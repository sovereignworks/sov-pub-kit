import hashlib, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from sov_pub_kit.channels import BookSpec
from sov_pub_kit.publishing import Chapter
from sov_pub_kit.print_pdf import compile_print_pdf, escape_typst, render_typst_source

FAKE = lambda cmd, **kw: (
    Path(cmd[3]).write_bytes(b"%PDF-1.4\n"),
    SimpleNamespace(returncode=0, stderr=""),
)[1]
SPEC = BookSpec(title="T #1", author="A *B*", language="en", trim_inches=(6.0, 9.0))
CH = Chapter("ch1", title="Ch *1", markdown="Hello #world\n\n---\n\n## Next _x_\n\nBody $5 `x` ~y")


class PrintPdfTests(unittest.TestCase):
    def test_print_pdf(self):
        self.assertEqual(
            escape_typst(r"#import $x$ *b* \ <t> @r [a]"),
            r"\#import \$x\$ \*b\* \\ \<t\> \@r \[a\]",
        )
        self.assertTrue(
            all(
                x in (src := render_typst_source(SPEC, [CH]))
                for x in (
                    "width: 6.0in",
                    "height: 9.0in",
                    r"Hello \#world",
                    r"#align(center)[#v(0.8em) \* \* \* #v(0.8em)]",
                    r"== Next \_x\_",
                    r"Body \$5 \`x\` \~y",
                    r"T \#1",
                    r"Ch \*1",
                )
            )
        )
        with self.assertRaises(ValueError):
            render_typst_source(
                BookSpec(title="T", author="A", language="en", trim_inches=(3.0, 9.0)), [CH]
            )
        self.assertTrue(
            (
                r := compile_print_pdf(
                    SPEC, [CH], Path(tempfile.mkdtemp()) / "o.pdf", typst_bin="typst", runner=FAKE
                )
            )["ok"]
            and r["bytes"] == 9
            and r["pdf_sha256"] == hashlib.sha256(b"%PDF-1.4\n").hexdigest()
        )
        with self.assertRaises(FileNotFoundError):
            compile_print_pdf(SPEC, [CH], Path("x.pdf"), typst_bin="/nonexistent/typst-xyz")
