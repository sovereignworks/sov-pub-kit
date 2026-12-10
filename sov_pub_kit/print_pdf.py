import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from sov_pub_kit.channels import BookSpec
from sov_pub_kit.publishing import Chapter

_SPECIALS = frozenset("\\#$*_<>@`[]~")
_FONTS = ("EB Garamond", "Libertinus Serif", "Liberation Serif", "DejaVu Serif", "Georgia")
_FONT_SOURCE = "(" + ", ".join(json.dumps(font) for font in _FONTS) + ")"
_STOP = frozenset(
    "There Their These Those Where Which While After Before Under About Every Never Again Could Would Should Though Through Because Chapter Story".split()
)


def escape_typst(text: str) -> str:
    return "".join("\\" + ch if ch in _SPECIALS else ch for ch in text)


def smart_typography(text: str) -> str:
    text = text.replace("...", "…").replace("---", "—").replace("--", "—")
    text = re.sub(r'(^|[\s(\[{—])"', r"\1“", text)
    text = text.replace('"', "”")
    text = re.sub(r"(?<=\w)'(?=\w)", "’", text)
    text = re.sub(r"(^|[\s(\[{—])'", r"\1‘", text)
    return text.replace("'", "’")


def _esc(text):
    return escape_typst(smart_typography(str(text)))


def clean_chapter_title(raw_title: str, markdown: str = "") -> tuple[str, str]:
    match = re.match(r"\A# ([^\r\n]+)(?:\r?\n|$)", markdown)
    if match:
        return match[1], markdown[match.end() :].lstrip("\r\n")
    title = re.sub(r"^\s*\d+[-_\s]+", "", raw_title).replace("_", " ").replace("-", " ")
    short = frozenset("of the in and to on at by for".split())
    return " ".join(
        word.lower() if i and word.lower() in short else word.capitalize()
        for i, word in enumerate(title.split())
    ), markdown


def _to_roman(n: int) -> str:
    if n < 1:
        raise ValueError("Roman numerals require a positive integer")
    result = []
    for value, glyph in (
        (1000, "M"),
        (900, "CM"),
        (500, "D"),
        (400, "CD"),
        (100, "C"),
        (90, "XC"),
        (50, "L"),
        (40, "XL"),
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    ):
        count, n = divmod(n, value)
        result.append(glyph * count)
    return "".join(result)


def _markdown(chapter):
    return str(getattr(chapter, "markdown", getattr(chapter, "text", "")))


def _chapter_content(chapter):
    markdown = _markdown(chapter)
    if re.match(r"^\s*\d+[-_\s]+", chapter.title) or markdown.startswith("# "):
        return clean_chapter_title(chapter.title, markdown)
    return chapter.title, markdown


def _extract_index_terms(chapters, explicit_terms):
    explicit = tuple(
        dict.fromkeys(str(term).strip() for term in explicit_terms if str(term).strip())
    )
    if explicit:
        return explicit
    counts = Counter(re.findall(r"\b[A-Z][a-z]{4,}\b", "\n".join(_markdown(ch) for ch in chapters)))
    return tuple(
        sorted(term for term, count in counts.items() if count > 1 and term not in _STOP)[:12]
    )


def _validate_trim(trim: tuple[float, float]) -> tuple[float, float]:
    try:
        w, h = trim
    except (TypeError, ValueError) as exc:
        raise ValueError("trim must contain exactly two numbers") from exc
    if any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
        for v in (w, h)
    ):
        raise ValueError("trim values must be finite real numbers")
    if not 4.0 <= w <= 12.0 or not 6.0 <= h <= 14.0:
        raise ValueError("trim out of range")
    return float(w), float(h)


