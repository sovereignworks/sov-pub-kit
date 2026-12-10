# Findings: checkout has no source files; integration tests could not run.
# rg and python were unavailable; Python 3 and git inspected the checkout.
# No files were written. Tests below lock the supplied public API contract.
import copy
import hashlib
import hmac
import tempfile
import unittest
import zipfile
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from sov_pub_kit import channels, opds, pipeline, publishing


class PipelineLockedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pubkit-locked-")
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "proof.epub"
        self.spec = channels.BookSpec(
            title="The Compass",
            author="Ada Author",
            language="en",
            isbn13="9780306406157",
            ku_enrolled=False,
        )
        self.chapters = [
            publishing.Chapter(
                "arrival",
                "Arrival",
                "# Arrival\n\nA **mistyped compass** guided the traveler.\n\n"
                "- Pack water\n- Follow the trail\n\n"
                "The morning was quiet, and the road led toward the sea.",
            ),
            publishing.Chapter(
                "return",
                "Return",
                "# Return\n\nThe traveler found a *quiet harbor*.\n\n"
                "> Every journey leaves a story.\n\n"
                "At sunset the traveler returned home with a new story.",
            ),
        ]
        self.corrections = [
            publishing.Correction(
                "arrival", "mistyped compass", "corrected compass", True, "fix typo"
            ),
            publishing.Correction(
                "return", "quiet harbor", "REVERTED_SENTINEL", False, "preserve voice"
            ),
        ]

    def proof(self, spec=None):
        return pipeline.build_proof_stage(
            self.spec if spec is None else spec,
            self.chapters,
            self.corrections,
            self.out,
        )

    def approval(self, receipt):
        return pipeline.AuthorProofApproval(receipt["epub_sha256"], "Ada Author")

    def release(self, receipt, approval=None, **kwargs):
        return pipeline.release_approved_book(
            self.spec,
            self.out,
            receipt,
            self.approval(receipt) if approval is None else approval,
            **kwargs,
        )

    def test_approval_validation_and_immutability(self):
        approval = pipeline.AuthorProofApproval("a" * 64, "Ada Author")
        self.assertEqual(approval.note, "")
        with self.assertRaises(FrozenInstanceError):
            approval.approved_by = "Someone Else"
        for digest in (
            "",
            "a" * 63,
            "a" * 65,
            "A" * 64,
            "g" * 64,
            "a" * 64 + "\n",
            "\n" + "a" * 64,
        ):
            with self.subTest(digest=repr(digest)), self.assertRaises(ValueError):
                pipeline.AuthorProofApproval(digest, "Ada Author")
        for author in ("", " ", "\t\n"):
            with self.subTest(author=repr(author)), self.assertRaises(ValueError):
                pipeline.AuthorProofApproval("a" * 64, author)

    def test_commonmark_corrections_proof_and_deterministic_release(self):
        originals = copy.deepcopy((self.chapters, self.corrections))
        receipt = self.proof()
        self.assertEqual((self.chapters, self.corrections), originals)
        digest = hashlib.sha256(self.out.read_bytes()).hexdigest()
        self.assertIs(receipt["ok"], True)
        self.assertIs(receipt["preflight"]["ok"], True)
        self.assertEqual(receipt["stage"], "awaiting_author_approval")
        self.assertEqual(receipt["epub_path"], str(self.out))
        self.assertEqual(receipt["epub_sha256"], digest)
        self.assertEqual(receipt["preflight"]["sha256"], digest)
        self.assertIsInstance(receipt["balance"], dict)
        with zipfile.ZipFile(self.out) as archive:
            self.assertEqual(archive.read("mimetype"), b"application/epub+zip")
            text = "\n".join(
                archive.read(n).decode("utf-8") for n in archive.namelist() if n.endswith(".xhtml")
            )
        self.assertIn("corrected compass", text)
        self.assertNotIn("mistyped compass", text)
        self.assertNotIn("REVERTED_SENTINEL", text)
        self.assertIn("corrected compass", text)
        before = self.out.read_bytes()
        self.assertEqual(self.proof(), receipt)
        self.assertEqual(self.out.read_bytes(), before)
        with patch("hmac.compare_digest", wraps=hmac.compare_digest) as compare:
            with patch.object(pipeline, "compare_digest", compare, create=True):
                released = self.release(receipt, opds_href="books/compass.epub")
            self.assertTrue(compare.called, "Approval must use compare_digest")
        expected_entry = opds.entry_from_book(
            self.spec, self.out, receipt["preflight"], "books/compass.epub"
        )
        self.assertEqual(
            released,
            {
                "stage": "released",
                "epub_sha256": digest,
                "approved_by": "Ada Author",
                "channel_packets": {
                    "kdp_ebook": channels.build_channel_packet(
                        self.spec, self.out, receipt["preflight"], "kdp_ebook"
                    )
                },
                "opds_catalog": opds.build_opds_catalog("Catalog", "opds.json", [expected_entry]),
            },
        )
        self.assertEqual(self.release(receipt, opds_href="books/compass.epub"), released)
        self.assertIsNone(self.release(receipt)["opds_catalog"])

    def test_byte_tampering_invalidates_approval(self):
        receipt = self.proof()
        approval = self.approval(receipt)
        self.out.write_bytes(self.out.read_bytes() + b"\x00")
        with self.assertRaises(ValueError):
            self.release(receipt, approval)

    def test_wrong_approval_or_receipt_digest_is_rejected(self):
        receipt = self.proof()
        wrong = ("0" if receipt["epub_sha256"][0] != "0" else "1") * 64
        with self.assertRaises(ValueError):
            self.release(receipt, pipeline.AuthorProofApproval(wrong, "Ada"))
        forged = dict(receipt, epub_sha256=wrong)
        with self.assertRaises(ValueError):
            self.release(forged, self.approval(receipt))

    def test_failed_preflight_and_truthy_flags_block_release(self):
        self.chapters[0] = publishing.Chapter(
            "arrival", "Arrival", "# Arrival\n\nTODO: resolve editorial marker.\n"
        )
        failed = self.proof()
        self.assertIs(failed["ok"], False)
        self.assertIs(failed["preflight"]["ok"], False)
        self.assertEqual(failed["stage"], "preflight_failed")
        with self.assertRaises(ValueError):
            self.release(failed)
        for key in ("ok", "preflight"):
            for flag in (False, None, 1, "true"):
                receipt = copy.deepcopy(failed)
                receipt.update(ok=True, preflight=dict(failed["preflight"], ok=True))
                if key == "ok":
                    receipt["ok"] = flag
                else:
                    receipt["preflight"]["ok"] = flag
                with self.subTest(key=key, flag=flag), self.assertRaises(ValueError):
                    self.release(receipt)

    def test_duplicate_channels_and_opds_identifiers_are_rejected(self):
        receipt = self.proof()
        for names in (("",), ("kdp_ebook", "kdp_ebook")):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.release(receipt, channels_to_build=names)
        entry = opds.entry_from_book(
            self.spec, self.out, receipt["preflight"], "books/compass.epub"
        )
        for entries in ([entry], [entry, entry]):
            with self.subTest(count=len(entries)), self.assertRaises(ValueError):
                self.release(receipt, opds_href="books/compass.epub", existing_entries=entries)

    def test_ku_guard_blocks_wide_channel_and_public_opds(self):
        self.spec = channels.BookSpec("The Compass", "Ada Author", "en", ku_enrolled=True)
        receipt = self.proof()
        for options in (
            {"channels_to_build": ("wide_ebook",)},
            {"opds_href": "books/compass.epub"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.release(receipt, **options)

    def test_qa_r1_strict_types_unicode_immutability_and_both_compare_digest_calls(self):
        # Non-str approval fields rejected with ValueError; Unicode author accepted
        self.assertEqual(
            pipeline.AuthorProofApproval("a" * 64, "Ren\u00e9e").approved_by, "Ren\u00e9e"
        )
        for bad_sha, bad_by, bad_note in (
            (None, "Ada", ""),
            (b"a" * 64, "Ada", ""),
            ("a" * 64, None, ""),
            ("a" * 64, b"Ada", ""),
            ("a" * 64, "Ada", 123),
        ):
            with self.assertRaises(ValueError):
                pipeline.AuthorProofApproval(bad_sha, bad_by, bad_note)

        receipt = self.proof()
        receipt_before = copy.deepcopy(receipt)
        existing = [opds.OpdsEntry("urn:book:prev", "Prev", "Author", "en", "0" * 64, "prev.epub")]
        existing_before = list(existing)

        # Malformed receipts & non-dict subclasses rejected cleanly with ValueError
        class DictLike:
            def get(self, k, d=None):
                return True if k == "ok" else d

        for bad_rcpt in (
            None,
            [],
            DictLike(),
            {"ok": True, "preflight": DictLike(), "epub_sha256": receipt["epub_sha256"]},
            {"ok": True, "preflight": {"ok": True}},
            {"ok": True, "preflight": {"ok": True}, "epub_sha256": 123},
        ):
            with self.assertRaises(ValueError):
                self.release(bad_rcpt, approval=self.approval(receipt))

        # Invalid channel & OPDS entry types rejected with ValueError
        for bad_ch in ((123,), (b"kdp_ebook",), (["kdp_ebook"],), "kdp_ebook"):
            with self.assertRaises(ValueError):
                self.release(receipt, channels_to_build=bad_ch)
        with self.assertRaises(ValueError):
            self.release(receipt, opds_href="books/c.epub", existing_entries=[{"identifier": 123}])

        # Nested preflight["sha256"] missing, malformed, or from another EPUB rejected before building
        for bad_pf in (
            {"ok": True},
            {"ok": True, "sha256": 123},
            {"ok": True, "sha256": "not-a-digest"},
            {"ok": True, "sha256": "f" * 64},
        ):
            forged = copy.deepcopy(receipt)
            forged["preflight"] = bad_pf
            with self.assertRaises(ValueError):
                self.release(forged, approval=self.approval(receipt))

        # All three digest comparisons call compare_digest (receipt, preflight, approval)
        with patch("sov_pub_kit.pipeline.compare_digest", wraps=hmac.compare_digest) as spy:
            rel = self.release(receipt, opds_href="books/c.epub", existing_entries=existing)
        self.assertEqual(rel["stage"], "released")
        self.assertEqual(spy.call_count, 3)
        live_b = receipt["epub_sha256"].encode("ascii")
        self.assertEqual(spy.call_args_list[0].args, (live_b, live_b))
        self.assertEqual(spy.call_args_list[1].args, (live_b, live_b))
        self.assertEqual(spy.call_args_list[2].args, (live_b, live_b))
        # Release inputs preserved unmodified
        self.assertEqual(receipt, receipt_before)
        self.assertEqual(existing, existing_before)
