"""Locked oracle tests for sov_pub_kit.page_checker (deterministic layout + local VLM queue)."""

from __future__ import annotations

import copy
import math
import unittest
from dataclasses import FrozenInstanceError

from sov_pub_kit import page_checker as pc


def _line(
    text: str = "Body text line.",
    x0: float = 60.0,
    y0: float = 72.0,
    x1: float = 360.0,
    y1: float = 86.0,
    font_size_pt: float = 11.0,
    is_heading: bool = False,
    paragraph_index: int | None = None,
    paragraph_line_count: int | None = None,
    line_in_paragraph: int | None = None,
) -> pc.PageLine:
    return pc.PageLine(
        text=text,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        font_size_pt=font_size_pt,
        is_heading=is_heading,
        paragraph_index=paragraph_index,
        paragraph_line_count=paragraph_line_count,
        line_in_paragraph=line_in_paragraph,
    )


def _page(
    page_num: int = 1,
    lines: tuple[pc.PageLine, ...] | None = None,
    images: tuple[pc.PageImage, ...] = (),
    is_blank: bool = False,
    chapter_start: bool = False,
) -> pc.PageGeometry:
    # 6x9 inch trade paperback = 432 x 648 pt; inside gutter 54pt, outside 36pt, top/bottom 54pt
    # Recto (odd): safe X = [54, 396]; Verso (even): safe X = [36, 378]; safe Y = [54, 594]
    return pc.PageGeometry(
        page_num=page_num,
        trim_width_pt=432.0,
        trim_height_pt=648.0,
        margin_top_pt=54.0,
        margin_bottom_pt=54.0,
        margin_inside_pt=54.0,
        margin_outside_pt=36.0,
        lines=(_line(),) if lines is None else lines,
        images=images,
        is_blank=is_blank,
        chapter_start=chapter_start,
    )


