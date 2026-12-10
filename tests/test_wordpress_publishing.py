"""Real-boundary unittest suite for sov.article.bundle@1 WordPress Gutenberg/WXR/REST publishing."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sov_pub_kit.mcp_server import serve_stdio
from sov_pub_kit.sov_bridge import PublishDeskStore
from sov_pub_kit.wordpress import (
    SCHEMA_ID,
    compile_article_bundle,
    parse_codex_markdown,
    slugify,
)
from sov_pub_kit.wordpress_ops import PublishOpStore
from sov_pub_kit.wordpress_rest import (
    load_verified_article_bundle,
    publish_wordpress_rest,
)

SAMPLE_CODEX_MD = """---
title: "Why Local-First AI Needs Deterministic Guardrails"
doc_type: article
framework: article_feature
genre: "Engineering"
word_count: 165
tags: ["ai-safety", "local-first", "sov-apps"]
---

# Why Local-First AI Needs Deterministic Guardrails

## Hook / Lede

Running a local 35B model against production workspaces works cleanly when **deterministic policy gates** enforce every write invariant.

> Never trust model prose where deterministic code can verify the invariant.

## Context & Evidence

- Tier-1 reversible writes emit a verifiable `changeset_id` for 1-click Undo.
- Tier-2 destructive actions require a single-use human confirmation ticket.
- See [NIST AI RMF 1.0](https://www.nist.gov/itl/ai-risk-management-framework) for governance guidance.

## Sources & References

- [NIST AI RMF 1.0](https://www.nist.gov/itl/ai-risk-management-framework)
"""


class TestWordPressPublishing(unittest.TestCase):
    def test_compile_article_bundle_schema_wxr_and_xss_safety(self) -> None:
        meta, body = parse_codex_markdown(SAMPLE_CODEX_MD)
        self.assertEqual(meta["title"], "Why Local-First AI Needs Deterministic Guardrails")
        self.assertEqual(meta["tags"], ["ai-safety", "local-first", "sov-apps"])
        self.assertIn("Hook / Lede", body)
        self.assertEqual(slugify("Epic Fantasy: 2026 Guide!"), "epic-fantasy-2026-guide")

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            bundle = compile_article_bundle(
                out_dir,
                markdown=SAMPLE_CODEX_MD,
                categories=["Architecture", "AI Lab"],
            )
            schema_path = (
                Path(__file__).resolve().parent.parent
                / "contracts"
                / "v1"
                / "sov.article.bundle.v1.schema.json"
            )
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            for req_key in schema["required"]:
                self.assertIn(req_key, bundle)
            self.assertEqual(bundle["schema"], SCHEMA_ID)
            self.assertTrue(bundle["preflight"]["ok"])
            self.assertIn("<!-- wp:heading", bundle["gutenberg_blocks"])
            self.assertIn("<!-- wp:quote -->", bundle["gutenberg_blocks"])
            self.assertIn(
                "https://www.nist.gov/itl/ai-risk-management-framework", bundle["sources"]
            )

            wxr_path = Path(bundle["artifacts"]["wxr_path"])
            root = ET.fromstring(wxr_path.read_text(encoding="utf-8"))
            self.assertEqual(root.tag, "rss")
            title_el = root.find(".//item/title")
            self.assertIsNotNone(title_el)
            assert title_el is not None
            self.assertEqual(title_el.text, "Why Local-First AI Needs Deterministic Guardrails")

            # Title/excerpt raw HTML (<script>), javascript: URLs, and JSON-escaped control chars fail preflight
            evil_md = (
                '---\ntitle: "XSS\\u0001 ]]> Test"\ndoc_type: article\n  nested: ignored\n# comment: ignored\n---\n\n'
                "<script>alert(1)</script> Click [here](javascript:alert(1)) long enough body paragraph."
            )
            bad = compile_article_bundle(out_dir, markdown=evil_md)
            self.assertFalse(bad["preflight"]["ok"])
            self.assertNotIn("<script>", bad["html"])
            self.assertNotIn("<script>", bad["excerpt"])
            self.assertNotIn("javascript:", bad["html"])
            self.assertNotIn("\x01", bad["title"])
            self.assertEqual(
                ET.fromstring(Path(bad["artifacts"]["wxr_path"]).read_text(encoding="utf-8")).tag,
                "rss",
            )

            # Tampered bundle.json fields (e.g., forged preflight/gutenberg_blocks) fail SHA-256 verification
            loaded = load_verified_article_bundle(out_dir, bundle["slug"])
            self.assertEqual(loaded["slug"], bundle["slug"])
            bjson_path = out_dir / f"article-{bundle['slug']}" / "bundle.json"
            forged = json.loads(bjson_path.read_text(encoding="utf-8"))
            forged["title"] = "Tampered Title"
            bjson_path.write_text(json.dumps(forged), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_verified_article_bundle(out_dir, bundle["slug"])

    def test_wordpress_rest_dry_run_live_loopback_and_mcp_tier2_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            bundle = compile_article_bundle(out_dir, markdown=SAMPLE_CODEX_MD, categories=["Tech"])

            dry = publish_wordpress_rest(bundle=bundle, site_url="https://epicfantasynovels.com")
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["endpoint"], "https://epicfantasynovels.com/wp-json/wp/v2/posts")
            with self.assertRaises(ValueError):
                publish_wordpress_rest(bundle=bundle, site_url="http://epicfantasynovels.com")

            received: list[dict[str, object]] = []

            class WpHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    return

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    received.append(
                        {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
                    )
                    raw = json.dumps(
                        {
                            "id": 777,
                            "link": "https://epicfantasynovels.com/?p=777",
                            "status": "draft",
                        }
                    ).encode()
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), WpHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                live_ops = PublishOpStore(out_dir / "live_ops.db")
                try:
                    live = publish_wordpress_rest(
                        bundle=bundle,
                        site_url=f"http://127.0.0.1:{srv.server_address[1]}",
                        username="mark",
                        app_password="app-secret-password",
                        status="draft",
                        dry_run=False,
                        allow_http_loopback=True,
                        ops_store=live_ops,
                    )
                finally:
                    live_ops.close()
                self.assertTrue(live["ok"])
                self.assertFalse(live["dry_run"])
                self.assertEqual(live["post_id"], 777)
                self.assertNotIn("app-secret-password", json.dumps(live))
                expected_auth = "Basic " + base64.b64encode(b"mark:app-secret-password").decode(
                    "ascii"
                )
                self.assertEqual(received[0]["path"], "/wp-json/wp/v2/posts")
                self.assertEqual(received[0]["auth"], expected_auth)
                # Live publish without ops_store fails closed
                with self.assertRaises(ValueError):
                    publish_wordpress_rest(
                        bundle=bundle,
                        site_url=f"http://127.0.0.1:{srv.server_address[1]}",
                        username="mark",
                        app_password="pw",
                        dry_run=False,
                        allow_http_loopback=True,
                    )
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)

            # Live publish without SOV_WP_ALLOWED_HOSTS fails closed (prevents credential exfiltration)
            with self.assertRaises(ValueError):
                publish_wordpress_rest(
                    bundle=bundle,
                    site_url="https://epicfantasynovels.com",
                    username="mark",
                    app_password="pw",
                    dry_run=False,
                )
            with self.assertRaises(ValueError):
                publish_wordpress_rest(
                    bundle=bundle,
                    site_url="https://evil.example.com",
                    allowed_hosts={"epicfantasynovels.com"},
                )
            with self.assertRaises(ValueError):
                publish_wordpress_rest(
                    bundle=bundle,
                    site_url="https://169.254.169.254",
                    username="mark",
                    app_password="pw",
                    allowed_hosts={"169.254.169.254"},
                    dry_run=False,
                )

            store = PublishDeskStore(out_dir / "desk")
            try:
                req1 = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "publish.compile_article",
                        "arguments": {"markdown": SAMPLE_CODEX_MD},
                    },
                }
                req2 = {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "publish.wordpress_post",
                        "arguments": {
                            "slug": bundle["slug"],
                            "site_url": "https://epicfantasynovels.com",
                        },
                    },
                }
                stdin = io.StringIO(json.dumps(req1) + "\n" + json.dumps(req2) + "\n")
                stdout = io.StringIO()
                serve_stdio(store, stdin=stdin, stdout=stdout)
                lines = [
                    json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()
                ]
                self.assertFalse(lines[0]["result"]["isError"])
                self.assertEqual(lines[0]["result"]["structuredContent"]["schema"], SCHEMA_ID)
                self.assertTrue(lines[1]["result"]["isError"])
                self.assertEqual(
                    lines[1]["result"]["structuredContent"]["status"], "REQUIRES_CONFIRMATION"
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
