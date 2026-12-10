"""Pure-stdlib cross-artifact validation & interior layout helpers for SOV App v1.2."""

from __future__ import annotations

import hashlib
import math
import os
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sov_pub_kit.channels import BookSpec, validate_isbn13
from sov_pub_kit.print_pdf import render_typst_source
from sov_pub_kit.publishing import Chapter, run_preflight

_KDP_THICKNESS = {
    "white": 0.002252,
    "cream": 0.0025,
    "color_standard": 0.002252,
    "color_premium": 0.002347,
}
_INGRAM_THICKNESS = {
    "white": 0.002252,
    "cream": 0.002304,
    "color_standard": 0.002252,
    "color_premium": 0.002347,
}
_TRIM_DIMS = {
    "5x8": (5.0, 8.0),
    "5.25x8": (5.25, 8.0),
    "5.5x8.5": (5.5, 8.5),
    "6x9": (6.0, 9.0),
    "6.14x9.21": (6.14, 9.21),
    "7x10": (7.0, 10.0),
    "8.25x11": (8.25, 11.0),
    "8.5x11": (8.5, 11.0),
}
_VALID_COVER_KINDS = frozenset(
    {"kdp_ebook", "kdp_paperback", "kdp_hardcover", "ingram_paperback", "ingram_hardcover"}
)
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_MAX_COVER_FILES = 12
_MAX_COVER_FILE_BYTES = 100 * 1024 * 1024


def parse_chapters(raw_chapters: list[dict[str, Any]]) -> list[Chapter]:
    if not raw_chapters:
        raise ValueError("chapters must contain at least one chapter")
    out: list[Chapter] = []
    for idx, item in enumerate(raw_chapters, start=1):
        cid = str(item.get("chapter_id") or f"ch_{idx:03d}")
        title = str(item.get("title") or f"Chapter {idx}").strip()
        md = str(item.get("markdown") or item.get("text") or "").strip()
        out.append(Chapter(chapter_id=cid, title=title, markdown=md))
    return out


def validate_book_brief(brief: dict[str, Any]) -> dict[str, Any]:
    for key in ("title", "author", "genre"):
        if not str(brief.get(key) or "").strip():
            raise ValueError(f"sov.book.brief@1 missing required field: {key}")
    trim = str(brief.get("trim_size") or "6x9")
    if trim not in _TRIM_DIMS:
        raise ValueError(f"Unsupported trim_size: {trim!r}")
    paper = str(brief.get("paper_type") or "cream")
    if paper not in _KDP_THICKNESS:
        raise ValueError(f"Unsupported paper_type: {paper!r}")
    isbn = str(brief.get("isbn") or "").strip()
    if isbn:
        validate_isbn13(isbn)
    return {
        **dict(brief),
        "trim_size": trim,
        "paper_type": paper,
        "language": str(brief.get("language") or "en"),
    }


def _expected_spine(kind: str, page_count: int, paper_type: str) -> float:
    table = _INGRAM_THICKNESS if kind.startswith("ingram_") else _KDP_THICKNESS
    is_hc = kind in ("kdp_hardcover", "ingram_hardcover")
    return round(page_count * table[paper_type] + (0.24 if is_hc else 0.0), 4)


def _verify_one_cover_file(fmt: dict[str, Any], roots: list[Path]) -> tuple[str, bytes, str] | None:
    kind, fid, raw_p = (
        str(fmt.get("kind") or ""),
        str(fmt.get("format_id") or ""),
        str(fmt.get("path") or ""),
    )
    if (
        kind not in _VALID_COVER_KINDS
        or not _SAFE_ID_RE.fullmatch(fid)
        or "\x00" in raw_p
        or not raw_p
    ):
        return None
    cand = Path(raw_p)
    if cand.is_symlink():
        return None
    resolved = cand.resolve()
    if roots and not any(resolved.is_relative_to(r) for r in roots):
        return None
    if not resolved.is_file() or resolved.stat().st_size > _MAX_COVER_FILE_BYTES:
        return None
    raw = resolved.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != str(fmt.get("sha256") or ""):
        return None
    ext = ".jpg" if kind == "kdp_ebook" else ".pdf"
    return (f"cover/{fid}{ext}", raw, digest)


def read_verified_cover_bytes(
    cover_package: dict[str, Any],
    allowed_roots: Sequence[Path] = (),
) -> tuple[bool, str, list[tuple[str, bytes, str]]]:
    """Read each cover file ONCE, enforce root confinement & no symlinks, and verify SHA-256."""
    formats = cover_package.get("formats") or []
    if not formats or len(formats) > _MAX_COVER_FILES:
        return False, "Cover artifact verification failed", []
    roots = [Path(r).resolve() for r in allowed_roots]
    blobs: list[tuple[str, bytes, str]] = []
    seen_names: set[str] = set()
    for fmt in formats:
        item = _verify_one_cover_file(fmt, roots)
        if item is None or item[0] in seen_names:
            return False, "Cover artifact verification failed", []
        seen_names.add(item[0])
        blobs.append(item)
    return True, f"Verified {len(blobs)} cover artifacts (single-read SHA-256 match)", blobs


