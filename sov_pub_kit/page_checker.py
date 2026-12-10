"""Deterministic Publishing Page Checker with local-only VLM queue dispatch."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass

TOL = 1e-6
OVL = 0.5
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_LOCAL_BACKEND_RE = re.compile(r"\Alocal_[a-z0-9][a-z0-9_-]{0,63}\Z")
_ED = tuple(
    re.compile(p, re.I)
    for p in (
        r"\bTODO\b",
        r"\bTBD\b",
        r"\bFIXME\b",
        r"\bTK\b",
        r"\bXXX\b",
        r"\[INSERT",
        r"\?\?\?",
        r"lorem\s+ipsum",
    )
)


def _num(v: object) -> float:
    if type(v) is bool or not isinstance(v, (int, float)):
        raise ValueError("invalid number")
    f = float(v)
    if not math.isfinite(f) or f < 0:
        raise ValueError("invalid number")
    return f


def _pos_int(v: object) -> int:
    if type(v) is not int or v < 1:
        raise ValueError("invalid int")
    return v


def _nonneg_int(v: object) -> int:
    if type(v) is not int or v < 0:
        raise ValueError("invalid non-negative int")
    return v


def _strict_bool(v: object, name: str) -> bool:
    if type(v) is not bool:
        raise ValueError(f"{name} must be bool")
    return v


def _box(x0: float, y0: float, x1: float, y1: float) -> None:
    if x0 >= x1 or y0 >= y1:
        raise ValueError("invalid box")


@dataclass(frozen=True)
class PageLine:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    font_size_pt: float
    is_heading: bool = False
    paragraph_index: int | None = None
    paragraph_line_count: int | None = None
    line_in_paragraph: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise ValueError("text must be str")
        xs = [_num(v) for v in (self.x0, self.y0, self.x1, self.y1)]
        object.__setattr__(self, "x0", xs[0])
        object.__setattr__(self, "y0", xs[1])
        object.__setattr__(self, "x1", xs[2])
        object.__setattr__(self, "y1", xs[3])
        _box(*xs)
        fs = _num(self.font_size_pt)
        if fs <= 0:
            raise ValueError("font_size_pt must be positive")
        object.__setattr__(self, "font_size_pt", fs)
        _strict_bool(self.is_heading, "is_heading")
        if self.paragraph_index is not None:
            _nonneg_int(self.paragraph_index)
        if self.paragraph_line_count is not None:
            _pos_int(self.paragraph_line_count)
        if self.line_in_paragraph is not None:
            _pos_int(self.line_in_paragraph)
        if (
            self.paragraph_line_count is not None
            and self.line_in_paragraph is not None
            and self.line_in_paragraph > self.paragraph_line_count
        ):
            raise ValueError("line_in_paragraph exceeds paragraph_line_count")


@dataclass(frozen=True)
class PageImage:
    image_id: str
    x0: float
    y0: float
    x1: float
    y1: float
    dpi: float
    bleed_allowed: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.image_id, str) or not self.image_id.strip():
            raise ValueError("image_id must be non-empty str")
        xs = [_num(v) for v in (self.x0, self.y0, self.x1, self.y1)]
        object.__setattr__(self, "x0", xs[0])
        object.__setattr__(self, "y0", xs[1])
        object.__setattr__(self, "x1", xs[2])
        object.__setattr__(self, "y1", xs[3])
        _box(*xs)
        d = _num(self.dpi)
        if d <= 0:
            raise ValueError("dpi must be positive")
        object.__setattr__(self, "dpi", d)
        _strict_bool(self.bleed_allowed, "bleed_allowed")


@dataclass(frozen=True)
class PageGeometry:
    page_num: int
    trim_width_pt: float
    trim_height_pt: float
    margin_top_pt: float
    margin_bottom_pt: float
    margin_inside_pt: float
    margin_outside_pt: float
    lines: tuple[PageLine, ...] = ()
    images: tuple[PageImage, ...] = ()
    is_blank: bool = False
    chapter_start: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "page_num", _pos_int(self.page_num))
        tw, th = _num(self.trim_width_pt), _num(self.trim_height_pt)
        if tw <= 0 or th <= 0:
            raise ValueError("trim dimensions must be positive")
        object.__setattr__(self, "trim_width_pt", tw)
        object.__setattr__(self, "trim_height_pt", th)
        mt, mb, mi, mo = (
            _num(v)
            for v in (
                self.margin_top_pt,
                self.margin_bottom_pt,
                self.margin_inside_pt,
                self.margin_outside_pt,
            )
        )
        if mi + mo >= tw or mt + mb >= th:
            raise ValueError("margins exceed trim area")
        object.__setattr__(self, "margin_top_pt", mt)
        object.__setattr__(self, "margin_bottom_pt", mb)
        object.__setattr__(self, "margin_inside_pt", mi)
        object.__setattr__(self, "margin_outside_pt", mo)
        if not isinstance(self.lines, tuple) or not all(
            isinstance(ln, PageLine) for ln in self.lines
        ):
            raise ValueError("lines must be tuple of PageLine")
        if not isinstance(self.images, tuple) or not all(
            isinstance(im, PageImage) for im in self.images
        ):
            raise ValueError("images must be tuple of PageImage")
        _strict_bool(self.is_blank, "is_blank")
        _strict_bool(self.chapter_start, "chapter_start")


@dataclass(frozen=True)
class PageFinding:
    page_num: int
    code: str
    severity: str
    message: str
    needs_vlm_review: bool = False


def _safe(page: PageGeometry) -> tuple[float, float, float, float]:
    if page.page_num % 2:
        return (
            page.margin_inside_pt,
            page.margin_top_pt,
            page.trim_width_pt - page.margin_outside_pt,
            page.trim_height_pt - page.margin_bottom_pt,
        )
    return (
        page.margin_outside_pt,
        page.margin_top_pt,
        page.trim_width_pt - page.margin_inside_pt,
        page.trim_height_pt - page.margin_bottom_pt,
    )


def _out(
    x0: float, y0: float, x1: float, y1: float, sx0: float, sy0: float, sx1: float, sy1: float
) -> bool:
    return x0 < sx0 - TOL or x1 > sx1 + TOL or y0 < sy0 - TOL or y1 > sy1 + TOL


def _ov(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def check_page(
    page: PageGeometry, *, min_dpi: float = 300.0, min_font_pt: float = 8.0
) -> list[PageFinding]:
    if not isinstance(page, PageGeometry):
        raise ValueError("page must be PageGeometry")
    min_dpi, min_font_pt = _num(min_dpi), _num(min_font_pt)
    out: list[PageFinding] = []
    sx0, sy0, sx1, sy1 = _safe(page)
    pn = page.page_num
    for ln in page.lines:
        if _out(ln.x0, ln.y0, ln.x1, ln.y1, sx0, sy0, sx1, sy1):
            out.append(PageFinding(pn, "MARGIN_VIOLATION", "error", "Line outside safe margins"))
        if ln.font_size_pt < min_font_pt:
            out.append(PageFinding(pn, "TINY_FONT", "warn", "Font below minimum"))
        if any(p.search(ln.text) for p in _ED):
            out.append(PageFinding(pn, "EDITORIAL_MARKER", "error", "Editorial marker", True))
    for im in page.images:
        if not im.bleed_allowed and _out(im.x0, im.y0, im.x1, im.y1, sx0, sy0, sx1, sy1):
            out.append(PageFinding(pn, "MARGIN_VIOLATION", "error", "Image outside safe margins"))
        if im.dpi < min_dpi:
            out.append(PageFinding(pn, "LOW_IMAGE_DPI", "error", "Low image DPI"))
    ls = list(page.lines)
    done = False
    for i in range(len(ls)):
        if done:
            break
        for j in range(i + 1, len(ls)):
            a, b = ls[i], ls[j]
            if _ov(a.x0, a.x1, b.x0, b.x1) > OVL and _ov(a.y0, a.y1, b.y0, b.y1) > OVL:
                out.append(PageFinding(pn, "TEXT_OVERLAP", "error", "Lines overlap"))
                done = True
                break
    if ls:
        ord_ls = sorted(ls, key=lambda x: (x.y0, x.x0))
        f, l = ord_ls[0], ord_ls[-1]
        if (
            f.paragraph_line_count is not None
            and f.line_in_paragraph is not None
            and f.paragraph_line_count >= 2
            and f.line_in_paragraph == f.paragraph_line_count
        ):
            out.append(PageFinding(pn, "WIDOW_LINE", "warn", "Widow line"))
        if (
            l.paragraph_line_count is not None
            and l.line_in_paragraph is not None
            and l.paragraph_line_count >= 2
            and l.line_in_paragraph == 1
        ):
            out.append(PageFinding(pn, "ORPHAN_LINE", "warn", "Orphan line"))
        if l.is_heading:
            out.append(PageFinding(pn, "HEADING_ORPHAN", "error", "Heading orphan"))
    return out


def _fd(f: PageFinding) -> dict[str, object]:
    return {
        "page_num": f.page_num,
        "code": f.code,
        "severity": f.severity,
        "message": f.message,
        "needs_vlm_review": f.needs_vlm_review,
    }


def check_book_pages(
    pages, *, min_dpi: float = 300.0, min_font_pt: float = 8.0
) -> dict[str, object]:
    pl = list(pages)
    for pg in pl:
        if not isinstance(pg, PageGeometry):
            raise ValueError("pages must contain PageGeometry instances")
    nums = [p.page_num for p in pl]
    exp = list(range(1, len(pl) + 1))
    allf: list[PageFinding] = []
    if sorted(nums) != exp or len(set(nums)) != len(nums):
        allf.append(PageFinding(0, "PAGE_SEQUENCE_GAP", "error", "Page sequence gap"))
    by = {p.page_num: p for p in pl}
    mx = max(nums) if nums else 0
    for pg in pl:
        allf.extend(check_page(pg, min_dpi=min_dpi, min_font_pt=min_font_pt))
        blank = pg.is_blank or (not pg.lines and not pg.images)
        if blank and pg.page_num != mx:
            nxt = by.get(pg.page_num + 1)
            if not (pg.page_num % 2 == 0 and nxt and nxt.chapter_start):
                allf.append(
                    PageFinding(
                        pg.page_num, "UNEXPECTED_BLANK_PAGE", "warn", "Unexpected blank", True
                    )
                )
    ec = sum(1 for f in allf if f.severity == "error")
    wc = sum(1 for f in allf if f.severity == "warn")
    body: dict[str, object] = {
        "ok": ec == 0,
        "page_count": len(pl),
        "error_count": ec,
        "warn_count": wc,
        "findings": [_fd(f) for f in allf],
        "vlm_queue_pages": sorted({f.page_num for f in allf if f.needs_vlm_review}),
    }
    body["report_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return body


def summarize_vlm_dispatch(
    report: dict, *, backend: str = "local_qwen3_vl_32b", max_vlm_pages: int = 25
) -> dict[str, object]:
    if type(report) is not dict:
        raise ValueError("report must be dict")
    max_vlm_pages = _pos_int(max_vlm_pages)
    if not isinstance(backend, str) or _LOCAL_BACKEND_RE.fullmatch(backend) is None:
        raise ValueError("valid local_* backend required")
    sha = report.get("report_sha256")
    if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
        raise ValueError("invalid report_sha256")
    q = report.get("vlm_queue_pages")
    if not isinstance(q, list):
        raise ValueError("invalid vlm_queue_pages")
    validated = [_pos_int(p) for p in q]
    sel = validated[:max_vlm_pages]
    return {
        "backend": backend,
        "selected_pages": sel,
        "deferred_count": max(0, len(validated) - len(sel)),
        "report_sha256": sha,
    }
