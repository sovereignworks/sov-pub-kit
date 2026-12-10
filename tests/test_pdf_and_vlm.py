"""Tests for adopt-first Poppler PDF extraction, keyed HMAC reports, and pinned local-only VLM."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib, hmac, json, os, shutil, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

from sov_pub_kit import page_cli, pdf_extract, vlm_local


def _make_valid_pdf(lines_per_page: list[list[str]]) -> bytes:
    """Build a valid PDF 1.4 with /Font and exact xref table for real Poppler pdftotext testing."""
    objs: list[bytes] = []
    # 1=Catalog, 2=Pages, 3=Font; pages start at 4 (page, content pairs)
    page_nums = [4 + 2 * i for i in range(len(lines_per_page))]
    kids = b" ".join(f"{n} 0 R".encode() for n in page_nums)
    objs.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    objs.append(
        b"2 0 obj << /Type /Pages /Kids ["
        + kids
        + b"] /Count "
        + str(len(page_nums)).encode()
        + b" >> endobj\n"
    )
    objs.append(b"3 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n")
    for idx, lines in enumerate(lines_per_page):
        pnum, cnum = 4 + 2 * idx, 5 + 2 * idx
        ops = [b"BT /F1 12 Tf 72 560 Td"]
        for li, text in enumerate(lines):
            esc = (
                text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1")
            )
            if li > 0:
                ops.append(b"0 -18 Td")
            ops.append(b"(" + esc + b") Tj")
        ops.append(b"ET")
        stream = b" ".join(ops)
        objs.append(
            f"{pnum} 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 432 648] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {cnum} 0 R >> endobj\n".encode()
        )
        objs.append(
            f"{cnum} 0 obj << /Length {len(stream)} >>\nstream\n".encode()
            + stream
            + b"\nendstream\nendobj\n"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_off = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_off}\n%%EOF\n".encode()
    )
    return bytes(out)


class PdfAndLocalVlmTests(unittest.TestCase):
    def test_bbox_xml_parsing_security_and_validation(self) -> None:
        xml = (
            b"<html><body><doc>"
            b'<page width="432.0" height="648.0">'
            b'<line xMin="72.0" yMin="72.0" xMax="360.0" yMax="92.0"><word>Chapter</word><word>One</word></line>'
            b"</page>"
            b'<page width="432.0" height="648.0">'
            b'<line xMin="72.0" yMin="80.0" xMax="310.0" yMax="94.0"><word>Second</word><word>Page</word></line>'
            b"</page>"
            b"</doc></body></html>"
        )
        pages = pdf_extract.parse_bbox_layout_xml(xml)
        self.assertEqual([p.lines[0].text for p in pages], ["Chapter One", "Second Page"])
        self.assertTrue(pages[0].lines[0].is_heading)
        with self.assertRaises(ValueError):
            pdf_extract.parse_bbox_layout_xml(b'<!DOCTYPE a [<!ENTITY x "boom">]><page/>')
        with self.assertRaises(ValueError):
            pdf_extract.parse_bbox_layout_xml(
                b'<doc><page width="432" height="648"><line xMin="100" yMin="10" xMax="50" yMax="20"><word>Bad</word></line></page></doc>'
            )
        with self.assertRaises(ValueError):
            pdf_extract.parse_bbox_layout_xml(b'<doc><page width="0" height="648"/></doc>')
        with self.assertRaises(ValueError):
            pdf_extract.parse_bbox_layout_xml(b"<doc></doc>")

    def test_regular_file_guard_poppler_extraction_and_missing_engine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_hdr = root / "not.pdf"
            bad_hdr.write_bytes(b"HELLO")
            with self.assertRaises(ValueError):
                pdf_extract.extract_pdf_pages(bad_hdr)

            real_pdf = root / "book.pdf"
            real_pdf.write_bytes(
                _make_valid_pdf([["Chapter One", "First paragraph."], ["Page Two"]])
            )
            sym = root / "link.pdf"
            os.symlink(real_pdf, sym)
            with self.assertRaises(ValueError):
                pdf_extract.extract_pdf_pages(sym)

            if shutil.which("pdftotext"):
                pages = pdf_extract.extract_pdf_pages(real_pdf)
                self.assertEqual(len(pages), 2)
                self.assertIn("Chapter One", pages[0].lines[0].text)
                self.assertIn("Page Two", pages[1].lines[0].text)

            with mock.patch("sov_pub_kit.pdf_extract.shutil.which", return_value=None):
                with self.assertRaises(RuntimeError):
                    pdf_extract.extract_pdf_pages(real_pdf)

    def test_poppler_cleanup_fault_isolation_and_hmac_all_modes(self) -> None:
        killed = {"kill": 0, "wait": 0, "close": 0}
        snaps: list[str] = []

        class _BadOut:
            def fileno(self) -> int:
                return 0

            def close(self) -> None:
                killed["close"] += 1
                raise OSError("close boom")

        class _FakeProc:
            def __init__(self, cmd: list[str], **kw: object) -> None:
                snaps.append(cmd[2])
                self.stdout = _BadOut()

            def poll(self) -> None:
                return None

            def kill(self) -> None:
                killed["kill"] += 1

            def wait(self, timeout: float | None = None) -> int:
                killed["wait"] += 1
                return 0

        class _BadSel:
            def register(self, fd: int, ev: int) -> None:
                raise RuntimeError("register boom")

            def close(self) -> None:
                raise OSError("sel close boom")

        with (
            mock.patch("sov_pub_kit.pdf_extract.selectors.DefaultSelector", return_value=_BadSel()),
            mock.patch("sov_pub_kit.pdf_extract.subprocess.Popen", side_effect=_FakeProc),
            mock.patch("sov_pub_kit.pdf_extract.os.set_blocking"),
        ):
            with self.assertRaises(RuntimeError):
                pdf_extract._run_pdftotext_bounded(b"%PDF-1.4\n%%EOF\n")
        self.assertEqual((killed["close"], killed["kill"], killed["wait"]), (1, 1, 1))
        self.assertEqual(len(snaps), 1)
        self.assertFalse(os.path.exists(snaps[0]))

        # Keyed HMAC signing across --pdf and --pages-json (plus whitespace-only key fail-closed)
        xml_sample = (
            b'<html><body><doc><page width="432.0" height="648.0">'
            b'<line xMin="72.0" yMin="72.0" xMax="360.0" yMax="85.0"><word>Proof</word><word>body</word><word>line.</word></line>'
            b"</page></doc></body></html>"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = root / "sample.pdf"
            pdf.write_bytes(_make_valid_pdf([["Proof"]]))
            key = b"unit-test-publishing-hmac-key"
            rep_pdf, rep_json = root / "p.json", root / "j.json"
            with (
                mock.patch(
                    "sov_pub_kit.pdf_extract.shutil.which", return_value="/usr/bin/pdftotext"
                ),
                mock.patch(
                    "sov_pub_kit.pdf_extract._run_pdftotext_bounded", return_value=xml_sample
                ),
                mock.patch.dict(
                    os.environ, {"SOV_PUB_REPORTS_HMAC_KEY": key.decode("ascii")}, clear=False
                ),
            ):
                self.assertEqual(
                    page_cli.main(
                        [
                            "--pdf",
                            str(pdf),
                            "--out-report",
                            str(rep_pdf),
                            "--book-title",
                            "PDF Proof",
                        ]
                    ),
                    0,
                )
                doc = json.loads(rep_pdf.read_text(encoding="utf-8"))
                unsigned = {
                    k: v for k, v in doc.items() if k not in ("report_sha256", "report_hmac_sha256")
                }
                canon = json.dumps(
                    unsigned, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
                self.assertEqual(
                    doc["report_hmac_sha256"], hmac.new(key, canon, hashlib.sha256).hexdigest()
                )
                pj = root / "in.json"
                pj.write_text(
                    json.dumps(
                        {
                            "book_title": "J",
                            "pages": [
                                {
                                    "page_num": 1,
                                    "trim_width_pt": 432,
                                    "trim_height_pt": 648,
                                    "margin_top_pt": 54,
                                    "margin_bottom_pt": 54,
                                    "margin_inside_pt": 54,
                                    "margin_outside_pt": 54,
                                    "lines": [],
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(
                    page_cli.main(["--pages-json", str(pj), "--out-report", str(rep_json)]), 0
                )
                self.assertEqual(
                    len(json.loads(rep_json.read_text(encoding="utf-8"))["report_hmac_sha256"]), 64
                )
            with (
                mock.patch(
                    "sov_pub_kit.pdf_extract.shutil.which", return_value="/usr/bin/pdftotext"
                ),
                mock.patch(
                    "sov_pub_kit.pdf_extract._run_pdftotext_bounded", return_value=xml_sample
                ),
            ):
                for bad_env in ("   ", " " * 24):
                    with mock.patch.dict(
                        os.environ, {"SOV_PUB_REPORTS_HMAC_KEY": bad_env}, clear=False
                    ):
                        self.assertEqual(
                            page_cli.main(
                                ["--pdf", str(pdf), "--out-report", str(root / "w.json")]
                            ),
                            1,
                        )

    def test_vlm_local_blocks_metadata_ip_redirects_and_queries_pinned_loopback(self) -> None:
        for bad_ip in ("8.8.8.8", "169.254.169.254", "fe80::1"):
            with self.assertRaises(vlm_local.LocalVlmPolicyError):
                vlm_local.validate_local_endpoint(
                    "http://meta.local",
                    resolve_fn=lambda h, p, type=0, ip=bad_ip: [(2, 1, 6, "", (ip, p))],
                )
        with self.assertRaises(vlm_local.LocalVlmPolicyError):
            vlm_local.inspect_flagged_pages_local(
                "http://127.0.0.1:8080", [], backend="cloud_openai"
            )
        mode = {"status": 200}

        class _H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if mode["status"] == 302:
                    self.send_response(302)
                    self.send_header("Location", "http://169.254.169.254/latest")
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        "choices": [
                            {"message": {"content": '{"ok": false, "notes": "gutter tight"}'}}
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a: object) -> None:
                return

        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            res = vlm_local.inspect_flagged_pages_local(
                url, [{"page_num": 1}, {"page_num": 2}], max_pages=1
            )
            self.assertEqual(
                (res["backend"], res["inspected_count"], res["truncated"]),
                ("local_qwen3_vl_32b", 1, True),
            )
            mode["status"] = 302
            with self.assertRaises(vlm_local.LocalVlmPolicyError):
                vlm_local.inspect_flagged_pages_local(url, [{"page_num": 1}])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_poppler_deadline_and_xml_overflow_kill_child_and_unlink_snapshot(self) -> None:
        # Nonblocking R12 polish: direct regressions for deadline expiry and XML byte-cap overflow
        snaps: list[str] = []
        killed = {"kill": 0}

        class _FakeOut:
            def __init__(self, rfd: int) -> None:
                self._rfd = rfd

            def fileno(self) -> int:
                return self._rfd

            def close(self) -> None:
                os.close(self._rfd)

        def _run_case(mode: str) -> None:
            rfd, wfd = os.pipe()
            if mode == "overflow":
                os.write(wfd, b"x" * 64)
            os.close(wfd)

            class _Proc:
                def __init__(self, cmd: list[str], **kw: object) -> None:
                    snaps.append(cmd[2])
                    self.stdout = _FakeOut(rfd)

                def poll(self) -> None:
                    return None

                def kill(self) -> None:
                    killed["kill"] += 1

                def wait(self, timeout: float | None = None) -> int:
                    return -9

            cap = 16 if mode == "overflow" else pdf_extract._MAX_BBOX_XML_BYTES
            with (
                mock.patch("sov_pub_kit.pdf_extract._MAX_BBOX_XML_BYTES", cap),
                mock.patch("sov_pub_kit.pdf_extract.subprocess.Popen", side_effect=_Proc),
            ):
                with self.assertRaises(ValueError):
                    pdf_extract._run_pdftotext_bounded(
                        b"%PDF-1.4\n%%EOF\n", timeout_s=0.01 if mode == "timeout" else 5.0
                    )

        _run_case("overflow")
        _run_case("timeout")
        self.assertEqual(killed["kill"], 2)
        self.assertEqual(len(snaps), 2)
        for sp in snaps:
            self.assertFalse(os.path.exists(sp))


if __name__ == "__main__":
    unittest.main()
