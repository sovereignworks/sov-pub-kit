"""Regression tests for manifest parity, cover metadata/staleness parity, and EPUB prose verification."""

from __future__ import annotations

import hashlib
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

from sov_pub_kit.sov_bridge import PublishDeskStore, compile_interior_spec
from sov_pub_kit.sov_validate import parse_chapters, validate_release_artifacts

ROOT = Path(__file__).resolve().parents[1]


def _make_cover(cover_dir: Path, page_count: int, *, title: str, stale: bool = False) -> dict:
    cover_dir.mkdir(parents=True, exist_ok=True)
    eb = cover_dir / "kdp_ebook.jpg"
    pb = cover_dir / "kdp_paperback_6x9.pdf"
    eb.write_bytes(b"fake-ebook-jpeg-bytes")
    pb.write_bytes(b"%PDF-1.4\n%%EOF\n")
    return {
        "project_id": "cov_test999",
        "book_title": title,
        "stale": stale,
        "preflight": {"passed": True, "checks": [{"name": "ok", "ok": True, "detail": "ok"}]},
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


class ReleaseIntegrityTests(unittest.TestCase):
    def test_root_and_pack_manifests_stay_in_sync(self) -> None:
        root_m = tomllib.loads((ROOT / "sov-app.toml").read_text(encoding="utf-8"))
        pack_m = tomllib.loads(
            (ROOT / "packs/publish-desk/sov-app.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(root_m["app_id"], pack_m["app"]["id"])
        self.assertEqual(root_m["name"], pack_m["app"]["name"])
        self.assertEqual(root_m["version"], pack_m["app"]["version"])
        self.assertEqual(root_m["ui_resource"], pack_m["app"]["ui_resource"])
        self.assertEqual(root_m["contracts_v12"]["consumes"], pack_m["contracts"]["consumes"])
        self.assertEqual(root_m["contracts_v12"]["produces"], pack_m["contracts"]["produces"])

    def test_parse_chapters_respects_exclusion_and_blocks_empty_prose(self) -> None:
        parsed = parse_chapters(
            [
                {
                    "chapter_id": "ch_1",
                    "title": "Chapter 1",
                    "markdown": "Real narrative prose for readers.",
                },
                {
                    "chapter_id": "ch_note",
                    "title": "Author Planning Note",
                    "markdown": "",
                    "include_in_edition": False,
                },
            ]
        )
        self.assertEqual([c.chapter_id for c in parsed], ["ch_1"])
        with self.assertRaises(ValueError):
            parse_chapters([{"chapter_id": "ch_empty", "title": "Empty", "markdown": "   "}])

    def test_stale_or_mismatched_cover_and_dropped_epub_prose_block_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brief = {
                "title": "The New Harbor",
                "author": "Ken Mercer",
                "genre": "Mystery",
                "trim_size": "6x9",
                "paper_type": "cream",
            }
            chapters = [
                {
                    "chapter_id": "ch_001",
                    "title": "Chapter 1",
                    "markdown": "Storm lanterns flickered above the granite breakwater as Mara read the cipher.",
                }
            ]
            interior = compile_interior_spec(brief, chapters, root / "int")
            pages = interior["exact_page_count"]
            cov_root = root / "covers"
            store = PublishDeskStore(root / "pub", allowed_cover_roots=[cov_root])
            try:
                old_title_cov = _make_cover(cov_root / "old", pages, title="The Harbor")
                staged_mismatch = store.stage_release(
                    brief=brief, chapters=chapters, cover_package=old_title_cov, release_id="rel_t1"
                )
                self.assertFalse(staged_mismatch["ok"])
                self.assertEqual(staged_mismatch["status"], "blocked")
                self.assertTrue(
                    any("Cover title mismatch" in b for b in staged_mismatch["blockers"])
                )

                stale_cov = _make_cover(
                    cov_root / "stale", pages, title="The New Harbor", stale=True
                )
                staged_stale = store.stage_release(
                    brief=brief, chapters=chapters, cover_package=stale_cov, release_id="rel_t2"
                )
                self.assertFalse(staged_stale["ok"])
                self.assertEqual(staged_stale["status"], "blocked")
                self.assertTrue(any("stale" in b.lower() for b in staged_stale["blockers"]))

                good_cov = _make_cover(cov_root / "good", pages, title="The New Harbor")
                staged_ok = store.stage_release(
                    brief=brief, chapters=chapters, cover_package=good_cov, release_id="rel_t3"
                )
                self.assertTrue(staged_ok["ok"])
                self.assertEqual(staged_ok["status"], "ready_for_review")

                # 1. Tamper EPUB XHTML middle words -> full-text parity MUST fail closed!
                long_ch = [
                    {
                        "chapter_id": "ch_nav",
                        "title": "Chapter Nav & Unicode",
                        "markdown": (
                            "One two three four five six seven eight LOST MIDDLE "
                            "nine ten eleven twelve thirteen fourteen fifteen sixteen. "
                            "Read [the guide](https://example.org) today. 雨が降っていた。"
                        ),
                    }
                ]
                long_pages = compile_interior_spec(brief, long_ch, root / "int2")[
                    "exact_page_count"
                ]
                long_cov = _make_cover(cov_root / "long", long_pages, title="The New Harbor")
                staged_long = store.stage_release(
                    brief=brief, chapters=long_ch, cover_package=long_cov, release_id="rel_t4"
                )
                self.assertTrue(staged_long["ok"], staged_long)

                tampered = root / "tampered.epub"
                with (
                    zipfile.ZipFile(staged_long["release"]["epub_path"], "r") as zin,
                    zipfile.ZipFile(tampered, "w") as zout,
                ):
                    for info in zin.infolist():
                        data = zin.read(info.filename)
                        if info.filename.endswith(".xhtml") and "ch_nav" in info.filename:
                            data = data.replace(b"LOST MIDDLE ", b"")
                        zout.writestr(info, data)
                rep, _ = validate_release_artifacts(
                    brief,
                    parse_chapters(long_ch),
                    tampered,
                    long_cov,
                    computed_page_count=long_pages,
                    allowed_cover_roots=[cov_root],
                )
                self.assertFalse(rep["passed"])
                by_name = {c["name"]: c for c in rep["checks"]}
                self.assertFalse(by_name["epub_content_parity"]["ok"])
                # 2. Blank ch_001 when ch_002 contains the exact same prose -> per-chapter parity MUST still fail!
                dup_ch = [
                    {"chapter_id": "ch_001", "title": "Ch 1", "markdown": "The ship sailed away."},
                    {
                        "chapter_id": "ch_002",
                        "title": "Ch 2",
                        "markdown": "At dawn the ship sailed away.",
                    },
                ]
                dup_pages = compile_interior_spec(brief, dup_ch, root / "int3")["exact_page_count"]
                dup_cov = _make_cover(cov_root / "dup", dup_pages, title="The New Harbor")
                staged_dup = store.stage_release(
                    brief=brief, chapters=dup_ch, cover_package=dup_cov, release_id="rel_t5"
                )
                self.assertTrue(staged_dup["ok"], staged_dup)
                blanked = root / "blanked_ch1.epub"
                with (
                    zipfile.ZipFile(staged_dup["release"]["epub_path"], "r") as zin,
                    zipfile.ZipFile(blanked, "w") as zout,
                ):
                    for info in zin.infolist():
                        data = zin.read(info.filename)
                        if info.filename.endswith("ch_001.xhtml"):
                            data = (
                                b'<?xml version="1.0" encoding="utf-8"?>'
                                b'<html xmlns="http://www.w3.org/1999/xhtml">'
                                b"<head><title>The ship sailed away.</title></head>"
                                b"<body><p></p></body></html>"
                            )
                        zout.writestr(info, data)
                rep_dup, _ = validate_release_artifacts(
                    brief,
                    parse_chapters(dup_ch),
                    blanked,
                    dup_cov,
                    computed_page_count=dup_pages,
                    allowed_cover_roots=[cov_root],
                )
                self.assertFalse(rep_dup["passed"])
                self.assertFalse(
                    {c["name"]: c for c in rep_dup["checks"]}["epub_content_parity"]["ok"]
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
