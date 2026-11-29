"""Regression tests covering all 6 Codex cross-family QA findings."""
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from sov_pub_kit.publishing import Chapter, build_epub3, run_preflight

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
                "Book", "Author", "en",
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
            '</rootfiles></container>'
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
            '</rootfiles></container>'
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


if __name__ == "__main__":
    unittest.main()
