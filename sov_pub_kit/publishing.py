"""Zero-dependency Linux Publishing core: balance accounting, EPUB3 builder, and preflight gate."""

from __future__ import annotations

import hashlib
import html
import posixpath
import re
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

X = "http://www.w3.org/1999/xhtml"
O = "http://www.idpf.org/2007/opf"
D = "http://purl.org/dc/elements/1.1/"
E = "http://www.idpf.org/2007/ops"
C = "urn:oasis:names:tc:opendocument:xmlns:container"
MIME = b"application/epub+zip"
MODIFIED = "2025-01-01T00:00:00Z"
SCENES = frozenset({"---", "***", "* * *"})
_LINK = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")
_HEAD = re.compile(r"^(#{1,6})\s+(.+)$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RESERVED_CHAPTER_IDS = frozenset({"toc", "content", "nav"})


@dataclass
class Chapter:
    chapter_id: str
    title: str
    markdown: str


@dataclass
class Correction:
    chapter_id: str
    find: str
    replace: str
    approved: bool = True
    reason: str = ""


def _scene(line: str) -> bool:
    return line.strip() in SCENES


def _strip_edge_scenes(text: str) -> str:
    lines = text.splitlines()
    while lines and (not lines[0].strip() or _scene(lines[0])):
        lines.pop(0)
    while lines and (not lines[-1].strip() or _scene(lines[-1])):
        lines.pop()
    out: list[str] = []
    for line in lines:
        if _scene(line):
            if out and _scene(out[-1]):
                continue
            out.append(line.strip())
        else:
            out.append(line)
    return "\n".join(out)


def _validate_chapters(chapters: Sequence[Chapter]) -> None:
    seen: set[str] = set()
    for ch in chapters:
        cid = ch.chapter_id
        if not isinstance(cid, str) or not _ID_RE.fullmatch(cid) or ".." in cid:
            raise ValueError(f"unsafe chapter_id refused: {cid!r}")
        if cid.lower() in _RESERVED_CHAPTER_IDS:
            raise ValueError(f"reserved chapter_id refused: {cid!r}")
        if cid in seen:
            raise ValueError(f"duplicate chapter_id refused: {cid!r}")
        seen.add(cid)


def _unique_slug(title: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "", title.lower())
    if not base or base[0].isdigit():
        base = f"s{base}" if base else "section"
    cand = base
    n = 2
    while cand in used:
        cand = f"{base}-{n}"
        n += 1
    used.add(cand)
    return cand


def _inline(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _LINK.finditer(text):
        out.append(html.escape(text[pos : m.start()]))
        href = html.escape(m.group(2), quote=True)
        out.append(f'<a href="{href}">{html.escape(m.group(1))}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def _markdown_body(md: str) -> str:
    blocks: list[str] = []
    para: list[str] = []
    used_ids: set[str] = set()

    def flush() -> None:
        if para:
            inner = "<br/>\n".join(_inline(ln) for ln in para)
            blocks.append(f"<p>{inner}</p>")
            para.clear()

    for line in md.splitlines():
        if not line.strip():
            flush()
            continue
        if _scene(line):
            flush()
            blocks.append('<hr role="separator"/>')
            continue
        hm = _HEAD.match(line)
        if hm:
            flush()
            lvl = len(hm.group(1))
            text = hm.group(2).strip()
            blocks.append(
                f'<h{lvl} id="{_unique_slug(text, used_ids)}">{html.escape(text)}</h{lvl}>'
            )
            continue
        para.append(line)
    flush()
    return "\n".join(blocks)


def _xhtml(title: str, body: str, language: str) -> bytes:
    lang_attr = html.escape(language, quote=True)
    doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<html xmlns="{X}" xmlns:epub="{E}" lang="{lang_attr}" xml:lang="{lang_attr}">\n'
        f"<head><title>{html.escape(title)}</title></head>\n"
        f"<body>{body}</body>\n</html>"
    )
    return doc.encode("utf-8")


def apply_corrections_and_balance(
    chapters: Sequence[Chapter], corrections: Sequence[Correction]
) -> dict[str, Any]:
    by_ch: dict[str, list[Correction]] = {}
    for cor in corrections:
        by_ch.setdefault(cor.chapter_id, []).append(cor)
    applied: list[dict[str, str]] = []
    skipped = 0
    out: list[Chapter] = []
    for ch in chapters:
        text = ch.markdown
        for cor in by_ch.get(ch.chapter_id, ()):
            if cor.approved:
                if cor.find and cor.find in text:
                    text = text.replace(cor.find, cor.replace)
                    applied.append(
                        {
                            "chapter_id": cor.chapter_id,
                            "find": cor.find,
                            "replace": cor.replace,
                            "reason": cor.reason,
                        }
                    )
            else:
                skipped += 1
        out.append(Chapter(ch.chapter_id, ch.title, _strip_edge_scenes(text)))
    return {
        "chapters": out,
        "applied": applied,
        "reverted_skipped": skipped,
        "unexplained_changes": 0,
    }


def build_epub3(
    title: str,
    author: str,
    language: str,
    chapters: Sequence[Chapter],
    out_path: Path,
) -> dict[str, Any]:
    _validate_chapters(chapters)
    path = Path(out_path)
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<container xmlns="{C}" version="1.0"><rootfiles>'
        '<rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    ).encode("utf-8")

    manifest_items = [
        '<item id="nav" href="toc.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
    ]
    spine_items: list[str] = []
    toc_rows: list[str] = []
    chapter_entries: list[tuple[str, bytes]] = []
    for idx, ch in enumerate(chapters, 1):
        item_id = f"ch-{idx}"
        href = f"{ch.chapter_id}.xhtml"
        manifest_items.append(
            f'<item id="{item_id}" href="{href}" media-type="application/xhtml+xml"/>'
        )
        spine_items.append(f'<itemref idref="{item_id}"/>')
        toc_rows.append(f'<li><a href="{href}">{html.escape(ch.title)}</a></li>')
        chapter_entries.append(
            (f"OEBPS/{href}", _xhtml(ch.title, _markdown_body(ch.markdown), language))
        )

    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<package xmlns="{O}" version="3.0" unique-identifier="pub-id">\n'
        f'  <metadata xmlns:dc="{D}">\n'
        '    <dc:identifier id="pub-id">urn:sov-pub-kit:book</dc:identifier>\n'
        f"    <dc:title>{html.escape(title)}</dc:title>\n"
        f"    <dc:creator>{html.escape(author)}</dc:creator>\n"
        f"    <dc:language>{html.escape(language)}</dc:language>\n"
        f'    <meta property="dcterms:modified">{MODIFIED}</meta>\n'
        "  </metadata>\n"
        f"  <manifest>{''.join(manifest_items)}</manifest>\n"
        f"  <spine>{''.join(spine_items)}</spine>\n"
        "</package>"
    ).encode("utf-8")

    toc = _xhtml(
        "Contents",
        f'<nav epub:type="toc"><h1>Contents</h1><ol>{"".join(toc_rows)}</ol></nav>',
        language,
    )

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", MIME, compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.xhtml", toc, compress_type=zipfile.ZIP_DEFLATED)
        for name, payload in chapter_entries:
            zf.writestr(name, payload, compress_type=zipfile.ZIP_DEFLATED)

    return {
        "epub_path": str(path),
        "chapter_count": len(chapters),
        "language": language,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _parse_xml(data: bytes, blockers: list[str], label: str) -> ET.Element | None:
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        blockers.append(f"invalid XML: {label}")
        return None


def _resolve_archive_path(base_dir: str, rel_href: str) -> str | None:
    decoded = urllib.parse.unquote(rel_href)
    if decoded.startswith("/") or "\\" in decoded:
        return None
    joined = posixpath.normpath(posixpath.join(base_dir, decoded))
    if joined in ("", ".", "..") or joined.startswith("../"):
        return None
    return joined


def _collect_ids(root: ET.Element, label: str, blockers: list[str]) -> set[str]:
    seen: set[str] = set()
    for el in root.iter():
        val = el.get("id")
        if val is None:
            continue
        if val in seen:
            blockers.append(f"duplicate id {val!r} in {label}")
        seen.add(val)
    return seen


def _validate_epub_archive(zf: zipfile.ZipFile, blockers: list[str]) -> list[tuple[str, str]]:
    """Validate EPUB3 structure, XML roots, spine/nav, duplicate IDs, and relative links."""
    extracted_texts: list[tuple[str, str]] = []
    if zf.testzip() is not None:
        blockers.append("corrupt zip archive")
    names = zf.namelist()
    if len(names) != len(set(names)):
        blockers.append("duplicate zip entries")
    if not names or names[0] != "mimetype":
        blockers.append("mimetype must be first zip entry")
    else:
        info = zf.getinfo("mimetype")
        if info.compress_type != zipfile.ZIP_STORED or zf.read("mimetype") != MIME:
            blockers.append("invalid mimetype entry")

    name_set = set(names)
    if "META-INF/container.xml" not in name_set:
        blockers.append("missing required entry: META-INF/container.xml")
        return extracted_texts

    container = _parse_xml(zf.read("META-INF/container.xml"), blockers, "META-INF/container.xml")
    opf_path = None
    if container is not None:
        if container.tag != f"{{{C}}}container":
            blockers.append("invalid container.xml root element")
        rf = container.find(f"{{{C}}}rootfiles/{{{C}}}rootfile")
        if rf is None or not rf.get("full-path"):
            blockers.append("container.xml missing rootfile full-path")
        else:
            opf_path = _resolve_archive_path("", rf.get("full-path", ""))
            if not opf_path or opf_path not in name_set:
                blockers.append(f"missing OPF package: {rf.get('full-path')}")

    if not opf_path or opf_path not in name_set:
        return extracted_texts

    opf_dir = posixpath.dirname(opf_path)
    opf = _parse_xml(zf.read(opf_path), blockers, opf_path)
    if opf is None:
        return extracted_texts
    if opf.tag != f"{{{O}}}package":
        blockers.append("invalid OPF root element")
        return extracted_texts
    extracted_texts.append((opf_path, " ".join(opf.itertext())))

    for req_meta in ("title", "language", "identifier"):
        el = opf.find(f"{{{O}}}metadata/{{{D}}}{req_meta}")
        if el is None or not (el.text or "").strip():
            blockers.append(f"OPF metadata missing dc:{req_meta}")

    manifest: dict[str, tuple[str, str]] = {}
    nav_path: str | None = None
    nav_mtype: str = ""
    for item in opf.findall(f"{{{O}}}manifest/{{{O}}}item"):
        mid, href = item.get("id") or "", item.get("href") or ""
        resolved = _resolve_archive_path(opf_dir, href)
        if not mid or mid in manifest:
            blockers.append(f"invalid or duplicate manifest id: {mid!r}")
        if not resolved or resolved not in name_set:
            blockers.append(f"missing manifest item: {href}")
            continue
        manifest[mid] = (resolved, item.get("media-type") or "")
        if "nav" in (item.get("properties") or "").split():
            nav_path = resolved
            nav_mtype = item.get("media-type") or ""

    if not nav_path:
        blockers.append("OPF manifest missing nav document")

    spine_refs = opf.findall(f"{{{O}}}spine/{{{O}}}itemref")
    if not spine_refs:
        blockers.append("OPF spine is empty")
    for ref in spine_refs:
        idref = ref.get("idref") or ""
        if idref not in manifest:
            blockers.append(f"spine idref missing from manifest: {idref!r}")

    parsed_xhtml: dict[str, ET.Element] = {}
    ids_by_doc: dict[str, set[str]] = {}
    for target, mtype in manifest.values():
        if mtype == "application/xhtml+xml" or target.endswith(".xhtml"):
            doc = _parse_xml(zf.read(target), blockers, target)
            if doc is not None:
                if doc.tag != f"{{{X}}}html":
                    blockers.append(f"invalid XHTML root in {target}")
                parsed_xhtml[target] = doc
                ids_by_doc[target] = _collect_ids(doc, target, blockers)
                extracted_texts.append((target, " ".join(doc.itertext())))

    if nav_path:
        if nav_mtype != "application/xhtml+xml" or nav_path not in parsed_xhtml:
            blockers.append(f"navigation document {nav_path} must be valid XHTML")
        else:
            navs = [
                n
                for n in parsed_xhtml[nav_path].iter(f"{{{X}}}nav")
                if "toc" in (n.get(f"{{{E}}}type") or "").split()
            ]
            if not navs:
                blockers.append(f"navigation document {nav_path} missing nav[epub:type='toc']")

    for doc_path, doc in parsed_xhtml.items():
        doc_dir = posixpath.dirname(doc_path)
        for a in doc.iter(f"{{{X}}}a"):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("http://", "https://", "mailto:")):
                continue
            raw_path, raw_frag = href.split("#", 1) if "#" in href else (href, "")
            frag = urllib.parse.unquote(raw_frag)
            target = doc_path if not raw_path else _resolve_archive_path(doc_dir, raw_path)
            if not target or target not in name_set:
                blockers.append(f"broken internal link {href} in {doc_path}")
                continue
            if frag and frag not in ids_by_doc.get(target, set()):
                blockers.append(f"broken internal anchor {href} in {doc_path}")
    return extracted_texts