def _front(spec, w, h, subtitle, imprint, copyright_note):
    title, author, publisher = map(_esc, (spec.title, spec.author, imprint))
    lang = (
        re.sub(r"[^A-Za-z-]", "", str(getattr(spec, "language", getattr(spec, "lang", "en"))))
        or "en"
    )
    return [
        f"#set document(title: {json.dumps(str(spec.title))}, author: {json.dumps(str(spec.author))})",
        f"#set page(width: {w}in, height: {h}in, margin: (top: 0.85in, bottom: 0.95in, inside: 0.90in, outside: 0.80in), header: none, footer: none)",
        f'#set text(font: {_FONT_SOURCE}, size: 11pt, number-type: "old-style", ligatures: true, fill: rgb("#161616"), lang: "{lang}")',
        '#let hairline = line(length: 100%, stroke: 0.35pt + rgb("#777777"))',
        "#let ornament = align(center)[— ✦ —]",
        '#let story-state = state("story-title", [])',
        "// Half-Title",
        "#v(2.3in)",
        f"#align(center)[#smallcaps[{title}]\n\n✦]",
        '#pagebreak(to: "odd")',
        "#v(0.75in)",
        f"#align(center)[#hairline\n#v(0.3in)\n#text(size: 24pt)[{title}]\n#v(0.2in)\n#ornament",
        f"#emph[{_esc(subtitle)}]" if subtitle else "",
        f"#v(0.55in)\n#smallcaps[{author}]\n#v(0.85in)\n#hairline\n#v(0.2in)\n#smallcaps[{publisher}]]",
        "#pagebreak()",
        "#v(2.1in)",
        "#block[#set par(leading: 0.75em, spacing: 1.25em)\n#set text(size: 9.5pt)",
        f"{title}\n\n{author}\n\n{publisher}\n\nCollector’s Edition · {_esc(w)} × {_esc(h)} inches.",
        "Set in a Garamond-led serif stack with old-style figures and ligatures. Composed with Typst for a facing-page trade paperback.",
        f"\n\n{_esc(copyright_note)}]" if copyright_note else "]",
        '#pagebreak(to: "odd")',
        "#v(0.90in)",
        "#align(center)[#text(size: 16pt, tracking: 0.14em)[#smallcaps[Contents]]]",
        "#ornament",
        "#show outline.entry: it => block(above: 0.65em, below: 0.65em, it)",
        "#v(0.30in)",
        "#outline(title: none, depth: 1, indent: 0pt)",
    ]


def _body_settings(author):
    return [
        '#pagebreak(to: "odd")',
        "#counter(page).update(1)",
        "#let is-blank-verso(pg) = { let ends = query(<ch-end>).map(m => m.location().page())\nlet starts = query(<ch-start>).map(m => m.location().page())\nends.zip(starts).any(((e, s)) => e < pg and pg < s) }",
        "#set page(margin: (top: 1.12in, bottom: 1.05in, inside: 0.90in, outside: 0.80in), header-ascent: 0.14in, footer-descent: 0.14in,",
        "header: context { let pg = here().page()\nlet opener = query(heading.where(level: 1)).any(h => h.location().page() == pg)\nif not opener and not is-blank-verso(pg) {",
        f'align(center, stack(dir: ttb, spacing: 4pt, text(size: 9.5pt, tracking: 0.14em, fill: rgb("#4a4a4a"), smallcaps(if calc.rem(pg, 2) == 0 [{_esc(author)}] else {{ story-state.get() }})), hairline))',
        "} }, footer: context if not is-blank-verso(here().page()) { align(center, text(size: 11pt, counter(page).display())) })",
        "#set par(justify: true, leading: 0.74em, spacing: 0.74em, first-line-indent: (amount: 0.24in, all: false))",
        "#set text(hyphenate: true)",
        "#show heading: set block(sticky: true)",
        "#show heading.where(level: 1): it => none",
        '#show heading.where(level: 2): it => { v(0.26in, weak: true)\nalign(center)[#text(size: 11.5pt, tracking: 0.08em, weight: "medium")[#smallcaps[#it.body]]]\nv(0.14in, weak: true) }',
    ]


