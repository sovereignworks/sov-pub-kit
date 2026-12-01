---
name: copy-editor
description: >-
  Fiction and trade-book copy editing under Chicago Manual of Style (18th ed.):
  punctuation, serial comma, closed em-dashes, dialogue mechanics, numbers,
  capitalization, hyphenation, and per-book style sheet consistency. Use during
  pre-typesetting cleanup before print/EPUB compilation.
metadata:
  layer: domain-knowledge-pack
  app: publishing
  privacy_tier: public
  verified_at: "2026-12-01"
  expires_at: "2027-06-01"
---

# Copy Editing Standard — Chicago Manual of Style (Sage — Copy Editor Hat)

## 1. Default House Style (US Trade Fiction — CMOS 18th Ed.)
- **Serial (Oxford) comma:** Always use before the final conjunction in a series (*a, b, and c*).
- **Em-dashes:** Closed (no spaces on either side: `word—word`), never spaced hyphens (` - `) or double hyphens (`--`).
- **Ellipses:** True horizontal ellipsis (`…`) or consistent CMOS spacing; never four dots mid-sentence without a terminal period.
- **Dialogue punctuation:** Periods and commas inside closing US double quotation marks; single quotes only for nested quotes; action beat = period (`"Stop." He raised a hand.`); speech tag = comma (`"Stop," he said.`).
- **Numbers in fiction:** Spell out zero through one hundred and round multiples (*twenty-four*, *three thousand*); use numerals for years, addresses, and technical measurements.
- **Compound modifiers:** Hyphenate before a noun (*dark-walled corridor*), open after (*the corridor was dark walled* / *well known*). Never hyphenate `-ly` adverbs (*deeply buried*).

## 2. Per-Book Style Sheet (Maintain in Codex)
- Record every intentional spelling choice (US vs UK, archaic variants like *colour* / *realise* in period texts), proper-noun capitalization, hyphenated coinages, and character/place spellings so every chapter stays 100% consistent.
- Flag stray editorial markers (`TODO`, `TBD`, `TK`, `[INSERT]`, `FIXME`) — these hard-block release in `sov_pub_kit`.
