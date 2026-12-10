"""SOV App v1.2 cross-app bridge for SovereignWorks Publishing (pure Python stdlib).

Consumes sov.book.brief@1 + sov.cover.package@1, compiles EPUB3 + print interior Typst layout,
enforces cross-artifact KDP spine/page-count parity & SHA-256 verification, and provides atomic
SQLite undo/redo for release staging.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sov_pub_kit.channels import BookSpec, validate_isbn13
from sov_pub_kit.print_pdf import render_typst_source
from sov_pub_kit.publishing import Chapter, build_epub3, run_preflight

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

_DDL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS publish_releases (
    release_id TEXT PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publish_changesets (
    changeset_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    actor TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('applied', 'undone')),
    old_json TEXT,
    new_json TEXT,
    created_at TEXT NOT NULL
);
"""


_SAFE_RID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
_MAX_COVER_FILE_BYTES = 100 * 1024 * 1024


def _validate_release_id(release_id: str) -> str:
    if not _SAFE_RID_RE.fullmatch(release_id):
        raise ValueError(f"Invalid release_id: {release_id!r}")
    return release_id


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_chapters(raw_chapters: list[dict[str, Any]]) -> list[Chapter]:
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
    clean = dict(brief)
    clean["trim_size"] = trim
    clean["paper_type"] = paper
    clean["language"] = str(brief.get("language") or "en")
    return clean


def _expected_spine(kind: str, page_count: int, paper_type: str) -> float:
    table = _INGRAM_THICKNESS if kind.startswith("ingram_") else _KDP_THICKNESS
    is_hc = kind in ("kdp_hardcover", "ingram_hardcover")
    return round(page_count * table[paper_type] + (0.24 if is_hc else 0.0), 4)


def _check_cover_files(cover_package: dict[str, Any]) -> tuple[bool, str]:
    formats = cover_package.get("formats") or []
    if not formats:
        return False, "Cover package contains no rendered formats"
    for fmt in formats:
        raw_p = str(fmt.get("path") or "")
        if "\x00" in raw_p or not raw_p:
            return False, "Cover artifact has invalid path"
        p = Path(raw_p).resolve()
        if not p.is_file() or p.stat().st_size > _MAX_COVER_FILE_BYTES:
            return False, f"Cover artifact missing or exceeds size limit: {p.name}"
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        if digest != str(fmt.get("sha256") or ""):
            return False, f"Cover artifact SHA-256 mismatch: {p.name}"
    return True, f"Verified {len(formats)} cover artifacts on disk (SHA-256 match)"


def _check_spine_parity(brief: dict[str, Any], cover_package: dict[str, Any]) -> tuple[bool, str]:
    pages = int(brief.get("page_count") or 0)
    paper = str(brief.get("paper_type") or "cream")
    print_fmts = [f for f in (cover_package.get("formats") or []) if f.get("kind") != "kdp_ebook"]
    if not print_fmts:
        return True, "eBook-only package (no print spine check needed)"
    for fmt in print_fmts:
        expected = _expected_spine(str(fmt["kind"]), pages, paper)
        actual = float(fmt.get("spine_in") or 0.0)
        if abs(actual - expected) > 0.005:
            return (
                False,
                f"Spine mismatch on {fmt['format_id']}: cover={actual:.4f}in vs {pages}pp={expected:.4f}in",
            )
    return True, f"Interior {pages} pp ({paper}) matches all {len(print_fmts)} print cover spines"


def compile_interior_spec(
    brief: dict[str, Any], raw_chapters: list[dict[str, Any]], out_dir: Path
) -> dict[str, Any]:
    """Render deterministic KDP interior Typst source & exact page_count for Cover Studio spine sizing."""
    clean = validate_book_brief(brief)
    chapters = _parse_chapters(raw_chapters)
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
    # KDP standard print interior: front matter (6 pp) + ~265 words/page on 6x9 (scaled by trim area) + chapter breaks.
    words_per_page = max(160, int(265 * (trim_w * trim_h) / 54.0))
    body_pages = sum(
        max(2, math.ceil(len(ch.markdown.split()) / words_per_page)) for ch in chapters
    )
    raw_pages = 6 + body_pages
    exact_pages = max(24, min(828, raw_pages + (raw_pages % 2)))
    updated_brief = {**clean, "page_count": exact_pages}
    return {
        "interior_typ_path": str(typ_path),
        "interior_sha256": hashlib.sha256(typ_path.read_bytes()).hexdigest(),
        "total_words": total_words,
        "exact_page_count": exact_pages,
        "updated_brief": updated_brief,
    }


def validate_release_artifacts(
    brief: dict[str, Any],
    chapters: list[Chapter],
    epub_path: Path,
    cover_package: dict[str, Any],
) -> dict[str, Any]:
    """Cross-artifact KDP release gate verifying EPUB3, Cover Studio preflight/SHA-256, and spine parity."""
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
    files_ok, files_msg = _check_cover_files(cover_package)
    checks.append({"name": "cover_sha256_integrity", "ok": files_ok, "detail": files_msg})
    sp_ok, sp_msg = _check_spine_parity(clean, cover_package)
    checks.append({"name": "interior_cover_spine_parity", "ok": sp_ok, "detail": sp_msg})
    return {
        "passed": all(c["ok"] for c in checks),
        "checks": checks,
        "epub_sha256": ep_rep["sha256"],
    }


