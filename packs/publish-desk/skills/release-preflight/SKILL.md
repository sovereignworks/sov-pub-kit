---
name: release-preflight
description: Cross-artifact KDP Release Gate verifying EPUB 3, Cover Studio 300 DPI files, SHA-256 integrity, and interior-to-spine page parity.
---

# Cross-Artifact KDP Release Gate Skill

Before allowing `publish.assemble_release` (Tier-2 confirm-gated):
1. Verify EPUB 3 passes `run_preflight` with zero editorial or XML errors.
2. Verify `sov.cover.package@1` reports `preflight.passed == true`.
3. Re-hash every rendered cover file on disk (`kdp_ebook.jpg`, paperback/hardcover PDFs) against its declared SHA-256.
4. Verify interior `page_count` matches the cover PDF spine width within `0.005"`.
