"""Verify publish.compile_article & wordpress_post enforce strict release_id == slug scoping."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from sov_pub_kit.wordpress_rest import build_article_tool_handlers


def _extract_tool_block(yaml_text: str, tool_name: str) -> str:
    marker = f'  - name: "{tool_name}"'
    start = yaml_text.index(marker)
    rest = yaml_text[start + len(marker) :]
    nxt = re.search(r"\n  - name: ", rest)
    return rest[: nxt.start()] if nxt else rest


class CompileArticleScopeTest(unittest.TestCase):
    def test_compile_article_accepts_release_id_and_blocks_slug_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            handlers = build_article_tool_handlers(Path(td))
            res = handlers["publish.compile_article"](
                {
                    "release_id": "rel-lantern-essay",
                    "markdown": "# Behind the Lantern\n\nA short test article for scope parity.",
                    "categories": ["Craft"],
                }
            )
            self.assertEqual(res["slug"], "rel-lantern-essay")
            self.assertTrue(res["preflight"]["ok"])

            with self.assertRaisesRegex(ValueError, "invalid or mismatched"):
                handlers["publish.compile_article"](
                    {
                        "release_id": "rel-lantern-essay",
                        "slug": "other-release-slug",
                        "markdown": "# Hijack Attempt\n\nBody text.",
                    }
                )

            with self.assertRaisesRegex(ValueError, "invalid or mismatched"):
                handlers["publish.wordpress_post"](
                    {
                        "release_id": "rel-lantern-essay",
                        "slug": "other-release-slug",
                        "site_url": "https://example.com",
                        "dry_run": True,
                    }
                )

            for bad_rel in ("rel_a", "REL-A"):
                with self.assertRaisesRegex(ValueError, "invalid or mismatched"):
                    handlers["publish.compile_article"](
                        {"release_id": bad_rel, "markdown": "# Collision\n\nBody."}
                    )

    def test_tools_yaml_declares_release_id_and_slug_pattern(self) -> None:
        tools_path = Path(__file__).resolve().parents[1] / "packs" / "publish-desk" / "tools.yaml"
        text = tools_path.read_text(encoding="utf-8")
        for tool in ("publish.compile_article", "publish.wordpress_post"):
            block = _extract_tool_block(text, tool)
            self.assertIn(
                'release_id: { type: string, maxLength: 48, pattern: "^[a-z0-9]+(?:-[a-z0-9]+)*$" }',
                block,
            )
            self.assertIn(
                'slug: { type: string, maxLength: 48, pattern: "^[a-z0-9]+(?:-[a-z0-9]+)*$" }',
                block,
            )
        reconcile_block = _extract_tool_block(text, "publish.reconcile_wordpress_op")
        self.assertNotIn("release_id:", reconcile_block)
