"""Signed page-check reports from page geometry JSON or EPUB3 files."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import stat
import tempfile
import zipfile
from pathlib import Path

from sov_pub_kit.epub_extract import _blocks, _chapter_pages, _extract_epub, _xml
from sov_pub_kit.pdf_extract import extract_pdf_pages
from sov_pub_kit.page_checker import (
    PageGeometry,
    PageImage,
    PageLine,
    check_book_pages,
    summarize_vlm_dispatch,
)

_MAX_JSON_BYTES = 32 * 1024 * 1024


def _bad_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _sha256(unsigned: dict) -> str:
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_report(unsigned: dict, out_report: Path, *, hmac_key: bytes | None = None) -> dict:
    doc = dict(unsigned)
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    doc["report_sha256"] = hashlib.sha256(canonical).hexdigest()
    if hmac_key is not None:
        if (
            not isinstance(hmac_key, (bytes, bytearray))
            or len(hmac_key) < 16
            or not bytes(hmac_key).strip()
        ):
            raise ValueError("hmac_key must be non-whitespace bytes of at least 16 bytes")
        doc["report_hmac_sha256"] = hmac.new(hmac_key, canonical, hashlib.sha256).hexdigest()
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(out_report.parent), prefix=out_report.name + ".", suffix=".tmp"
    )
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


def _build_report(
    title: str,
    pages: list,
    out_report: Path,
    vlm_backend: str,
    max_vlm_pages: int,
    min_dpi: float,
    min_font_pt: float,
    *,
    hmac_key: bytes | None = None,
) -> dict:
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
    return _write_report(unsigned, Path(out_report), hmac_key=hmac_key)


def _parse_line(entry: object) -> PageLine:
    if not isinstance(entry, dict):
        raise ValueError("line entry must be an object")
    try:
        return PageLine(
            text=entry["text"],
            x0=entry["x0"],
            y0=entry["y0"],
            x1=entry["x1"],
            y1=entry["y1"],
            font_size_pt=entry["font_size_pt"],
            is_heading=entry.get("is_heading", False),
            paragraph_index=entry.get("paragraph_index"),
            paragraph_line_count=entry.get("paragraph_line_count"),
            line_in_paragraph=entry.get("line_in_paragraph"),
        )
    except KeyError:
        raise ValueError("line entry is missing a required field") from None


def _parse_image(entry: object) -> PageImage:
    if not isinstance(entry, dict):
        raise ValueError("image entry must be an object")
    try:
        return PageImage(
            image_id=entry["image_id"],
            x0=entry["x0"],
            y0=entry["y0"],
            x1=entry["x1"],
            y1=entry["y1"],
            dpi=entry["dpi"],
            bleed_allowed=entry.get("bleed_allowed", False),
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
            page_num=entry["page_num"],
            trim_width_pt=entry["trim_width_pt"],
            trim_height_pt=entry["trim_height_pt"],
            margin_top_pt=entry["margin_top_pt"],
            margin_bottom_pt=entry["margin_bottom_pt"],
            margin_inside_pt=entry["margin_inside_pt"],
            margin_outside_pt=entry["margin_outside_pt"],
            lines=tuple(_parse_line(item) for item in lines_raw),
            images=tuple(_parse_image(item) for item in images_raw),
            is_blank=entry.get("is_blank", False),
            chapter_start=entry.get("chapter_start", False),
        )
    except KeyError:
        raise ValueError("page entry is missing a required field") from None


_MAX_ENTRY_BYTES = 4 * 1024 * 1024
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


def run_pages_json(
    pages_json: Path,
    out_report: Path,
    *,
    vlm_backend: str = "local_qwen3_vl_32b",
    max_vlm_pages: int = 25,
    min_dpi: float = 300.0,
    min_font_pt: float = 8.0,
    hmac_key: bytes | None = None,
) -> dict:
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
    return _build_report(
        title.strip(),
        pages,
        Path(out_report),
        vlm_backend,
        max_vlm_pages,
        min_dpi,
        min_font_pt,
        hmac_key=hmac_key,
    )


def run_pdf(
    pdf_path: Path,
    out_report: Path,
    *,
    book_title: str | None = None,
    vlm_backend: str = "local_qwen3_vl_32b",
    max_vlm_pages: int = 25,
    min_dpi: float = 300.0,
    min_font_pt: float = 8.0,
    hmac_key: bytes | None = None,
) -> dict:
    pages = extract_pdf_pages(Path(pdf_path))
    title = (
        book_title.strip()
        if isinstance(book_title, str) and book_title.strip()
        else Path(pdf_path).stem
    )
    return _build_report(
        title,
        pages,
        Path(out_report),
        vlm_backend,
        max_vlm_pages,
        min_dpi,
        min_font_pt,
        hmac_key=hmac_key,
    )


def run_epub(
    epub_path: Path,
    out_report: Path,
    *,
    book_title: str | None = None,
    vlm_backend: str = "local_qwen3_vl_32b",
    max_vlm_pages: int = 25,
    min_dpi: float = 300.0,
    min_font_pt: float = 8.0,
    hmac_key: bytes | None = None,
) -> dict:
    title, pages = _extract_epub(Path(epub_path), book_title)
    return _build_report(
        title,
        pages,
        Path(out_report),
        vlm_backend,
        max_vlm_pages,
        min_dpi,
        min_font_pt,
        hmac_key=hmac_key,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="page_cli")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--pages-json", type=Path)
    group.add_argument("--epub", type=Path)
    group.add_argument("--pdf", type=Path)
    parser.add_argument("--out-report", type=Path, required=True)
    parser.add_argument("--book-title")
    parser.add_argument("--vlm-backend", default="local_qwen3_vl_32b")
    parser.add_argument("--max-vlm-pages", type=int, default=25)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 1
    try:
        hk = (
            os.environ["SOV_PUB_REPORTS_HMAC_KEY"].encode("utf-8")
            if "SOV_PUB_REPORTS_HMAC_KEY" in os.environ
            else None
        )
        if args.pages_json is not None:
            doc = run_pages_json(
                args.pages_json,
                args.out_report,
                vlm_backend=args.vlm_backend,
                max_vlm_pages=args.max_vlm_pages,
                hmac_key=hk,
            )
        elif args.pdf is not None:
            doc = run_pdf(
                args.pdf,
                args.out_report,
                book_title=args.book_title,
                vlm_backend=args.vlm_backend,
                max_vlm_pages=args.max_vlm_pages,
                hmac_key=hk,
            )
        else:
            doc = run_epub(
                args.epub,
                args.out_report,
                book_title=args.book_title,
                vlm_backend=args.vlm_backend,
                max_vlm_pages=args.max_vlm_pages,
                hmac_key=hk,
            )
    except (ValueError, OSError, zipfile.BadZipFile, RecursionError, OverflowError):
        return 1
    return 0 if doc["ok"] is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
