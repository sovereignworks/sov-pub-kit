"""Locked oracle tests for sov_pub_kit.page_cli (EPUB3 & PDF-geometry JSON -> signed sov-client report)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from sov_pub_kit import page_cli, publishing


def _pg(num: int, lines: list[dict], *, blank: bool = False, ch: bool = False) -> dict:
    return {
        "page_num": num,
        "trim_width_pt": 432.0,
        "trim_height_pt": 648.0,
        "margin_top_pt": 54.0,
        "margin_bottom_pt": 54.0,
        "margin_inside_pt": 54.0,
        "margin_outside_pt": 36.0,
        "is_blank": blank,
        "chapter_start": ch,
        "lines": lines,
        "images": [],
    }


def _ln(text: str, y0: float = 108.0, x0: float = 60.0, *, heading: bool = False) -> dict:
    return {
        "text": text,
        "x0": x0,
        "y0": y0,
        "x1": 360.0,
        "y1": y0 + 14.0,
        "font_size_pt": 15.0 if heading else 11.0,
        "is_heading": heading,
    }


_CONTAINER = '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'


class PageCliLockedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def _verify_signed_report(self, path: Path) -> dict:
        doc = json.loads(path.read_text(encoding="utf-8"))
        unsigned = {k: v for k, v in doc.items() if k != "report_sha256"}
        expected = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
                "utf-8"
            )
        ).hexdigest()
        self.assertEqual(doc["report_sha256"], expected)
        self.assertTrue(doc["vlm_backend"].startswith("local_"))
        return doc

    def test_pages_json_clean_and_blocked_reports_with_atomic_signed_output(self) -> None:
        pages_data = {
            "book_title": "Harbor Atlas",
            "pages": [
                _pg(
                    1,
                    [_ln("Chapter One", 72.0, heading=True), _ln("Clear morning over the bay.")],
                    ch=True,
                ),
                _pg(2, [], blank=True),
                _pg(
                    3,
                    [_ln("Chapter Two", 72.0, heading=True), _ln("Second chapter prose.")],
                    ch=True,
                ),
            ],
        }
        in_json = self.root / "pages_ok.json"
        in_json.write_text(json.dumps(pages_data), encoding="utf-8")
        out_ok = self.root / "out_ok.json"
        self.assertEqual(
            page_cli.main(
                [
                    "--pages-json",
                    str(in_json),
                    "--out-report",
                    str(out_ok),
                    "--vlm-backend",
                    "local_qwen3_vl_32b",
                ]
            ),
            0,
        )
        doc = self._verify_signed_report(out_ok)
        self.assertTrue(doc["ok"])
        self.assertEqual(
            (doc["book_title"], doc["page_count"], doc["error_count"], doc["vlm_queue_pages"]),
            ("Harbor Atlas", 3, 0, []),
        )

        pages_data["pages"][2]["lines"].append(_ln("TODO fix harbor map", 130.0, x0=10.0))
        in_bad = self.root / "pages_bad.json"
        in_bad.write_text(json.dumps(pages_data), encoding="utf-8")
        out_bad = self.root / "out_bad.json"
        self.assertEqual(
            page_cli.main(["--pages-json", str(in_bad), "--out-report", str(out_bad)]), 2
        )
        doc2 = self._verify_signed_report(out_bad)
        self.assertFalse(doc2["ok"])
        self.assertGreaterEqual(doc2["error_count"], 2)
        self.assertEqual(doc2["vlm_queue_pages"], [3])

    def test_epub_input_extracts_chapters_and_flags_markers(self) -> None:
        epub = self.root / "book.epub"
        chapters = [
            publishing.Chapter(
                "ch1", "Opening", "Calm waters stretched to the horizon.\n\nA lantern flickered."
            ),
            publishing.Chapter("ch2", "Draft Note", "We still need TODO verify lighthouse height."),
        ]
        publishing.build_epub3("Lantern Log", "A. Example", "en", chapters, epub)
        out_rep = self.root / "epub_report.json"
        self.assertEqual(page_cli.main(["--epub", str(epub), "--out-report", str(out_rep)]), 2)
        doc = self._verify_signed_report(out_rep)
        self.assertEqual(
            (doc["book_title"], doc["ok"], doc["vlm_queue_pages"]), ("Lantern Log", False, [2])
        )
        self.assertIn("EDITORIAL_MARKER", {f["code"] for f in doc["findings"]})

    def test_rejects_cloud_backend_nan_json_and_malicious_epub(self) -> None:
        (self.root / "nan.json").write_text(
            '{"book_title":"Bad","pages":[{"page_num":1,"trim_width_pt":NaN}]}', encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            page_cli.run_pages_json(self.root / "nan.json", self.root / "out.json")
        (self.root / "ok.json").write_text(
            json.dumps({"book_title": "X", "pages": []}), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            page_cli.run_pages_json(
                self.root / "ok.json", self.root / "out.json", vlm_backend="gemini"
            )
        bad_epub = self.root / "bad.epub"
        with zipfile.ZipFile(bad_epub, "w") as zf:
            zf.writestr("../evil.xhtml", "<html/>")
        with self.assertRaises(ValueError):
            page_cli.run_epub(bad_epub, self.root / "out.json")

    def test_qa_r1_to_r3_security_dos_xml_encoding_and_deflate_regressions(self) -> None:
        # Nested blockquotes must not duplicate inner text
        nested = ("<blockquote>" * 200) + "<p>Unique Harbor Text</p>" + ("</blockquote>" * 200)
        xhtml = f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body>{nested}</body></html>'.encode(
            "utf-8"
        )
        self.assertEqual(page_cli._blocks(xhtml), [("Unique Harbor Text", False)])

        # Duplicate spine refs rejected
        dup_epub = self.root / "dup.epub"
        with zipfile.ZipFile(dup_epub, "w") as zf:
            zf.writestr("META-INF/container.xml", _CONTAINER)
            zf.writestr(
                "content.opf",
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Dup</dc:title></metadata><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/><itemref idref="c1"/></spine></package>',
            )
            zf.writestr("c1.xhtml", xhtml)
        with self.assertRaises(ValueError):
            page_cli.run_epub(dup_epub, self.root / "dup_out.json")

        # UTF-16 entity expansion & unknown XML encoding rejected
        with self.assertRaises(ValueError):
            page_cli._xml(
                '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE a [<!ENTITY x "boom">]><a>&x;</a>'.encode(
                    "utf-16"
                )
            )
        with self.assertRaises(ValueError):
            page_cli._xml(b'<?xml version="1.0" encoding="x-unknown-codec"?><html/>')

        # Deep JSON nesting, huge overflow int, special file /dev/zero, corrupt DEFLATE, LZMA -> CLI exit 1
        (self.root / "deep.json").write_text(
            '{"book_title":"D","pages":[],"x":' + ("[" * 5000) + ("]" * 5000) + "}",
            encoding="utf-8",
        )
        self.assertEqual(
            page_cli.main(
                [
                    "--pages-json",
                    str(self.root / "deep.json"),
                    "--out-report",
                    str(self.root / "d.json"),
                ]
            ),
            1,
        )
        (self.root / "ov.json").write_text(
            '{"book_title":"H","pages":[{"page_num":1,"trim_width_pt":1'
            + ("0" * 400)
            + ',"trim_height_pt":648,"margin_top_pt":54,"margin_bottom_pt":54,"margin_inside_pt":54,"margin_outside_pt":36}]}',
            encoding="utf-8",
        )
        self.assertEqual(
            page_cli.main(
                [
                    "--pages-json",
                    str(self.root / "ov.json"),
                    "--out-report",
                    str(self.root / "o.json"),
                ]
            ),
            1,
        )
        if Path("/dev/zero").exists():
            self.assertEqual(
                page_cli.main(
                    ["--pages-json", "/dev/zero", "--out-report", str(self.root / "z.json")]
                ),
                1,
            )

        bad_zip = self.root / "bad_deflate.epub"
        with zipfile.ZipFile(bad_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("META-INF/container.xml", "<container>" + ("A" * 500) + "</container>")
        raw = bytearray(bad_zip.read_bytes())
        idx = raw.find(b"META-INF/container.xml") + len(b"META-INF/container.xml") + 2
        raw[idx : idx + 8] = bytes([255] * 8)
        bad_zip.write_bytes(bytes(raw))
        self.assertEqual(
            page_cli.main(["--epub", str(bad_zip), "--out-report", str(self.root / "df.json")]), 1
        )

        lzma_epub = self.root / "lzma.epub"
        with zipfile.ZipFile(lzma_epub, "w", compression=zipfile.ZIP_LZMA) as zf:
            zf.writestr("META-INF/container.xml", "<container/>")
        self.assertEqual(
            page_cli.main(["--epub", str(lzma_epub), "--out-report", str(self.root / "lz.json")]), 1
        )

    def test_qa_r4_to_r9_html_svg_boundaries_pagination_nav_and_templates(self) -> None:
        # Mixed content, inline splits (span/em/label/output/svg tspan), block boundaries (br/div/aside/form/fieldset), skipped head/style/script/template/defs
        xml = (
            b'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
            b"<head><title>TODO head</title><style>/* TODO css */</style></head><body>"
            b'<style>/* TODO */</style><script>var x="TODO";</script><template><p>TODO tmpl</p></template>'
            b"<li><span>TODO fix</span> tail<p>Clean.</p></li>"
            b"<p>TO<span>DO</span> <label>A</label><output>B</output></p>"
            b"<p>Done<br/>TBD line</p><div>X</div><div>Y</div>"
            b"<aside>A1</aside><aside>TODO A2</aside><form>F1</form><form>TODO F2</form><fieldset>FS</fieldset>"
            b'<svg xmlns="http://www.w3.org/2000/svg"><defs><text>TODO def</text></defs><text y="20">TO<tspan>DO</tspan> svg</text></svg>'
            b"</body></html>"
        )
        self.assertEqual(
            [t for t, _ in page_cli._blocks(xml)],
            [
                "TODO fix tail",
                "Clean.",
                "TODO AB",
                "Done",
                "TBD line",
                "X",
                "Y",
                "A1",
                "TODO A2",
                "F1",
                "TODO F2",
                "FS",
                "TODO svg",
            ],
        )

        # nav.xhtml without properties="nav" MUST still be checked
        epub_nav = self.root / "chap_nav.epub"
        with zipfile.ZipFile(epub_nav, "w") as zf:
            zf.writestr("META-INF/container.xml", _CONTAINER)
            zf.writestr(
                "content.opf",
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>NavTest</dc:title></metadata><manifest><item id="toc" href="toc.xhtml" properties="nav" media-type="application/xhtml+xml"/><item id="c1" href="nav.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="toc"/><itemref idref="c1"/></spine></package>',
            )
            zf.writestr(
                "toc.xhtml",
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>Contents</p></body></html>',
            )
            zf.writestr(
                "nav.xhtml",
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>TODO nav chapter</p></body></html>',
            )
        self.assertEqual(
            page_cli.main(["--epub", str(epub_nav), "--out-report", str(self.root / "nv.json")]), 2
        )

        # Keep-with-next heading pagination + 400-block long chapter passes with zero false layout errors
        blocks = [(f"Prose {i}.", False) for i in range(27)] + [
            ("Section Two", True),
            ("Following prose.", False),
        ]
        pages = page_cli._chapter_pages(1, blocks)
        self.assertEqual(
            (len(pages), pages[0].lines[-1].is_heading, pages[1].lines[0].is_heading),
            (2, False, True),
        )

        long_epub = self.root / "long.epub"
        publishing.build_epub3(
            "Long Novel",
            "A. Example",
            "en",
            [
                publishing.Chapter(
                    "ch1", "Part One", "\n\n".join(f"Clean paragraph {i}." for i in range(400))
                )
            ],
            long_epub,
        )
        long_out = self.root / "long_out.json"
        self.assertEqual(
            page_cli.main(["--epub", str(long_epub), "--out-report", str(long_out)]), 0
        )
        doc = self._verify_signed_report(long_out)
        self.assertTrue(doc["ok"] and doc["page_count"] > 10 and doc["error_count"] == 0)


if __name__ == "__main__":
    unittest.main()
