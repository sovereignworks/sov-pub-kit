"""Tier-2 confirmation-gated WordPress REST v2 adapter with fenced op reconciliation."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sov_pub_kit.wordpress import (
    SCHEMA_ID,
    VALID_STATUSES,
    compile_article_bundle,
    compute_article_bundle_sha256,
)
from sov_pub_kit.wordpress_ops import (
    HONEST_REMOTE_FIELDS as _HONEST_REMOTE_FIELDS,
)
from sov_pub_kit.wordpress_ops import (
    PublishOpStore,
    derive_operation_id,
    validate_operation_id,
)
from sov_pub_kit.wordpress_ops import (
    ambiguous_result as _ambiguous_result,
)
from sov_pub_kit.wordpress_ops import (
    confirmed_result as _confirmed_result,
)
from sov_pub_kit.wordpress_ops import (
    op_marker as _op_marker,
)
from sov_pub_kit.wordpress_ops import (
    validate_wp_site_url as _validate_wp_site_url,
)

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MAX_WP_RESPONSE_BYTES = 4 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def load_verified_article_bundle(articles_root: Path, slug: str) -> dict[str, Any]:
    """Load an article bundle from disk by slug and verify its deterministic content SHA-256."""
    clean_slug = (slug or "").strip().lower()
    if not _SLUG_RE.fullmatch(clean_slug):
        raise ValueError(f"Invalid article slug: {slug!r}")
    root = articles_root.resolve()
    bundle_dir = (root / f"article-{clean_slug}").resolve()
    if not bundle_dir.is_relative_to(root):
        raise ValueError("Article bundle path escapes articles root")
    bundle_path = bundle_dir / "bundle.json"
    if not bundle_path.is_file():
        raise KeyError(f"Compiled article bundle not found for slug {clean_slug!r}")
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    if bundle.get("schema") != SCHEMA_ID:
        raise ValueError(f"Expected {SCHEMA_ID} bundle")
    md_text = (bundle_dir / "article.md").read_text(encoding="utf-8")
    wp_text = (bundle_dir / "article.gutenberg.html").read_text(encoding="utf-8").rstrip("\n")
    if bundle.get("markdown") != md_text or bundle.get("gutenberg_blocks") != wp_text:
        raise ValueError("Article bundle disk content mismatch")
    expected_sha = compute_article_bundle_sha256(
        title=str(bundle.get("title") or ""),
        slug=str(bundle.get("slug") or ""),
        excerpt=str(bundle.get("excerpt") or ""),
        markdown=md_text,
        gutenberg_blocks=wp_text,
        preflight_ok=bool((bundle.get("preflight") or {}).get("ok")),
    )
    stored_sha = str((bundle.get("artifacts") or {}).get("bundle_sha256") or "")
    if stored_sha != expected_sha:
        raise ValueError("Article bundle SHA-256 verification failed")
    return bundle


def _wp_headers(username: str, app_password: str) -> dict[str, str]:
    auth_b64 = base64.b64encode(f"{username.strip()}:{app_password.strip()}".encode()).decode(
        "ascii"
    )
    return {
        "Authorization": f"Basic {auth_b64}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "sov-pub-kit/0.5",
    }


def _item_matches_op(item: dict[str, Any], marker: str, expected_author_id: int) -> bool:
    if item.get("author") != expected_author_id:
        return False
    content = item.get("content")
    texts = [content] if isinstance(content, str) else []
    if isinstance(content, dict):
        texts.extend(str(content.get(k) or "") for k in ("raw", "rendered"))
    return any(marker in text for text in texts)


def _match_remote_post(items: Any, marker: str, expected_author_id: int) -> dict[str, Any] | None:
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and _item_matches_op(item, marker, expected_author_id):
            return {
                "post_id": item.get("id"),
                "link": item.get("link"),
                "status": str(item.get("status") or ""),
            }
    return None


def _fetch_wp_user_id(clean_site: str, headers: dict[str, str], timeout_s: float) -> int | None:
    req = urllib.request.Request(
        f"{clean_site}/wp-json/wp/v2/users/me", method="GET", headers=headers
    )
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read(65536).decode("utf-8", "replace"))
            uid = data.get("id") if isinstance(data, dict) else None
            return uid if type(uid) is int else None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        return None


def _query_one_url(url: str, headers: dict[str, str], timeout_s: float) -> tuple[bool, Any, str]:
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                return False, None, f"reconcile_http_{resp.status}"
            data = json.loads(resp.read(_MAX_WP_RESPONSE_BYTES).decode("utf-8", "replace"))
            return True, data, ""
    except urllib.error.HTTPError as exc:
        return False, None, f"reconcile_http_{exc.code}"
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        return False, None, f"reconcile_error:{exc}"


def _query_remote_op(
    clean_site: str,
    operation_id: str,
    bundle_sha256: str,
    headers: dict[str, str],
    timeout_s: float,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Fail-closed GET reconciliation: requires /users/me + BOTH author-list and search lookups."""
    author_id = _fetch_wp_user_id(clean_site, headers, timeout_s)
    if author_id is None:
        return False, None, "reconcile_users_me_failed"
    endpoint = f"{clean_site}/wp-json/wp/v2/posts"
    marker = _op_marker(operation_id, bundle_sha256)
    search_q = quote(f"sov-publish-op:{operation_id}")
    urls = (
        f"{endpoint}?author={author_id}&status=any&context=edit&orderby=date&per_page=100",
        f"{endpoint}?search={search_q}&status=any&context=edit",
    )
    for url in urls:
        ok_req, data, err = _query_one_url(url, headers, timeout_s)
        if not ok_req:
            return False, None, err
        found = _match_remote_post(data, marker, author_id)
        if found is not None:
            return True, found, ""
    return True, None, ""


