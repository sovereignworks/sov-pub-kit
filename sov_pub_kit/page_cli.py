"""Signed page-check reports from page geometry JSON or EPUB3 files."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from xml.parsers import expat
import posixpath
import tempfile
import urllib.parse
import zipfile
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path

from sov_pub_kit.page_checker import PageGeometry, PageImage, PageLine, check_book_pages, summarize_vlm_dispatch

_MAX_JSON_BYTES = 32 * 1024 * 1024
_MAX_ENTRY_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


def _bad_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _sha256(unsigned: dict) -> str:
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_report(unsigned: dict, out_report: Path) -> dict:
    doc = dict(unsigned)
    doc["report_sha256"] = _sha256(unsigned)
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(out_report.parent), prefix=out_report.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, out_report)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return doc


def _build_report(title: str, pages: list, out_report: Path, vlm_backend: str, max_vlm_pages: int, min_dpi: float, min_font_pt: float) -> dict:
    rep = check_book_pages(pages, min_dpi=min_dpi, min_font_pt=min_font_pt)
    dispatch = summarize_vlm_dispatch(rep, backend=vlm_backend, max_vlm_pages=max_vlm_pages)
    unsigned = {
        "book_title": title,
        "ok": rep["ok"],
        "page_count": rep["page_count"],
        "error_count": rep["error_count"],
        "warn_count": rep["warn_count"],
        "findings": rep["findings"],
        "vlm_queue_pages": dispatch["selected_pages"],
        "vlm_backend": dispatch["backend"],
    }
    return _write_report(unsigned, Path(out_report))


def _parse_line(entry: object) -> PageLine:
    if not isinstance(entry, dict):
        raise ValueError("line entry must be an object")
    try:
        return PageLine(
            text=entry["text"], x0=entry["x0"], y0=entry["y0"], x1=entry["x1"], y1=entry["y1"],
            font_size_pt=entry["font_size_pt"], is_heading=entry.get("is_heading", False),
            paragraph_index=entry.get("paragraph_index"), paragraph_line_count=entry.get("paragraph_line_count"),
            line_in_paragraph=entry.get("line_in_paragraph"),
        )
    except KeyError:
        raise ValueError("line entry is missing a required field") from None


def _parse_image(entry: object) -> PageImage:
    if not isinstance(entry, dict):
        raise ValueError("image entry must be an object")
    try:
        return PageImage(
            image_id=entry["image_id"], x0=entry["x0"], y0=entry["y0"], x1=entry["x1"], y1=entry["y1"],
            dpi=entry["dpi"], bleed_allowed=entry.get("bleed_allowed", False),
        )
    except KeyError:
        raise ValueError("image entry is missing a required field") from None


def _parse_page(entry: object) -> PageGeometry:
    if not isinstance(entry, dict):
        raise ValueError("page entry must be an object")
    lines_raw = entry.get("lines", [])
    images_raw = entry.get("images", [])
    if not isinstance(lines_raw, list) or not isinstance(images_raw, list):
        raise ValueError("page lines and images must be lists")
    try:
        return PageGeometry(
            page_num=entry["page_num"], trim_width_pt=entry["trim_width_pt"], trim_height_pt=entry["trim_height_pt"],
            margin_top_pt=entry["margin_top_pt"], margin_bottom_pt=entry["margin_bottom_pt"],
            margin_inside_pt=entry["margin_inside_pt"], margin_outside_pt=entry["margin_outside_pt"],
            lines=tuple(_parse_line(item) for item in lines_raw), images=tuple(_parse_image(item) for item in images_raw),
            is_blank=entry.get("is_blank", False), chapter_start=entry.get("chapter_start", False),
        )
    except KeyError:
        raise ValueError("page entry is missing a required field") from None


_MAX_BOOK_TEXT_CHARS = 8 * 1024 * 1024
_MAX_SPINE_DOCS = 2000
_MAX_ENTRY_BYTES = 4 * 1024 * 1024
_INLINE_TAGS = frozenset({"a", "abbr", "acronym", "area", "audio", "b", "bdi", "bdo", "big", "button", "canvas", "cite", "code", "data", "datalist", "del", "dfn", "em", "embed", "font", "i", "iframe", "img", "input", "ins", "kbd", "label", "map", "mark", "math", "meter", "nobr", "object", "output", "picture", "progress", "q", "rp", "rt", "ruby", "s", "samp", "select", "slot", "small", "span", "strike", "strong", "sub", "sup", "svg", "textarea", "time", "tt", "u", "var", "video", "wbr", "tspan", "tref", "textpath", "altglyph"})
_O_RDONLY = getattr(os, "O_RDONLY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read_regular_bounded(path: Path, max_bytes: int) -> bytes:
    try:
        fd = os.open(path, _O_RDONLY | _O_NONBLOCK)
    except OSError:
        raise ValueError("cannot read pages JSON") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("pages JSON must be a regular file")
        if st.st_size > max_bytes:
            raise ValueError("pages JSON is too large")
        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ValueError("pages JSON is too large")
        return data
    except ValueError:
        raise
    except OSError:
        raise ValueError("cannot read pages JSON") from None
    finally:
        os.close(fd)


def run_pages_json(pages_json: Path, out_report: Path, *, vlm_backend: str = "local_qwen3_vl_32b", max_vlm_pages: int = 25, min_dpi: float = 300.0, min_font_pt: float = 8.0) -> dict:
    raw = _read_regular_bounded(Path(pages_json), _MAX_JSON_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("pages JSON must be UTF-8") from None
    depth = 0
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == chr(92):
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            if depth > 64:
                raise ValueError("JSON nesting exceeds maximum depth")
        elif ch in "}]":
            depth = max(0, depth - 1)
    try:
        data = json.loads(text, parse_constant=_bad_constant)
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise ValueError("malformed pages JSON") from None
    if not isinstance(data, dict):
        raise ValueError("pages JSON root must be an object")
    title = data.get("book_title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("book_title must be a non-blank string")
    pages_raw = data.get("pages")
    if not isinstance(pages_raw, list):
        raise ValueError("pages must be a list")
    try:
        pages = [_parse_page(entry) for entry in pages_raw]
    except OverflowError:
        raise ValueError("numeric value out of range") from None
    return _build_report(title.strip(), pages, Path(out_report), vlm_backend, max_vlm_pages, min_dpi, min_font_pt)


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _xml(data: bytes) -> ET.Element:
    parser = expat.ParserCreate()

    def _forbid(*_args: object) -> None:
        raise ValueError("XML DOCTYPE/ENTITY declarations are not allowed")

    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    try:
        parser.Parse(data, True)
    except ValueError:
        raise
    except (expat.ExpatError, LookupError):
        raise ValueError("malformed XML") from None
    try:
        return ET.fromstring(data)
    except (ET.ParseError, RecursionError, LookupError):
        raise ValueError("malformed XML") from None


def _zip_read(archive: zipfile.ZipFile, name: str, max_bytes: int = _MAX_ENTRY_BYTES) -> bytes:
    try:
        info = archive.getinfo(name)
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ValueError("unsupported EPUB compression method")
        with archive.open(info, "r") as fh:
            data = fh.read(max_bytes + 1)
    except ValueError:
        raise
    except (KeyError, OSError, RuntimeError, zipfile.BadZipFile, zlib.error, EOFError):
        raise ValueError("cannot read EPUB entry") from None
    if len(data) > max_bytes:
        raise ValueError("EPUB entry exceeds size limit")
    return data


def _blocks(data: bytes, budget: list[int] | None = None) -> list:
    root = _xml(data)
    rem = budget if budget is not None else [_MAX_BOOK_TEXT_CHARS]
    found: list = []
    buf: list[str] = []
    buf_heading = False

    def _flush() -> None:
        nonlocal buf_heading
        if not buf:
            return
        clean = " ".join("".join(buf).split())
        buf.clear()
        is_h = buf_heading
        buf_heading = False
        if not clean:
            return
        rem[0] -= len(clean)
        if rem[0] < 0:
            raise ValueError("EPUB extracted text exceeds budget")
        found.append((clean, is_h))

    skip_tags = frozenset({"head", "style", "script", "title", "meta", "link", "noscript", "template", "defs", "desc", "metadata"})
    start_node = root
    for cand in root.iter():
        if _local(cand.tag) == "body":
            start_node = cand
            break

    # Explicit iterative traversal: visits every rendered .text and .tail once in document order
    stack: list[tuple[str, object, bool]] = [("enter", start_node, False)]
    while stack:
        op, obj, in_h = stack.pop()
        if op == "text":
            if obj:
                if not buf:
                    buf_heading = in_h
                buf.append(str(obj))
        elif op == "leave_block":
            _flush()
        else:
            el = obj  # ET.Element
            kind = _local(el.tag)
            if kind in skip_tags:
                continue
            if kind == "br":
                _flush()
                continue
            is_block = kind not in _INLINE_TAGS
            child_h = in_h or (kind in _HEADINGS)
            if is_block:
                _flush()
                stack.append(("leave_block", None, False))
            for child in reversed(list(el)):
                if child.tail:
                    stack.append(("text", child.tail, child_h))
                stack.append(("enter", child, child_h))
            if el.text:
                stack.append(("text", el.text, child_h))
    _flush()
    return found


_LINES_PER_PAGE = 28


def _chapter_pages(start_num: int, blocks: list) -> list:
    if not blocks:
        return [
            PageGeometry(
                page_num=start_num,
                trim_width_pt=432.0,
                trim_height_pt=648.0,
                margin_top_pt=54.0,
                margin_bottom_pt=54.0,
                margin_inside_pt=54.0,
                margin_outside_pt=36.0,
                lines=(),
                images=(),
                is_blank=True,
                chapter_start=True,
            )
        ]
    pages: list = []
    pos = 0
    while pos < len(blocks):
        end = min(pos + _LINES_PER_PAGE, len(blocks))
        # Keep trailing headings with their following content (avoid synthetic HEADING_ORPHAN)
        if end < len(blocks):
            trim = end
            while trim > pos and blocks[trim - 1][1]:
                trim -= 1
            if trim > pos:
                end = trim
        chunk = blocks[pos:end]
        is_first = (pos == 0)
        pos = end
        page_num = start_num + len(pages)
        # Recto safe X=[54,396], Verso safe X=[36,378]; [60,360] is strictly inside both!
        lines = tuple(
            PageLine(
                text=text,
                x0=60.0,
                y0=60.0 + i * 18.0,
                x1=360.0,
                y1=72.0 + i * 18.0,
                font_size_pt=14.0 if is_heading else 11.0,
                is_heading=is_heading,
            )
            for i, (text, is_heading) in enumerate(chunk)
        )
        pages.append(
            PageGeometry(
                page_num=page_num,
                trim_width_pt=432.0,
                trim_height_pt=648.0,
                margin_top_pt=54.0,
                margin_bottom_pt=54.0,
                margin_inside_pt=54.0,
                margin_outside_pt=36.0,
                lines=lines,
                images=(),
                is_blank=False,
                chapter_start=is_first,
            )
        )
    return pages


def _extract_epub(epub_path: Path, override: str | None) -> tuple:
    if override is not None and (not isinstance(override, str) or not override.strip()):
        raise ValueError("book_title must be a non-blank string")
    try:
        with zipfile.ZipFile(epub_path) as archive:
            names: set = set()
            total = 0
            for info in archive.infolist():
                name = info.filename
                if "\\" in name or name.startswith("/") or ".." in name.split("/"):
                    raise ValueError("unsafe EPUB entry path")
                if info.is_dir():
                    names.add(name)
                    continue
                if info.file_size > _MAX_ENTRY_BYTES:
                    raise ValueError("EPUB entry is too large")
                total += info.file_size
                if total > _MAX_TOTAL_BYTES:
                    raise ValueError("EPUB contents are too large")
                names.add(name)
            if "META-INF/container.xml" not in names:
                raise ValueError("EPUB is missing container.xml")
            container = _xml(_zip_read(archive, "META-INF/container.xml"))
            opf_path = None
            for element in container.iter():
                if _local(element.tag) == "rootfile":
                    opf_path = element.get("full-path")
                    break
            if not opf_path or opf_path not in names:
                raise ValueError("EPUB is missing its package document")
            package = _xml(_zip_read(archive, opf_path))
            if _local(package.tag) != "package":
                raise ValueError("EPUB package document is invalid")
            title, manifest, spine = None, {}, []
            for element in package.iter():
                kind = _local(element.tag)
                if kind == "title" and title is None:
                    title = " ".join("".join(element.itertext()).split()) or None
                elif kind == "item" and element.get("id") and element.get("href"):
                    manifest[element.get("id")] = (element.get("href"), element.get("properties") or "", element.get("media-type") or "")
                elif kind == "itemref" and element.get("idref"):
                    spine.append(element.get("idref"))
            book_title = override.strip() if override is not None else title
            if not book_title:
                raise ValueError("EPUB is missing dc:title")
            base = posixpath.dirname(opf_path)
            if len(spine) > _MAX_SPINE_DOCS:
                raise ValueError("EPUB spine exceeds document limit")
            docs: list = []
            seen_idrefs: set[str] = set()
            seen_docs: set[str] = set()
            for idref in spine:
                if idref in seen_idrefs:
                    raise ValueError("duplicate EPUB spine idref")
                seen_idrefs.add(idref)
                if idref not in manifest:
                    raise ValueError("EPUB spine references an unknown manifest item")
                href, properties, media_type = manifest[idref]
                if "nav" in properties.split():
                    continue
                raw_href = urllib.parse.unquote(href.split("#", 1)[0])
                if not raw_href or raw_href.startswith("/"):
                    raise ValueError("unsafe EPUB spine path")
                resolved = posixpath.normpath(posixpath.join(base, raw_href)) if base else posixpath.normpath(raw_href)
                if resolved.startswith("../") or resolved not in names:
                    raise ValueError("EPUB spine document is missing")
                if media_type not in ("", "application/xhtml+xml"):
                    continue
                if resolved in seen_docs:
                    raise ValueError("duplicate EPUB spine document")
                seen_docs.add(resolved)
                docs.append(resolved)
            if not docs:
                raise ValueError("EPUB has no spine XHTML documents")
            budget = [_MAX_BOOK_TEXT_CHARS]
            pages = []
            for doc in docs:
                pages.extend(_chapter_pages(len(pages) + 1, _blocks(_zip_read(archive, doc), budget)))
            return book_title, pages
    except ValueError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError):
        raise ValueError("invalid EPUB archive") from None


def run_epub(epub_path: Path, out_report: Path, *, book_title: str | None = None, vlm_backend: str = "local_qwen3_vl_32b", max_vlm_pages: int = 25, min_dpi: float = 300.0, min_font_pt: float = 8.0) -> dict:
    title, pages = _extract_epub(Path(epub_path), book_title)
    return _build_report(title, pages, Path(out_report), vlm_backend, max_vlm_pages, min_dpi, min_font_pt)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="page_cli")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--pages-json", type=Path)
    group.add_argument("--epub", type=Path)
    parser.add_argument("--out-report", type=Path, required=True)
    parser.add_argument("--book-title")
    parser.add_argument("--vlm-backend", default="local_qwen3_vl_32b")
    parser.add_argument("--max-vlm-pages", type=int, default=25)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 1
    try:
        if args.pages_json is not None:
            doc = run_pages_json(args.pages_json, args.out_report, vlm_backend=args.vlm_backend, max_vlm_pages=args.max_vlm_pages)
        else:
            doc = run_epub(args.epub, args.out_report, book_title=args.book_title, vlm_backend=args.vlm_backend, max_vlm_pages=args.max_vlm_pages)
    except (ValueError, OSError, zipfile.BadZipFile, RecursionError, OverflowError):
        return 1
    return 0 if doc["ok"] is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
