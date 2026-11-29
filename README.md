# sov-pub-kit

Simplified, 100% Linux, zero-dependency Python 3.11+ **Publishing SOV-APP**, built and verified through the **SovWorks** (`sovereignworks/sov-factory`) multi-model delivery spine.

## Capabilities

1. **Approved Corrections & Balance Accounting (`apply_corrections_and_balance`)** — deterministically applies only `approved=True` corrections, skips reverted edits, strips chapter-edge scene breaks, and flags unexplained voice drift.
2. **Valid EPUB3 Packager (`build_epub3`)** — generates a spec-compliant EPUB3 `.epub` (uncompressed `mimetype` first entry, `META-INF/container.xml`, `OEBPS/content.opf`, `OEBPS/toc.xhtml`, XHTML-escaped chapters with `<hr role="separator" />` and internal links) with an exact SHA-256 receipt.
3. **Release Preflight Gate (`run_preflight`)** — blocks release on unresolved editorial markers, broken internal links, malformed XML/ZIP, unexplained balance deltas, or Kindle Unlimited / wide-channel conflicts, while binding release approval to the exact `.epub` SHA-256.

## Quickstart

```bash
python3 -W error -m unittest discover -s tests -v
```

## License

MIT