def _reconcile_existing(
    *,
    rec: dict[str, Any],
    action: str,
    clean_site: str,
    headers: dict[str, str],
    ops_store: PublishOpStore,
    timeout_s: float,
    lease_s: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (response, None) if POST must be skipped, else (None, lease_token) to proceed."""
    endpoint = f"{clean_site}/wp-json/wp/v2/posts"
    op_id = rec["operation_id"]
    if action == "confirmed":
        return (
            _confirmed_result(
                endpoint,
                op_id,
                post_id=rec["remote_post_id"],
                link=rec["remote_link"],
                status=rec["remote_status"] or rec["status"],
                reconciled=True,
            ),
            None,
        )
    if action == "in_flight":
        return (
            _ambiguous_result(
                endpoint, op_id, rec["status"], "publish_operation_in_flight", state="in_flight"
            ),
            None,
        )
    ok_get, match, err = _query_remote_op(
        clean_site, op_id, rec["bundle_sha256"], headers, timeout_s
    )
    if not ok_get:
        ops_store.mark_state(op_id, state="ambiguous", error=err)
        return _ambiguous_result(endpoint, op_id, rec["status"], err), None
    if match is not None:
        ops_store.mark_confirmed(
            op_id,
            remote_post_id=match["post_id"],
            remote_link=match["link"],
            remote_status=match["status"] or rec["status"],
        )
        return (
            _confirmed_result(
                endpoint,
                op_id,
                post_id=match["post_id"],
                link=match["link"],
                status=match["status"] or rec["status"],
                reconciled=True,
            ),
            None,
        )
    lease_tok = ops_store.claim_for_retry(
        op_id, expected_version=int(rec["version"]), lease_s=lease_s
    )
    if lease_tok is None:
        return (
            _ambiguous_result(
                endpoint, op_id, rec["status"], "publish_operation_lease_lost", state="in_flight"
            ),
            None,
        )
    return None, lease_tok


def _handle_wp_http_error(
    exc: urllib.error.HTTPError,
    *,
    endpoint: str,
    operation_id: str,
    status: str,
    ops_store: PublishOpStore,
    lease_token: str,
) -> dict[str, Any]:
    if 300 <= exc.code < 400:
        ops_store.mark_state(
            operation_id, state="failed", error=f"redirect_{exc.code}", lease_token=lease_token
        )
        raise ValueError(
            f"WordPress redirect refused (HTTP {exc.code}); use the canonical site URL"
        ) from None
    if 400 <= exc.code < 500:
        ops_store.mark_state(
            operation_id, state="failed", error=f"http_{exc.code}", lease_token=lease_token
        )
        raise ValueError(f"WordPress REST error HTTP {exc.code}") from None
    err = f"WordPress REST uncertain HTTP {exc.code}"
    ops_store.mark_state(operation_id, state="ambiguous", error=err, lease_token=lease_token)
    return _ambiguous_result(endpoint, operation_id, status, err)


def _execute_wp_post(
    *,
    endpoint: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    operation_id: str,
    status: str,
    ops_store: PublishOpStore,
    lease_token: str,
    timeout_s: float,
) -> dict[str, Any]:
    req = urllib.request.Request(
        endpoint, data=json.dumps(payload).encode("utf-8"), method="POST", headers=headers
    )
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout_s) as resp:
            if resp.status not in (200, 201):
                raise ValueError(f"Unexpected WordPress REST status HTTP {resp.status}")
            raw = resp.read(_MAX_WP_RESPONSE_BYTES).decode("utf-8", errors="replace")
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("id") is None:
                raise ValueError("post_created_missing_id_response")
    except urllib.error.HTTPError as exc:
        return _handle_wp_http_error(
            exc,
            endpoint=endpoint,
            operation_id=operation_id,
            status=status,
            ops_store=ops_store,
            lease_token=lease_token,
        )
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        err = f"WordPress response ambiguous: {exc}"
        ops_store.mark_state(operation_id, state="ambiguous", error=err, lease_token=lease_token)
        return _ambiguous_result(endpoint, operation_id, status, err)
    ops_store.mark_confirmed(
        operation_id,
        remote_post_id=data.get("id"),
        remote_link=data.get("link"),
        remote_status=str(data.get("status") or status),
        lease_token=lease_token,
    )
    return _confirmed_result(
        endpoint,
        operation_id,
        post_id=data.get("id"),
        link=data.get("link"),
        status=str(data.get("status") or status),
        reconciled=False,
    )


def _resolve_op_id(
    operation_id: str | None, *, site_url: str, slug: str, bundle_sha: str, status: str
) -> str:
    if operation_id:
        return validate_operation_id(operation_id)
    return derive_operation_id(
        site_url=site_url, slug=slug, bundle_sha256=bundle_sha, status=status
    )


def _validate_publish_inputs(bundle: dict[str, Any], status: str) -> str:
    if bundle.get("schema") != SCHEMA_ID:
        raise ValueError(f"Expected {SCHEMA_ID} bundle")
    if status not in VALID_STATUSES:
        raise ValueError(f"Unsupported post status: {status!r}")
    if not (bundle.get("preflight") or {}).get("ok"):
        raise ValueError("Cannot publish article with failing preflight checks")
    return str((bundle.get("artifacts") or {}).get("bundle_sha256") or "")


def publish_wordpress_rest(
    *,
    bundle: dict[str, Any],
    site_url: str,
    username: str = "",
    app_password: str = "",
    status: str = "draft",
    dry_run: bool = True,
    allowed_hosts: set[str] | None = None,
    allow_http_loopback: bool = False,
    timeout_s: float = 20.0,
    ops_store: PublishOpStore | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Build or POST a WordPress REST v2 post with fenced lease & fail-closed reconciliation."""
    bundle_sha = _validate_publish_inputs(bundle, status)
    clean_site = _validate_wp_site_url(
        site_url,
        allowed_hosts=allowed_hosts,
        allow_http_loopback=allow_http_loopback,
        check_dns=(not dry_run),
        require_allowlist_for_https=(not dry_run),
    )
    op_id = _resolve_op_id(
        operation_id,
        site_url=clean_site,
        slug=str(bundle["slug"]),
        bundle_sha=bundle_sha,
        status=status,
    )
    endpoint = f"{clean_site}/wp-json/wp/v2/posts"
    payload = {
        "title": bundle["title"],
        "slug": bundle["slug"],
        "excerpt": bundle["excerpt"],
        "content": f"{_op_marker(op_id, bundle_sha)}\n{bundle['gutenberg_blocks']}",
        "status": status,
    }
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "operation_id": op_id,
            "endpoint": endpoint,
            "status": status,
            "slug": bundle["slug"],
            "payload_sha256": hashlib.sha256(
                json.dumps(payload, sort_keys=True).encode()
            ).hexdigest(),
            **_HONEST_REMOTE_FIELDS,
        }
    if ops_store is None:
        raise ValueError("ops_store is required for live WordPress publishing")
    if not username.strip() or not app_password.strip():
        raise ValueError(
            "WordPress username and application password are required for live publish"
        )
    headers = _wp_headers(username, app_password)
    lease_s = max(60.0, float(timeout_s) * 3.0)
    rec, action = ops_store.inspect_or_claim(
        operation_id=op_id,
        site_url=clean_site,
        slug=str(bundle["slug"]),
        bundle_sha256=bundle_sha,
        status=status,
        lease_s=lease_s,
    )
    lease_tok: str | None = rec["lease_token"]
    if action != "claimed":
        skipped, lease_tok = _reconcile_existing(
            rec=rec,
            action=action,
            clean_site=clean_site,
            headers=headers,
            ops_store=ops_store,
            timeout_s=timeout_s,
            lease_s=lease_s,
        )
        if skipped is not None:
            return skipped
    assert lease_tok is not None
    return _execute_wp_post(
        endpoint=endpoint,
        payload=payload,
        headers=headers,
        operation_id=op_id,
        status=status,
        ops_store=ops_store,
        lease_token=lease_tok,
        timeout_s=timeout_s,
    )


