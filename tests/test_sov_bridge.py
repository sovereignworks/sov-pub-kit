"""Real-boundary unit tests for sov-pub-kit SOV App v1.2 cross-app bridge."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from sov_pub_kit.mcp_server import serve_stdio
from sov_pub_kit.sov_bridge import (
    PublishDeskStore,
    build_publish_tool_handlers,
    compile_interior_spec,
)


def _sample_chapters(tag: str = "v1") -> list[dict[str, str]]:
    body = f"The brass harbor clock ({tag}) struck thirteen across foggy Port Aldridge. " * 45
    return [
        {
            "chapter_id": "ch_001",
            "title": "Chapter One: Fog Over Aldridge",
            "markdown": f"# Fog Over Aldridge\n\n{body}",
        },
        {
            "chapter_id": "ch_002",
            "title": "Chapter Two: The Brass Cipher",
            "markdown": f"# The Brass Cipher\n\n{body}",
        },
    ]


def _make_cover_pkg(
    cover_dir: Path, page_count: int, *, passed: bool = True, spine_override: object = None
) -> dict:
    cover_dir.mkdir(parents=True, exist_ok=True)
    eb = cover_dir / "kdp_ebook.jpg"
    pb = cover_dir / "kdp_paperback_6x9.pdf"
    eb.write_bytes(b"fake-ebook-jpeg-bytes")
    pb.write_bytes(b"%PDF-1.4\n%%EOF\n")
    spine_val = round(page_count * 0.0025, 4) if spine_override is None else spine_override
    return {
        "project_id": "cov_test123",
        "book_title": "Clockwork Harbor",
        "preflight": {"passed": passed, "checks": [{"name": "ok", "ok": passed, "detail": "test"}]},
        "formats": [
            {
                "format_id": "kdp_ebook",
                "kind": "kdp_ebook",
                "path": str(eb),
                "sha256": hashlib.sha256(eb.read_bytes()).hexdigest(),
                "spine_in": 0.0,
            },
            {
                "format_id": "kdp_paperback_6x9",
                "kind": "kdp_paperback",
                "path": str(pb),
                "sha256": hashlib.sha256(pb.read_bytes()).hexdigest(),
                "spine_in": spine_val,
            },
        ],
    }


class TestSovBridge(unittest.TestCase):
    def test_spine_parity_nan_confinement_snapshot_undo_and_mcp_stdio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brief = {
                "title": "Clockwork Harbor",
                "author": "Ken Mercer",
                "genre": "Cozy Mystery",
                "isbn": "978-1-960421-10-4",
                "trim_size": "6x9",
                "paper_type": "cream",
            }
            chapters_v1 = _sample_chapters("v1")
            interior = compile_interior_spec(brief, chapters_v1, root / "int")
            exact_pages = interior["exact_page_count"]
            self.assertGreaterEqual(exact_pages, 24)

            cov_root = root / "allowed_covers"
            store = PublishDeskStore(root / "pub", allowed_cover_roots=[cov_root])
            try:
                handlers = build_publish_tool_handlers(store)

                # B1: Caller-forged page_count CANNOT override computed interior page_count!
                forged_brief = {**brief, "page_count": exact_pages + 100}
                bad_pkg = _make_cover_pkg(cov_root / "bad", exact_pages + 100)
                staged_bad = handlers["publish.stage_release"](
                    {"brief": forged_brief, "chapters": chapters_v1, "cover_package": bad_pkg}
                )
                self.assertFalse(staged_bad["validation"]["passed"])
                rid = staged_bad["release"]["release_id"]
                self.assertTrue(store.verify_applied(staged_bad["changeset_id"], f"release:{rid}"))

                # B2: NaN spine_in MUST fail closed!
                nan_pkg = _make_cover_pkg(cov_root / "nan", exact_pages, spine_override="nan")
                staged_nan = handlers["publish.stage_release"](
                    {
                        "release_id": rid,
                        "brief": brief,
                        "chapters": chapters_v1,
                        "cover_package": nan_pkg,
                    }
                )
                self.assertFalse(staged_nan["validation"]["passed"])

                # B4: Out-of-root cover path MUST fail confinement!
                outside_pkg = _make_cover_pkg(root / "outside", exact_pages)
                staged_out = handlers["publish.stage_release"](
                    {
                        "release_id": rid,
                        "brief": brief,
                        "chapters": chapters_v1,
                        "cover_package": outside_pkg,
                    }
                )
                self.assertFalse(staged_out["validation"]["passed"])

                # Stage v1 with matching cover inside allowed root -> PASSES!
                good_pkg = _make_cover_pkg(cov_root / "good", exact_pages)
                staged_v1 = handlers["publish.stage_release"](
                    {
                        "release_id": rid,
                        "brief": brief,
                        "chapters": chapters_v1,
                        "cover_package": good_pkg,
                    }
                )
                self.assertTrue(staged_v1["validation"]["passed"])
                v1_epub_sha = staged_v1["release"]["epub_sha256"]

                # Stage v2 with DIFFERENT chapters -> different EPUB SHA-256 in immutable snapshot dir!
                staged_v2 = handlers["publish.stage_release"](
                    {
                        "release_id": rid,
                        "brief": brief,
                        "chapters": _sample_chapters("v2"),
                        "cover_package": good_pkg,
                    }
                )
                self.assertNotEqual(staged_v2["release"]["epub_sha256"], v1_epub_sha)

                # B3: Undo restores v1 EPUB artifact AND v1 hash, and assemble_release zips v1!
                with self.assertRaises(ValueError):
                    handlers["publish.undo"](
                        {"release_id": rid, "expected_changeset_id": "cs_wrong"}
                    )
                undone = handlers["publish.undo"](
                    {"release_id": rid, "expected_changeset_id": staged_v2["changeset_id"]}
                )
                self.assertEqual(undone["release"]["epub_sha256"], v1_epub_sha)

                # B5: expected_changeset_id mismatch blocks assembly; matching v1 succeeds!
                with self.assertRaises(ValueError):
                    handlers["publish.assemble_release"](
                        {"release_id": rid, "expected_changeset_id": staged_v2["changeset_id"]}
                    )
                bundle = handlers["publish.assemble_release"](
                    {"release_id": rid, "expected_changeset_id": staged_v1["changeset_id"]}
                )
                with zipfile.ZipFile(bundle["bundle_path"], "r") as zf:
                    manifest = json.loads(zf.read("release_manifest.json"))
                    self.assertEqual(manifest["page_count"], exact_pages)
                    self.assertEqual(
                        hashlib.sha256(zf.read("interior/book.epub")).hexdigest(), v1_epub_sha
                    )

                # Redo restores v2!
                redone = handlers["publish.redo"](
                    {"release_id": rid, "expected_changeset_id": staged_v2["changeset_id"]}
                )
                self.assertEqual(
                    redone["release"]["epub_sha256"], staged_v2["release"]["epub_sha256"]
                )

                # Path-traversal release_id rejected cleanly!
                with self.assertRaises(ValueError):
                    store.get_release("../escape")

                # Runnable stdio MCP ignores notifications without id & fails-closed on Tier-2 assemble!
                stdin_buf = io.StringIO(
                    "{bad-json}\n"
                    + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                    + "\n"
                    + json.dumps(
                        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
                    )
                    + "\n"
                    + json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "publish.assemble_release",
                                "arguments": {"release_id": rid},
                            },
                        }
                    )
                    + "\n"
                    + json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "resources/read",
                            "params": {"uri": "ui://publish-desk/release-card"},
                        }
                    )
                    + "\n"
                )
                stdout_buf = io.StringIO()
                serve_stdio(store, stdin=stdin_buf, stdout=stdout_buf)
                lines = [json.loads(x) for x in stdout_buf.getvalue().splitlines() if x.strip()]
                self.assertEqual(len(lines), 4)
                self.assertEqual(lines[0]["error"]["code"], -32700)
                self.assertEqual(lines[1]["result"]["serverInfo"]["name"], "publish-desk-mcp")
                self.assertEqual(
                    lines[2]["result"]["structuredContent"]["status"], "REQUIRES_CONFIRMATION"
                )
                self.assertIn("expected_changeset_id", lines[3]["result"]["contents"][0]["text"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
