"""Locked oracle tests for sov_pub_kit.page_cli (EPUB3 & PDF-geometry JSON -> signed sov-client report)."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from sov_pub_kit import page_cli, publishing


class PageCliLockedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def _verify_signed_report(self, path: Path) -> dict:
        raw_text = path.read_text(encoding="utf-8")
        doc = json.loads(raw_text)
        sha = doc["report_sha256"]
        unsigned = {k: v for k, v in doc.items() if k != "report_sha256"}
        expected = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        self.assertEqual(sha, expected)
        self.assertTrue(doc["vlm_backend"].startswith("local_"))
        return doc

    def test_pages_json_clean_and_blocked_reports_with_atomic_signed_output(self) -> None:
        pages_data = {
            "book_title": "Harbor Atlas",
            "pages": [
                {
                    "page_num": 1,
                    "trim_width_pt": 432.0,
                    "trim_height_pt": 648.0,
                    "margin_top_pt": 54.0,
                    "margin_bottom_pt": 54.0,
                    "margin_inside_pt": 54.0,
                    "margin_outside_pt": 36.0,
                    "chapter_start": True,
                    "lines": [
                        {"text": "Chapter One", "x0": 60.0, "y0": 72.0, "x1": 240.0, "y1": 90.0, "font_size_pt": 15.0, "is_heading": True},
                        {"text": "Clear morning over the bay.", "x0": 60.0, "y0": 108.0, "x1": 360.0, "y1": 122.0, "font_size_pt": 11.0},
                    ],
                    "images": [],
                },
                {
                    "page_num": 2,
                    "trim_width_pt": 432.0,
                    "trim_height_pt": 648.0,
                    "margin_top_pt": 54.0,
                    "margin_bottom_pt": 54.0,
                    "margin_inside_pt": 54.0,
                    "margin_outside_pt": 36.0,
                    "is_blank": True,
                    "lines": [],
                    "images": [],
                },
                {
                    "page_num": 3,
                    "trim_width_pt": 432.0,
                    "trim_height_pt": 648.0,
                    "margin_top_pt": 54.0,
                    "margin_bottom_pt": 54.0,
                    "margin_inside_pt": 54.0,
                    "margin_outside_pt": 36.0,
                    "chapter_start": True,
                    "lines": [
                        {"text": "Chapter Two", "x0": 60.0, "y0": 72.0, "x1": 240.0, "y1": 90.0, "font_size_pt": 15.0, "is_heading": True},
                        {"text": "Second chapter prose.", "x0": 60.0, "y0": 108.0, "x1": 360.0, "y1": 122.0, "font_size_pt": 11.0},
                    ],
                    "images": [],
                },
            ],
        }
        in_json = self.root / "pages_ok.json"
        in_json.write_text(json.dumps(pages_data), encoding="utf-8")
        out_ok = self.root / "out_ok.json"
        rc = page_cli.main(["--pages-json", str(in_json), "--out-report", str(out_ok), "--vlm-backend", "local_qwen3_vl_32b"])
        self.assertEqual(rc, 0)
        doc = self._verify_signed_report(out_ok)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["book_title"], "Harbor Atlas")
        self.assertEqual(doc["page_count"], 3)
        self.assertEqual(doc["error_count"], 0)
        self.assertEqual(doc["vlm_queue_pages"], [])

        # Inject editorial marker + margin violation -> exit code 2, signed blocked report written
        pages_data["pages"][2]["lines"].append(
            {"text": "TODO fix harbor map", "x0": 10.0, "y0": 130.0, "x1": 360.0, "y1": 144.0, "font_size_pt": 11.0}
        )
        in_bad = self.root / "pages_bad.json"
        in_bad.write_text(json.dumps(pages_data), encoding="utf-8")
        out_bad = self.root / "out_bad.json"
        rc2 = page_cli.main(["--pages-json", str(in_bad), "--out-report", str(out_bad)])
        self.assertEqual(rc2, 2)
        doc2 = self._verify_signed_report(out_bad)
        self.assertFalse(doc2["ok"])
        self.assertGreaterEqual(doc2["error_count"], 2)
        self.assertEqual(doc2["vlm_queue_pages"], [3])

    def test_epub_input_extracts_chapters_and_flags_markers(self) -> None:
        epub = self.root / "book.epub"
        chapters = [
            publishing.Chapter("ch1", "Opening", "Calm waters stretched to the horizon.\n\nA lantern flickered."),
            publishing.Chapter("ch2", "Draft Note", "We still need TODO verify lighthouse height."),
        ]
        publishing.build_epub3("Lantern Log", "A. Example", "en", chapters, epub)
        out_rep = self.root / "epub_report.json"
        rc = page_cli.main(["--epub", str(epub), "--out-report", str(out_rep)])
        self.assertEqual(rc, 2)
        doc = self._verify_signed_report(out_rep)
        self.assertEqual(doc["book_title"], "Lantern Log")
        self.assertFalse(doc["ok"])
        self.assertIn("EDITORIAL_MARKER", {f["code"] for f in doc["findings"]})
        self.assertEqual(doc["vlm_queue_pages"], [2])

    def test_rejects_cloud_backend_nan_json_and_malicious_epub(self) -> None:
        in_json = self.root / "nan.json"
        in_json.write_text('{"book_title":"Bad","pages":[{"page_num":1,"trim_width_pt":NaN}]}', encoding="utf-8")
        out_rep = self.root / "out.json"
        with self.assertRaises(ValueError):
            page_cli.run_pages_json(in_json, out_rep)

        # Cloud VLM backend refused
        valid_json = self.root / "ok.json"
        valid_json.write_text(json.dumps({"book_title": "X", "pages": []}), encoding="utf-8")
        with self.assertRaises(ValueError):
            page_cli.run_pages_json(valid_json, out_rep, vlm_backend="gemini")

        # Corrupt / non-EPUB zip rejected
        bad_epub = self.root / "bad.epub"
        with zipfile.ZipFile(bad_epub, "w") as zf:
            zf.writestr("../evil.xhtml", "<html/>")
        with self.assertRaises(ValueError):
            page_cli.run_epub(bad_epub, out_rep)



    def test_qa_r1_nested_blockquotes_dup_spine_utf16_entity_deep_json_and_special_file(self) -> None:
        # 1a. Deeply nested blockquotes must NOT duplicate inner text O(depth) times
        nested = ("<blockquote>" * 200) + "<p>Unique Harbor Text</p>" + ("</blockquote>" * 200)
        xhtml = f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body>{nested}</body></html>'.encode("utf-8")
        blocks = page_cli._blocks(xhtml)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0][0], "Unique Harbor Text")

        # 1b. Duplicate spine references rejected
        dup_epub = self.root / "dup_spine.epub"
        with zipfile.ZipFile(dup_epub, "w") as zf:
            zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Dup</dc:title></metadata><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/><itemref idref="c1"/></spine></package>')
            zf.writestr("c1.xhtml", xhtml)
        with self.assertRaises(ValueError):
            page_cli.run_epub(dup_epub, self.root / "dup_out.json")

        # 2. UTF-16 XML DOCTYPE / ENTITY expansion rejected via encoding-aware Expat check
        utf16_xml = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE a [<!ENTITY x "boom">]><a>&x;</a>'.encode("utf-16")
        with self.assertRaises(ValueError):
            page_cli._xml(utf16_xml)

        # 3. Deeply nested JSON returns CLI exit code 1 (no uncaught RecursionError)
        deep_json = self.root / "deep.json"
        deep_json.write_text('{"book_title":"Deep","pages":[],"extra":' + ("[" * 5000) + ("]" * 5000) + "}", encoding="utf-8")
        self.assertEqual(page_cli.main(["--pages-json", str(deep_json), "--out-report", str(self.root / "deep_out.json")]), 1)

        # 4. Special non-regular file (/dev/zero) rejected cleanly without unbounded read
        dev_zero = Path("/dev/zero")
        if dev_zero.exists():
            self.assertEqual(page_cli.main(["--pages-json", str(dev_zero), "--out-report", str(self.root / "zero_out.json")]), 1)



    def test_qa_r2_mixed_content_preserved_and_unknown_xml_encoding_rejected(self) -> None:
        mixed = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><li><span>TODO fix this</span> tail<p>Clean text.</p></li></body></html>'
        blocks = page_cli._blocks(mixed)
        texts = [t for t, _ in blocks]
        self.assertEqual(texts, ["TODO fix this tail", "Clean text."])

        bad_enc = b'<?xml version="1.0" encoding="x-unknown-codec"?><html/>'
        with self.assertRaises(ValueError):
            page_cli._xml(bad_enc)



    def test_qa_r3_inline_split_marker_and_corrupt_deflate_handled(self) -> None:
        split_todo = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>TO<span>DO</span> fix this</p></body></html>'
        self.assertEqual([t for t, _ in page_cli._blocks(split_todo)], ["TODO fix this"])

        # Corrupt deflate payload inside a ZIP entry raises ValueError (and CLI returns 1), never uncaught zlib.error
        bad_zip = self.root / "bad_deflate.epub"
        with zipfile.ZipFile(bad_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("META-INF/container.xml", "<container>" + ("A" * 500) + "</container>")
        raw = bytearray(bad_zip.read_bytes())
        # Corrupt compressed bytes after local header (offset ~60)
        idx = raw.find(b"META-INF/container.xml") + len(b"META-INF/container.xml") + 2
        raw[idx:idx + 8] = bytes([255] * 8)
        bad_zip.write_bytes(bytes(raw))
        self.assertEqual(page_cli.main(["--epub", str(bad_zip), "--out-report", str(self.root / "deflate_out.json")]), 1)



    def test_qa_r4_br_div_boundaries_long_chapter_pagination_and_lzma_rejected(self) -> None:
        # 1. <br/> and <div> boundaries preserve word/marker separation
        br_xml = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>Done<br/>TODO fix this</p><div>Alpha</div><div>TBD check</div></body></html>'
        self.assertEqual([t for t, _ in page_cli._blocks(br_xml)], ["Done", "TODO fix this", "Alpha", "TBD check"])

        # 2. 400-block clean chapter paginates cleanly with ZERO false margin/overlap errors
        long_paras = (chr(10) * 2).join(f"Clean paragraph number {i} in a long chapter." for i in range(400))
        long_epub = self.root / "long.epub"
        publishing.build_epub3("Long Novel", "A. Example", "en", [publishing.Chapter("ch1", "Part One", long_paras)], long_epub)
        long_out = self.root / "long_out.json"
        rc = page_cli.main(["--epub", str(long_epub), "--out-report", str(long_out)])
        self.assertEqual(rc, 0)
        doc = self._verify_signed_report(long_out)
        self.assertTrue(doc["ok"])
        self.assertGreater(doc["page_count"], 10)
        self.assertEqual(doc["error_count"], 0)

        # 3. LZMA-compressed EPUB entry rejected cleanly (EPUB3 only permits STORED/DEFLATED)
        lzma_epub = self.root / "lzma.epub"
        with zipfile.ZipFile(lzma_epub, "w", compression=zipfile.ZIP_LZMA) as zf:
            zf.writestr("META-INF/container.xml", "<container/>")
        self.assertEqual(page_cli.main(["--epub", str(lzma_epub), "--out-report", str(self.root / "lzma_out.json")]), 1)



    def test_qa_r5_nav_filename_not_skipped_heading_keep_with_next_and_style_ignored(self) -> None:
        # 1. Chapter named nav.xhtml without properties="nav" MUST still be checked
        epub_nav = self.root / "chap_nav.epub"
        with zipfile.ZipFile(epub_nav, "w") as zf:
            zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>NavTest</dc:title></metadata><manifest><item id="toc" href="toc.xhtml" properties="nav" media-type="application/xhtml+xml"/><item id="c1" href="nav.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="toc"/><itemref idref="c1"/></spine></package>')
            zf.writestr("toc.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>Contents</p></body></html>')
            zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>TODO fix navigation chapter</p></body></html>')
        rc = page_cli.main(["--epub", str(epub_nav), "--out-report", str(self.root / "nav_out.json")])
        self.assertEqual(rc, 2)

        # 2. 27 prose blocks + heading + prose -> heading moves to page 2 (zero HEADING_ORPHAN)
        blocks = [(f"Prose line {i}.", False) for i in range(27)] + [("Section Two", True), ("Following prose.", False)]
        pages = page_cli._chapter_pages(1, blocks)
        self.assertEqual(len(pages), 2)
        self.assertFalse(pages[0].lines[-1].is_heading)
        self.assertTrue(pages[1].lines[0].is_heading)

        # 3. <head>, <style>, <script> text is ignored (CSS TODO comments do not produce false markers)
        styled = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>TODO head</title><style>/* TODO adjust spacing */</style></head><body><style>/* TODO inline */</style><script>var x = "TODO";</script><p>Clean body prose.</p></body></html>'
        self.assertEqual([t for t, _ in page_cli._blocks(styled)], ["Clean body prose."])



    def test_qa_r6_aside_figure_boundaries_and_overflow_int_rejected(self) -> None:
        aside_xml = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><aside>Done</aside><aside>TODO fix this</aside><figure><figcaption>Caption</figcaption></figure></body></html>'
        self.assertEqual([t for t, _ in page_cli._blocks(aside_xml)], ["Done", "TODO fix this", "Caption"])

        ov_json = self.root / "overflow.json"
        ov_json.write_text('{"book_title":"Huge","pages":[{"page_num":1,"trim_width_pt":1' + ("0" * 400) + ',"trim_height_pt":648,"margin_top_pt":54,"margin_bottom_pt":54,"margin_inside_pt":54,"margin_outside_pt":36}]}', encoding="utf-8")
        self.assertEqual(page_cli.main(["--pages-json", str(ov_json), "--out-report", str(self.root / "ov_out.json")]), 1)



    def test_qa_r7_inline_allowlist_preserves_form_fieldset_and_custom_block_boundaries(self) -> None:
        form_xml = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><form>Done</form><form>TODO fix this</form><fieldset>Part A</fieldset><fieldset>TBD B</fieldset><p>TO<em>DO</em> inline</p><p>TO<label>DO</label> and <output>TBD</output></p></body></html>'
        self.assertEqual([t for t, _ in page_cli._blocks(form_xml)], ["Done", "TODO fix this", "Part A", "TBD B", "TODO inline", "TODO and TBD"])



    def test_qa_r9_svg_tspan_inline_and_template_skipped(self) -> None:
        xml = b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body><template><p>TODO hidden template</p></template><svg xmlns="http://www.w3.org/2000/svg"><defs><text>TODO hidden def</text></defs><text y="20">TO<tspan>DO</tspan> fix this</text></svg><p>Clean body prose.</p></body></html>'
        self.assertEqual([t for t, _ in page_cli._blocks(xml)], ["TODO fix this", "Clean body prose."])


if __name__ == "__main__":
    unittest.main()
