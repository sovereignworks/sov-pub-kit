import dataclasses
import hashlib
import json
from pathlib import Path

_ALLOWED_CHANNELS = frozenset(
    {"kdp_ebook", "wide_ebook", "kdp_print", "ingram_print"}
)
_PRINT_CHANNELS = frozenset({"kdp_print", "ingram_print"})
_ASCII_DIGITS = frozenset("0123456789")


def validate_isbn13(isbn: str) -> str:
    cleaned = isbn.replace(" ", "").replace("-", "")
    if len(cleaned) != 13 or not all(c in _ASCII_DIGITS for c in cleaned):
        raise ValueError("invalid ISBN-13")
    if not cleaned.startswith(("978", "979")):
        raise ValueError("invalid ISBN-13")
    total = sum(
        int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(cleaned)
    )
    if total % 10 != 0:
        raise ValueError("invalid ISBN-13")
    return cleaned


@dataclasses.dataclass(frozen=True)
class BookSpec:
    title: str
    author: str
    language: str
    isbn13: str | None = None
    ku_enrolled: bool | None = None
    trim_inches: tuple[float, float] = (6.0, 9.0)


def build_channel_packet(
    spec: BookSpec,
    epub_path: Path,
    preflight_report: dict,
    channel: str,
) -> dict:
    if channel not in _ALLOWED_CHANNELS:
        raise ValueError("unknown channel")
    if preflight_report.get("ok") is not True:
        raise ValueError("preflight not ok")
    artifact = Path(epub_path).read_bytes()
    artifact_sha256 = hashlib.sha256(artifact).hexdigest()
    if preflight_report.get("sha256") != artifact_sha256:
        raise ValueError("preflight sha256 mismatch")
    if channel == "wide_ebook" and spec.ku_enrolled is not False:
        raise ValueError("KU exclusivity undecided or active")
    isbn13: str | None = None
    if spec.isbn13 is None:
        if channel in _PRINT_CHANNELS:
            raise ValueError("ISBN-13 required for print")
    else:
        isbn13 = validate_isbn13(spec.isbn13)
    fields = {
        "channel": channel,
        "title": spec.title,
        "author": spec.author,
        "language": spec.language,
        "isbn13": isbn13,
        "trim_inches": list(spec.trim_inches),
        "artifact_sha256": artifact_sha256,
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    fields["packet_sha256"] = hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()
    return fields
