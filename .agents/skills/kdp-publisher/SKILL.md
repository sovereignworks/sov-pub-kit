---
name: kdp-publisher
description: >-
  Amazon KDP print paperback and ebook production specs: trim sizes, inside gutter
  by page count, spine-width math for white/cream paper, bleed, cover wrap layout,
  barcode safe zone, BISAC/keywords, and physical proof gate. Use when preparing
  books or covers for KDP publishing.
metadata:
  layer: domain-knowledge-pack
  app: publishing
  privacy_tier: public
  verified_at: "2026-12-01"
  expires_at: "2027-06-01"
---

# Amazon KDP Publishing Standard (SovereignWorks Press)

## 1. Interior Trim & Gutter Rules (Verify against KDP Help if expired)
- Standard trade paperback trim: **6.0 × 9.0 in** (non-bleed default; full-bleed adds `+0.125 in` top, bottom, and outside edge ONLY — never inside spine).
- Minimum inside (gutter) margin by page count:
  - `24–150` pages: `>= 0.375 in` (SovereignWorks Press uses **`0.90 in`** for luxury readability).
  - `151–300` pages: `>= 0.500 in` (SovereignWorks Press uses `0.90 in`).
  - `301–500` pages: `>= 0.625 in` (SovereignWorks Press uses `0.95 in`).
  - `501–700` pages: `>= 0.750 in` (SovereignWorks Press uses `1.00 in`).
  - `701–828` pages: `>= 0.875 in` (SovereignWorks Press uses `1.05 in`).
- Outside / top / bottom minimum safe zone: `>= 0.25 in` non-bleed (`0.375 in` bleed); SovereignWorks Press enforces `>= 0.75 in` (`54 pt`) so Poppler `page_cli` passes with `0` margin violations.

## 2. Paperback Spine-Width & Full Cover Wrap Math
- Spine thickness per page (KDP standard black-and-white interior):
  - **White paper:** `pages × 0.002252 in`
  - **Cream paper (preferred for fiction):** `pages × 0.0025 in`
  - **Standard color:** `pages × 0.002347 in`
- Minimum page count for spine text: **`>= 79` pages** (leave spine blank below 79 pages).
- Full wraparound cover PDF dimensions (300 DPI CMYK/RGB):
  - `cover_width = 0.125 + trim_w + spine_w + trim_w + 0.125`
  - `cover_height = 0.125 + trim_h + 0.125`
- Back-cover barcode safe box: bottom-right of back cover, `2.0 × 1.2 in`, `0.25 in` clearance from spine & bottom trim.

## 3. Release Checklist & Physical Proof Gate
1. **Preflight EPUB:** Run `sov_pub_kit` EPUB preflight (`0` broken links, `0` editorial markers, valid OPF/NAV).
2. **Preflight Print PDF:** Compile via `sov_pub_kit.print_pdf`, verify **`0` Typst warnings**, Poppler `page_cli` **`errors == 0`**, and PDF text-layer word-count parity against manuscript.
3. **Physical Proof Gate:** Never mark a print title live for public sale without ordering and visually inspecting a physical proof copy (spine centering, gutter readability, ink density, blank versos).
4. **Metadata & Privacy:** Draft 2–3 accurate BISAC categories, 7 non-stuffed keyword phrases, and verify `privacy_tier = "local_only"` for unpublished manuscripts before release.