def check_spine_parity(
    page_count: int, paper_type: str, cover_package: dict[str, Any]
) -> tuple[bool, str]:
    formats = cover_package.get("formats") or []
    if any(str(f.get("kind") or "") not in _VALID_COVER_KINDS for f in formats):
        return False, "Cover package contains unsupported format kind"
    print_fmts = [f for f in formats if f.get("kind") != "kdp_ebook"]
    if not print_fmts:
        return True, "eBook-only package (no print spine check needed)"
    for fmt in print_fmts:
        try:
            actual = float(fmt["spine_in"])
        except (KeyError, TypeError, ValueError):
            return False, f"Invalid spine_in on {fmt.get('format_id')}"
        expected = _expected_spine(str(fmt["kind"]), page_count, paper_type)
        if not (math.isfinite(actual) and abs(actual - expected) <= 0.005):
            return (
                False,
                f"Spine mismatch on {fmt['format_id']}: cover={actual}in vs {page_count}pp={expected:.4f}in",
            )
    return (
        True,
        f"Interior {page_count} pp ({paper_type}) matches all {len(print_fmts)} print spines",
    )


def compile_interior_spec(
    brief: dict[str, Any], raw_chapters: list[dict[str, Any]], out_dir: Path
) -> dict[str, Any]:
    """Render deterministic KDP interior Typst source & computed page_count for Cover Studio spine sizing."""
    clean = validate_book_brief(brief)
    chapters = parse_chapters(raw_chapters)
    trim_w, trim_h = _TRIM_DIMS[clean["trim_size"]]
    spec = BookSpec(
        title=str(clean["title"]),
        author=str(clean["author"]),
        language=str(clean["language"]),
        isbn13=str(clean.get("isbn") or "") or None,
        trim_inches=(trim_w, trim_h),
    )
    typst_src = render_typst_source(spec, chapters)
    out_dir.mkdir(parents=True, exist_ok=True)
    typ_path = (out_dir / "interior.typ").resolve()
    tmp_typ = typ_path.with_name(f".interior.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_typ.write_text(typst_src, encoding="utf-8")
        os.replace(tmp_typ, typ_path)
    finally:
        tmp_typ.unlink(missing_ok=True)
    total_words = sum(len(ch.markdown.split()) for ch in chapters)
    words_per_page = max(160, int(265 * (trim_w * trim_h) / 54.0))
    body_pages = sum(
        max(2, math.ceil(len(ch.markdown.split()) / words_per_page)) for ch in chapters
    )
    raw_pages = 6 + body_pages
    exact_pages = max(24, min(828, raw_pages + (raw_pages % 2)))
    return {
        "interior_typ_path": str(typ_path),
        "interior_sha256": hashlib.sha256(typ_path.read_bytes()).hexdigest(),
        "total_words": total_words,
        "exact_page_count": exact_pages,
        "updated_brief": {**clean, "page_count": exact_pages},
    }


def validate_release_artifacts(
    brief: dict[str, Any],
    chapters: list[Chapter],
    epub_path: Path,
    cover_package: dict[str, Any],
    *,
    computed_page_count: int,
    allowed_cover_roots: Sequence[Path] = (),
) -> tuple[dict[str, Any], list[tuple[str, bytes, str]]]:
    """Cross-artifact KDP release gate verifying EPUB3, single-read cover SHA-256, and computed spine parity."""
    clean = validate_book_brief(brief)
    checks: list[dict[str, Any]] = []
    ep_rep = run_preflight(epub_path, chapters)
    checks.append(
        {
            "name": "epub3_preflight",
            "ok": bool(ep_rep.get("ok")),
            "detail": (
                f"EPUB3 verified ({str(ep_rep.get('sha256', ''))[:16]})"
                if ep_rep.get("ok")
                else "; ".join(ep_rep.get("blockers") or ["epub failed"])
            ),
        }
    )
    cov_ok = bool((cover_package.get("preflight") or {}).get("passed"))
    checks.append(
        {
            "name": "cover_preflight",
            "ok": cov_ok,
            "detail": "sov.cover.package@1 preflight PASS" if cov_ok else "Cover preflight failed",
        }
    )
    files_ok, files_msg, cover_blobs = read_verified_cover_bytes(cover_package, allowed_cover_roots)
    checks.append({"name": "cover_sha256_integrity", "ok": files_ok, "detail": files_msg})
    sp_ok, sp_msg = check_spine_parity(computed_page_count, str(clean["paper_type"]), cover_package)
    checks.append({"name": "interior_cover_spine_parity", "ok": sp_ok, "detail": sp_msg})
    report = {
        "passed": all(c["ok"] for c in checks),
        "checks": checks,
        "epub_sha256": ep_rep["sha256"],
    }
    return report, cover_blobs
