"""Verify publish.compile_article & wordpress_post enforce strict release_id == slug scoping."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sov_pub_kit.wordpress_rest import build_article_tool_handlers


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

            with self.assertRaisesRegex(ValueError, "must match release_id"):
                handlers["publish.compile_article"](
                    {
                        "release_id": "rel-lantern-essay",
                        "slug": "other-release-slug",
                        "markdown": "# Hijack Attempt\n\nBody text.",
                    }
                )

            with self.assertRaisesRegex(ValueError, "must match release_id"):
                handlers["publish.wordpress_post"](
                    {
                        "release_id": "rel-lantern-essay",
                        "slug": "other-release-slug",
                        "site_url": "https://example.com",
                        "dry_run": True,
                    }
                )

    def test_tools_yaml_declares_release_id_and_slug_pattern(self) -> None:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(
            (Path(__file__).resolve().parents[1] / "packs" / "publish-desk" / "tools.yaml").read_text(
                encoding="utf-8"
            )
        )
        by_name = {t["name"]: t["input_schema"]["properties"] for t in data["tools"]}
        for tool in ("publish.compile_article", "publish.wordpress_post"):
            self.assertIn("release_id", by_name[tool])
            self.assertEqual(by_name[tool]["release_id"]["pattern"], "^[a-zA-Z0-9_-]{1,48}$")
            self.assertEqual(by_name[tool]["slug"]["pattern"], "^[a-zA-Z0-9_-]{1,48}$")
        self.assertNotIn("release_id", by_name["publish.reconcile_wordpress_op"])
