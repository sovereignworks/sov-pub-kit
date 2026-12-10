"""Real-PDF page geometry extraction via bounded Poppler `pdftotext -bbox-layout`."""

from __future__ import annotations

import math
import os
from pathlib import Path
import selectors
import shutil
import stat
import subprocess
import tempfile
import time

from sov_pub_kit.epub_extract import _local, _xml
from sov_pub_kit.page_checker import PageGeometry, PageLine

_MAX_PDF_BYTES = 32 * 1024 * 1024
_MAX_BBOX_XML_BYTES = 16 * 1024 * 1024
_MAX_PAGES = 2000
_POPPLER_XHTML_DOCTYPE = (
    b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
    b'"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">'
)


def _fnum(raw: object, label: str = "number") -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str, bytes)):
        raise ValueError(f"invalid {label}")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {label}") from None
    if not math.isfinite(val):
        raise ValueError(f"non-finite {label}")
    return val


def _read_regular_pdf(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"cannot open PDF: {exc}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("PDF path must be a regular file")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, _MAX_PDF_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > _MAX_PDF_BYTES:
                raise ValueError("PDF exceeds maximum byte limit")
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if not data.startswith(b"%PDF-"):
        raise ValueError("invalid PDF header")
    return data


def _strip_poppler_prolog_doctype(xml_bytes: bytes) -> bytes:
    """Strip ONLY Poppler's exact benign XHTML DOCTYPE when at the XML prolog (zero internal subset)."""
    idx = xml_bytes.find(_POPPLER_XHTML_DOCTYPE)
    if idx == -1:
        return xml_bytes
    prefix = xml_bytes[:idx].lstrip(b"\xef\xbb\xbf \t\r\n").rstrip(b" \t\r\n")
    if prefix == b"" or (
        prefix.startswith(b"<?xml") and prefix.endswith(b"?>") and b"<" not in prefix[1:]
    ):
        return xml_bytes[:idx] + xml_bytes[idx + len(_POPPLER_XHTML_DOCTYPE) :]
    return xml_bytes


def parse_bbox_layout_xml(xml_bytes: bytes) -> list[PageGeometry]:
    """Parse `pdftotext -bbox-layout` XML into deterministic PageGeometry records."""
    if len(xml_bytes) > _MAX_BBOX_XML_BYTES:
        raise ValueError("bbox-layout XML exceeds size cap")
    root = _xml(_strip_poppler_prolog_doctype(xml_bytes))
    pages: list[PageGeometry] = []
    for el in root.iter():
        if _local(el.tag) != "page":
            continue
        if len(pages) >= _MAX_PAGES:
            raise ValueError("PDF exceeds maximum page count")
        w, h = (
            _fnum(el.attrib.get("width", "432.0"), "width"),
            _fnum(el.attrib.get("height", "648.0"), "height"),
        )
        if w <= 0 or h <= 0:
            raise ValueError("invalid page dimensions in bbox XML")
        plines: list[PageLine] = []
        for sub in el.iter():
            if _local(sub.tag) != "line":
                continue
            words = [
                w_el.text.strip()
                for w_el in sub.iter()
                if _local(w_el.tag) == "word" and w_el.text and w_el.text.strip()
            ]
            text = " ".join(words).strip()
            if not text:
                continue
            x0, y0 = _fnum(sub.attrib.get("xMin"), "xMin"), _fnum(sub.attrib.get("yMin"), "yMin")
            x1, y1 = _fnum(sub.attrib.get("xMax"), "xMax"), _fnum(sub.attrib.get("yMax"), "yMax")
            if x1 < x0 or y1 < y0:
                raise ValueError("inverted line bounding box in bbox XML")
            font_pt = max(6.0, round((y1 - y0) * 0.85, 2))
            plines.append(
                PageLine(
                    text=text,
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    font_size_pt=font_pt,
                    is_heading=font_pt >= 14.0,
                )
            )
        pages.append(
            PageGeometry(len(pages) + 1, w, h, 54.0, 54.0, 54.0, 54.0, lines=tuple(plines))
        )
    if not pages:
        raise ValueError("bbox-layout XML contained no pages")
    return pages


def _run_pdftotext_bounded(raw_pdf: bytes, *, timeout_s: float = 60.0) -> bytes:
    """Run Poppler `pdftotext -bbox-layout` on a private snapshot with strict deadline and cleanup."""
    snap_path: str | None = None
    proc = None
    sel = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            snap_path = tf.name
            tf.write(raw_pdf)
        sel = selectors.DefaultSelector()
        proc = subprocess.Popen(
            ["pdftotext", "-bbox-layout", snap_path, "-"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        sel.register(fd, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout_s
        chunks, total = [], 0
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise ValueError("pdftotext timed out")
            events = sel.select(min(rem, 0.25))
            if not events:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(fd, _MAX_BBOX_XML_BYTES + 1 - total)
            except BlockingIOError:
                continue
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > _MAX_BBOX_XML_BYTES:
                raise ValueError("pdftotext output exceeded byte cap")
        rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        out = b"".join(chunks)
        if rc != 0 or not out:
            raise ValueError(f"pdftotext failed (rc={rc})")
        return out
    except subprocess.TimeoutExpired:
        raise ValueError("pdftotext timed out") from None
    finally:
        if sel is not None:
            try:
                sel.close()
            except Exception:
                pass
        if proc is not None:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        if snap_path is not None:
            try:
                os.unlink(snap_path)
            except OSError:
                pass


def extract_pdf_pages(pdf_path: Path, *, timeout_s: float = 60.0) -> list[PageGeometry]:
    """Extract real PageGeometry via bounded Poppler `pdftotext -bbox-layout` (fail closed if absent)."""
    raw = _read_regular_pdf(Path(pdf_path))
    if not shutil.which("pdftotext"):
        raise RuntimeError("PDF geometry extraction requires `pdftotext` (poppler-utils)")
    return parse_bbox_layout_xml(_run_pdftotext_bounded(raw, timeout_s=timeout_s))
