from __future__ import annotations

import argparse
import html
import json
import os
import re
import signal
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


def resolve_git_sha(app_root: Path | None = None) -> str:
    env = os.environ.get("SOV_GIT_SHA", "").strip().lower()
    if _SHA_RE.match(env):
        return env
    root = app_root or Path(__file__).resolve().parents[1]
    try:
        text = (root / ".git_sha").read_text(encoding="utf-8").strip().lower()
    except OSError:
        text = ""
    if _SHA_RE.match(text):
        return text
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=3
        )
        sha = out.stdout.strip().lower()
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return sha if out.returncode == 0 and _SHA_RE.match(sha) else "unknown"


def detect_poppler_version() -> str:
    try:
        out = subprocess.run(["pdftotext", "-v"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    text = (out.stderr or out.stdout or "").strip()
    if not text:
        return "unavailable"
    return text.splitlines()[0].strip() or "unavailable"


def _reject_constant(value: str) -> None:
    raise ValueError(value)


def load_reports(
    reports_dir: Path | None, *, max_files: int = 50, max_bytes: int = 2_000_000
) -> dict:
    if reports_dir is None or not Path(reports_dir).is_dir():
        return {"books": [], "rejected": [], "reports_dir_ok": False}
    books: list[dict] = []
    rejected: list[str] = []
    paths = sorted(Path(reports_dir).glob("*.json"))
    for index, path in enumerate(paths):
        if index >= max_files or path.is_symlink() or not path.is_file():
            rejected.append(path.name)
            continue
        try:
            if path.stat().st_size > max_bytes:
                rejected.append(path.name)
                continue
            data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
        except (OSError, ValueError):
            rejected.append(path.name)
            continue
        if not isinstance(data, dict) or not (data.get("book_title") or data.get("title")):
            rejected.append(path.name)
            continue
        books.append(data)
    return {"books": books, "rejected": rejected, "reports_dir_ok": True}


def _count(value: object) -> int:
    if isinstance(value, (list, tuple, set, dict)):
        return len(value)
    if isinstance(value, int):
        return value
    return 0


def _render_html(sha: str, poppler: str, report: dict) -> bytes:
    rows = []
    for book in report["books"]:
        title = html.escape(str(book.get("book_title") or book.get("title") or "Untitled"))
        pages = html.escape(str(book.get("page_count", "")))
        errors = _count(book.get("errors", 0))
        warnings = _count(book.get("warnings", 0))
        badge = "PASS" if errors == 0 else "BLOCKED"
        rows.append(
            f"<tr><td>{title}</td><td>{pages}</td><td>{errors}</td><td>{warnings}</td><td>{badge}</td></tr>"
        )
    body = "".join(rows) or '<tr><td colspan="5">No reports</td></tr>'
    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Publishing Page Checker</title>"
        "<style>body{background:#111;color:#eee;font-family:sans-serif}code{color:#8f8}</style></head>"
        "<body><h1>Publishing Page Checker</h1>"
        f"<p>Service status: OK</p><p>Git SHA: <code>{html.escape(sha)}</code></p>"
        f"<p>Poppler: {html.escape(poppler)}</p>"
        "<table><tr><th>Title</th><th>Pages</th><th>Errors</th><th>Warnings</th><th>Status</th></tr>"
        f"{body}</table></body></html>"
    )
    return page.encode("utf-8")


def create_server(
    host: str,
    port: int,
    *,
    reports_dir: Path | None = None,
    git_sha: str | None = None,
    poppler_version: str | None = None,
) -> ThreadingHTTPServer:
    sha = git_sha if git_sha is not None else resolve_git_sha()
    poppler = poppler_version if poppler_version is not None else detect_poppler_version()
    resolved_dir = Path(reports_dir) if reports_dir is not None else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict) -> None:
            self._send(status, "application/json", json.dumps(payload).encode("utf-8"))

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/health":
                self._json(
                    200, {"ok": True, "service": "sov-pub-kit", "git_sha": sha, "poppler": poppler}
                )
            elif path == "/api/reports":
                self._json(200, load_reports(resolved_dir))
            elif path == "/":
                self._send(
                    200,
                    "text/html; charset=utf-8",
                    _render_html(sha, poppler, load_reports(resolved_dir)),
                )
            else:
                self._json(404, {"error": "not found"})

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publishing Page Checker server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--reports-dir", type=Path, default=None)
    parser.add_argument("--git-sha", default=None)
    args = parser.parse_args(argv)
    server = create_server(args.host, args.port, reports_dir=args.reports_dir, git_sha=args.git_sha)

    def _stop(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
