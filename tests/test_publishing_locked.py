"""Locked, synthetic contract tests for Story 1. No implementation belongs here."""

import hashlib
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from sov_pub_kit.publishing import (
    Chapter,
    Correction,
    apply_corrections_and_balance,
    build_epub3,
    run_preflight,
)

X = "{http://www.w3.org/1999/xhtml}"
O = "{http://www.idpf.org/2007/opf}"
D = "{http://purl.org/dc/elements/1.1/}"
E = "{http://www.idpf.org/2007/ops}"
C = "{urn:oasis:names:tc:opendocument:xmlns:container}"
MIME = b"application/epub+zip"


class PublishingLockedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="publishing-locked-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.chapters = [
            Chapter("ch01", "Harbor", "# Harbor\nA lantern glows."),
            Chapter("ch02", "Ridge", "## Ridge\nThe path continues."),
        ]

    def entries(self, links=()):
        container = (
            f'<container xmlns="{C[1:-1]}" version="1.0"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>'
        )
        package = (
            f'<package xmlns="{O[1:-1]}" version="3.0" unique-identifier="book">'
            f'<metadata xmlns:dc="{D[1:-1]}"><dc:identifier id="book">'
            "urn:synthetic:lantern</dc:identifier><dc:title>The Lantern Keepers"
            "</dc:title><dc:creator>Example Writer</dc:creator>"
            '<dc:language>en</dc:language><meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta></metadata><manifest>"
            '<item id="nav" href="toc.xhtml" media-type="application/xhtml+xml" '
            'properties="nav"/><item id="one" href="ch01.xhtml" '
            'media-type="application/xhtml+xml"/><item id="two" href="ch02.xhtml" '
            'media-type="application/xhtml+xml"/></manifest><spine>'
            '<itemref idref="one"/><itemref idref="two"/></spine></package>'
        )

        def page(title, body):
            return (
                f'<html xmlns="{X[1:-1]}" xmlns:epub="{E[1:-1]}" lang="en">'
                f"<head><title>{title}</title></head><body>{body}</body></html>"
            )

        navigation = (
            '<nav epub:type="toc"><h1>Contents</h1><ol>'
            '<li><a href="ch01.xhtml">Harbor</a></li>'
            '<li><a href="ch02.xhtml">Ridge</a></li></ol></nav>'
        )
        anchors = "".join(f'<p><a href="{href}">Trail</a></p>' for href in links)
        files = [
            ("mimetype", MIME),
            ("META-INF/container.xml", container),
            ("OEBPS/content.opf", package),
            ("OEBPS/toc.xhtml", page("Contents", navigation)),
            (
                "OEBPS/ch01.xhtml",
                page("Harbor", '<h1 id="harbor">Harbor</h1><p>A lantern glows.</p>' + anchors),
            ),
            (
                "OEBPS/ch02.xhtml",
                page("Ridge", '<h2 id="ridge">Ridge</h2><p>The path continues.</p>'),
            ),
        ]
        return [(name, data, zipfile.ZIP_STORED) for name, data in files]

    def write(self, entries):
        path = self.root / "fixture.epub"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data, compression in entries:
                archive.writestr(name, data, compress_type=compression)
        return path

    def check_preflight(self, path, expected, chapters=None, **kwargs):
        report = run_preflight(path, self.chapters if chapters is None else chapters, **kwargs)
        self.assertIs(report["ok"], expected)
        self.assertEqual(report["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertIsInstance(report["blockers"], list)
        self.assertTrue(all(isinstance(reason, str) for reason in report["blockers"]))
        if expected:
            self.assertEqual(report["blockers"], [])
        else:
            self.assertTrue(report["blockers"])
        return report

    def test_dataclasses_and_defaults(self):
        self.assertEqual(list(Chapter.__dataclass_fields__), ["chapter_id", "title", "markdown"])
        self.assertEqual(
            list(Correction.__dataclass_fields__),
            ["chapter_id", "find", "replace", "approved", "reason"],
        )
        chapter = Chapter("c", "Title", "Text")
        self.assertEqual(
            (chapter.chapter_id, chapter.title, chapter.markdown), ("c", "Title", "Text")
        )
        correction = Correction("c", "old", "new")
        self.assertIs(correction.approved, True)
        self.assertEqual(correction.reason, "")

    def test_corrections_are_scoped_balanced_and_deterministic(self):
        def exercise():
            chapters = [
                Chapter("b", "First", "\n---\n***\nold\n---\nkept\n* * *\n"),
                Chapter("a", "Second", "old\n***\nkept"),
            ]
            corrections = [
                Correction("b", "old", "new", reason="Approved edit"),
                Correction("a", "old", "forbidden", False, "Reverted"),
                Correction("b", "kept", "forbidden", False),
            ]
            return apply_corrections_and_balance(chapters, corrections)

        first, second = exercise(), exercise()
        self.assertEqual(first, second)
        self.assertIsInstance(first["chapters"], list)
        self.assertTrue(all(isinstance(c, Chapter) for c in first["chapters"]))
        self.assertEqual(
            [(c.chapter_id, c.title) for c in first["chapters"]], [("b", "First"), ("a", "Second")]
        )
        self.assertEqual(first["chapters"][0].markdown.strip(), "new\n---\nkept")
        self.assertEqual(first["chapters"][1].markdown.strip(), "old\n***\nkept")
        self.assertIsInstance(first["applied"], list)
        self.assertEqual(len(first["applied"]), 1)
        self.assertIsInstance(first["applied"][0], dict)
        self.assertEqual(first["reverted_skipped"], 2)
        self.assertEqual(first["unexplained_changes"], 0)

    def test_every_edge_scene_break_form_and_internal_preservation(self):
        for scene in ("---", "***", "* * *"):
            with self.subTest(scene=scene):
                chapter = Chapter("c", "Title", f"\n{scene}\n\nFirst\n{scene}\nLast\n\n{scene}\n")
                report = apply_corrections_and_balance([chapter], [])
                lines = [
                    line for line in report["chapters"][0].markdown.splitlines() if line.strip()
                ]
                self.assertEqual(lines, ["First", scene, "Last"])
                self.assertEqual(report["applied"], [])
                self.assertEqual(report["unexplained_changes"], 0)
                self.assertEqual(report["reverted_skipped"], 0)

    def test_epub_structure_rendering_order_metadata_and_exact_hash(self):
        payload = '<script>&" > Lantern'
        chapters = [
            Chapter(
                "z02",
                'Harbor & "Light"',
                "# Harbor\n## Cove\n" + payload + "\n\n---\n\nAcross\n\n***\n\n[Here](#harbor)\n"
                "[Next](a01.xhtml#ridge)",
            ),
            Chapter("a01", "Ridge", "# Ridge\nA quiet path."),
        ]
        path = self.root / "book.epub"
        title, author, language = 'The <Lantern> & "Keepers"', "Example & Writer", "fr"
        report = build_epub3(title, author, language, chapters, path)
        self.assertEqual(report["epub_path"], str(path))
        self.assertEqual(report["chapter_count"], 2)
        self.assertEqual(report["language"], language)
        self.assertEqual(report["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        with zipfile.ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist()[0], "mimetype")
            self.assertEqual(archive.getinfo("mimetype").compress_type, zipfile.ZIP_STORED)
            self.assertEqual(archive.read("mimetype"), MIME)
            container = ET.fromstring(archive.read("META-INF/container.xml"))
            self.assertEqual(container.tag, C + "container")
            rootfile = container.find(f"{C}rootfiles/{C}rootfile")
            self.assertIsNotNone(rootfile)
            self.assertEqual(rootfile.get("full-path"), "OEBPS/content.opf")
            self.assertEqual(rootfile.get("media-type"), "application/oebps-package+xml")
            opf = ET.fromstring(archive.read("OEBPS/content.opf"))
            self.assertEqual(opf.tag, O + "package")
            self.assertEqual(opf.get("version"), "3.0")
            for tag, value in (("title", title), ("creator", author), ("language", language)):
                self.assertEqual(opf.find(f"{O}metadata/{D}{tag}").text, value)
            identifiers = opf.findall(f"{O}metadata/{D}identifier")
            self.assertTrue(
                any(
                    item.get("id") == opf.get("unique-identifier") and item.text
                    for item in identifiers
                )
            )
            manifest = {item.get("id"): item for item in opf.findall(f"{O}manifest/{O}item")}
            spine = [manifest[item.get("idref")] for item in opf.findall(f"{O}spine/{O}itemref")]
            resolve = lambda href: str(Path("OEBPS") / href.split("#", 1)[0])
            self.assertEqual(
                [resolve(item.get("href")) for item in spine],
                ["OEBPS/z02.xhtml", "OEBPS/a01.xhtml"],
            )
            self.assertTrue(
                all(item.get("media-type") == "application/xhtml+xml" for item in spine)
            )
            self.assertTrue(
                any(
                    resolve(item.get("href")) == "OEBPS/toc.xhtml"
                    and "nav" in item.get("properties", "").split()
                    for item in manifest.values()
                )
            )
            toc = ET.fromstring(archive.read("OEBPS/toc.xhtml"))
            self.assertEqual(toc.tag, X + "html")
            navs = [nav for nav in toc.iter(X + "nav") if "toc" in nav.get(E + "type", "").split()]
            self.assertEqual(len(navs), 1)
            links = list(navs[0].iter(X + "a"))
            self.assertEqual(
                [resolve(link.get("href")) for link in links],
                ["OEBPS/z02.xhtml", "OEBPS/a01.xhtml"],
            )
            self.assertEqual(
                ["".join(link.itertext()) for link in links],
                [chapter.title for chapter in chapters],
            )
            pages = [ET.fromstring(archive.read(f"OEBPS/{c.chapter_id}.xhtml")) for c in chapters]
            self.assertTrue(all(page.tag == X + "html" for page in pages))
            self.assertIn(payload, "".join(pages[0].itertext()))
            self.assertFalse(any(node.tag.split("}")[-1] == "script" for node in pages[0].iter()))
            for tag, text in (("h1", "Harbor"), ("h2", "Cove")):
                headings = [h for h in pages[0].iter(X + tag) if "".join(h.itertext()) == text]
                self.assertEqual(len(headings), 1)
                self.assertTrue(headings[0].get("id"))
            separators = list(pages[0].iter(X + "hr"))
            self.assertEqual(len(separators), 2)
            self.assertTrue(all(node.get("role") == "separator" for node in separators))
            self.assertEqual(
                [a.get("href") for a in pages[0].iter(X + "a")], ["#harbor", "a01.xhtml#ridge"]
            )

    def test_unsafe_ids_rejected_and_boundary_ids_accepted(self):
        for chapter_id in (
            "../evil",
            "",
            ".",
            "..",
            "a..b",
            "a/b",
            "a\\b",
            "a b",
            "a\n",
            "é",
            "a:b",
            "x" * 65,
        ):
            with self.subTest(chapter_id=chapter_id), self.assertRaises(ValueError):
                build_epub3(
                    "Lantern",
                    "Example Writer",
                    "en",
                    [Chapter(chapter_id, "Harbor", "Text")],
                    self.root / "unsafe.epub",
                )
        chapters = [Chapter(cid, "Harbor", "Text") for cid in ("A", "a_0-Z", "x" * 64)]
        path = self.root / "safe.epub"
        build_epub3("Lantern", "Example Writer", "en", chapters, path)
        self.check_preflight(path, True, chapters=chapters)

    def test_editorial_markers_block_only_at_preflight_and_are_configurable(self):
        for marker in ("toDo", "fIxMe", "bookMARK", "Editorial Review"):
            with self.subTest(marker=marker):
                chapters = [Chapter("ch01", "Harbor", f"A prefix{marker}suffix remains.")]
                path = self.root / "draft.epub"
                build_epub3("Lantern", "Example Writer", "en", chapters, path)
                report = self.check_preflight(path, False, chapters=chapters)
                self.assertTrue(
                    any(marker.lower() in b.lower() and "ch01" in b for b in report["blockers"])
                )
                self.check_preflight(path, True, chapters=chapters, release_markers=())
        path = self.write(self.entries())
        chapters = [Chapter("ch01", "Harbor", "preHoLdpost"), self.chapters[1]]
        self.check_preflight(path, False, chapters=chapters, release_markers=("HOLD",))
        chapters[0] = Chapter("ch01", "Harbor", "TODO")
        self.check_preflight(path, True, chapters=chapters, release_markers=("HOLD",))

    def test_valid_and_broken_internal_links(self):
        path = self.write(
            self.entries(
                ("#harbor", "ch02.xhtml", "ch02.xhtml#ridge", "https://example.invalid/#missing")
            )
        )
        self.check_preflight(path, True)
        for href in ("#missing", "absent.xhtml", "absent.xhtml#ridge", "ch02.xhtml#missing"):
            with self.subTest(href=href):
                self.check_preflight(self.write(self.entries((href,))), False)

    def test_balance_and_ku_guards(self):
        path = self.write(self.entries())
        self.check_preflight(path, True, balance_report={"unexplained_changes": 0})
        self.check_preflight(path, False, balance_report={"unexplained_changes": 1})
        for enrolled in (None, True, False):
            self.check_preflight(path, True, ku_enrolled=enrolled, target_channel="kdp")
            report = self.check_preflight(
                path, enrolled is False, ku_enrolled=enrolled, target_channel="wide"
            )
            if enrolled is not False:
                self.assertTrue(
                    any(
                        "ku exclusivity undecided or active" in b.lower()
                        for b in report["blockers"]
                    )
                )
        self.check_preflight(path, False, target_channel="wide")

    def test_preflight_rejects_corrupt_zip_mimetype_and_required_xml(self):
        entries = self.entries()
        variants = [
            entries[1:] + entries[:1],
            entries[1:],
            [("mimetype", MIME, zipfile.ZIP_DEFLATED)] + entries[1:],
            [("mimetype", MIME + b"\n", zipfile.ZIP_STORED)] + entries[1:],
        ]
        for index in range(1, len(entries)):
            variants.append(entries[:index] + entries[index + 1 :])
            variants.append(
                entries[:index] + [(entries[index][0], "<broken>", 0)] + entries[index + 1 :]
            )
        for number, variant in enumerate(variants):
            with self.subTest(variant=number):
                self.check_preflight(self.write(variant), False)
        path = self.root / "corrupt.epub"
        path.write_bytes(b"This is synthetic text, not a ZIP archive.")
        self.check_preflight(path, False)


if __name__ == "__main__":
    unittest.main()