def _recto():
    return ['#metadata("end") <ch-end>', '#pagebreak(to: "odd")', '#metadata("start") <ch-start>']


def _paragraphs(markdown, terms):
    lines, seen, first = [], set(), True
    blocks = re.split(r"\n\s*\n|(?m:^[ \t]*(?=## |---\s*$|\*\*\*\s*$|\* \* \*\s*$))", markdown)
    for block in blocks:
        stripped = block.strip()
        if not stripped:
            continue
        if stripped in ("---", "***", "* * *"):
            lines.extend([r"#align(center)[#v(0.8em) \* \* \* #v(0.8em)]", ""])
            first = True
            continue
        if stripped.startswith("## "):
            heading, _, remainder = stripped.partition("\n")
            lines.extend([f"== {_esc(heading[3:].strip())}", ""])
            first, stripped = True, remainder.strip()
            if not stripped:
                continue
        markers = []
        for term in terms:
            if term not in seen and re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", stripped):
                markers.append(f"#metadata({json.dumps(term)}) <idx>")
                seen.add(term)
        prose, words = _esc(stripped), stripped.split()
        if first and len(words) > 6 and not stripped.startswith(('"', "'", "“", "‘")):
            lead = re.match(r"(?:\S+\s+){3}\S+", stripped).end()
            prose = f"#smallcaps[{_esc(stripped[:lead])}]" + _esc(stripped[lead:])
        prose = "".join(markers) + prose
        lines.extend([f"#par(first-line-indent: 0pt)[{prose}]" if first else prose, ""])
        first = False
    return lines


def _back(chapters, terms, author, about_author):
    lines = _recto() + [
        "#story-state.update([Index & Chronology])",
        "= Index & Chronology",
        "#align(center)[#text(size: 19pt)[Index & Chronology]]",
        "#ornament",
        "#v(0.25in)",
        '#table(columns: (auto, 1fr, auto, auto), inset: 6pt, stroke: (x: none, y: 0.35pt + rgb("#cccccc")), align: (left, left, right, right), table.header([No.], [Title], [Words], [Page]),',
    ]
    for idx, chapter in enumerate(chapters, 1):
        title, markdown = _chapter_content(chapter)
        count = len(re.findall(r"\b\w+\b", markdown))
        lines.append(
            f"[{_to_roman(idx)}], [{_esc(title)}], [{count:,}], [#context counter(page).at(<ch-{idx}>).first()],"
        )
    lines.extend(
        [
            ")",
            "#context { let hits = query(<idx>)\nif hits.len() > 0 [",
            "== Index",
            "#grid(columns: (1fr, 1fr), column-gutter: 0.36in, align: top,",
        ]
    )
    middle = (len(terms) + 1) // 2
    for column in (terms[:middle], terms[middle:]):
        lines.append("[")
        for term in column:
            lines.append(
                f'#context {{ let pages = query(<idx>).filter(m => m.value == {json.dumps(term)}).map(m => counter(page).at(m.location()).first()).dedup().sorted()\nif pages.len() > 0 {{ block(above: 0.35em, below: 0.82em)[#grid(columns: (auto, 1fr, auto), gutter: 0.35em, align: (left, bottom, right), text(size: 10pt, weight: "medium")[{_esc(term)}], box(width: 1fr, repeat(text(size: 9pt, fill: rgb("#aaaaaa"))[. ])), text(size: 10pt, fill: rgb("#333333"))[#pages.map(str).join(", ")])] }} }}'
            )
        lines.append("],")
    lines.extend([")", "] }"])
    lines.extend(
        _recto()
        + [
            "#story-state.update([About the Author & Colophon])",
            "= About the Author & Colophon",
            "#align(center)[#text(size: 19pt)[About the Author & Colophon]]",
            "#ornament",
            "#v(0.25in)",
        ]
    )
    lines.extend(
        _paragraphs(
            about_author
            or f"This Collector’s Edition presents the work of {author} in a carefully composed trade-paperback format.",
            (),
        )
    )
    lines.extend(
        [
            "== Colophon",
            "#block[#set par(leading: 0.78em, spacing: 0.78em, first-line-indent: 0pt)",
            "Composed with Typst using a Garamond-led serif stack, old-style figures, and traditional ligatures. Generous inside margins, quiet running heads, and recto chapter openings support sustained reading.\n\nThe chronology records chapter word counts and opening pages. Index references identify the first matching paragraph in each chapter.]",
        ]
    )
    return lines


