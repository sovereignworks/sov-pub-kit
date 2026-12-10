"""Persistent SQLite WAL ledger with lease-token-fenced WordPress publish operations."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import secrets
import socket
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_OP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
_SAFE_URL_PATH_RE = re.compile(r"^(?:/[A-Za-z0-9._-]+)*/?$")
HONEST_REMOTE_FIELDS: dict[str, Any] = {
    "remote_reversible": False,
    "remote_reversal_verified": False,
    "local_undo_note": "Local Undo does not unpublish remote WordPress posts.",
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS publish_operations (
    operation_id TEXT PRIMARY KEY,
    site_url TEXT NOT NULL,
    slug TEXT NOT NULL,
    bundle_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    state TEXT NOT NULL,
    claimed_until REAL NOT NULL DEFAULT 0,
    lease_token TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 0,
    remote_post_id INTEGER,
    remote_link TEXT,
    remote_status TEXT,
    remote_reversible INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def op_marker(operation_id: str, bundle_sha256: str) -> str:
    return f"<!-- sov-publish-op:{operation_id} sha256:{bundle_sha256[:16]} -->"


def ambiguous_result(
    endpoint: str, operation_id: str, status: str, error: str, *, state: str = "ambiguous"
) -> dict[str, Any]:
    return {
        "ok": False,
        "dry_run": False,
        "state": state,
        "reconciliation_needed": True,
        "operation_id": operation_id,
        "endpoint": endpoint,
        "status": status,
        "error": error[:400],
        **HONEST_REMOTE_FIELDS,
    }


def confirmed_result(
    endpoint: str,
    operation_id: str,
    *,
    post_id: Any,
    link: Any,
    status: str,
    reconciled: bool,
) -> dict[str, Any]:
    return {
        "ok": True,
        "dry_run": False,
        "state": "confirmed",
        "reconciled": reconciled,
        "duplicate_prevented": reconciled,
        "operation_id": operation_id,
        "endpoint": endpoint,
        "post_id": post_id,
        "link": link,
        "status": status,
        **HONEST_REMOTE_FIELDS,
    }


def normalize_site_url(site_url: str) -> str:
    parsed = urlsplit((site_url or "").strip().rstrip("/"))
    host = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{host}{port}{path}"


def _assert_public_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ValueError(f"Unable to resolve WordPress host {host!r}") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise ValueError(f"WordPress host {host!r} resolves to non-public address")


def _check_allowlist(host: str, allowed_hosts: set[str] | None, *, required: bool) -> None:
    if required and not allowed_hosts:
        raise ValueError("SOV_WP_ALLOWED_HOSTS must be set for live WordPress publishing")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError(f"WordPress host {host!r} is not in SOV_WP_ALLOWED_HOSTS allowlist")


def _validate_url_shape(parsed: Any) -> str:
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("WordPress site_url must include a valid host")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("WordPress site_url must not contain userinfo, query, or fragment")
    if parsed.path and not _SAFE_URL_PATH_RE.fullmatch(parsed.path):
        raise ValueError("WordPress site_url path contains invalid characters")
    return host


def validate_wp_site_url(
    site_url: str,
    *,
    allowed_hosts: set[str] | None = None,
    allow_http_loopback: bool = False,
    check_dns: bool = False,
    require_allowlist_for_https: bool = False,
) -> str:
    raw = (site_url or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    host = _validate_url_shape(parsed)
    clean = normalize_site_url(raw)
    if parsed.scheme == "https":
        _check_allowlist(host, allowed_hosts, required=require_allowlist_for_https)
        if check_dns:
            _assert_public_host(host)
        return clean
    if allow_http_loopback and parsed.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        _check_allowlist(host, allowed_hosts, required=False)
        return clean
    raise ValueError("WordPress site_url must use https:// (or loopback http:// in test mode)")


def validate_operation_id(operation_id: str) -> str:
    clean = str(operation_id or "").strip()
    if not _OP_ID_RE.fullmatch(clean):
        raise ValueError(f"Invalid publish_operation_id: {operation_id!r}")
    return clean


def derive_operation_id(*, site_url: str, slug: str, bundle_sha256: str, status: str) -> str:
    canonical = f"{normalize_site_url(site_url)}|{slug.lower()}|{bundle_sha256}|{status.lower()}"
    return f"wpop_{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:20]}"


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "operation_id": row["operation_id"],
        "site_url": row["site_url"],
        "slug": row["slug"],
        "bundle_sha256": row["bundle_sha256"],
        "status": row["status"],
        "state": row["state"],
        "claimed_until": float(row["claimed_until"] or 0.0),
        "lease_token": str(row["lease_token"] or ""),
        "version": int(row["version"] or 0),
        "remote_post_id": row["remote_post_id"],
        "remote_link": row["remote_link"],
        "remote_status": row["remote_status"],
        "remote_reversible": bool(row["remote_reversible"]),
        "remote_reversal_verified": False,
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _assert_same_target(
    rec: dict[str, Any], *, clean_site: str, slug: str, bundle_sha256: str, status: str
) -> None:
    same = (
        rec["site_url"] == clean_site
        and rec["slug"] == slug
        and rec["bundle_sha256"] == bundle_sha256
        and rec["status"] == status
    )
    if not same:
        raise ValueError(
            f"publish_operation_id {rec['operation_id']!r} already bound to different target/bundle"
        )


def _precreate_0600(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if not db_path.exists():
        fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)


class PublishOpStore:
    """Durable lease-token-fenced operation ledger (single-host wall-clock lease)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        _precreate_0600(self.db_path)
        self._conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()
        self._harden_permissions()

    def _harden_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            if p.exists():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

    def close(self) -> None:
        self._conn.close()

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        clean = validate_operation_id(operation_id)
        row = self._conn.execute(
            "SELECT * FROM publish_operations WHERE operation_id = ?", (clean,)
        ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def inspect_or_claim(
        self,
        *,
        operation_id: str,
        site_url: str,
        slug: str,
        bundle_sha256: str,
        status: str,
        lease_s: float = 60.0,
    ) -> tuple[dict[str, Any], str]:
        """Atomically claim a new op with a unique lease_token, or report existing state."""
        clean_id = validate_operation_id(operation_id)
        clean_site = normalize_site_url(site_url)
        now_ts = time.time()
        now = _now_iso()
        lease_tok = secrets.token_hex(16)
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            existing = cur.execute(
                "SELECT * FROM publish_operations WHERE operation_id = ?", (clean_id,)
            ).fetchone()
            if existing is not None:
                rec = _row_to_dict(existing)
                _assert_same_target(
                    rec,
                    clean_site=clean_site,
                    slug=slug,
                    bundle_sha256=bundle_sha256,
                    status=status,
                )
                self._conn.commit()
                if rec["state"] == "confirmed":
                    return rec, "confirmed"
                if rec["state"] == "in_flight" and rec["claimed_until"] > now_ts:
                    return rec, "in_flight"
                return rec, "reconcile_first"
            cur.execute(
                """
                INSERT INTO publish_operations (
                    operation_id, site_url, slug, bundle_sha256, status,
                    state, claimed_until, lease_token, remote_reversible,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'in_flight', ?, ?, 0, '', ?, ?)
                """,
                (
                    clean_id,
                    clean_site,
                    slug,
                    bundle_sha256,
                    status,
                    now_ts + lease_s,
                    lease_tok,
                    now,
                    now,
                ),
            )
            row = cur.execute(
                "SELECT * FROM publish_operations WHERE operation_id = ?", (clean_id,)
            ).fetchone()
            self._conn.commit()
            self._harden_permissions()
            return _row_to_dict(row), "claimed"
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    def claim_for_retry(
        self, operation_id: str, *, expected_version: int, lease_s: float = 60.0
    ) -> str | None:
        """CAS-fenced retry claim: fails if any other writer updated the row since inspect."""
        clean_id = validate_operation_id(operation_id)
        now_ts = time.time()
        lease_tok = secrets.token_hex(16)
        cur = self._conn.execute(
            """
            UPDATE publish_operations
            SET state = 'in_flight', claimed_until = ?, lease_token = ?,
                version = version + 1, updated_at = ?
            WHERE operation_id = ?
              AND version = ?
              AND state != 'confirmed'
              AND (state != 'in_flight' OR claimed_until <= ?)
            """,
            (now_ts + lease_s, lease_tok, _now_iso(), clean_id, expected_version, now_ts),
        )
        self._conn.commit()
        return lease_tok if cur.rowcount == 1 else None

    def mark_confirmed(
        self,
        operation_id: str,
        *,
        remote_post_id: int | None,
        remote_link: str | None,
        remote_status: str,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        """Monotonically transition an operation to terminal 'confirmed' (fenced when token given)."""
        clean_id = validate_operation_id(operation_id)
        if lease_token is not None:
            self._conn.execute(
                """
                UPDATE publish_operations
                SET state = 'confirmed', claimed_until = 0, lease_token = '',
                    version = version + 1,
                    remote_post_id = COALESCE(remote_post_id, ?),
                    remote_link = COALESCE(remote_link, ?),
                    remote_status = COALESCE(remote_status, ?),
                    remote_reversible = 0, last_error = '', updated_at = ?
                WHERE operation_id = ? AND state != 'confirmed' AND lease_token = ?
                """,
                (remote_post_id, remote_link, remote_status, _now_iso(), clean_id, lease_token),
            )
        else:
            self._conn.execute(
                """
                UPDATE publish_operations
                SET state = 'confirmed', claimed_until = 0, lease_token = '',
                    version = version + 1,
                    remote_post_id = COALESCE(remote_post_id, ?),
                    remote_link = COALESCE(remote_link, ?),
                    remote_status = COALESCE(remote_status, ?),
                    remote_reversible = 0, last_error = '', updated_at = ?
                WHERE operation_id = ? AND state != 'confirmed'
                """,
                (remote_post_id, remote_link, remote_status, _now_iso(), clean_id),
            )
        self._conn.commit()
        rec = self.get_operation(clean_id)
        if rec is None:
            raise KeyError(f"Unknown publish_operation_id: {clean_id}")
        return rec

    def mark_state(
        self,
        operation_id: str,
        *,
        state: str,
        error: str,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        """Fenced state update: never overwrites 'confirmed' or another worker's live lease."""
        if state not in ("ambiguous", "failed"):
            raise ValueError(f"Unsupported publish op state: {state!r}")
        clean_id = validate_operation_id(operation_id)
        if lease_token is not None:
            self._conn.execute(
                """
                UPDATE publish_operations
                SET state = ?, claimed_until = 0, lease_token = '',
                    version = version + 1, last_error = ?, updated_at = ?
                WHERE operation_id = ? AND state != 'confirmed' AND lease_token = ?
                """,
                (state, str(error or "")[:500], _now_iso(), clean_id, lease_token),
            )
        else:
            self._conn.execute(
                """
                UPDATE publish_operations
                SET state = ?, claimed_until = 0, version = version + 1,
                    last_error = ?, updated_at = ?
                WHERE operation_id = ?
                  AND state != 'confirmed'
                  AND NOT (state = 'in_flight' AND claimed_until > ?)
                """,
                (state, str(error or "")[:500], _now_iso(), clean_id, time.time()),
            )
        self._conn.commit()
        rec = self.get_operation(clean_id)
        if rec is None:
            raise KeyError(f"Unknown publish_operation_id: {clean_id}")
        return rec
