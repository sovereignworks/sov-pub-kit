"""Locked synthetic contract tests; run with python -W error -m unittest discover.
Findings: implementation was not inspected or executed; no files were written.
"""

import dataclasses
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from sov_pub_kit.channels import BookSpec, build_channel_packet, validate_isbn13


CHANNELS = ("kdp_ebook", "wide_ebook", "kdp_print", "ingram_print")
ISBN = "9780000000002"
ISBN_ALT = "9790000000001"


class ChannelsLockedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="channels-locked-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic.epub"
        self.path.write_bytes(b"synthetic artifact\x00\xff\n")
        self.digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.report = {"ok": True, "sha256": self.digest}

    def spec(self, **changes):
        values = dict(
            title="Synthetic Title",
            author="Synthetic Author",
            language="en",
            isbn13=ISBN,
            ku_enrolled=False,
        )
        values.update(changes)
        return BookSpec(**values)

    def packet(self, channel="kdp_ebook", spec=None, report=None):
        return build_channel_packet(
            self.spec() if spec is None else spec,
            self.path,
            self.report if report is None else report,
            channel,
        )

    def assert_packet(self, packet, channel, spec, isbn):
        expected = dict(
            channel=channel,
            title=spec.title,
            author=spec.author,
            language=spec.language,
            isbn13=isbn,
            trim_inches=list(spec.trim_inches),
            artifact_sha256=self.digest,
        )
        canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"))
        expected["packet_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.assertEqual(packet, expected)
        self.assertIsInstance(packet["trim_inches"], list)

    def test_isbn_normalization_and_both_prefixes(self):
        for raw, normalized in (
            (ISBN, ISBN),
            (ISBN_ALT, ISBN_ALT),
            (" 978-0-0000-0000-2 ", ISBN),
            ("9 7 9 - 0 0 0 0 0 0 0 0 0 - 1", ISBN_ALT),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(validate_isbn13(raw), normalized)

    def test_isbn_rejects_malformed_and_non_ascii_digits(self):
        invalid = (
            "",
            " - ",
            ISBN[:-1],
            ISBN + "0",
            "0000000000000",
            "9770000000003",
            "\t" + ISBN,
            ISBN + "\n",
            ISBN[:3] + "\u00a0" + ISBN[3:],
            ISBN.replace("0", "\u0660"),
            ISBN.replace("0", "\uff10"),
            ISBN[:3] + "\u2010" + ISBN[3:],
            ISBN[:-1] + "x",
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_isbn13(value)

    def test_every_single_digit_corruption_is_rejected(self):
        for index, original in enumerate(ISBN):
            for replacement in "0123456789":
                if replacement == original:
                    continue
                corrupted = ISBN[:index] + replacement + ISBN[index + 1 :]
                with self.subTest(value=corrupted):
                    with self.assertRaises(ValueError):
                        validate_isbn13(corrupted)

    def test_bookspec_is_frozen_with_documented_defaults(self):
        spec = BookSpec("Synthetic Title", "Synthetic Author", "en")
        self.assertTrue(dataclasses.is_dataclass(spec))
        self.assertEqual((spec.isbn13, spec.ku_enrolled), (None, None))
        self.assertEqual(spec.trim_inches, (6.0, 9.0))
        for field in dataclasses.fields(spec):
            with self.subTest(field=field.name):
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    setattr(spec, field.name, getattr(spec, field.name))

    def test_all_channels_exact_fields_normalized_isbn_and_hash(self):
        spec = self.spec(isbn13="978-0-0000-0000-2", trim_inches=(5.5, 8.5))
        for channel in CHANNELS:
            with self.subTest(channel=channel):
                self.assert_packet(self.packet(channel, spec), channel, spec, ISBN)

    def test_unknown_channels_rejected(self):
        for channel in ("", "KDP_EBOOK", "wide_ebook ", "print", "unknown"):
            with self.subTest(channel=channel):
                with self.assertRaises(ValueError):
                    self.packet(channel)

    def test_preflight_requires_literal_true_and_matching_digest(self):
        reports = [{}, {"ok": True}, {"sha256": self.digest}]
        reports += [
            dict(ok=value, sha256=self.digest) for value in (False, None, 0, 1, "true", [], {})
        ]
        reports += [
            dict(ok=True, sha256=value) for value in (None, "", "0" * 64, self.digest.upper())
        ]
        for channel in CHANNELS:
            for report in reports:
                with self.subTest(channel=channel, report=report):
                    with self.assertRaises(ValueError):
                        self.packet(channel, report=report)

    def test_artifact_change_invalidates_previous_preflight(self):
        self.path.write_bytes(b"changed synthetic artifact")
        for channel in CHANNELS:
            with self.subTest(channel=channel):
                with self.assertRaises(ValueError):
                    self.packet(channel)

    def test_ku_guard_and_other_channels(self):
        for enrolled in (None, True, False):
            spec = self.spec(ku_enrolled=enrolled)
            for channel in CHANNELS:
                with self.subTest(enrolled=enrolled, channel=channel):
                    if channel == "wide_ebook" and enrolled is not False:
                        with self.assertRaises(ValueError) as caught:
                            self.packet(channel, spec)
                        self.assertEqual(
                            str(caught.exception), "KU exclusivity undecided or active"
                        )
                    else:
                        self.assert_packet(self.packet(channel, spec), channel, spec, ISBN)

    def test_missing_and_invalid_isbn_guards(self):
        for channel in CHANNELS:
            for isbn in (None, "", "9780000000000", "0000000000000"):
                with self.subTest(channel=channel, isbn=isbn):
                    spec = self.spec(isbn13=isbn)
                    if isbn is None and channel.endswith("_ebook"):
                        self.assert_packet(self.packet(channel, spec), channel, spec, None)
                    else:
                        with self.assertRaises(ValueError):
                            self.packet(channel, spec)

    def test_determinism_path_independence_and_input_preservation(self):
        spec = self.spec()
        before = dataclasses.asdict(spec)
        report = dict(sha256=self.digest, extra={"synthetic": [1]}, ok=True)
        snapshot = json.loads(json.dumps(report))
        first = self.packet(spec=spec, report=report)
        other = Path(self.temp.name) / "other.epub"
        other.write_bytes(self.path.read_bytes())
        self.assertEqual(first, self.packet(spec=spec))
        self.assertEqual(first, build_channel_packet(spec, other, report, "kdp_ebook"))
        self.assertEqual(report, snapshot)
        self.assertEqual(dataclasses.asdict(spec), before)


if __name__ == "__main__":
    unittest.main()
