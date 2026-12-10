"""Strictly local-only OpenAI-compatible VLM client for flagged book page inspection."""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import urllib.parse

_LOCAL_BACKEND_RE = re.compile(r"\Alocal_[a-z0-9][a-z0-9_-]{0,63}\Z")
_LOCAL_V4_NETS = (
    ipaddress.IPv4Network((0x7F000000, 8)),  # loopback
    ipaddress.IPv4Network((0x0A000000, 8)),  # RFC1918 /8
    ipaddress.IPv4Network((0xAC100000, 12)),  # RFC1918 /12
    ipaddress.IPv4Network((0xC0A80000, 16)),  # RFC1918 /16
    ipaddress.IPv4Network((0x64400000, 10)),  # RFC6598 shared/CGNAT
)
_LOCAL_V6_NETS = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
)
_MAX_RESP_BYTES = 65536
_MAX_VLM_PAGES = 25


class LocalVlmPolicyError(ValueError):
    """Raised when a VLM request attempts to use a non-local backend or non-local host."""


def _is_local_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if ip.version == 4:
        return any(ip in net for net in _LOCAL_V4_NETS)
    if ip.ipv4_mapped is not None:
        return any(ip.ipv4_mapped in net for net in _LOCAL_V4_NETS)
    return any(ip in net for net in _LOCAL_V6_NETS)


def validate_local_endpoint(
    endpoint_url: str, *, resolve_fn=socket.getaddrinfo
) -> tuple[str, str, int, str, str]:
    """Validate http(s) URL and return (scheme, host, port, base_path, pinned_ip)."""
    if not isinstance(endpoint_url, str) or not endpoint_url.strip():
        raise LocalVlmPolicyError("endpoint_url must be non-empty")
    parsed = urllib.parse.urlsplit(endpoint_url.strip())
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise LocalVlmPolicyError("endpoint_url must be http(s) without embedded credentials")
    if parsed.query or parsed.fragment:
        raise LocalVlmPolicyError("endpoint_url must not include query or fragment")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = resolve_fn(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise LocalVlmPolicyError(f"cannot resolve local VLM host {host!r}: {exc}") from None
    if not infos:
        raise LocalVlmPolicyError(f"no addresses resolved for {host!r}")
    pinned_ip = ""
    for info in infos:
        addr = info[4][0]
        if not _is_local_ip(addr):
            raise LocalVlmPolicyError(f"non-local VLM endpoint rejected: {host!r} -> {addr}")
        if not pinned_ip:
            pinned_ip = addr
    return parsed.scheme, host, port, parsed.path.rstrip("/"), pinned_ip


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, pinned_ip: str, port: int, server_hostname: str, timeout: int) -> None:
        ctx = ssl.create_default_context()
        super().__init__(pinned_ip, port=port, timeout=timeout, context=ctx)
        self._pinned_ip = pinned_ip
        self._server_hostname = server_hostname

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._server_hostname)


def _post_pinned(
    scheme: str, host: str, port: int, pinned_ip: str, path: str, body: bytes, timeout_s: int
) -> bytes:
    """Send POST directly to pinned_ip (no re-resolve, no ambient proxy, no redirects)."""
    conn = (
        _PinnedHTTPSConnection(pinned_ip, port, host, timeout_s)
        if scheme == "https"
        else http.client.HTTPConnection(pinned_ip, port=port, timeout=timeout_s)
    )
    host_hdr = (
        f"{host}:{port}"
        if (scheme == "http" and port != 80) or (scheme == "https" and port != 443)
        else host
    )
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Host": host_hdr,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            raise LocalVlmPolicyError(
                f"local VLM endpoint returned HTTP {resp.status} (redirects disabled)"
            )
        raw = resp.read(_MAX_RESP_BYTES + 1)
        if len(raw) > _MAX_RESP_BYTES:
            raise LocalVlmPolicyError("VLM response exceeded byte cap")
        return raw
    finally:
        conn.close()


def inspect_flagged_pages_local(
    endpoint_url: str,
    flagged_pages: list[dict],
    *,
    backend: str = "local_qwen3_vl_32b",
    model: str = "qwen3-vl-32b",
    max_pages: int = 10,
    timeout_s: int = 30,
    resolve_fn=socket.getaddrinfo,
) -> dict:
    """Inspect flagged pages against a strictly local OpenAI-compatible VLM server."""
    if not isinstance(backend, str) or _LOCAL_BACKEND_RE.fullmatch(backend) is None:
        raise LocalVlmPolicyError(f"non-local VLM backend rejected: {backend!r}")
    if (
        isinstance(max_pages, bool)
        or not isinstance(max_pages, int)
        or not 1 <= max_pages <= _MAX_VLM_PAGES
    ):
        raise LocalVlmPolicyError("max_pages must be 1..25")
    scheme, host, port, base_path, pinned_ip = validate_local_endpoint(
        endpoint_url, resolve_fn=resolve_fn
    )
    batch = list(flagged_pages[:max_pages])
    results: list[dict] = []
    req_path = f"{base_path}/v1/chat/completions"
    for item in batch:
        page_num = item.get("page_num")
        prompt = (
            f"Inspect book page {page_num} summary for layout defects (margins, overlap, orphans, stray markers). "
            f"Reply with concise JSON {{'ok': bool, 'notes': str}}.\nContext: {json.dumps(item, sort_keys=True)[:1500]}"
        )
        body = json.dumps(
            {
                "model": model,
                "temperature": 0.0,
                "max_tokens": 256,
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode("utf-8")
        raw = _post_pinned(scheme, host, port, pinned_ip, req_path, body, timeout_s)
        data = json.loads(raw.decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        results.append({"page_num": page_num, "response": str(content)[:1000]})
    return {
        "backend": backend,
        "endpoint": f"{scheme}://{host}:{port}{base_path}",
        "inspected_count": len(results),
        "truncated": len(flagged_pages) > max_pages,
        "results": results,
    }
