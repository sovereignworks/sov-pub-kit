---
name: epub3-packaging
description: Spec-compliant EPUB 3 assembly and editorial balance validation from sov.book.brief@1 and manuscript chapters.
---

# EPUB 3 Packaging Skill

- Always write `mimetype` uncompressed as the first ZIP entry (`application/epub+zip`).
- Include valid `META-INF/container.xml`, `OEBPS/content.opf`, `OEBPS/toc.xhtml`, and XHTML-escaped chapter files.
- Bind every compiled `.epub` to its exact SHA-256 checksum and reject unresolved editorial markers before release.
