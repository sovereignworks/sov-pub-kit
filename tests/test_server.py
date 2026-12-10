import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sov_pub_kit.server import create_server, load_reports, resolve_git_sha


def _fetch(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get_content_type(), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get_content_type(), exc.read()


class ResolveGitShaTests(unittest.TestCase):
    def test_reads_git_sha_file(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git_sha").write_text("abc1234\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(resolve_git_sha(root), "abc1234")

    def test_env_var_wins(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git_sha").write_text("abc1234\n", encoding="utf-8")
            with patch.dict(os.environ, {"SOV_GIT_SHA": "DEF5678"}):
                self.assertEqual(resolve_git_sha(root), "def5678")


class LiveServerTests(unittest.TestCase):
    def test_endpoints(self) -> None:
        with TemporaryDirectory() as td:
            root = Path(td)
            book = {
                "book_title": "<script>alert(1)</script>",
                "page_count": 12,
                "errors": 0,
                "warnings": 1,
            }
            (root / "good.json").write_text(json.dumps(book), encoding="utf-8")
            (root / "bad.json").write_text("{not json", encoding="utf-8")
            (root / "link.json").symlink_to(root / "good.json")
            direct = load_reports(root)
            self.assertEqual(len(direct["books"]), 1)
            self.assertIn("bad.json", direct["rejected"])
            self.assertIn("link.json", direct["rejected"])
            server = create_server(
                "127.0.0.1", 0, reports_dir=root, git_sha="abc1234", poppler_version="pdftotext 1.0"
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, ctype, body = _fetch(base + "/health")
                self.assertEqual((status, ctype), (200, "application/json"))
                health = json.loads(body)
                self.assertEqual(
                    (health["ok"], health["service"], health["git_sha"]),
                    (True, "sov-pub-kit", "abc1234"),
                )
                status, _, body = _fetch(base + "/api/reports")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["books"][0]["page_count"], 12)
                status, ctype, body = _fetch(base + "/")
                page = body.decode("utf-8")
                self.assertEqual((status, ctype), (200, "text/html"))
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
                self.assertNotIn("<script>alert(1)</script>", page)
                self.assertIn("<code>abc1234</code>", page)
                self.assertIn("PASS", page)
                status, _, body = _fetch(base + "/nope")
                self.assertEqual((status, json.loads(body)), (404, {"error": "not found"}))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
