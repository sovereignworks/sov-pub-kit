---
name: kdp-print-interior
description: KDP interior layout calculation and exact page-count handoff back to Book Cover Studio (sov-cover) for spine sizing.
---

# KDP Print Interior Skill

- Generate deterministic Typst print interior layouts using the book's `trim_size`, mirrored KDP gutter margins, and chapter drop spacing.
- Measure exact interior `page_count` (clamped to valid KDP print ranges) and emit an updated `sov.book.brief@1` so `sov-cover` computes the exact spine width (`white: 0.002252"/pg`, `cream: 0.0025"/pg`).
