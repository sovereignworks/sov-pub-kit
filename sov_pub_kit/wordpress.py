"""Deterministic WordPress & blog article compiler, WXR 1.2 exporter, and preflight checks."""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

SCHEMA_ID = "sov.article.bundle@1"
VALID_DOC_TYPES = frozenset({"article", "essay", "short_story"})
VALID_STATUSES = frozenset({"draft", "publish"})
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"\*([^*]+)\*")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+)$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")


def _clean_text(raw: str) -> str:
    return _CTRL_RE.sub("", raw or "").replace("\r\n", "\n")


def slugify(text: str, *, max_len: int = 80) -> str:
    """Create a deterministic lowercase ASCII WordPress slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", _clean_text(text).strip().lower()).strip("-")
    return cleaned[:max_len].strip("-") or "untitled-article"


def _unquote_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            return _clean_text(str(json.loads(val)))
        except ValueError:
            return _clean_text(val[1:-1])
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return _clean_text(val[1:-1])
    return _clean_text(val)


def _parse_yaml_list(raw: str) -> list[str]:
    inner = raw.strip()
    if inner.startswith("[") and inner.endswith("]"):
        try:
            parsed = json.loads(inner)
            if isinstance(parsed, list):
                return [_clean_text(str(x)).strip() for x in parsed if _clean_text(str(x)).strip()]
        except ValueError:
            pass
        inner = inner[1:-1]
    return [s for part in inner.split(",") if (s := _unquote_yaml_scalar(part).strip())]


def parse_codex_markdown(markdown: str) -> tuple[dict[str, Any], str]:
    """Parse top-level YAML frontmatter emitted by CODEX export_markdown safely."""
    text = _clean_text(markdown)
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text.strip()
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), -1)
    if end_idx == -1:
        return {}, text.strip()
    meta: dict[str, Any] = {}
    for line in lines[1:end_idx]:
        if not line or line[0].isspace() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        k = key.strip()
        if not k:
            continue
        meta[k] = (
            _parse_yaml_list(raw_val)
            if k in {"tags", "categories"}
            else _unquote_yaml_scalar(raw_val)
        )
    return meta, "\n".join(lines[end_idx + 1 :]).strip()


def _is_safe_http_url(url: str) -> bool:
    parsed = urlsplit(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _render_inline(raw: str, *, unsafe_urls: list[str], found_urls: list[str]) -> str:
    tokens: list[str] = []

    def _stash_link(match: re.Match[str]) -> str:
        label = html.escape(match.group(1).strip(), quote=True)
        href = match.group(2).strip()
        if _is_safe_http_url(href):
            found_urls.append(href)
            safe_href = html.escape(href, quote=True)
            tokens.append(f'<a href="{safe_href}" rel="noopener noreferrer">{label}</a>')
        else:
            unsafe_urls.append(href)
            tokens.append(label)
        return f"\x00TOK{len(tokens) - 1}\x00"

    text = _LINK_RE.sub(_stash_link, raw)
    text = html.escape(text, quote=False)
    text = _INLINE_CODE_RE.sub(r"<code>\1</code>", text)
    text = _BOLD_RE.sub(r"<strong>\1</strong>", text)
    text = _ITALIC_RE.sub(r"<em>\1</em>", text)
    for idx, replacement in enumerate(tokens):
        text = text.replace(f"\x00TOK{idx}\x00", replacement)
    return text


def _flush_list(items: list[str], html_parts: list[str], wp_parts: list[str]) -> None:
    if not items:
        return
    inner = "".join(f"<li>{it}</li>" for it in items)
    html_parts.append(f"<ul>{inner}</ul>")
    wp_parts.append(f"<!-- wp:list -->\n<ul>{inner}</ul>\n<!-- /wp:list -->")
    items.clear()


def _flush_paragraph(
    buf: list[str], html_parts: list[str], wp_parts: list[str], unsafe: list[str], urls: list[str]
) -> None:
    if not buf:
        return
    rendered = _render_inline(" ".join(buf), unsafe_urls=unsafe, found_urls=urls)
    html_parts.append(f"<p>{rendered}</p>")
    wp_parts.append(f"<!-- wp:paragraph -->\n<p>{rendered}</p>\n<!-- /wp:paragraph -->")
    buf.clear()


def markdown_to_safe_html_and_blocks(body: str) -> tuple[str, str, list[str], list[str]]:
    """Convert Markdown body to XSS-safe HTML5 and WordPress Gutenberg blocks."""
    html_parts: list[str] = []
    wp_parts: list[str] = []
    unsafe_urls: list[str] = []
    found_urls: list[str] = []
    para_buf: list[str] = []
    list_buf: list[str] = []

    for raw_line in _clean_text(body).splitlines():
        line = raw_line.strip()
        if not line:
            _flush_paragraph(para_buf, html_parts, wp_parts, unsafe_urls, found_urls)
            _flush_list(list_buf, html_parts, wp_parts)
            continue
        if line in {"---", "***", "___"}:
            _flush_paragraph(para_buf, html_parts, wp_parts, unsafe_urls, found_urls)
            _flush_list(list_buf, html_parts, wp_parts)
            html_parts.append("<hr />")
            wp_parts.append(
                '<!-- wp:separator -->\n<hr class="wp-block-separator"/>\n<!-- /wp:separator -->'
            )
            continue
        if m := _HEADING_RE.match(line):
            _flush_paragraph(para_buf, html_parts, wp_parts, unsafe_urls, found_urls)
            _flush_list(list_buf, html_parts, wp_parts)
            lvl = len(m.group(1))
            inner = _render_inline(
                m.group(2).strip(), unsafe_urls=unsafe_urls, found_urls=found_urls
            )
            html_parts.append(f"<h{lvl}>{inner}</h{lvl}>")
            wp_parts.append(
                f'<!-- wp:heading {{"level":{lvl}}} -->\n<h{lvl}>{inner}</h{lvl}>\n<!-- /wp:heading -->'
            )
            continue
        if line.startswith(("- ", "* ")):
            _flush_paragraph(para_buf, html_parts, wp_parts, unsafe_urls, found_urls)
            list_buf.append(
                _render_inline(line[2:].strip(), unsafe_urls=unsafe_urls, found_urls=found_urls)
            )
            continue
        if line.startswith("> "):
            _flush_paragraph(para_buf, html_parts, wp_parts, unsafe_urls, found_urls)
            _flush_list(list_buf, html_parts, wp_parts)
            inner = _render_inline(line[2:].strip(), unsafe_urls=unsafe_urls, found_urls=found_urls)
            html_parts.append(f"<blockquote><p>{inner}</p></blockquote>")
            wp_parts.append(
                f'<!-- wp:quote -->\n<blockquote class="wp-block-quote"><p>{inner}</p></blockquote>\n<!-- /wp:quote -->'
            )
            continue
        _flush_list(list_buf, html_parts, wp_parts)
        para_buf.append(line)

    _flush_paragraph(para_buf, html_parts, wp_parts, unsafe_urls, found_urls)
    _flush_list(list_buf, html_parts, wp_parts)
    return (
        "\n".join(html_parts),
        "\n\n".join(wp_parts),
        list(dict.fromkeys(found_urls)),
        unsafe_urls,
    )


def _cdata(text: str) -> str:
    return "<![CDATA[" + _clean_text(text).replace("]]>", "]]]]><![CDATA[>") + "]]>"


def export_wxr_xml(
    *,
    title: str,
    slug: str,
    excerpt: str,
    gutenberg_blocks: str,
    status: str,
    categories: list[str],
    tags: list[str],
    post_date_gmt: str | None = None,
) -> str:
    """Generate a valid WordPress WXR 1.2 XML import document."""
    now = post_date_gmt or datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    cat_lines = [
        f'      <category domain="category" nicename="{xml_escape(slugify(c))}">{_cdata(c)}</category>'
        for c in categories
    ]
    tag_lines = [
        f'      <category domain="post_tag" nicename="{xml_escape(slugify(t))}">{_cdata(t)}</category>'
        for t in tags
    ]
    return "\n".join(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<rss version="2.0" xmlns:excerpt="http://wordpress.org/export/1.2/excerpt/" '
            'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
            'xmlns:wp="http://wordpress.org/export/1.2/">',
            "  <channel>",
            "    <wp:wxr_version>1.2</wp:wxr_version>",
            "    <item>",
            f"      <title>{xml_escape(_clean_text(title))}</title>",
            f"      <content:encoded>{_cdata(gutenberg_blocks)}</content:encoded>",
            f"      <excerpt:encoded>{_cdata(excerpt)}</excerpt:encoded>",
            f"      <wp:post_date_gmt>{now}</wp:post_date_gmt>",
            f"      <wp:post_name>{_cdata(slug)}</wp:post_name>",
            f"      <wp:status>{_cdata(status)}</wp:status>",
            "      <wp:post_type><![CDATA[post]]></wp:post_type>",
            *cat_lines,
            *tag_lines,
            "    </item>",
            "  </channel>",
            "</rss>",
            "",
        ]
    )


def compute_article_bundle_sha256(
    *,
    title: str,
    slug: str,
    excerpt: str,
    markdown: str,
    gutenberg_blocks: str,
    preflight_ok: bool,
) -> str:
    """Deterministic SHA-256 over all published article fields (independent of WXR clock)."""
    canonical = json.dumps(
        {
            "title": title,
            "slug": slug,
            "excerpt": excerpt,
            "markdown": markdown,
            "gutenberg_blocks": gutenberg_blocks,
            "preflight_ok": bool(preflight_ok),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _run_preflight(
    *,
    raw_title: str,
    raw_excerpt: str,
    slug: str,
    doc_type: str,
    word_count: int,
    categories: list[str],
    tags: list[str],
    sources: list[str],
    unsafe_urls: list[str],
    featured_image_url: str | None,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    if not raw_title.strip():
        errors.append("Article title must not be blank.")
    if "<" in raw_title or "<" in raw_excerpt:
        errors.append("Raw HTML angle brackets are forbidden in title or excerpt.")
    if not _SLUG_RE.fullmatch(slug):
        errors.append(f"Invalid WordPress slug: {slug!r}")
    if word_count < 10:
        errors.append(f"Article body is too short ({word_count} words; minimum 10).")
    if len(raw_excerpt) > 300:
        errors.append("Excerpt exceeds 300 characters.")
    if unsafe_urls:
        errors.append(f"Blocked unsafe URL scheme(s): {', '.join(unsafe_urls[:5])}")
    if featured_image_url and not _is_safe_http_url(featured_image_url):
        errors.append("featured_image_url must use http:// or https://.")
    if 10 <= word_count < 150:
        warnings.append(f"Short article ({word_count} words; typical posts are >= 150 words).")
    if not categories:
        warnings.append("No WordPress categories set.")
    if not tags:
        warnings.append("No WordPress tags set.")
    if doc_type == "article" and not sources:
        warnings.append("No cited http(s) sources found in article.")
    if len(slug) > 60:
        warnings.append("Slug exceeds 60 characters (consider tightening for SEO).")
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings}


def _extract_default_excerpt(body: str) -> str:
    for line in body.splitlines():
        clean = line.strip()
        if clean and not clean.startswith(("#", "- ", "* ", "> ", "---")):
            return _LINK_RE.sub(r"\1", clean)[:260]
    return ""


def _resolve_article_meta(
    meta: dict[str, Any],
    body: str,
    *,
    slug: str | None,
    excerpt: str | None,
    categories: list[str] | None,
    tags: list[str] | None,
) -> tuple[str, str, str, str, str, list[str], list[str]]:
    raw_title = _clean_text(str(meta.get("title") or "")).strip()[:240]
    if not raw_title:
        raw_title = next(
            (
                _clean_text(ln.strip()[2:]).strip()[:240]
                for ln in body.splitlines()
                if ln.strip().startswith("# ")
            ),
            "",
        )
    doc_type = str(meta.get("doc_type") or "article").strip().lower()
    if doc_type not in VALID_DOC_TYPES:
        doc_type = "article"
    final_slug = slugify(slug) if slug else slugify(raw_title)
    raw_tags = tags if tags is not None else meta.get("tags") or []
    raw_cats = (
        categories if categories is not None else ([meta["genre"]] if meta.get("genre") else [])
    )
    final_tags = sorted(
        {_clean_text(str(t)).strip()[:64] for t in raw_tags if _clean_text(str(t)).strip()}
    )
    final_cats = sorted(
        {_clean_text(str(c)).strip()[:64] for c in raw_cats if _clean_text(str(c)).strip()}
    )
    raw_excerpt = (
        _clean_text(excerpt).strip()
        if isinstance(excerpt, str) and _clean_text(excerpt).strip()
        else _extract_default_excerpt(body)
    )[:300]
    safe_title = html.escape(raw_title or final_slug, quote=True)[:240]
    safe_excerpt = html.escape(raw_excerpt, quote=True)[:320]
    return raw_title, safe_title, doc_type, final_slug, raw_excerpt, final_cats, final_tags


def compile_article_bundle(
    out_dir: Path,
    *,
    markdown: str,
    slug: str | None = None,
    excerpt: str | None = None,
    categories: list[str] | None = None,
    tags: list[str] | None = None,
    featured_image_url: str | None = None,
    status: str = "draft",
) -> dict[str, Any]:
    """Compile a CODEX Markdown article into a validated sov.article.bundle@1 directory."""
    if status not in VALID_STATUSES:
        raise ValueError(f"Unsupported post status: {status!r}")
    clean_md = _clean_text(markdown)
    meta, body = parse_codex_markdown(clean_md)
    raw_title, safe_title, doc_type, final_slug, raw_excerpt, final_cats, final_tags = (
        _resolve_article_meta(
            meta, body, slug=slug, excerpt=excerpt, categories=categories, tags=tags
        )
    )
    safe_excerpt = html.escape(raw_excerpt, quote=True)[:320]
    html_out, wp_blocks, sources, unsafe_urls = markdown_to_safe_html_and_blocks(body)
    word_count = len(re.findall(r"\b\w+\b", body))
    preflight = _run_preflight(
        raw_title=raw_title,
        raw_excerpt=raw_excerpt,
        slug=final_slug,
        doc_type=doc_type,
        word_count=word_count,
        categories=final_cats,
        tags=final_tags,
        sources=sources,
        unsafe_urls=unsafe_urls,
        featured_image_url=featured_image_url,
    )
    wxr = export_wxr_xml(
        title=safe_title,
        slug=final_slug,
        excerpt=safe_excerpt,
        gutenberg_blocks=wp_blocks,
        status=status,
        categories=final_cats,
        tags=final_tags,
    )

    bundle_dir = out_dir.resolve() / f"article-{final_slug}"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    md_path = bundle_dir / "article.md"
    html_path = bundle_dir / "article.html"
    wp_path = bundle_dir / "article.gutenberg.html"
    wxr_path = bundle_dir / "wordpress.wxr.xml"
    md_path.write_text(clean_md, encoding="utf-8")
    html_path.write_text(html_out + "\n", encoding="utf-8")
    wp_path.write_text(wp_blocks + "\n", encoding="utf-8")
    wxr_path.write_text(wxr, encoding="utf-8")

    bundle_sha = compute_article_bundle_sha256(
        title=safe_title,
        slug=final_slug,
        excerpt=safe_excerpt,
        markdown=clean_md,
        gutenberg_blocks=wp_blocks,
        preflight_ok=bool(preflight["ok"]),
    )
    bundle: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "title": safe_title,
        "slug": final_slug,
        "doc_type": doc_type,
        "excerpt": safe_excerpt,
        "status": status,
        "categories": final_cats,
        "tags": final_tags,
        "featured_image_url": featured_image_url,
        "word_count": word_count,
        "html": html_out,
        "gutenberg_blocks": wp_blocks,
        "markdown": clean_md,
        "sources": sources,
        "preflight": preflight,
        "artifacts": {
            "markdown_path": str(md_path),
            "html_path": str(html_path),
            "gutenberg_path": str(wp_path),
            "wxr_path": str(wxr_path),
            "bundle_sha256": bundle_sha,
        },
    }
    (bundle_dir / "bundle.json").write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
    return bundle