class PageCheckerLockedTests(unittest.TestCase):
    def test_dataclasses_frozen_and_validation(self) -> None:
        ln = _line()
        with self.assertRaises(FrozenInstanceError):
            ln.text = "mutated"  # type: ignore[misc]
        img = pc.PageImage("fig1", 60.0, 100.0, 260.0, 300.0, dpi=300.0)
        with self.assertRaises(FrozenInstanceError):
            img.dpi = 72.0  # type: ignore[misc]
        pg = _page()
        with self.assertRaises(FrozenInstanceError):
            pg.page_num = 2  # type: ignore[misc]

        for bad_kw in (
            {"x0": 100.0, "x1": 100.0},
            {"x0": 120.0, "x1": 100.0},
            {"y0": math.nan, "y1": 20.0},
            {"font_size_pt": 0.0},
            {"font_size_pt": -2.0},
            {"font_size_pt": True},
        ):
            with self.assertRaises(ValueError):
                _line(**bad_kw)

        for bad_img in (
            (" ", 10.0, 10.0, 50.0, 50.0, 300.0),
            ("fig1", 50.0, 10.0, 50.0, 50.0, 300.0),
            ("fig1", 10.0, 10.0, 50.0, 50.0, 0.0),
            ("fig1", 10.0, 10.0, 50.0, 50.0, math.inf),
        ):
            with self.assertRaises(ValueError):
                pc.PageImage(*bad_img)

        with self.assertRaises(ValueError):
            pc.PageGeometry(0, 432.0, 648.0, 54.0, 54.0, 54.0, 36.0, ())
        with self.assertRaises(ValueError):
            pc.PageGeometry(True, 432.0, 648.0, 54.0, 54.0, 54.0, 36.0, ())  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            pc.PageGeometry(1, 100.0, 648.0, 54.0, 54.0, 60.0, 50.0, ())  # margins >= width

    def test_recto_verso_gutter_margins_and_bleed_images(self) -> None:
        # Recto (page 1): safe X = [54, 396]. Line at [38, 360] violates inside gutter!
        recto_bad = _page(1, lines=(_line(x0=38.0, x1=360.0),))
        codes_r = [f.code for f in pc.check_page(recto_bad)]
        self.assertIn("MARGIN_VIOLATION", codes_r)

        # Verso (page 2): safe X = [36, 378]. Line at [38, 360] is SAFE; line at [60, 390] violates inside gutter!
        verso_ok = _page(2, lines=(_line(x0=38.0, x1=360.0),))
        self.assertEqual(pc.check_page(verso_ok), [])
        verso_bad = _page(2, lines=(_line(x0=60.0, x1=390.0),))
        self.assertIn("MARGIN_VIOLATION", [f.code for f in pc.check_page(verso_bad)])

        # Full-bleed image allowed outside margin only when bleed_allowed=True
        bleed_img = pc.PageImage("cover-art", 0.0, 0.0, 432.0, 648.0, dpi=300.0, bleed_allowed=True)
        self.assertEqual(pc.check_page(_page(1, lines=(), images=(bleed_img,))), [])
        non_bleed = pc.PageImage(
            "inline-fig", 0.0, 0.0, 432.0, 648.0, dpi=300.0, bleed_allowed=False
        )
        self.assertIn(
            "MARGIN_VIOLATION",
            [f.code for f in pc.check_page(_page(1, lines=(), images=(non_bleed,)))],
        )

    def test_overlap_dpi_tiny_font_widow_orphan_heading_and_markers(self) -> None:
        l1 = _line(
            "Last line of previous paragraph.",
            y0=72.0,
            y1=86.0,
            paragraph_index=1,
            paragraph_line_count=4,
            line_in_paragraph=4,
        )
        l2 = _line(
            "Overlapping TODO draft line", x0=60.0, y0=80.0, x1=300.0, y1=94.0, font_size_pt=6.5
        )
        l3 = _line("Chapter 2 Heading", y0=550.0, y1=568.0, is_heading=True)
        low_img = pc.PageImage("fig-low", 60.0, 200.0, 260.0, 350.0, dpi=144.0)
        pg = _page(1, lines=(l1, l2, l3), images=(low_img,))
        findings = pc.check_page(pg)
        codes = {f.code for f in findings}
        self.assertTrue(
            {
                "WIDOW_LINE",
                "TEXT_OVERLAP",
                "TINY_FONT",
                "EDITORIAL_MARKER",
                "HEADING_ORPHAN",
                "LOW_IMAGE_DPI",
            }
            <= codes
        )

        # First line of a multi-line paragraph stranded at bottom -> ORPHAN_LINE
        orphan_pg = _page(
            1,
            lines=(
                _line("Normal line", y0=72.0, y1=86.0),
                _line(
                    "First line of new paragraph",
                    y0=560.0,
                    y1=574.0,
                    paragraph_index=5,
                    paragraph_line_count=3,
                    line_in_paragraph=1,
                ),
            ),
        )
        self.assertIn("ORPHAN_LINE", {f.code for f in pc.check_page(orphan_pg)})

    def test_blank_page_rules_and_book_sequence_and_local_vlm_queue(self) -> None:
        # Valid blank verso (page 2) immediately before recto chapter_start (page 3)
        p1 = _page(1)
        p2_blank_ok = _page(2, lines=(), is_blank=True)
        p3_ch = _page(3, chapter_start=True)
        p4_blank_bad = _page(4, lines=(), is_blank=True)
        p5 = _page(5)
        pages = [p1, p2_blank_ok, p3_ch, p4_blank_bad, p5]
        before = copy.deepcopy(pages)

        rep = pc.check_book_pages(pages)
        self.assertEqual(pages, before)
        self.assertEqual(rep["page_count"], 5)
        self.assertTrue(rep["ok"])  # warnings do not fail ok; only errors do
        blank_pages = [
            f["page_num"] for f in rep["findings"] if f["code"] == "UNEXPECTED_BLANK_PAGE"
        ]
        self.assertEqual(blank_pages, [4])
        self.assertEqual(rep["vlm_queue_pages"], [4])
        self.assertEqual(len(rep["report_sha256"]), 64)
        # Deterministic hash
        self.assertEqual(rep["report_sha256"], pc.check_book_pages(pages)["report_sha256"])

        # Sequence gap fails ok
        bad_seq = pc.check_book_pages([_page(1), _page(3)])
        self.assertFalse(bad_seq["ok"])
        self.assertIn("PAGE_SEQUENCE_GAP", {f["code"] for f in bad_seq["findings"]})

    def test_vlm_dispatch_is_local_only_and_capped(self) -> None:
        # Build 40 flagged pages, ensure dispatch caps at max_vlm_pages and refuses non-local backends
        flagged_pages = [
            _page(i, lines=(_line(f"Page {i} has TODO marker"),)) for i in range(1, 41)
        ]
        rep = pc.check_book_pages(flagged_pages)
        self.assertFalse(rep["ok"])
        dispatch = pc.summarize_vlm_dispatch(rep, backend="local_qwen3_vl_32b", max_vlm_pages=10)
        self.assertEqual(dispatch["backend"], "local_qwen3_vl_32b")
        self.assertEqual(dispatch["selected_pages"], list(range(1, 11)))
        self.assertEqual(dispatch["deferred_count"], 30)
        self.assertEqual(dispatch["report_sha256"], rep["report_sha256"])

        for forbidden_backend in ("gemini", "antigravity", "claude", "openai", "cloud_vlm", ""):
            with self.assertRaises(ValueError):
                pc.summarize_vlm_dispatch(rep, backend=forbidden_backend)
        with self.assertRaises(ValueError):
            pc.summarize_vlm_dispatch(rep, max_vlm_pages=0)

    def test_qa_r1_negative_margins_strict_bools_paragraph_meta_and_dispatch_ids(self) -> None:
        for kw in (
            {"margin_top_pt": -1.0},
            {"margin_bottom_pt": -1.0},
            {"margin_inside_pt": -5.0},
            {"margin_outside_pt": -20.0},
        ):
            base = dict(
                page_num=1,
                trim_width_pt=432.0,
                trim_height_pt=648.0,
                margin_top_pt=54.0,
                margin_bottom_pt=54.0,
                margin_inside_pt=54.0,
                margin_outside_pt=36.0,
            )
            base.update(kw)
            with self.assertRaises(ValueError):
                pc.PageGeometry(**base)

        with self.assertRaises(ValueError):
            pc.PageImage("fig1", 60.0, 100.0, 200.0, 200.0, 300.0, bleed_allowed="false")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            _line(is_heading="false")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            pc.PageGeometry(1, 432.0, 648.0, 54.0, 54.0, 54.0, 36.0, (), (), is_blank="false")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            pc.PageGeometry(1, 432.0, 648.0, 54.0, 54.0, 54.0, 36.0, (), (), chapter_start="false")  # type: ignore[arg-type]

        for bad_meta in (
            {"paragraph_index": True},
            {"paragraph_index": -1},
            {"paragraph_line_count": True},
            {"paragraph_line_count": 0},
            {"paragraph_line_count": math.nan},
            {"paragraph_line_count": "3"},
            {"line_in_paragraph": True},
            {"line_in_paragraph": 0},
            {"paragraph_line_count": 2, "line_in_paragraph": 3},
        ):
            with self.assertRaises(ValueError):
                _line(**bad_meta)  # type: ignore[arg-type]

        rep = pc.check_book_pages([_page(1)])
        for bad_q in ([True], [1.9], [0], [-2], ["1"], "not-a-list"):
            bad_rep = dict(rep, vlm_queue_pages=bad_q)
            with self.assertRaises(ValueError):
                pc.summarize_vlm_dispatch(bad_rep)
        with self.assertRaises(ValueError):
            pc.summarize_vlm_dispatch(dict(rep, report_sha256="not-hex"))
        with self.assertRaises(ValueError):
            pc.summarize_vlm_dispatch(rep, backend="local_")


if __name__ == "__main__":
    unittest.main()
