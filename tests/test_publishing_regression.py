"""Regression tests covering publishing QA findings."""

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from sov_pub_kit.channels import BookSpec
from sov_pub_kit.print_pdf import (
    check_pdf_text_parity,
    clean_chapter_title,
    compile_print_pdf,
    render_typst_source,
)
from sov_pub_kit.publishing import Chapter, build_epub3, run_preflight
from sov_pub_kit.radar import RadarFinding, SceneInput, finding_fingerprint, run_radar

X = "{http://www.w3.org/1999/xhtml}"


class PublishingQaRegressionTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="pub-reg-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def test_duplicate_and_reserved_chapter_ids_rejected(self):
        with self.assertRaises(ValueError):
            build_epub3("Book", "Author", "en", [Chapter("toc", "T", "x")], self.root / "r1.epub")
        with self.assertRaises(ValueError):
            build_epub3(
                "Book",
                "Author",
                "en",
                [Chapter("ch01", "A", "x"), Chapter("ch01", "B", "y")],
                self.root / "r2.epub",
            )

    def test_language_propagated_and_duplicate_headings_uniquified(self):
        ch = Chapter("ch01", "Part One", "# Intro\nText\n## Intro\nMore\n## 123\nDigits")
        out = self.root / "lang.epub"
        build_epub3("Livre", "Auteur", "fr", [ch], out)
        with zipfile.ZipFile(out) as zf:
            doc = ET.fromstring(zf.read("OEBPS/ch01.xhtml"))
            self.assertEqual(doc.get("lang"), "fr")
            ids = [el.get("id") for el in doc.iter() if el.get("id")]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertTrue(all(not i[0].isdigit() for i in ids))
        self.assertTrue(run_preflight(out, [ch])["ok"])

    def test_relative_directory_traversal_links_rejected(self):
        ch1 = Chapter("ch01", "One", "# One\n[Bad](missing/ch02.xhtml#two)\n")
        ch2 = Chapter("ch02", "Two", "# Two\nBody")
        out = self.root / "badlink.epub"
        build_epub3("Book", "Author", "en", [ch1, ch2], out)
        rep = run_preflight(out, [ch1, ch2])
        self.assertFalse(rep["ok"])
        self.assertTrue(any("missing/ch02.xhtml" in b for b in rep["blockers"]))

    def test_dummy_xml_elements_fail_structural_preflight(self):
        out = self.root / "dummy.epub"
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", "<x/>")
            zf.writestr("OEBPS/content.opf", "<x/>")
            zf.writestr("OEBPS/toc.xhtml", "<x/>")
        self.assertFalse(run_preflight(out, [])["ok"])

    def test_marker_in_book_title_or_chapter_title_blocks_release(self):
        ch = Chapter("ch01", "Harbor TODO", "# Harbor\nClean body.")
        out = self.root / "title_marker.epub"
        build_epub3("Clean Book", "Author", "en", [ch], out)
        self.assertFalse(run_preflight(out, [ch])["ok"])

        ch_clean = Chapter("ch01", "Harbor", "# Harbor\nClean body.")
        out2 = self.root / "meta_marker.epub"
        build_epub3("Draft FIXME Title", "Author", "en", [ch_clean], out2)
        self.assertFalse(run_preflight(out2, [ch_clean])["ok"])

    def test_non_xhtml_nav_manifest_item_rejected(self):
        out = self.root / "badnav.epub"
        container = (
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>"
        )
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="b">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="b">urn:x</dc:identifier><dc:title>T</dc:title><dc:language>en</dc:language></metadata>'
            '<manifest><item id="nav" href="nav.bin" media-type="application/octet-stream" properties="nav"/>'
            '<item id="c1" href="ch01.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>'
        )
        ch = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>C</title></head><body><p>Hi</p></body></html>'
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", container)
            zf.writestr("OEBPS/content.opf", opf)
            zf.writestr("OEBPS/nav.bin", b"binary")
            zf.writestr("OEBPS/ch01.xhtml", ch)
        rep = run_preflight(out, [])
        self.assertFalse(rep["ok"])
        self.assertTrue(any("valid xhtml" in b.lower() for b in rep["blockers"]))

    def test_xhtml_nav_with_wrong_media_type_rejected(self):
        out = self.root / "wrongmime.epub"
        container = (
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>"
        )
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="b">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="b">urn:x</dc:identifier><dc:title>T</dc:title><dc:language>en</dc:language></metadata>'
            '<manifest><item id="nav" href="toc.xhtml" media-type="application/octet-stream" properties="nav"/>'
            '<item id="c1" href="ch01.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>'
        )
        toc = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<head><title>TOC</title></head><body><nav epub:type="toc"><ol><li><a href="ch01.xhtml">C</a></li></ol></nav></body></html>'
        )
        ch = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>C</title></head><body><p>Hi</p></body></html>'
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", container)
            zf.writestr("OEBPS/content.opf", opf)
            zf.writestr("OEBPS/toc.xhtml", toc)
            zf.writestr("OEBPS/ch01.xhtml", ch)
        rep = run_preflight(out, [])
        self.assertFalse(rep["ok"])
        self.assertTrue(any("valid xhtml" in b.lower() for b in rep["blockers"]))

    def test_print_pdf_collectors_edition_and_live_page_check(self):
        self.assertEqual(clean_chapter_title("03-rats-in-the-walls", ""), ("Rats in the Walls", ""))
        self.assertEqual(
            clean_chapter_title("01-foo", "# The Real Title\n\nBody text."),
            ("The Real Title", "Body text."),
        )
        spec = BookSpec(
            title="Tales of the Night",
            author="H. P. Lovecraft",
            language="en",
            trim_inches=(6.0, 9.0),
        )
        paragraph = (
            "Across the silent valley Randolph followed the river toward Arkham. "
            "The ancient houses stood beneath a pale moon, their windows dark and still. "
            "Beyond the bridge he heard the distant bells and paused to listen. "
            "Nobody answered when he called into the empty street."
        )
        body = "\n\n".join([paragraph] * 24)
        chapters = [
            Chapter("rats", "03-rats-in-the-walls", body),
            Chapter(
                "dream",
                "01-foo",
                "# The Real Title\n\n" + body + "\n\n## The Return\n\n" + paragraph,
            ),
        ]
        terms = ("Arkham", "Randolph")
        source = render_typst_source(spec, chapters, index_terms=terms)
        for marker in (
            "Half-Title",
            "Contents",
            "<ch-end>",
            "<ch-start>",
            "Index & Chronology",
            "About the Author & Colophon",
            "leading: 0.74em, spacing: 0.74em",
            "Rats in the Walls",
            "The Real Title",
        ):
            self.assertIn(marker, source)
        self.assertNotIn("03-rats", source)
        self.assertNotIn("01-foo", source)
        self.assertNotIn("\\# The Real Title", source)
        self.assertIn(
            "Ch \\*1", render_typst_source(spec, [Chapter("literal", "Ch *1", paragraph)])
        )
        exe = shutil.which("typst")
        fallback = Path.home() / ".local" / "bin" / "typst"
        if exe is None and fallback.is_file():
            exe = str(fallback)
        if exe is None:
            self.skipTest("Source assertions passed, live compilation requires Typst")
        out = self.root / "collectors.pdf"
        results, real_run = [], subprocess.run

        def record_run(*args, **kwargs):
            result = real_run(*args, **kwargs)
            results.append(result)
            return result

        with patch("sov_pub_kit.print_pdf.subprocess.run", side_effect=record_run):
            result = compile_print_pdf(spec, chapters, out, typst_bin=exe, index_terms=terms)
        compiled = [item for item in results if item.args[1] == "compile"]
        self.assertEqual(len(compiled), 1)
        self.assertEqual(compiled[0].returncode, 0)
        self.assertNotRegex(compiled[0].stderr or "", r"(?i)\bwarning:")
        raw = out.read_bytes()
        self.assertTrue(result["ok"])
        self.assertTrue(raw.startswith(b"%PDF-"))
        self.assertTrue(raw.rstrip().endswith(b"%%EOF"))
        self.assertEqual(result["bytes"], len(raw))
        self.assertEqual(result["pdf_sha256"], hashlib.sha256(raw).hexdigest())
        if shutil.which("pdftotext") and shutil.which("pdfinfo"):
            from sov_pub_kit.page_cli import main as page_main

            report_path = self.root / "page-report.json"
            rc = page_main(["--pdf", str(out), "--out-report", str(report_path)])
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(rc, 0, report)
            self.assertEqual(report["error_count"], 0, report)

    def test_radar_sticky_fingerprint_dismissal_survives_line_shift(self):
        scene = SceneInput("s1", "I walked to the harbor.", person="third", tense="past")
        first = run_radar("book", [scene])
        self.assertEqual(len(first["findings"]), 1)
        fp = first["findings"][0]["fingerprint"]
        expected = finding_fingerprint(
            RadarFinding(
                "POV_PERSON_DRIFT",
                "warn",
                "s1",
                1,
                "Narrative perspective differs from the scene POV.",
                "I walked to the harbor.",
            )
        )
        self.assertEqual(fp, expected)
        shifted = SceneInput(
            "s1", "\n\nThe harbor was quiet.\nI walked to the harbor.", person="third", tense="past"
        )
        moved = run_radar("book", [shifted])
        self.assertEqual(len(moved["findings"]), 1)
        self.assertNotEqual(moved["findings"][0]["line_num"], first["findings"][0]["line_num"])
        self.assertEqual(moved["findings"][0]["fingerprint"], fp)
        dismissed = run_radar("book", [shifted], dismissed_fingerprints={fp})
        self.assertEqual(dismissed["findings"], [])

    def test_print_pdf_text_layer_parity(self):
        exe = shutil.which("typst")
        fallback = Path.home() / ".local" / "bin" / "typst"
        if exe is None and fallback.is_file():
            exe = str(fallback)
        if exe is None or shutil.which("pdftotext") is None:
            self.skipTest("Typst and pdftotext required for live PDF parity check")
        spec = BookSpec(
            title="Harbor Tales", author="Marina Ellis", language="en", trim_inches=(6.0, 9.0)
        )
        paragraph = (
            "Marina walked toward the harbor lighthouse before dawn. "
            "Calm waves rolled over dark stones beside the pier. "
            "Gulls circled above the boats while morning light spread across the water. "
            "Marina listened to distant bells and watched clouds gather beyond the headland."
        )
        body = "\n\n".join([paragraph] * 8)
        chapters = [
            Chapter("ch01", "Harbor Dawn", "# Harbor Dawn\n\n" + body),
            Chapter("ch02", "Harbor Return", "# Harbor Return\n\n" + body),
        ]
        out = self.root / "parity.pdf"
        compile_print_pdf(spec, chapters, out, typst_bin=exe)
        report = check_pdf_text_parity(out, chapters)
        self.assertTrue(report["ok"], report)
        self.assertGreaterEqual(report["token_recall"], 0.90)
        bogus = [
            Chapter(
                "bogus",
                "Bogus",
                "# Bogus\n\nZebra xylophone quasar vortex krypton jambalaya zephyr onyx puzzle wandered ultraviolet meadows.",
            )
        ]
        mismatched = check_pdf_text_parity(out, bogus)
        self.assertFalse(mismatched["ok"], mismatched)


if __name__ == "__main__":
    unittest.main()