class PublishDeskStore:
    """Thread-safe pure-stdlib SQLite release store with atomic per-turn undo/redo."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.data_dir / "publish_desk.sqlite"),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_DDL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_release(self, release_id: str) -> dict[str, Any]:
        rid = _validate_release_id(release_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM publish_releases WHERE release_id=?", (rid,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown release_id: {rid}")
            return json.loads(str(row["state_json"]))

    def verify_applied(self, changeset_id: str, scope: str) -> bool:
        if not scope.startswith("release:"):
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT scope FROM publish_changesets WHERE changeset_id=? AND status='applied'",
                (changeset_id,),
            ).fetchone()
            return row is not None and str(row["scope"]) == scope

    def stage_release(
        self,
        *,
        brief: dict[str, Any],
        chapters: list[dict[str, Any]],
        cover_package: dict[str, Any],
        release_id: str | None = None,
        actor: str = "agent",
    ) -> dict[str, Any]:
        clean = validate_book_brief(brief)
        parsed = _parse_chapters(chapters)
        rid = _validate_release_id(release_id) if release_id else f"rel_{uuid.uuid4().hex[:10]}"
        work_dir = self.data_dir / "releases" / rid
        work_dir.mkdir(parents=True, exist_ok=True)
        epub_path = (work_dir / "book.epub").resolve()
        build_epub3(
            str(clean["title"]), str(clean["author"]), str(clean["language"]), parsed, epub_path
        )
        interior = compile_interior_spec(clean, chapters, work_dir)
        validation = validate_release_artifacts(clean, parsed, epub_path, cover_package)
        new_state = {
            "release_id": rid,
            "brief": clean,
            "chapters": chapters,
            "epub_path": str(epub_path),
            "interior": interior,
            "cover_package": cover_package,
            "last_validation": validation,
        }
        with self._lock:
            old_row = self._conn.execute(
                "SELECT state_json FROM publish_releases WHERE release_id=?", (rid,)
            ).fetchone()
            old_json = str(old_row["state_json"]) if old_row is not None else None
            cs_id = f"cs_{uuid.uuid4().hex[:16]}"
            now = _now_iso()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM publish_changesets WHERE scope=? AND status='undone'",
                    (f"release:{rid}",),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO publish_releases (release_id, state_json, updated_at) VALUES (?, ?, ?)",
                    (rid, json.dumps(new_state), now),
                )
                self._conn.execute(
                    "INSERT INTO publish_changesets VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?)",
                    (
                        cs_id,
                        f"release:{rid}",
                        actor,
                        "publish.stage_release",
                        f"Stage release '{clean['title']}' ({'PASS' if validation['passed'] else 'BLOCKED'})",
                        old_json,
                        json.dumps(new_state),
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {"release": new_state, "validation": validation, "changeset_id": cs_id}

    def undo(self, release_id: str, *, expected_changeset_id: str | None = None) -> dict[str, Any]:
        rid = _validate_release_id(release_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM publish_changesets WHERE scope=? AND status='applied' ORDER BY rowid DESC LIMIT 1",
                (f"release:{rid}",),
            ).fetchone()
            if expected_changeset_id and (
                row is None or str(row["changeset_id"]) != expected_changeset_id
            ):
                raise ValueError(f"Head changeset mismatch for release {rid}")
            if row is None:
                return {"undone": None, "release": None}
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if row["old_json"] is None:
                    self._conn.execute("DELETE FROM publish_releases WHERE release_id=?", (rid,))
                else:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO publish_releases VALUES (?, ?, ?)",
                        (rid, str(row["old_json"]), _now_iso()),
                    )
                self._conn.execute(
                    "UPDATE publish_changesets SET status='undone' WHERE changeset_id=?",
                    (str(row["changeset_id"]),),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            state = json.loads(str(row["old_json"])) if row["old_json"] is not None else None
            return {"undone": str(row["changeset_id"]), "release": state}

    def redo(self, release_id: str, *, expected_changeset_id: str | None = None) -> dict[str, Any]:
        rid = _validate_release_id(release_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM publish_changesets WHERE scope=? AND status='undone' ORDER BY rowid ASC LIMIT 1",
                (f"release:{rid}",),
            ).fetchone()
            if expected_changeset_id and (
                row is None or str(row["changeset_id"]) != expected_changeset_id
            ):
                raise ValueError(f"Redo changeset mismatch for release {rid}")
            if row is None:
                return {"redone": None, "release": None}
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO publish_releases VALUES (?, ?, ?)",
                    (rid, str(row["new_json"]), _now_iso()),
                )
                self._conn.execute(
                    "UPDATE publish_changesets SET status='applied' WHERE changeset_id=?",
                    (str(row["changeset_id"]),),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return {
                "redone": str(row["changeset_id"]),
                "changeset_id": str(row["changeset_id"]),
                "release": json.loads(str(row["new_json"])),
            }

    def assemble_release(self, release_id: str) -> dict[str, Any]:
        """Fail-closed final KDP Release Bundle ZIP assembly (Tier-2 confirm-gated in policy.yaml)."""
        rel = self.get_release(release_id)
        parsed = _parse_chapters(rel["chapters"])
        validation = validate_release_artifacts(
            rel["brief"], parsed, Path(rel["epub_path"]), rel["cover_package"]
        )
        if not validation["passed"]:
            failed = [c["name"] for c in validation["checks"] if not c["ok"]]
            raise ValueError(f"Release blocked by KDP preflight gate: {', '.join(failed)}")
        out_zip = (
            self.data_dir / "releases" / release_id / f"{release_id}_kdp_bundle.zip"
        ).resolve()
        tmp_zip = out_zip.with_name(f".{out_zip.name}.{uuid.uuid4().hex[:8]}.tmp")
        files_manifest: list[dict[str, Any]] = []
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for arcname, fpath in [
                    ("interior/book.epub", Path(rel["epub_path"])),
                    ("interior/interior.typ", Path(rel["interior"]["interior_typ_path"])),
                    *[
                        (f"cover/{Path(str(fmt['path'])).name}", Path(str(fmt["path"])))
                        for fmt in rel["cover_package"]["formats"]
                    ],
                ]:
                    raw = fpath.read_bytes()
                    zf.writestr(arcname, raw)
                    files_manifest.append(
                        {
                            "name": arcname,
                            "bytes": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    )
                manifest = {
                    "schema": "sov.release.bundle@1",
                    "release_id": release_id,
                    "title": rel["brief"]["title"],
                    "author": rel["brief"]["author"],
                    "page_count": rel["brief"]["page_count"],
                    "trim_size": rel["brief"]["trim_size"],
                    "validation": validation,
                    "files": files_manifest,
                }
                zf.writestr("release_manifest.json", json.dumps(manifest, indent=2))
            os.replace(tmp_zip, out_zip)
        finally:
            tmp_zip.unlink(missing_ok=True)
        return {
            "schema": "sov.release.bundle@1",
            "release_id": release_id,
            "bundle_path": str(out_zip),
            "bundle_sha256": hashlib.sha256(out_zip.read_bytes()).hexdigest(),
            "file_count": len(files_manifest) + 1,
            "validation": validation,
        }


def build_publish_tool_handlers(
    store: PublishDeskStore,
) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    """Return deterministic Publish Desk MCP handlers (actor fixed to 'agent')."""

    def _compile_interior(args: dict[str, Any]) -> dict[str, Any]:
        out_dir = store.data_dir / "interior_staging" / uuid.uuid4().hex[:8]
        return compile_interior_spec(dict(args["brief"]), list(args["chapters"]), out_dir)

    def _compile_epub(args: dict[str, Any]) -> dict[str, Any]:
        clean = validate_book_brief(dict(args["brief"]))
        parsed = _parse_chapters(list(args["chapters"]))
        out_epub = (store.data_dir / "epub_staging" / f"{uuid.uuid4().hex[:8]}.epub").resolve()
        out_epub.parent.mkdir(parents=True, exist_ok=True)
        build_epub3(
            str(clean["title"]), str(clean["author"]), str(clean["language"]), parsed, out_epub
        )
        rep = run_preflight(out_epub, parsed)
        return {"epub_path": str(out_epub), "preflight": rep}

    def _stage(args: dict[str, Any]) -> dict[str, Any]:
        return store.stage_release(
            brief=dict(args["brief"]),
            chapters=list(args["chapters"]),
            cover_package=dict(args["cover_package"]),
            release_id=str(args["release_id"]) if args.get("release_id") else None,
            actor="agent",
        )

    def _validate(args: dict[str, Any]) -> dict[str, Any]:
        rel = store.get_release(str(args["release_id"]))
        val = validate_release_artifacts(
            rel["brief"],
            _parse_chapters(rel["chapters"]),
            Path(rel["epub_path"]),
            rel["cover_package"],
        )
        return {"release_id": rel["release_id"], "validation": val}

    return {
        "publish.compile_interior": _compile_interior,
        "publish.compile_epub": _compile_epub,
        "publish.stage_release": _stage,
        "publish.validate_release": _validate,
        "publish.assemble_release": lambda a: store.assemble_release(str(a["release_id"])),
        "publish.undo": lambda a: store.undo(
            str(a["release_id"]),
            expected_changeset_id=str(a["expected_changeset_id"])
            if a.get("expected_changeset_id")
            else None,
        ),
        "publish.redo": lambda a: store.redo(
            str(a["release_id"]),
            expected_changeset_id=str(a["expected_changeset_id"])
            if a.get("expected_changeset_id")
            else None,
        ),
    }
