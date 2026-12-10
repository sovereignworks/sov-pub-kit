"""Tier-2 confirmation-gated WordPress REST v2 adapter and MCP handlers for sov.article.bundle@1."""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sov_pub_kit.wordpress import SCHEMA_ID, VALID_STATUSES, compile_article_bundle


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _validate_wp_site_url(site_url: str, *, allow_http_loopback: bool = False) -> str:
    clean = (site_url or "").strip().rstrip("/")
    parsed = urlsplit(clean)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return clean
    if allow_http_loopback and parsed.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        return clean
    raise ValueError("WordPress site_url must use https:// (or loopback http:// in test mode)")


def publish_wordpress_rest(
    *,
    bundle: dict[str, Any],
    site_url: str,
    username: str = "",
    app_password: str = "",
    status: str = "draft",
    dry_run: bool = True,
    allow_http_loopback: bool = False,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Build or POST a WordPress REST v2 post from sov.article.bundle@1 (defaults to zero-network dry_run)."""
    if bundle.get("schema") != SCHEMA_ID:
        raise ValueError(f"Expected {SCHEMA_ID} bundle")
    if status not in VALID_STATUSES:
        raise ValueError(f"Unsupported post status: {status!r}")
    if not (bundle.get("preflight") or {}).get("ok"):
        raise ValueError("Cannot publish article with failing preflight checks")
    clean_site = _validate_wp_site_url(site_url, allow_http_loopback=allow_http_loopback)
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
            data = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
            return {
                "ok": True,
                "dry_run": False,
                "endpoint": endpoint,
                "post_id": data.get("id"),
                "link": data.get("link"),
                "status": data.get("status") or status,
            }
    except urllib.error.HTTPError as exc:
        raise ValueError(f"WordPress REST error HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise ValueError(f"WordPress connection error: {exc.reason}") from None


def build_article_tool_handlers(data_dir: Path) -> dict[str, Any]:
    """Return deterministic MCP handlers for WordPress/article compilation and Tier-2 REST publishing."""
    articles_root = (data_dir / "articles").resolve()

    def _compile_article(args: dict[str, Any]) -> dict[str, Any]:
        return compile_article_bundle(
            articles_root,
            markdown=str(args["markdown"]),
            slug=str(args["slug"]) if args.get("slug") else None,
            excerpt=str(args["excerpt"]) if args.get("excerpt") else None,
            categories=list(args["categories"]) if args.get("categories") is not None else None,
            tags=list(args["tags"]) if args.get("tags") is not None else None,
            featured_image_url=str(args["featured_image_url"])
            if args.get("featured_image_url")
            else None,
            status=str(args.get("status") or "draft"),
        )

    def _wordpress_post(args: dict[str, Any]) -> dict[str, Any]:
        return publish_wordpress_rest(
            bundle=dict(args["bundle"]),
            site_url=str(args["site_url"]),
            username=str(args.get("username") or ""),
            app_password=str(args.get("app_password") or ""),
            status=str(args.get("status") or "draft"),
            dry_run=bool(args.get("dry_run", True)),
        )

    return {
        "publish.compile_article": _compile_article,
        "publish.wordpress_post": _wordpress_post,
    }
