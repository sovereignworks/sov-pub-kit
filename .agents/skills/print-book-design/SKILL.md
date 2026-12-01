---
name: print-book-design
description: >-
  Trade-paperback (6x9 in) print typography, front/back matter, Typst layout rules,
  and KDP/Poppler Page Checker compliance for SovereignWorks Press books.
  Use whenever generating, reviewing, or upgrading print PDFs in sov-pub-kit.
metadata:
  layer: domain-knowledge-pack
  app: publishing
  privacy_tier: public
  verified_at: "2026-11-30"
  expires_at: "2027-06-30"
---

# Print Book Design Standard (SovereignWorks Press)

Follow these non-negotiable bookmaking standards (Bringhurst / Vellum / Chicago Manual of Style / Amazon KDP) for every 6 × 9 inch trade paperback produced by `sov_pub_kit`.

## 1. Never Leak Filenames into Book Headings
- Never render raw file stems such as `01-dagon` or `03 Rats In The Walls`.
- Prefer an explicit `# Heading` (H1) inside the chapter Markdown; strip that H1 from the body so it is not duplicated.
- Otherwise strip leading numeric prefixes (`01-`, `03_`, `03 `) and apply proper English title case (keep short prepositions lowercase unless first word).

## 2. Front Matter Sequence (No Running Headers or Folios)
1. **Half-Title (Page i, Recto):** Centered small-caps title + subtle ornament (`✦`).
2. **Blank Verso (Page ii).**
3. **Full Title Page (Page iii, Recto):** Hairline rule, 24pt display title, fleuron (`— ✦ —`), optional italic subtitle, small-caps author, hairline rule, and press imprint (`SovereignWorks Press`). Must fit cleanly on a single recto page.
4. **Copyright & Edition Note (Page iv, Verso):** 9.5pt, `leading: 0.75em`, `spacing: 1.25em`, provenance & colophon notes.
5. **Contents (Page v, Recto):** Centered small-caps heading, dotted leaders (`repeat([. ])`), and generous entry spacing (`block(above: 0.65em, below: 0.65em)`) so Poppler sees zero vertical bounding-box overlap.

## 3. Body Matter Grid & Fiction Typography
- **Trim:** `6.0in × 9.0in` (`432 × 648 pt`).
- **Typeface:** `("EB Garamond", "Libertinus Serif", "Liberation Serif", "DejaVu Serif", "Georgia")` at `11pt`, oldstyle figures (`number-type: "old-style"`), ligatures enabled, hyphenation enabled.
- **KDP & Poppler-Safe Facing Margins:** `top: 1.12in`, `bottom: 1.05in`, `inside: 0.90in` (gutter), `outside: 0.80in`, `header-ascent: 0.14in`, `footer-descent: 0.14in`. This keeps running headers strictly `>= 54pt` from top, folios strictly `<= 594pt` from top, and hyphenated lines strictly inside the outer safe margin.
- **Fiction Paragraph Rhythm (Typst Pitfall!):** In Typst, `par(spacing: 0pt)` collapses lines together. Set **`leading: 0.74em` AND `spacing: 0.74em`** (11pt on ~15pt for EB Garamond) so consecutive paragraphs have zero extra vertical gap AND zero Poppler glyph-box overlap (`TEXT_OVERLAP`).
- **Indents & Lead-Ins:** `first-line-indent: (amount: 0.24in, all: false)`. Opening paragraphs after chapter starts, subheadings, or scene breaks have `first-line-indent: 0pt` and a 4-word `#smallcaps[...]` lead-in (when > 6 words).
- **Smart Typography:** Convert straight quotes to curly quotes/apostrophes (`“”`, `‘’`), `--`/`---` to `—`, and `...` to `…` before Typst escaping.

## 4. Chapter Openings, Running Heads & Blank Versos
- Every chapter/story opens on a **Recto (odd)** page (`#pagebreak(to: "odd")`) with a ~1.1in drop sink, Roman numeral label (`CHAPTER I` / `STORY I`), `— ✦ —`, 19pt title, and optional italic subtitle.
- Use `#show heading.where(level: 1): it => none` so `#outline()` and page queries work without emitting duplicate hidden PDF text boxes.
- **Alternating Running Headers:** Author name (small caps) on even Verso pages; current chapter title on odd Recto pages, separated from text by a `0.35pt` rule via `stack(dir: ttb, spacing: 4pt, ...)`.
- **Suppression:** Suppress headers on chapter-opening pages. Suppress BOTH headers and footers on intentional blank Verso pages using `<ch-end>` / `<ch-start>` metadata markers (never mutate state conditionally inside `context` around `pagebreak`, which causes convergence oscillation).

## 5. Back Matter
- **Index & Chronology (Recto):** Word-count & page table using live Typst `#context counter(page).at(<ch-N>).first()`, plus a balanced 2-column `grid(columns: (1fr, 1fr), ...)` dotted-leader index (`block(above: 0.35em, below: 0.82em)` per row for zero Poppler overlap).
- **About the Author & Colophon (Recto):** Clean author bio and deterministic build colophon.

## 6. Mandatory Pre-Delivery Verification Gate
Before shipping any PDF or template change:
1. Compile with `typst compile ... --font-path ~/.local/share/fonts` with **0 warnings**.
2. Run `python3 -m sov_pub_kit.page_cli --pdf <file> --out-report <json>` and verify **`errors == 0`** (`ok == true`).
3. Render key pages (`Title`, `Copyright`, `Contents`, `Chapter 1`, `Verso`, `Recto`, `Index`, `Colophon`) with `pdftoppm -png -r 150` and visually inspect them.