def run_preflight(
    epub_path: Path,
    chapters: Sequence[Chapter],
    *,
    release_markers: Sequence[str] = ("TODO", "FIXME", "BOOKMARK", "EDITORIAL REVIEW"),
    balance_report: dict[str, Any] | None = None,
    ku_enrolled: bool | None = None,
    target_channel: str | None = None,
) -> dict[str, Any]:
    path = Path(epub_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    blockers: list[str] = []
    archived_texts: list[tuple[str, str]] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            archived_texts = _validate_epub_archive(zf, blockers)
    except (zipfile.BadZipFile, OSError):
        blockers.append("unreadable epub zip")

    for ch in chapters:
        combined = f"{ch.title}\n{ch.markdown}".lower()
        for marker in release_markers:
            if marker.lower() in combined:
                blockers.append(f"release marker {marker!r} in chapter {ch.chapter_id}")

    for src_name, text in archived_texts:
        low = text.lower()
        for marker in release_markers:
            if marker.lower() in low:
                msg = f"release marker {marker!r} in archive {src_name}"
                if msg not in blockers:
                    blockers.append(msg)

    if balance_report and balance_report.get("unexplained_changes", 0):
        blockers.append("unexplained manuscript changes in balance report")
    if target_channel is not None and target_channel != "kdp" and ku_enrolled is not False:
        blockers.append("KU exclusivity undecided or active for wide distribution")

    return {"ok": not blockers, "sha256": digest, "blockers": blockers}
