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


def _sample_chapters() -> list[dict[str, str]]:
    body = "The brass harbor clock struck thirteen across foggy Port Aldridge. " * 45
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


def _make_cover_pkg(cover_dir: Path, page_count: int, *, passed: bool = True) -> dict:
    cover_dir.mkdir(parents=True, exist_ok=True)
    eb = cover_dir / "kdp_ebook.jpg"
    pb = cover_dir / "kdp_paperback_6x9.pdf"
    eb.write_bytes(b"fake-ebook-jpeg-bytes")
    pb.write_bytes(b"%PDF-1.4\n%%EOF\n")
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
                "spine_in": round(page_count * 0.0025, 4),
            },
        ],
    }


class TestSovBridge(unittest.TestCase):
    def test_interior_spine_parity_atomic_undo_and_release_bundle(self) -> None:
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
            chapters = _sample_chapters()
            interior = compile_interior_spec(brief, chapters, root / "int")
            exact_pages = interior["exact_page_count"]
            self.assertGreaterEqual(exact_pages, 24)
            updated_brief = interior["updated_brief"]

            store = PublishDeskStore(root / "pub")
            try:
                handlers = build_publish_tool_handlers(store)
                # Mismatched spine width (wrong page count) MUST block release assembly!
                bad_pkg = _make_cover_pkg(root / "cov_bad", exact_pages + 100)
                staged_bad = handlers["publish.stage_release"](
                    {"brief": updated_brief, "chapters": chapters, "cover_package": bad_pkg}
                )
                self.assertFalse(staged_bad["validation"]["passed"])
                rid = staged_bad["release"]["release_id"]
                self.assertTrue(store.verify_applied(staged_bad["changeset_id"], f"release:{rid}"))
                with self.assertRaises(ValueError):
                    handlers["publish.assemble_release"]({"release_id": rid})

                # Re-stage with matching exact page_count -> PASSES & assembles verified KDP Release ZIP!
                good_pkg = _make_cover_pkg(root / "cov_good", exact_pages)
                staged_ok = handlers["publish.stage_release"](
                    {
                        "release_id": rid,
                        "brief": updated_brief,
                        "chapters": chapters,
                        "cover_package": good_pkg,
                    }
                )
                self.assertTrue(staged_ok["validation"]["passed"])
                bundle = handlers["publish.assemble_release"]({"release_id": rid})
                self.assertEqual(bundle["schema"], "sov.release.bundle@1")
                with zipfile.ZipFile(bundle["bundle_path"], "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("release_manifest.json", names)
                    self.assertIn("interior/book.epub", names)
                    self.assertIn("cover/kdp_paperback_6x9.pdf", names)
                    manifest = json.loads(zf.read("release_manifest.json"))
                    self.assertEqual(manifest["page_count"], exact_pages)

                # Atomic 1-click Undo (with idempotent expected_changeset_id check) & Redo!
                with self.assertRaises(ValueError):
                    handlers["publish.undo"](
                        {"release_id": rid, "expected_changeset_id": "cs_wrong"}
                    )
                undone = handlers["publish.undo"](
                    {"release_id": rid, "expected_changeset_id": staged_ok["changeset_id"]}
                )
                self.assertFalse(undone["release"]["last_validation"]["passed"])
                redone = handlers["publish.redo"](
                    {"release_id": rid, "expected_changeset_id": staged_ok["changeset_id"]}
                )
                self.assertTrue(redone["release"]["last_validation"]["passed"])

                # Path-traversal release_id rejected cleanly!
                with self.assertRaises(ValueError):
                    store.get_release("../escape")

                # Runnable stdio MCP server handles malformed JSON & fails-closed on Tier-2 assemble_release!
                stdin_buf = io.StringIO(
                    "{bad-json}\n"
                    + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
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
                self.assertEqual(lines[0]["error"]["code"], -32700)
                self.assertEqual(lines[1]["result"]["serverInfo"]["name"], "publish-desk-mcp")
                self.assertEqual(
                    lines[2]["result"]["structuredContent"]["status"], "REQUIRES_CONFIRMATION"
                )
                self.assertIn(
                    "ui/notifications/initialized", lines[3]["result"]["contents"][0]["text"]
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
