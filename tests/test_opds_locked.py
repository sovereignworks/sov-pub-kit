import hashlib
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from tempfile import TemporaryDirectory

from sov_pub_kit.channels import BookSpec
from sov_pub_kit.opds import OpdsEntry, build_opds_catalog, entry_from_book


class OpdsLockedTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "book.epub"
        self.path.write_bytes(b"locked EPUB proof fixture\x00\xff")
        self.digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.report = {"ok": True, "sha256": self.digest}

    def entry(self, **overrides):
        fields = dict(
            identifier="urn:locked:a",
            title="Alpha",
            author="Author",
            language="en",
            epub_sha256=self.digest,
            href="books/a.epub",
        )
        fields.update(overrides)
        return OpdsEntry(**fields)

    def one(self):
        return [self.entry(identifier="urn:book:cat")]

    def spec(self, ku=False):
        return BookSpec(
            title="Proof Book",
            author="Proof Author",
            language="en",
            isbn13=None,
            ku_enrolled=ku,
            trim_inches=(6, 9),
        )

    def export(self, ku=False, **overrides):
        fields = dict(
            spec=self.spec(ku),
            epub_path=self.path,
            preflight_report=self.report,
            href="books/proof.epub",
        )
        fields.update(overrides)
        return entry_from_book(**fields)

    def test_catalog_exact_structure_and_sorting(self):
        a = self.entry(identifier="urn:book:a", shelf="art", title="Alpha", isbn13="9780306406157")
        b = self.entry(identifier="urn:book:b", shelf="art", title="Alpha")
        c = self.entry(identifier="urn:book:c", shelf="art", title="Zulu")
        d = self.entry(identifier="urn:book:d", shelf="science", title="Aardvark")
        entries = [d, c, b, a]
        publications = []
        for e in (a, b, c, d):
            metadata = {
                "@type": "http://schema.org/Book",
                "identifier": e.identifier,
                "title": e.title,
                "author": e.author,
                "language": e.language,
                "subject": [e.shelf],
            }
            if e.isbn13 is not None:
                metadata["isbn"] = e.isbn13
            publications.append(
                {
                    "metadata": metadata,
                    "links": [
                        {
                            "rel": "http://opds-spec.org/acquisition",
                            "href": e.href,
                            "type": "application/epub+zip",
                            "properties": {"sha256": self.digest},
                        }
                    ],
                }
            )
        expected = {
            "metadata": {"title": "Library", "numberOfItems": 4},
            "links": [{"rel": "self", "href": "catalog.json", "type": "application/opds+json"}],
            "publications": publications,
        }
        for ordering in (entries, list(reversed(entries)), [b, d, a, c]):
            self.assertEqual(build_opds_catalog("Library", "catalog.json", ordering), expected)

    def test_empty_catalog(self):
        with self.assertRaises(ValueError) as ctx:
            build_opds_catalog("Empty", "catalog.json", [])
        self.assertEqual(str(ctx.exception), "catalog must contain at least one entry")

    def test_qa_round1_regressions(self):
        base = self.entry()
        for href in ("%2e%2e", "%2e%2e%5c", "%252e%252e", "%0d%0a", "\x00javascript:alert(1)"):
            with self.subTest(href=href):
                with self.assertRaises(ValueError):
                    self.entry(href=href)
                with self.assertRaises(ValueError):
                    build_opds_catalog("L", href, [base])
        with self.assertRaises(ValueError):
            self.entry(epub_sha256="a" * 64 + "\n")
        with self.assertRaises(ValueError):
            self.entry(identifier="a")
        with self.assertRaises(ValueError):
            self.entry(language="not a language")
        self.assertEqual(self.entry(isbn13="9790000000001").isbn13, "9790000000001")
        for isbn in ("8790306406157", "９７８０３０６４０６１５７"):
            with self.assertRaises(ValueError):
                self.entry(isbn13=isbn)

    def test_qa_round2_regressions(self):
        base = self.one()[0]
        for ident in ("urn:book:%GG", "urn:book:<bad>", "https://[invalid"):
            with self.subTest(identifier=ident):
                with self.assertRaises(ValueError):
                    self.entry(identifier=ident)
        for lang in ("en-u-ca-gregory", "en-x-private", "i-klingon"):
            self.assertEqual(self.entry(language=lang).language, lang)
        for lang in ("en-12", "en-US-US"):
            with self.subTest(language=lang):
                with self.assertRaises(ValueError):
                    self.entry(language=lang)
        over = "%25252525252e%25252525252e/book.epub"
        for href in (over, "books/%2e%2e/x.epub", "books/%GG.epub", "https://:443/book.epub"):
            with self.subTest(href=href):
                with self.assertRaises(ValueError):
                    self.entry(href=href)
                with self.assertRaises(ValueError):
                    build_opds_catalog("L", href, [base])
        for href in ("books/edition..2.epub", "https://example.org/book.epub?q=a..b"):
            with self.subTest(href=href):
                self.assertEqual(self.entry(href=href).href, href)

    def test_qa_round3_regressions(self):
        base = self.one()[0]
        for href in (
            "books/a%3fb/%2e%2e/%2e%2e/secret.epub",
            "books/a%23b/%2e%2e/%2e%2e/secret.epub",
        ):
            with self.subTest(href=href):
                with self.assertRaises(ValueError):
                    self.entry(href=href)
                with self.assertRaises(ValueError):
                    build_opds_catalog("L", href, [base])
        for lang in ("en-u-ca-gregory-x-private", "en-a-foo-b-bar"):
            self.assertEqual(self.entry(language=lang).language, lang)
        with self.assertRaises(ValueError):
            self.entry(language="en-u-ca-u-tz")
        for ident in (
            "urn:book:[bad]",
            "https://example.org/book#one#two",
            "https://a@b@" + "example.org/book",
            "https://:443/book",
        ):
            with self.subTest(identifier=ident):
                with self.assertRaises(ValueError):
                    self.entry(identifier=ident)
        with self.assertRaises(ValueError):
            self.entry(href="https://example.org/[book].epub")
        self.assertEqual(self.entry(href="books/100%25.epub").href, "books/100%25.epub")

    def test_export_binds_live_digest_and_book_metadata(self):
        self.assertEqual(
            self.export(shelf="fiction"),
            OpdsEntry(
                identifier="urn:sha256:" + self.digest,
                title="Proof Book",
                author="Proof Author",
                language="en",
                epub_sha256=self.digest,
                href="books/proof.epub",
                shelf="fiction",
                isbn13=None,
            ),
        )
        self.assertEqual(self.export().shelf, "general")

    def test_ku_guard_requires_explicit_opt_out_or_literal_override(self):
        for ku in (True, None):
            for override in (False, None, 1, "true"):
                with self.subTest(ku=ku, override=override):
                    with self.assertRaises(ValueError):
                        self.export(ku, allow_ku_internal=override)
            self.assertEqual(self.export(ku, allow_ku_internal=True).epub_sha256, self.digest)
        self.assertEqual(self.export(False).epub_sha256, self.digest)

    def test_preflight_ok_must_be_literal_true(self):
        reports = [{"sha256": self.digest}]
        reports += [{"ok": ok, "sha256": self.digest} for ok in (False, None, 0, 1, "true", [], {})]
        for report in reports:
            with self.subTest(report=report):
                with self.assertRaises(ValueError):
                    self.export(preflight_report=report, allow_ku_internal=True)

    def test_preflight_digest_missing_invalid_or_stale(self):
        reports = [{"ok": True}]
        reports += [
            {"ok": True, "sha256": digest} for digest in (None, "", "0" * 64, self.digest.upper())
        ]
        for report in reports:
            with self.subTest(report=report):
                with self.assertRaises(ValueError):
                    self.export(preflight_report=report)
        self.path.write_bytes(b"changed after successful preflight")
        with self.assertRaises(ValueError):
            self.export(allow_ku_internal=True)

    def test_duplicate_identifiers_rejected(self):
        a = self.entry(identifier="urn:book:dup")
        alt = self.entry(
            title="Different",
            shelf="other",
            href="books/other.epub",
            epub_sha256="0" * 64,
            identifier="urn:book:dup",
        )
        for b in (a, alt):
            with self.subTest(b=b):
                with self.assertRaises(ValueError):
                    build_opds_catalog("Library", "catalog.json", [a, b])

    def test_unsafe_hrefs_rejected_for_entries_and_catalog(self):
        for href in (
            "",
            " ",
            "../book.epub",
            "books/../book.epub",
            "javascript:alert(1)",
            "data:text/plain,book",
            "file:///book.epub",
            "books\\book.epub",
            "books/a b.epub",
            "books/\tbook.epub",
            "book.epub\n",
        ):
            with self.subTest(href=href):
                with self.assertRaises(ValueError):
                    self.entry(href=href)
                with self.assertRaises(ValueError):
                    build_opds_catalog("Library", href, self.one())

    def test_clean_hrefs_accepted(self):
        filler = self.entry(identifier="urn:book:fill", href="books/ok.epub")
        for href in (
            "book.epub",
            "books/book.epub",
            "http://example.org/book.epub",
            "https://example.org/books/book.epub",
        ):
            with self.subTest(href=href):
                self.assertEqual(self.entry(href=href).href, href)
                self.assertEqual(
                    build_opds_catalog("Library", href, [filler])["links"][0]["href"], href
                )

    def test_blank_fields_hex_isbn_and_frozen_entry(self):
        for field in ("identifier", "title", "author", "language", "shelf"):
            for value in ("", " \t\n"):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ValueError):
                        self.entry(**{field: value})
        for title in ("", " \t\n"):
            with self.assertRaises(ValueError):
                build_opds_catalog(title, "catalog.json", self.one())
        for digest in ("", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 63 + "\n", " " + "a" * 64):
            with self.subTest(digest=digest):
                with self.assertRaises(ValueError):
                    self.entry(epub_sha256=digest)
        for isbn in ("9780306406158", "978030640615", "invalid"):
            with self.subTest(isbn=isbn):
                with self.assertRaises(ValueError):
                    self.entry(isbn13=isbn)
        self.assertEqual(self.entry(isbn13="978-0-306-40615-7").isbn13, "9780306406157")
        with self.assertRaises(FrozenInstanceError):
            self.entry().title = "Changed"

    def test_qa_round4_ascii_and_ipv6_scope_regressions(self):
        for lang in ("en-u-\u00e9\u00e9", "en-a-\u4e2d\u6587"):
            with self.assertRaises(ValueError):
                self.entry(language=lang)
        bad_urls = (
            "https://example.org:\uff14\uff14\uff13/book",
            "https://[::1]:\uff14\uff14\uff13/book",
            "https://[fe80::1%25<bad>]/book",
            "https://[fe80::1%25\u00e9]/book",
            "https://[fe80::1%25eth0]/book",
        )
        for url in bad_urls:
            with self.assertRaises(ValueError):
                self.entry(identifier=url)
            with self.assertRaises(ValueError):
                self.entry(href=url)
            with self.assertRaises(ValueError):
                build_opds_catalog("Library", url, self.one())

    def test_qa_round5_ascii_language_and_grandfathered(self):
        self.assertEqual(self.entry(language="i-bnn").language, "i-bnn")
        for lang in (
            "i-bbn",
            "x-\u0130",
            "x-\u0131",
            "x-\u017f",
            "x-\u212a",
            "i-\u212alingon",
            "\u017fgn-be-fr",
        ):
            with self.assertRaises(ValueError):
                self.entry(language=lang)


if __name__ == "__main__":
    unittest.main()