def render_typst_source(
    spec: BookSpec,
    chapters: Sequence[Chapter],
    *,
    subtitle="",
    imprint="SovereignWorks Press",
    copyright_note="",
    about_author="",
    index_terms=(),
    chapter_label="Chapter",
) -> str:
    if not chapters:
        raise ValueError("chapters must not be empty")
    w, h = _validate_trim(spec.trim_inches)
    terms = _extract_index_terms(chapters, index_terms)
    lines = _front(spec, w, h, subtitle, imprint, copyright_note) + _body_settings(spec.author)
    for idx, chapter in enumerate(chapters, 1):
        if idx > 1:
            lines.extend(_recto())
        raw_title, markdown = _chapter_content(chapter)
        title, roman = _esc(raw_title), _to_roman(idx)
        lines.extend(
            [
                f"#story-state.update([{title}])",
                f"= {roman}. {title} <ch-{idx}>",
                "#v(1.10in)",
                f"#align(center)[#smallcaps[{_esc(chapter_label)} {roman}]\n#ornament\n#text(size: 19pt)[{title}]",
            ]
        )
        if getattr(chapter, "subtitle", ""):
            lines.append(f"\n#emph[{_esc(chapter.subtitle)}]")
        lines.extend(["]", "#v(0.34in)", ""])
        lines.extend(_paragraphs(markdown, terms))
    lines.extend(_back(chapters, terms, spec.author, about_author))
    return "\n".join(lines).rstrip() + "\n"


