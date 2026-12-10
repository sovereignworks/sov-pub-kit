"""Tier-2 confirmation-gated WordPress REST v2 adapter and MCP handlers for sov.article.bundle@1."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sov_pub_kit.wordpress import (
    SCHEMA_ID,
    VALID_STATUSES,
    compile_article_bundle,
    compute_article_bundle_sha256,
)

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MAX_WP_RESPONSE_BYTES = 4 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _assert_public_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ValueError(f"Unable to resolve WordPress host {host!r}") from exc
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise ValueError(f"WordPress host {host!r} resolves to non-public address")


def _validate_wp_site_url(
    site_url: str,
    *,
    allowed_hosts: set[str] | None = None,
    allow_http_loopback: bool = False,
    check_dns: bool = False,
) -> str:
    clean = (site_url or "").strip().rstrip("/")
    parsed = urlsplit(clean)
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("WordPress site_url must include a valid host")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError(f"WordPress host {host!r} is not in SOV_WP_ALLOWED_HOSTS allowlist")
    if parsed.scheme == "https":
        if check_dns:
            _assert_public_host(host)
        return clean
    if allow_http_loopback and parsed.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        return clean
    raise ValueError("WordPress site_url must use https:// (or loopback http:// in test mode)")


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


def _parse_wp_post_response(resp: Any, endpoint: str, status: str) -> dict[str, Any]:
    if resp.status not in (200, 201):
        raise ValueError(f"Unexpected WordPress REST status HTTP {resp.status}")
    raw = resp.read(_MAX_WP_RESPONSE_BYTES).decode("utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except ValueError:
        return {
            "ok": True,
            "dry_run": False,
            "endpoint": endpoint,
            "post_id": None,
            "link": None,
            "status": status,
            "warning": "post_created_unparseable_response",
        }
    if not isinstance(data, dict):
        return {
            "ok": True,
            "dry_run": False,
            "endpoint": endpoint,
            "post_id": None,
            "link": None,
            "status": status,
            "warning": "post_created_non_object_response",
        }
    return {
        "ok": True,
        "dry_run": False,
        "endpoint": endpoint,
        "post_id": data.get("id"),
        "link": data.get("link"),
        "status": data.get("status") or status,
    }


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
) -> dict[str, Any]:
    """Build or POST a WordPress REST v2 post from a verified sov.article.bundle@1."""
    if bundle.get("schema") != SCHEMA_ID:
        raise ValueError(f"Expected {SCHEMA_ID} bundle")
    if status not in VALID_STATUSES:
        raise ValueError(f"Unsupported post status: {status!r}")
    if not (bundle.get("preflight") or {}).get("ok"):
        raise ValueError("Cannot publish article with failing preflight checks")
    if not dry_run and not allow_http_loopback and not allowed_hosts:
        raise ValueError("SOV_WP_ALLOWED_HOSTS must be set for live WordPress publishing")
    clean_site = _validate_wp_site_url(
        site_url,
        allowed_hosts=allowed_hosts,
        allow_http_loopback=allow_http_loopback,
        check_dns=(not dry_run and not allow_http_loopback),
    )
    endpoint = f"{clean_site}/wp-json/wp/v2/posts"
    payload = {
        "title": bundle["title"],
        "slug": bundle["slug"],
        "excerpt": bundle["excerpt"],
        "content": bundle["gutenberg_blocks"],
        "status": status,
    }
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "endpoint": endpoint,
            "status": status,
            "slug": bundle["slug"],
            "payload_sha256": hashlib.sha256(
                json.dumps(payload, sort_keys=True).encode()
            ).hexdigest(),
        }
    if not username.strip() or not app_password.strip():
        raise ValueError(
            "WordPress username and application password are required for live publish"
        )
    auth_b64 = base64.b64encode(f"{username.strip()}:{app_password.strip()}".encode()).decode(
        "ascii"
    )
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Basic {auth_b64}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "sov-pub-kit/0.4",
        },
    )
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout_s) as resp:
            return _parse_wp_post_response(resp, endpoint, status)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise ValueError(
                f"WordPress redirect refused (HTTP {exc.code}); use the canonical site URL"
            ) from None
        raise ValueError(f"WordPress REST error HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise ValueError(f"WordPress connection error: {exc.reason}") from None


def _opt_str_list(raw: object, name: str) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{name} must be a list of strings")
    return [str(x) for x in raw]


def build_article_tool_handlers(data_dir: Path) -> dict[str, Any]:
    """Return deterministic MCP handlers (credentials stay server-side in env, never LLM args)."""
    articles_root = (data_dir / "articles").resolve()

    def _compile_article(args: dict[str, Any]) -> dict[str, Any]:
        return compile_article_bundle(
            articles_root,
            markdown=str(args["markdown"]),
            slug=str(args["slug"]) if args.get("slug") else None,
            excerpt=str(args["excerpt"]) if args.get("excerpt") else None,
            categories=_opt_str_list(args.get("categories"), "categories"),
            tags=_opt_str_list(args.get("tags"), "tags"),
            featured_image_url=str(args["featured_image_url"])
            if args.get("featured_image_url")
            else None,
            status=str(args.get("status") or "draft"),
        )

    def _wordpress_post(args: dict[str, Any]) -> dict[str, Any]:
        bundle = load_verified_article_bundle(articles_root, str(args["slug"]))
        raw_hosts = os.environ.get("SOV_WP_ALLOWED_HOSTS", "")
        allowed = {h.strip().lower() for h in raw_hosts.split(",") if h.strip()} or None
        return publish_wordpress_rest(
            bundle=bundle,
            site_url=str(args["site_url"]),
            username=os.environ.get("SOV_WP_USERNAME", ""),
            app_password=os.environ.get("SOV_WP_APP_PASSWORD", ""),
            status=str(args.get("status") or "draft"),
            dry_run=bool(args.get("dry_run", True)),
            allowed_hosts=allowed,
        )

    return {
        "publish.compile_article": _compile_article,
        "publish.wordpress_post": _wordpress_post,
    }