def reconcile_wordpress_operation(
    *,
    ops_store: PublishOpStore,
    operation_id: str,
    username: str,
    app_password: str,
    allowed_hosts: set[str] | None = None,
    allow_http_loopback: bool = False,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Read-only reconciliation for a persisted publish_operation_id (never clears live leases)."""
    rec = ops_store.get_operation(operation_id)
    if rec is None:
        raise KeyError(f"Unknown publish_operation_id: {operation_id!r}")
    clean_site = _validate_wp_site_url(
        rec["site_url"],
        allowed_hosts=allowed_hosts,
        allow_http_loopback=allow_http_loopback,
        check_dns=True,
        require_allowlist_for_https=True,
    )
    endpoint = f"{clean_site}/wp-json/wp/v2/posts"
    if rec["state"] == "confirmed":
        return _confirmed_result(
            endpoint,
            rec["operation_id"],
            post_id=rec["remote_post_id"],
            link=rec["remote_link"],
            status=rec["remote_status"] or rec["status"],
            reconciled=True,
        )
    if rec["state"] == "in_flight" and rec["claimed_until"] > time.time():
        return _ambiguous_result(
            endpoint,
            rec["operation_id"],
            rec["status"],
            "publish_operation_in_flight",
            state="in_flight",
        )
    if not username.strip() or not app_password.strip():
        raise ValueError("WordPress credentials required for reconciliation")
    ok_get, match, err = _query_remote_op(
        clean_site,
        rec["operation_id"],
        rec["bundle_sha256"],
        _wp_headers(username, app_password),
        timeout_s,
    )
    if not ok_get:
        ops_store.mark_state(rec["operation_id"], state="ambiguous", error=err)
        return _ambiguous_result(endpoint, rec["operation_id"], rec["status"], err)
    if match is not None:
        ops_store.mark_confirmed(
            rec["operation_id"],
            remote_post_id=match["post_id"],
            remote_link=match["link"],
            remote_status=match["status"] or rec["status"],
        )
        return _confirmed_result(
            endpoint,
            rec["operation_id"],
            post_id=match["post_id"],
            link=match["link"],
            status=match["status"] or rec["status"],
            reconciled=True,
        )
    return {
        "ok": True,
        "found": False,
        "state": rec["state"],
        "operation_id": rec["operation_id"],
        "endpoint": endpoint,
        **_HONEST_REMOTE_FIELDS,
    }


def _opt_str_list(raw: object, name: str) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{name} must be a list of strings")  # noqa: TRY004
    return [str(x) for x in raw]


def _allowed_hosts_from_env() -> set[str] | None:
    raw = os.environ.get("SOV_WP_ALLOWED_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()} or None


def _enforce_release_slug(args: dict[str, Any]) -> str | None:
    rel_id = str(args["release_id"]).strip() if args.get("release_id") else ""
    slug_val = str(args["slug"]).strip() if args.get("slug") else ""
    if rel_id and slug_val and slug_val != rel_id:
        raise ValueError(f"slug {slug_val!r} must match release_id {rel_id!r}")
    return slug_val or rel_id or None


def build_article_tool_handlers(data_dir: Path) -> dict[str, Any]:
    """Return deterministic MCP handlers (credentials stay server-side in env, never LLM args)."""
    articles_root = (data_dir / "articles").resolve()
    ops_db = articles_root / "publish_ops.db"

    def _compile_article(args: dict[str, Any]) -> dict[str, Any]:
        slug = _enforce_release_slug(args)
        return compile_article_bundle(
            articles_root,
            markdown=str(args["markdown"]),
            slug=slug,
            excerpt=str(args["excerpt"]) if args.get("excerpt") else None,
            categories=_opt_str_list(args.get("categories"), "categories"),
            tags=_opt_str_list(args.get("tags"), "tags"),
            featured_image_url=str(args["featured_image_url"])
            if args.get("featured_image_url")
            else None,
            status=str(args.get("status") or "draft"),
        )

    def _wordpress_post(args: dict[str, Any]) -> dict[str, Any]:
        slug = _enforce_release_slug(args) or str(args["slug"])
        bundle = load_verified_article_bundle(articles_root, slug)
        with closing(PublishOpStore(ops_db)) as ops:
            return publish_wordpress_rest(
                bundle=bundle,
                site_url=str(args["site_url"]),
                username=os.environ.get("SOV_WP_USERNAME", ""),
                app_password=os.environ.get("SOV_WP_APP_PASSWORD", ""),
                status=str(args.get("status") or "draft"),
                dry_run=bool(args.get("dry_run", True)),
                allowed_hosts=_allowed_hosts_from_env(),
                ops_store=ops,
                operation_id=str(args["operation_id"]) if args.get("operation_id") else None,
            )

    def _reconcile_op(args: dict[str, Any]) -> dict[str, Any]:
        with closing(PublishOpStore(ops_db)) as ops:
            return reconcile_wordpress_operation(
                ops_store=ops,
                operation_id=str(args["operation_id"]),
                username=os.environ.get("SOV_WP_USERNAME", ""),
                app_password=os.environ.get("SOV_WP_APP_PASSWORD", ""),
                allowed_hosts=_allowed_hosts_from_env(),
            )

    return {
        "publish.compile_article": _compile_article,
        "publish.wordpress_post": _wordpress_post,
        "publish.reconcile_wordpress_op": _reconcile_op,
    }