def compile_print_pdf(
    spec: BookSpec,
    chapters: Sequence[Chapter],
    out_pdf: Path,
    *,
    typst_bin: str | None = None,
    timeout_s: float = 30.0,
    runner=None,
    font_path: Path | None = None,
    subtitle="",
    imprint="SovereignWorks Press",
    copyright_note="",
    about_author="",
    index_terms=(),
    chapter_label="Chapter",
) -> dict:
    w, h = _validate_trim(spec.trim_inches)
    source = render_typst_source(
        spec,
        chapters,
        subtitle=subtitle,
        imprint=imprint,
        copyright_note=copyright_note,
        about_author=about_author,
        index_terms=index_terms,
        chapter_label=chapter_label,
    )
    exe = typst_bin or shutil.which("typst") or str(Path.home() / ".local" / "bin" / "typst")
    if runner is None and not (Path(exe).is_file() or shutil.which(exe)):
        raise FileNotFoundError("typst binary not found")
    candidates = (Path(__file__).parent / "fonts", Path.home() / ".local" / "share" / "fonts")
    fpath = (
        Path(font_path)
        if font_path is not None
        else next((path for path in candidates if path.is_dir()), None)
    )
    font_args = ["--font-path", str(fpath)] if fpath is not None else []
    if runner is None:
        fonts = subprocess.run(
            [exe, "fonts", *font_args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
        )
        if fonts.returncode:
            raise RuntimeError(f"typst font discovery failed: {(fonts.stderr or '').strip()[:200]}")
        available = {line.strip().casefold() for line in fonts.stdout.splitlines()}
        selected = [font for font in _FONTS if font.casefold() in available]
        if not selected:
            raise RuntimeError(
                "Install EB Garamond or another supported serif font, or supply --font-path"
            )
        source = source.replace(
            _FONT_SOURCE, "(" + ", ".join(json.dumps(font) for font in selected) + ",)", 1
        )
    out_path = Path(out_pdf)
    with tempfile.TemporaryDirectory() as tmp:
        typ_file, tmp_pdf = Path(tmp) / "book.typ", Path(tmp) / "book.pdf"
        typ_file.write_text(source, encoding="utf-8")
        cmd = [exe, "compile", str(typ_file), str(tmp_pdf)]
        cmd.extend(font_args)
        result = (runner or subprocess.run)(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            **({} if runner else {"shell": False}),
        )
        if result.returncode != 0 or re.search(r"\bwarning:", result.stderr or "", re.I):
            raise RuntimeError(
                f"typst compile failed or emitted warnings: {(result.stderr or '').strip()[:500]}"
            )
        raw = tmp_pdf.read_bytes()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
            os.replace(tmp_name, out_path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    return {
        "ok": True,
        "pdf_path": str(out_path),
        "pdf_sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "trim_inches": [w, h],
        "chapters": len(chapters),
    }


def check_pdf_text_parity(
    pdf_path: Path,
    chapters: Sequence[Chapter],
    *,
    min_ratio: float = 0.85,
    pdftotext_bin: str | None = None,
) -> dict:
    exe = pdftotext_bin or shutil.which("pdftotext") or "pdftotext"
    result = subprocess.run(
        [exe, str(Path(pdf_path)), "-"], capture_output=True, text=True, timeout=20, shell=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"pdftotext failed: {(result.stderr or '').strip()[:200]}")
    source = "\n".join(_markdown(chapter) for chapter in chapters)
    source = re.sub(r"(?m)^\s*#{1,6}\s+", "", source)
    source = re.sub(r"(?m)^\s*(?:-{3,}|\*{3,}|\* \* \*)\s*$", "", source)
    pdf_text = (result.stdout or "").replace("-\n", "")
    src_words = {word for word in re.findall(r"[a-z0-9]+", source.lower()) if len(word) > 2}
    pdf_words = {word for word in re.findall(r"[a-z0-9]+", pdf_text.lower()) if len(word) > 2}
    token_recall = len(src_words & pdf_words) / max(1, len(src_words))
    return {
        "ok": bool(token_recall >= min_ratio and pdf_words),
        "source_words": len(src_words),
        "pdf_words": len(pdf_words),
        "token_recall": token_recall,
        "min_ratio": min_ratio,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile a Collector’s Edition print PDF with Typst"
    )
    for name in ("title", "author"):
        parser.add_argument("--" + name, required=True)
    for name, default in (
        ("language", "en"),
        ("trim", "6.0x9.0"),
        ("typst-bin", None),
        ("subtitle", ""),
        ("imprint", "SovereignWorks Press"),
        ("chapter-label", "Chapter"),
        ("about-author", ""),
        ("copyright-note", ""),
    ):
        parser.add_argument("--" + name, default=default)
    parser.add_argument("--chapter", type=Path, action="append", required=True)
    parser.add_argument("--out-pdf", type=Path, required=True)
    parser.add_argument("--font-path", type=Path)
    parser.add_argument("--index-term", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        trim = _validate_trim(tuple(float(part) for part in args.trim.lower().split("x")))
    except ValueError as exc:
        parser.error(f"--trim must look like 6.0x9.0: {exc}")
    spec = BookSpec(title=args.title, author=args.author, language=args.language, trim_inches=trim)
    chapters = []
    for path in args.chapter:
        title, markdown = clean_chapter_title(path.stem, path.read_text(encoding="utf-8"))
        chapters.append(Chapter(chapter_id=path.stem, title=title, markdown=markdown))
    options = {
        name: getattr(args, name)
        for name in (
            "typst_bin",
            "font_path",
            "subtitle",
            "imprint",
            "chapter_label",
            "about_author",
            "copyright_note",
        )
    }
    print(
        json.dumps(
            compile_print_pdf(spec, chapters, args.out_pdf, index_terms=args.index_term, **options)
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
