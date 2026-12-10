"""SOV App v1.2 SQLite release store & MCP handlers for SovereignWorks Publishing (pure stdlib)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sov_pub_kit.publishing import build_epub3, run_preflight
from sov_pub_kit.sov_validate import (
    compile_interior_spec,
    parse_chapters,
    validate_book_brief,
    validate_release_artifacts,
)

__all__ = [
    "PublishDeskStore",
    "build_publish_tool_handlers",
    "compile_interior_spec",
    "validate_book_brief",
    "validate_release_artifacts",
]

_SAFE_RID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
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


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_release_id(release_id: str) -> str:
    if not _SAFE_RID_RE.fullmatch(release_id):
        raise ValueError(f"Invalid release_id: {release_id!r}")
    return release_id


class PublishDeskStore:
    """Thread-safe pure-stdlib SQLite release store with immutable per-changeset artifact snapshots."""

    def __init__(
        self, data_dir: str | Path, *, allowed_cover_roots: Sequence[str | Path] = ()
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.allowed_cover_roots = tuple(Path(r).resolve() for r in allowed_cover_roots)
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
        parsed = parse_chapters(chapters)
        rid = _validate_release_id(release_id) if release_id else f"rel_{uuid.uuid4().hex[:10]}"
        cs_id = f"cs_{uuid.uuid4().hex[:16]}"
        snap_dir = self.data_dir / "releases" / rid / cs_id
        snap_dir.mkdir(parents=True, exist_ok=True)
        epub_path = (snap_dir / "book.epub").resolve()
        build_epub3(
            str(clean["title"]), str(clean["author"]), str(clean["language"]), parsed, epub_path
        )
        interior = compile_interior_spec(clean, chapters, snap_dir)
        computed_pages = int(interior["exact_page_count"])
        authoritative_brief = dict(interior["updated_brief"])
        validation, _ = validate_release_artifacts(
            authoritative_brief,
            parsed,
            epub_path,
            cover_package,
            computed_page_count=computed_pages,
            allowed_cover_roots=self.allowed_cover_roots,
        )
        new_state = {
            "release_id": rid,
            "changeset_id": cs_id,
            "brief": authoritative_brief,
            "chapters": chapters,
            "epub_path": str(epub_path),
            "epub_sha256": validation["epub_sha256"],
            "interior": interior,
            "cover_package": cover_package,
            "last_validation": validation,
        }
        self._commit_stage(rid, cs_id, actor, authoritative_brief["title"], validation, new_state)
        return {"release": new_state, "validation": validation, "changeset_id": cs_id}

    def _commit_stage(
        self,
        rid: str,
        cs_id: str,
        actor: str,
        title: str,
        validation: dict[str, Any],
        new_state: dict[str, Any],
    ) -> None:
        with self._lock:
            now = _now_iso()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                old_row = self._conn.execute(
                    "SELECT state_json FROM publish_releases WHERE release_id=?", (rid,)
                ).fetchone()
                old_json = str(old_row["state_json"]) if old_row is not None else None
                self._conn.execute(
                    "DELETE FROM publish_changesets WHERE scope=? AND status='undone'",
                    (f"release:{rid}",),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO publish_releases VALUES (?, ?, ?)",
                    (rid, json.dumps(new_state), now),
                )
                self._conn.execute(
                    "INSERT INTO publish_changesets VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?)",
                    (
                        cs_id,
                        f"release:{rid}",
                        actor,
                        "publish.stage_release",
                        f"Stage '{title}' ({'PASS' if validation['passed'] else 'BLOCKED'})",
                        old_json,
                        json.dumps(new_state),
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def undo(self, release_id: str, *, expected_changeset_id: str | None = None) -> dict[str, Any]:
        rid = _validate_release_id(release_id)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM publish_changesets WHERE scope=? AND status='applied' ORDER BY rowid DESC LIMIT 1",
                    (f"release:{rid}",),
                ).fetchone()
                if expected_changeset_id and (
                    row is None or str(row["changeset_id"]) != expected_changeset_id
                ):
                    self._conn.execute("ROLLBACK")
                    raise ValueError(f"Head changeset mismatch for release {rid}")
                if row is None:
                    self._conn.execute("COMMIT")
                    return {"undone": None, "release": None}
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
            except ValueError:
                raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            state = json.loads(str(row["old_json"])) if row["old_json"] is not None else None
            return {"undone": str(row["changeset_id"]), "release": state}

    def redo(self, release_id: str, *, expected_changeset_id: str | None = None) -> dict[str, Any]:
        rid = _validate_release_id(release_id)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM publish_changesets WHERE scope=? AND status='undone' ORDER BY rowid ASC LIMIT 1",
                    (f"release:{rid}",),
                ).fetchone()
                if expected_changeset_id and (
                    row is None or str(row["changeset_id"]) != expected_changeset_id
                ):
                    self._conn.execute("ROLLBACK")
                    raise ValueError(f"Redo changeset mismatch for release {rid}")
                if row is None:
                    self._conn.execute("COMMIT")
                    return {"redone": None, "release": None}
                self._conn.execute(
                    "INSERT OR REPLACE INTO publish_releases VALUES (?, ?, ?)",
                    (rid, str(row["new_json"]), _now_iso()),
                )
                self._conn.execute(
                    "UPDATE publish_changesets SET status='applied' WHERE changeset_id=?",
                    (str(row["changeset_id"]),),
                )
                self._conn.execute("COMMIT")
            except ValueError:
                raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return {
                "redone": str(row["changeset_id"]),
                "changeset_id": str(row["changeset_id"]),
                "release": json.loads(str(row["new_json"])),
            }

    def assemble_release(
        self, release_id: str, *, expected_changeset_id: str | None = None
    ) -> dict[str, Any]:
        """Fail-closed TOCTOU-free KDP Release Bundle ZIP assembly serialized under store lock."""
        rid = _validate_release_id(release_id)
        with self._lock:
            rel = self.get_release(rid)
            if expected_changeset_id and rel.get("changeset_id") != expected_changeset_id:
                raise ValueError(f"Release {rid} changeset changed before assembly")
            parsed = parse_chapters(rel["chapters"])
            epub_path, typ_path = Path(rel["epub_path"]), Path(rel["interior"]["interior_typ_path"])
            epub_bytes, typ_bytes = epub_path.read_bytes(), typ_path.read_bytes()
            if hashlib.sha256(epub_bytes).hexdigest() != rel.get("epub_sha256"):
                raise ValueError("Staged EPUB SHA-256 mismatch")
            if hashlib.sha256(typ_bytes).hexdigest() != rel["interior"].get("interior_sha256"):
                raise ValueError("Staged interior SHA-256 mismatch")
            computed_pages = int(rel["interior"]["exact_page_count"])
            validation, cover_blobs = validate_release_artifacts(
                rel["brief"],
                parsed,
                epub_path,
                rel["cover_package"],
                computed_page_count=computed_pages,
                allowed_cover_roots=self.allowed_cover_roots,
            )
            if not validation["passed"]:
                failed = [c["name"] for c in validation["checks"] if not c["ok"]]
                raise ValueError(f"Release blocked by KDP preflight gate: {', '.join(failed)}")
            return self._write_bundle_zip(
                rid, rel, computed_pages, epub_bytes, typ_bytes, validation, cover_blobs
            )

    def _write_bundle_zip(
        self,
        rid: str,
        rel: dict[str, Any],
        computed_pages: int,
        epub_bytes: bytes,
        typ_bytes: bytes,
        validation: dict[str, Any],
        cover_blobs: list[tuple[str, bytes, str]],
    ) -> dict[str, Any]:
        out_zip = (self.data_dir / "releases" / rid / f"{rid}_kdp_bundle.zip").resolve()
        tmp_zip = out_zip.with_name(f".{out_zip.name}.{uuid.uuid4().hex[:8]}.tmp")
        files_manifest: list[dict[str, Any]] = []
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for arcname, raw, digest in [
                    ("interior/book.epub", epub_bytes, hashlib.sha256(epub_bytes).hexdigest()),
                    ("interior/interior.typ", typ_bytes, hashlib.sha256(typ_bytes).hexdigest()),
                    *cover_blobs,
                ]:
                    zf.writestr(arcname, raw)
                    files_manifest.append({"name": arcname, "bytes": len(raw), "sha256": digest})
                manifest = {
                    "schema": "sov.release.bundle@1",
                    "release_id": rid,
                    "changeset_id": rel.get("changeset_id"),
                    "title": rel["brief"]["title"],
                    "author": rel["brief"]["author"],
                    "page_count": computed_pages,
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
            "release_id": rid,
            "changeset_id": rel.get("changeset_id"),
            "bundle_path": str(out_zip),
            "bundle_sha256": hashlib.sha256(out_zip.read_bytes()).hexdigest(),
            "file_count": len(files_manifest) + 1,
            "validation": validation,
        }


from sov_pub_kit.wordpress_rest import build_article_tool_handlers


def build_publish_tool_handlers(
    store: PublishDeskStore,
) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    """Return deterministic Publish Desk MCP handlers (actor fixed to 'agent')."""

    def _compile_interior(args: dict[str, Any]) -> dict[str, Any]:
        out_dir = store.data_dir / "interior_staging" / uuid.uuid4().hex[:8]
        return compile_interior_spec(dict(args["brief"]), list(args["chapters"]), out_dir)

    def _compile_epub(args: dict[str, Any]) -> dict[str, Any]:
        clean = validate_book_brief(dict(args["brief"]))
        parsed = parse_chapters(list(args["chapters"]))
        out_epub = (store.data_dir / "epub_staging" / f"{uuid.uuid4().hex[:8]}.epub").resolve()
        out_epub.parent.mkdir(parents=True, exist_ok=True)
        build_epub3(
            str(clean["title"]), str(clean["author"]), str(clean["language"]), parsed, out_epub
        )
        return {"epub_path": str(out_epub), "preflight": run_preflight(out_epub, parsed)}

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
        val, _ = validate_release_artifacts(
            rel["brief"],
            parse_chapters(rel["chapters"]),
            Path(rel["epub_path"]),
            rel["cover_package"],
            computed_page_count=int(rel["interior"]["exact_page_count"]),
            allowed_cover_roots=store.allowed_cover_roots,
        )
        return {
            "release_id": rel["release_id"],
            "changeset_id": rel.get("changeset_id"),
            "validation": val,
        }

    return {
        "publish.compile_interior": _compile_interior,
        "publish.compile_epub": _compile_epub,
        "publish.stage_release": _stage,
        "publish.validate_release": _validate,
        "publish.assemble_release": lambda a: store.assemble_release(
            str(a["release_id"]),
            expected_changeset_id=str(a["expected_changeset_id"])
            if a.get("expected_changeset_id")
            else None,
        ),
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
        **build_article_tool_handlers(store.data_dir),
    }
