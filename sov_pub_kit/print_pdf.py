import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from sov_pub_kit.channels import BookSpec
from sov_pub_kit.publishing import Chapter

_SPECIALS = frozenset("\\#$*_<>@`[]~")


def escape_typst(text: str) -> str:
    return "".join("\\" + ch if ch in _SPECIALS else ch for ch in text)


def _validate_trim(trim: tuple[float, float]) -> tuple[float, float]:
    try:
        w, h = trim
    except (TypeError, ValueError) as exc:
        raise ValueError("trim must contain exactly two numbers") from exc
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (w, h)):
        raise ValueError("trim values must be finite real numbers")
    if not 4.0 <= w <= 12.0 or not 6.0 <= h <= 14.0:
        raise ValueError("trim out of range")
    return float(w), float(h)


def render_typst_source(spec: BookSpec, chapters: Sequence[Chapter]) -> str:
    if not chapters:
        raise ValueError("chapters must not be empty")
    w, h = _validate_trim(spec.trim_inches)
    raw_lang = getattr(spec, "language", getattr(spec, "lang", "en"))
    safe_lang = re.sub(r"[^A-Za-z-]", "", str(raw_lang)) or "en"
    lines = [
        f"#set page(width: {w}in, height: {h}in, margin: (top: 0.85in, bottom: 1.05in, inside: 0.85in, outside: 0.85in), footer-descent: 0.15in, footer: context if counter(page).get().first() > 1 [ #align(center)[#text(size: 11pt)[#counter(page).display()]] ])",
        f'#set text(font: ("Liberation Serif", "DejaVu Serif", "Georgia"), size: 10.5pt, lang: "{safe_lang}")',
        "#set par(justify: true, leading: 0.65em, first-line-indent: 0.22in)",
        "#show heading: set block(sticky: true)",
        "#show heading.where(level: 1): set text(size: 15pt)",
        "#align(center)[",
        f'#text(size: 20pt, weight: "bold")[{escape_typst(str(spec.title))}]',
        "#v(0.6em)",
        f"#text(size: 13pt)[{escape_typst(str(spec.author))}]",
        "]",
        "#pagebreak()",
        "",
    ]
    for chapter in chapters:
        lines.append("#pagebreak(weak: true)")
        lines.append(f"#align(center)[= {escape_typst(str(getattr(chapter, 'title', '')))}]")
        lines.append("")
        markdown = getattr(chapter, "markdown", getattr(chapter, "text", ""))
        for block in str(markdown).split("\n\n"):
            stripped = block.strip()
            if not stripped:
                continue
            if stripped in ("---", "***", "* * *"):
                lines.append(r"#align(center)[#v(0.8em) \* \* \* #v(0.8em)]")
            elif stripped.startswith("## "):
                lines.append(f"== {escape_typst(stripped[3:].strip())}")
            else:
                lines.append(escape_typst(stripped))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def compile_print_pdf(spec: BookSpec, chapters: Sequence[Chapter], out_pdf: Path, *, typst_bin: str | None = None, timeout_s: float = 30.0, runner=None) -> dict:
    w, h = _validate_trim(spec.trim_inches)
    source = render_typst_source(spec, chapters)
    exe = typst_bin or shutil.which("typst") or str(Path.home() / ".local" / "bin" / "typst")
    if runner is None and not Path(exe).is_file():
        raise FileNotFoundError("typst binary not found")
    out_path = Path(out_pdf)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        typ_file = tmp_dir / "book.typ"
        typ_file.write_text(source, encoding="utf-8")
        tmp_pdf = tmp_dir / "book.pdf"
        cmd = [exe, "compile", str(typ_file), str(tmp_pdf)]
        if runner is None:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, shell=False)
        else:
            result = runner(cmd, capture_output=True, text=True, timeout=timeout_s)
        if result.returncode != 0:
            raise RuntimeError(f"typst compile failed: {(result.stderr or '').strip()[:200]}")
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
    sha = hashlib.sha256(raw).hexdigest()
    return {"ok": True, "pdf_path": str(out_path), "pdf_sha256": sha, "bytes": len(raw), "trim_inches": [w, h], "chapters": len(chapters)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile a print PDF with Typst")
    parser.add_argument("--title", required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--language", default="en")
    parser.add_argument("--trim", default="6.0x9.0")
    parser.add_argument("--chapter", type=Path, action="append", required=True)
    parser.add_argument("--out-pdf", type=Path, required=True)
    parser.add_argument("--typst-bin", default=None)
    args = parser.parse_args(argv)
    parts = args.trim.lower().split("x")
    if len(parts) != 2:
        parser.error("--trim must look like 6.0x9.0")
    try:
        trim = (float(parts[0]), float(parts[1]))
    except ValueError:
        parser.error("--trim must look like 6.0x9.0")
    spec = BookSpec(title=args.title, author=args.author, language=args.language, trim_inches=trim)
    chapters = [Chapter(chapter_id=path.stem, title=path.stem.replace("-", " ").title(), markdown=path.read_text(encoding="utf-8")) for path in args.chapter]
    result = compile_print_pdf(spec, chapters, args.out_pdf, typst_bin=args.typst_bin)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
