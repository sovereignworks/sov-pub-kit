"""EPUB3 XML/ZIP extraction and pagination helpers for page_cli."""

from __future__ import annotations

import os
import posixpath
import stat
import urllib.parse
from xml.parsers import expat
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

from sov_pub_kit.page_checker import PageGeometry, PageLine

_MAX_ENTRY_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_MAX_BOOK_TEXT_CHARS = 8 * 1024 * 1024
_MAX_SPINE_DOCS = 2000
_INLINE_TAGS = frozenset(
    {
        "a",
        "abbr",
        "acronym",
        "area",
        "audio",
        "b",
        "bdi",
        "bdo",
        "big",
        "button",
        "canvas",
        "cite",
        "code",
        "data",
        "datalist",
        "del",
        "dfn",
        "em",
        "embed",
        "font",
        "i",
        "iframe",
        "img",
        "input",
        "ins",
        "kbd",
        "label",
        "map",
        "mark",
        "math",
        "meter",
        "nobr",
        "object",
        "output",
        "picture",
        "progress",
        "q",
        "rp",
        "rt",
        "ruby",
        "s",
        "samp",
        "select",
        "slot",
        "small",
        "span",
        "strike",
        "strong",
        "sub",
        "sup",
        "svg",
        "textarea",
        "time",
        "tt",
        "u",
        "var",
        "video",
        "wbr",
        "tspan",
        "tref",
        "textpath",
        "altglyph",
    }
)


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

    skip_tags = frozenset(
        {
            "head",
            "style",
            "script",
            "title",
            "meta",
            "link",
            "noscript",
            "template",
            "defs",
            "desc",
            "metadata",
        }
    )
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
        is_first = pos == 0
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
                    manifest[element.get("id")] = (
                        element.get("href"),
                        element.get("properties") or "",
                        element.get("media-type") or "",
                    )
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
                resolved = (
                    posixpath.normpath(posixpath.join(base, raw_href))
                    if base
                    else posixpath.normpath(raw_href)
                )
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
                pages.extend(
                    _chapter_pages(len(pages) + 1, _blocks(_zip_read(archive, doc), budget))
                )
            return book_title, pages
    except ValueError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError):
        raise ValueError("invalid EPUB archive") from None
