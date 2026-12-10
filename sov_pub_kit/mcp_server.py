"""Runnable JSON-RPC MCP stdio server for SovereignWorks Publishing (pure stdlib, PolicyGateway-ready)."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from sov_pub_kit.sov_bridge import PublishDeskStore, build_publish_tool_handlers

_PACK_DIR = Path(__file__).resolve().parent.parent / "packs" / "publish-desk"
_WIDGET_URI = "ui://publish-desk/release-card"
# Tier-2 confirmation-gated tools are NEVER executed unconfirmed over standalone stdio.
_CONFIRM_GATED = frozenset({"publish.assemble_release"})


def _dispatch_rpc(
    req: dict[str, Any], handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]]
) -> dict[str, Any]:
    req_id = req.get("id")
    method = str(req.get("method") or "")
    raw_params = req.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "publish-desk-mcp", "version": "0.3.0"},
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [{"name": n, "inputSchema": {"type": "object"}} for n in sorted(handlers)]
            },
        }
    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"resources": [{"uri": _WIDGET_URI, "mimeType": "text/html"}]},
        }
    if method == "resources/read" and params.get("uri") == _WIDGET_URI:
        html = (_PACK_DIR / "ui" / "release_card.html").read_text(encoding="utf-8")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"contents": [{"uri": _WIDGET_URI, "mimeType": "text/html", "text": html}]},
        }
    if method == "tools/call":
        name = str(params.get("name") or "")
        raw_args = params.get("arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        if name not in handlers:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": name}}
        if name in _CONFIRM_GATED:
            blocked = {
                "ok": False,
                "status": "REQUIRES_CONFIRMATION",
                "detail": f"{name} requires sov-expert PolicyGateway Tier-2 confirmation",
            }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(blocked)}],
                    "structuredContent": blocked,
                    "isError": True,
                },
            }
        out = handlers[name](args)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(out)}],
                "structuredContent": out,
                "isError": False,
            },
        }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}}


def serve_stdio(
    store: PublishDeskStore, *, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout
) -> None:
    """Serve Publish Desk MCP over stdio with fail-closed Tier-2 gating & error resilience."""
    handlers = build_publish_tool_handlers(store)
    for raw in stdin:
        if not raw.strip():
            continue
        req_id: Any = None
        try:
            req = json.loads(raw)
            if isinstance(req, dict):
                req_id = req.get("id")
            resp = _dispatch_rpc(req if isinstance(req, dict) else {}, handlers)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}
        stdout.write(json.dumps(resp) + "\n")
        stdout.flush()


def main() -> None:
    data_dir = Path(os.environ.get("SOV_PUBLISH_DATA_DIR") or "./publish_data").resolve()
    store = PublishDeskStore(data_dir)
    try:
        serve_stdio(store)
    finally:
        store.close()


if __name__ == "__main__":
    main()
