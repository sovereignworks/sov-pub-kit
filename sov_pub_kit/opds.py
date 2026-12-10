from __future__ import annotations
import hashlib
import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit
from sov_pub_kit.channels import BookSpec, validate_isbn13

_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")
_SCHEME = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*\Z")
_PCHAR = r"(?:[A-Za-z0-9\-._~!$&'()*+,;=:@]|%[0-9A-Fa-f]{2})"
_RE_PATH = re.compile(rf"\A(?:{_PCHAR}|/)*\Z")
_RE_QF = re.compile(rf"\A(?:{_PCHAR}|/|\?)*\Z")
_RE_REG = re.compile(r"(?:[A-Za-z0-9\-._~!$&'()*+,;=]|%[0-9A-Fa-f]{2})+")
_EXT1 = re.compile(r"[0-9A-WY-Za-wy-z]")
_UNSAFE = ("javascript:", "data:", "file:")
_GRAND = frozenset(
    "en-gb-oed i-ami i-bnn i-default i-enochian i-hak i-klingon i-lux i-mingo i-navajo i-pwn i-tao i-tay i-tsu sgn-be-fr sgn-be-nl sgn-ch-de art-lojban cel-gaulish no-bok no-nyn zh-guoyu zh-hakka zh-min zh-min-nan zh-xiang".split()
)


def _require_text(value: str, label: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{label} must be non-empty")
    return text


def _bad(c: str) -> bool:
    return ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() or c == "\\"


def _pct_ok(s: str) -> None:
    i = 0
    while i < len(s):
        if s[i] == "%":
            if i + 2 >= len(s) or not re.fullmatch(r"[0-9A-Fa-f]{2}", s[i + 1 : i + 3]):
                raise ValueError("pct")
            i += 3
        else:
            i += 1


def _path_seg_ok(path: str) -> None:
    if any(_bad(c) for c in path) or any(p == ".." for p in path.split("/")):
        raise ValueError("path")


def _stable_path(path: str) -> str:
    _path_seg_ok(path)
    cur = path
    for _ in range(5):
        nxt = unquote(cur)
        if nxt == cur:
            return cur
        _path_seg_ok(nxt)
        cur = nxt
    if unquote(cur) != cur:
        raise ValueError("over-encoded path")
    return cur


_RE_USER = re.compile(r"(?:[A-Za-z0-9\-._~!$&'()*+,;=]|%[0-9A-Fa-f]{2}|[:])*")


def _netloc_ok(netloc: str) -> None:
    if not netloc or netloc.count("@") > 1:
        raise ValueError("netloc")
    _pct_ok(netloc)
    userinfo, at, hp = netloc.rpartition("@")
    if at:
        _pct_ok(userinfo)
        if any(_bad(c) for c in userinfo) or not _RE_USER.fullmatch(userinfo):
            raise ValueError("userinfo")
    else:
        hp = netloc
    if hp.startswith("["):
        end = hp.find("]")
        if end < 0:
            raise ValueError("host")
        inner = hp[1:end]
        if not inner or "%" in inner or not inner.isascii():
            raise ValueError("host")
        try:
            ipaddress.IPv6Address(inner)
        except ValueError as exc:
            raise ValueError("host") from exc
        tail = hp[end + 1 :]
        if tail and (
            not tail.startswith(":")
            or not re.fullmatch(r"[0-9]+", tail[1:])
            or int(tail[1:]) > 65535
        ):
            raise ValueError("port")
        return
    host = hp.rsplit(":", 1)[0] if ":" in hp else hp
    if ":" in hp:
        ps = hp.rsplit(":", 1)[1]
        if not re.fullmatch(r"[0-9]+", ps) or int(ps) > 65535:
            raise ValueError("port")
    if not host or not _RE_REG.fullmatch(host):
        raise ValueError("host")
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise ValueError("host") from exc


def _components_ok(p, *, require_path: bool) -> None:
    if p.scheme:
        if not _SCHEME.fullmatch(p.scheme):
            raise ValueError("scheme")
        _pct_ok(p.scheme)
    if p.netloc:
        _netloc_ok(p.netloc)
    path = p.path or ""
    if require_path or path:
        _pct_ok(path)
        if not _RE_PATH.fullmatch(path):
            raise ValueError("path")
        _stable_path(path)
    for q in (p.query, p.fragment):
        if q:
            _pct_ok(q)
            if any(_bad(c) for c in q) or not _RE_QF.fullmatch(q):
                raise ValueError("qf")


def _validate_href(href: str) -> str:
    if not href or href.strip() != href or not href.strip():
        raise ValueError("unsafe href")
    if "\\" in href or any(_bad(c) for c in href):
        raise ValueError("unsafe href")
    try:
        raw = urlsplit(href)
    except ValueError:
        raise ValueError("unsafe href") from None
    try:
        _components_ok(raw, require_path=False)
    except ValueError:
        raise ValueError("unsafe href") from None
    if any(href.lower().startswith(s) for s in _UNSAFE) or href.startswith("//"):
        raise ValueError("unsafe href")
    scheme = raw.scheme.lower()
    if scheme in ("http", "https"):
        if not raw.netloc:
            raise ValueError("unsafe href")
        return href
    if raw.scheme or raw.netloc:
        raise ValueError("unsafe href")
    path = raw.path or href.split("?")[0].split("#")[0]
    seg = _stable_path(path).lstrip("/").split("/")[0] if path else ""
    if ":" in seg:
        raise ValueError("unsafe href")
    return href


def _validate_uri(value: str, label: str) -> str:
    text = _require_text(value, label)
    if any(_bad(c) for c in text):
        raise ValueError(f"invalid {label}")
    try:
        p = urlsplit(text)
    except ValueError:
        raise ValueError(f"invalid {label}") from None
    if not p.scheme or not _SCHEME.fullmatch(p.scheme) or (not p.netloc and not p.path):
        raise ValueError(f"invalid {label}")
    try:
        _components_ok(p, require_path=bool(p.path))
    except ValueError:
        raise ValueError(f"invalid {label}") from None
    if p.scheme in ("http", "https") and not p.netloc:
        raise ValueError(f"invalid {label}")
    return text


def _var(p: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3}", p))


def _langtag(parts: list[str]) -> bool:
    if not parts:
        return False
    i, p0 = 0, parts[0]
    if re.fullmatch(r"[A-Za-z]{2,3}", p0):
        i = 1
        for _ in range(3):
            if i < len(parts) and re.fullmatch(r"[A-Za-z]{3}", parts[i]):
                i += 1
            else:
                break
    elif re.fullmatch(r"[A-Za-z]{4}", p0) or re.fullmatch(r"[A-Za-z]{5,8}", p0):
        i = 1
    else:
        return False
    if i < len(parts) and re.fullmatch(r"[A-Za-z]{4}", parts[i]):
        i += 1
    if i < len(parts) and (
        re.fullmatch(r"[A-Za-z]{2}", parts[i]) or re.fullmatch(r"[0-9]{3}", parts[i])
    ):
        i += 1
    seen: set[str] = set()
    while i < len(parts) and _var(parts[i]):
        if parts[i].casefold() in seen:
            return False
        seen.add(parts[i].casefold())
        i += 1
    ex: set[str] = set()
    n = len(parts)
    while i < n and len(parts[i]) == 1 and _EXT1.fullmatch(parts[i]):
        if parts[i].casefold() in ex:
            return False
        ex.add(parts[i].casefold())
        i += 1
        got = 0
        while i < n and re.fullmatch(r"[A-Za-z0-9]{2,8}", parts[i]):
            i += 1
            got += 1
        if not got:
            return False
    if i < n and parts[i].casefold() == "x":
        i += 1
        if i >= n:
            return False
        while i < n:
            if not re.fullmatch(r"[A-Za-z0-9]{1,8}", parts[i]):
                return False
            i += 1
    return i == n


def _validate_language(value: str) -> str:
    text = _require_text(value, "language")
    if not text.isascii():
        raise ValueError("invalid language")
    if text.casefold() in _GRAND:
        return text
    if re.fullmatch(r"x(?:-[A-Za-z0-9]{1,8})+", text, re.I | re.ASCII):
        return text
    if _langtag(text.split("-")):
        return text
    raise ValueError("invalid language")


@dataclass(frozen=True)
class OpdsEntry:
    identifier: str
    title: str
    author: str
    language: str
    epub_sha256: str
    href: str
    shelf: str = "general"
    isbn13: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "identifier", _validate_uri(self.identifier, "identifier"))
        for field in ("title", "author", "shelf"):
            object.__setattr__(self, field, _require_text(getattr(self, field), field))
        object.__setattr__(self, "language", _validate_language(self.language))
        if _HEX64.fullmatch(self.epub_sha256) is None:
            raise ValueError("invalid epub_sha256")
        object.__setattr__(self, "href", _validate_href(self.href))
        if self.isbn13 is not None:
            object.__setattr__(self, "isbn13", validate_isbn13(self.isbn13))


