"""Deterministic book release pipeline with content-bound author proof approval."""

from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass
from hmac import compare_digest
from pathlib import Path

from sov_pub_kit import channels, opds, publishing
from sov_pub_kit.channels import BookSpec
from sov_pub_kit.opds import OpdsEntry

_SHA256_HEX = re.compile(r"\A[0-9a-f]{64}\Z")


def _require_sha256_hex(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256_HEX.fullmatch(value) is None:
        raise ValueError(f"invalid {label}")
    return value


@dataclass(frozen=True)
class AuthorProofApproval:
    approved_epub_sha256: str
    approved_by: str
    note: str = ""

    def __post_init__(self) -> None:
        _require_sha256_hex(self.approved_epub_sha256, "approved_epub_sha256")
        if not isinstance(self.approved_by, str) or not self.approved_by.strip():
            raise ValueError("approved_by must be non-empty str")
        if not isinstance(self.note, str):
            raise ValueError("note must be str")
        object.__setattr__(self, "approved_by", self.approved_by.strip())


def build_proof_stage(
    spec: BookSpec,
    chapters: list[publishing.Chapter],
    corrections: list[publishing.Correction],
    out_epub: Path,
) -> dict:
    ch = copy.deepcopy(chapters)
    corr = copy.deepcopy(corrections)
    bal_out = publishing.apply_corrections_and_balance(ch, corr)
    balanced = bal_out["chapters"]
    balance = {k: v for k, v in bal_out.items() if k != "chapters"}
    publishing.build_epub3(spec.title, spec.author, spec.language, balanced, out_epub)
    preflight = publishing.run_preflight(out_epub, balanced)
    ok = isinstance(preflight, dict) and preflight.get("ok") is True
    stage = "awaiting_author_approval" if ok else "preflight_failed"
    return {
        "ok": ok,
        "epub_path": str(out_epub),
        "epub_sha256": preflight["sha256"],
        "balance": balance,
        "preflight": preflight,
        "stage": stage,
    }


def _validate_channels(channels_to_build: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if not isinstance(channels_to_build, (tuple, list)) or not channels_to_build:
        raise ValueError("channels_to_build must be non-empty")
    seen: set[str] = set()
    out: list[str] = []
    for ch in channels_to_build:
        if not isinstance(ch, str) or not ch.strip():
            raise ValueError("channel must be non-empty str")
        if ch in seen:
            raise ValueError(f"duplicate channel: {ch}")
        seen.add(ch)
        out.append(ch)
    return tuple(out)


def _entry_identifier(entry: object) -> str:
    if not isinstance(entry, OpdsEntry):
        raise ValueError("existing_entries must contain OpdsEntry instances")
    ident = entry.identifier
    if not isinstance(ident, str) or not ident.strip():
        raise ValueError("opds entry missing string identifier")
    return ident


def release_approved_book(
    spec: BookSpec,
    out_epub: Path,
    proof_receipt: dict,
    approval: AuthorProofApproval,
    *,
    channels_to_build: tuple[str, ...] = ("kdp_ebook",),
    opds_href: str | None = None,
    opds_catalog_title: str = "Catalog",
    opds_self_href: str = "opds.json",
    shelf: str = "general",
    allow_ku_internal: bool = False,
    existing_entries: tuple[OpdsEntry, ...] | list[OpdsEntry] = (),
) -> dict:
    if not isinstance(approval, AuthorProofApproval):
        raise ValueError("approval must be AuthorProofApproval")
    if type(proof_receipt) is not dict or proof_receipt.get("ok") is not True:
        raise ValueError("proof_receipt must be dict with ok=True")
    preflight = proof_receipt.get("preflight")
    if type(preflight) is not dict or preflight.get("ok") is not True:
        raise ValueError("preflight must be dict with ok=True")
    receipt_sha = _require_sha256_hex(proof_receipt.get("epub_sha256"), "proof_receipt epub_sha256")
    preflight_sha = _require_sha256_hex(preflight.get("sha256"), "preflight sha256")
    if not isinstance(out_epub, Path) or not out_epub.is_file():
        raise ValueError("out_epub file missing")
    live_sha = hashlib.sha256(out_epub.read_bytes()).hexdigest()
    if not compare_digest(live_sha.encode("ascii"), receipt_sha.encode("ascii")):
        raise ValueError("live epub_sha256 does not match proof_receipt")
    if not compare_digest(live_sha.encode("ascii"), preflight_sha.encode("ascii")):
        raise ValueError("live epub_sha256 does not match preflight sha256")
    if not compare_digest(live_sha.encode("ascii"), approval.approved_epub_sha256.encode("ascii")):
        raise ValueError("live epub_sha256 does not match author approval")

    valid_channels = _validate_channels(channels_to_build)
    preflight_copy = copy.deepcopy(preflight)
    channel_packets: dict[str, dict] = {}
    for ch in valid_channels:
        channel_packets[ch] = channels.build_channel_packet(spec, out_epub, preflight_copy, ch)

    opds_catalog: dict | None = None
    if opds_href is not None:
        if not isinstance(existing_entries, (tuple, list)):
            raise ValueError("existing_entries must be list or tuple")
        existing_list = list(existing_entries)
        seen_ids = {_entry_identifier(e) for e in existing_list}
        entry = opds.entry_from_book(
            spec,
            out_epub,
            preflight_copy,
            href=opds_href,
            shelf=shelf,
            allow_ku_internal=allow_ku_internal,
        )
        if entry.identifier in seen_ids:
            raise ValueError("duplicate opds identifier")
        opds_catalog = opds.build_opds_catalog(
            opds_catalog_title, opds_self_href, [*existing_list, entry]
        )

    return {
        "stage": "released",
        "epub_sha256": live_sha,
        "approved_by": approval.approved_by,
        "channel_packets": channel_packets,
        "opds_catalog": opds_catalog,
    }