def entry_from_book(
    spec: BookSpec,
    epub_path: Path,
    preflight_report: dict,
    href: str,
    shelf: str = "general",
    allow_ku_internal: bool = False,
) -> OpdsEntry:
    if preflight_report.get("ok") is not True:
        raise ValueError("preflight not ok")
    digest = hashlib.sha256(epub_path.read_bytes()).hexdigest()
    if digest != preflight_report.get("sha256"):
        raise ValueError("sha256 mismatch")
    if allow_ku_internal is not True and spec.ku_enrolled is not False:
        raise ValueError("ku guard")
    isbn = validate_isbn13(spec.isbn13) if spec.isbn13 is not None else None
    return OpdsEntry(
        identifier=f"urn:sha256:{digest}",
        title=spec.title,
        author=spec.author,
        language=spec.language,
        epub_sha256=digest,
        href=href,
        shelf=shelf,
        isbn13=isbn,
    )


def build_opds_catalog(title: str, self_href: str, entries: list[OpdsEntry]) -> dict:
    catalog_title = _require_text(title, "title")
    safe_self = _validate_href(self_href)
    if not entries:
        raise ValueError("catalog must contain at least one entry")
    seen: set[str] = set()
    for entry in entries:
        if entry.identifier in seen:
            raise ValueError("duplicate identifier")
        seen.add(entry.identifier)
    fixed = sorted(entries, key=lambda e: (e.shelf, e.title, e.identifier))
    publications: list[dict] = []
    for e in fixed:
        meta: dict = {
            "@type": "http://schema.org/Book",
            "identifier": e.identifier,
            "title": e.title,
            "author": e.author,
            "language": e.language,
            "subject": [e.shelf],
        }
        if e.isbn13 is not None:
            meta["isbn"] = e.isbn13
        publications.append(
            {
                "metadata": meta,
                "links": [
                    {
                        "rel": "http://opds-spec.org/acquisition",
                        "href": e.href,
                        "type": "application/epub+zip",
                        "properties": {"sha256": e.epub_sha256},
                    }
                ],
            }
        )
    return {
        "metadata": {"title": catalog_title, "numberOfItems": len(entries)},
        "links": [{"rel": "self", "href": safe_self, "type": "application/opds+json"}],
        "publications": publications,
    }
