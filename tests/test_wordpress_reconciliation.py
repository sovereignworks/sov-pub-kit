"""Chaos & CAS-fencing tests for WordPress publish_operation_id reconciliation."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sov_pub_kit.wordpress import compile_article_bundle
from sov_pub_kit.wordpress_ops import PublishOpStore
from sov_pub_kit.wordpress_rest import publish_wordpress_rest, reconcile_wordpress_operation
from tests.test_wordpress_publishing import SAMPLE_CODEX_MD


class TestWordPressReconciliation(unittest.TestCase):
    def test_ambiguous_publish_dropped_response_reconciles_exactly_once(self) -> None:
        """Council P0 chaos test: WordPress accepts POST, drops response, worker restarts -> 1 post total."""
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            bundle = compile_article_bundle(out_dir, markdown=SAMPLE_CODEX_MD, categories=["Tech"])
            wp_posts: list[dict[str, object]] = []
            post_attempts = {"count": 0}

            class FlakyWpHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    return

                def do_POST(self) -> None:
                    post_attempts["count"] += 1
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    # Simulate WordPress wp_unique_post_slug renaming slug -> slug-2!
                    wp_posts.append(
                        {
                            "id": 900 + len(wp_posts) + 1,
                            "author": 42,
                            "slug": f"{body['slug']}-2",
                            "status": body["status"],
                            "link": f"https://epicfantasynovels.com/?p={900 + len(wp_posts) + 1}",
                            "content": {"raw": body["content"], "rendered": body["content"]},
                        }
                    )
                    # Simulate dropped TCP response AFTER WordPress committed the post!
                    self.connection.close()

                def do_GET(self) -> None:
                    if "/users/me" in self.path:
                        raw = json.dumps({"id": 42, "name": "mark"}).encode("utf-8")
                    elif "author=" in self.path:
                        # Author list returns empty so search= must independently catch the renamed '-2' post!
                        raw = json.dumps([]).encode("utf-8")
                    else:
                        # Include a spoofed post by another author (author=99) to ensure author match
                        spoof = {
                            "id": 666,
                            "author": 99,
                            "slug": "spoof",
                            "status": "draft",
                            "link": "https://evil.invalid/?p=666",
                            "content": wp_posts[0]["content"] if wp_posts else {"raw": ""},
                        }
                        raw = json.dumps([spoof, *wp_posts]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), FlakyWpHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            site = f"http://127.0.0.1:{srv.server_address[1]}"
            ops_db = out_dir / "publish_ops.db"
            try:
                # Worker 1 persists operation_id before POST; connection drops after WP commit
                ops1 = PublishOpStore(ops_db)
                try:
                    amb = publish_wordpress_rest(
                        bundle=bundle,
                        site_url=site,
                        username="mark",
                        app_password="pw",
                        status="draft",
                        dry_run=False,
                        allow_http_loopback=True,
                        ops_store=ops1,
                    )
                finally:
                    ops1.close()
                self.assertFalse(amb["ok"])
                self.assertEqual(amb["state"], "ambiguous")
                self.assertTrue(amb["reconciliation_needed"])
                self.assertFalse(amb["remote_reversible"])
                self.assertFalse(amb["remote_reversal_verified"])
                op_id = amb["operation_id"]
                self.assertEqual(len(wp_posts), 1)

                # Worker 2 restarts: read-only reconcile confirms post #901 with ZERO second POST
                ops2 = PublishOpStore(ops_db)
                try:
                    rec = reconcile_wordpress_operation(
                        ops_store=ops2,
                        operation_id=op_id,
                        username="mark",
                        app_password="pw",
                        allow_http_loopback=True,
                    )
                    self.assertTrue(rec["ok"])
                    self.assertTrue(rec["reconciled"])
                    self.assertTrue(rec["duplicate_prevented"])
                    self.assertEqual(rec["post_id"], 901)
                    self.assertFalse(rec["remote_reversible"])

                    # Retrying publish_wordpress_rest with same op_id also skips POST cleanly
                    dup = publish_wordpress_rest(
                        bundle=bundle,
                        site_url=site,
                        username="mark",
                        app_password="pw",
                        status="draft",
                        dry_run=False,
                        allow_http_loopback=True,
                        ops_store=ops2,
                        operation_id=op_id,
                    )
                    self.assertTrue(dup["ok"])
                    self.assertTrue(dup["duplicate_prevented"])
                    self.assertEqual(dup["post_id"], 901)
                    self.assertEqual(post_attempts["count"], 1)
                    self.assertEqual(len(wp_posts), 1)

                    # Terminal confirmed state is monotonic (cannot be overwritten by stale writes)
                    ops2.mark_state(op_id, state="ambiguous", error="stale_error")
                    self.assertEqual(ops2.get_operation(op_id)["state"], "confirmed")  # type: ignore[index]

                    # Active in_flight lease blocks concurrent duplicate POST and reconcile leaves lease intact
                    claimed_rec, _ = ops2.inspect_or_claim(
                        operation_id="wpop_inflight_test_01",
                        site_url=site,
                        slug=bundle["slug"],
                        bundle_sha256=bundle["artifacts"]["bundle_sha256"],
                        status="draft",
                        lease_s=60.0,
                    )
                    in_fl = publish_wordpress_rest(
                        bundle=bundle,
                        site_url=site,
                        username="mark",
                        app_password="pw",
                        status="draft",
                        dry_run=False,
                        allow_http_loopback=True,
                        ops_store=ops2,
                        operation_id="wpop_inflight_test_01",
                    )
                    self.assertFalse(in_fl["ok"])
                    self.assertEqual(in_fl["state"], "in_flight")
                    rec_infl = reconcile_wordpress_operation(
                        ops_store=ops2,
                        operation_id="wpop_inflight_test_01",
                        username="mark",
                        app_password="pw",
                        allow_http_loopback=True,
                    )
                    self.assertEqual(rec_infl["state"], "in_flight")
                    # Stale worker with wrong lease_token cannot clear live lease
                    ops2.mark_state(
                        "wpop_inflight_test_01",
                        state="ambiguous",
                        error="stale_worker",
                        lease_token="wrong-token",
                    )
                    after_stale = ops2.get_operation("wpop_inflight_test_01")
                    assert after_stale is not None
                    self.assertEqual(after_stale["state"], "in_flight")
                    self.assertEqual(after_stale["lease_token"], claimed_rec["lease_token"])
                    self.assertEqual(post_attempts["count"], 1)

                    # Reusing operation_id for a different status/target fails closed
                    with self.assertRaises(ValueError):
                        publish_wordpress_rest(
                            bundle=bundle,
                            site_url=site,
                            username="mark",
                            app_password="pw",
                            status="publish",
                            dry_run=False,
                            allow_http_loopback=True,
                            ops_store=ops2,
                            operation_id=op_id,
                        )
                finally:
                    ops2.close()

                # Reject URLs with query/fragment/userinfo and disallow https without allowlist
                for bad_url in (
                    "https://epicfantasynovels.com/?x=1",
                    "https://epicfantasynovels.com/#frag",
                    "https://user:pass@epicfantasynovels.com",
                ):
                    with self.assertRaises(ValueError):
                        publish_wordpress_rest(
                            bundle=bundle,
                            site_url=bad_url,
                            allowed_hosts={"epicfantasynovels.com"},
                        )
                with self.assertRaises(ValueError):
                    publish_wordpress_rest(
                        bundle=bundle,
                        site_url="https://epicfantasynovels.com",
                        username="mark",
                        app_password="pw",
                        dry_run=False,
                        allow_http_loopback=True,
                    )
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)

    def test_reconcile_fail_closed_on_search_500_or_users_me_500(self) -> None:
        """Partial lookup failure (search 500 or /users/me 500) must stay ambiguous and never POST."""
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            bundle = compile_article_bundle(out_dir, markdown=SAMPLE_CODEX_MD, categories=["Tech"])
            mode = {"fail": "search"}
            posts_seen = {"count": 0}

            class PartialFailHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    return

                def do_POST(self) -> None:
                    posts_seen["count"] += 1
                    self.send_response(201)
                    self.end_headers()

                def do_GET(self) -> None:
                    if "/users/me" in self.path:
                        if mode["fail"] == "users_me":
                            self.send_response(500)
                            self.end_headers()
                            return
                        raw = json.dumps({"id": 42}).encode()
                    elif "search=" in self.path and mode["fail"] == "search":
                        self.send_response(500)
                        self.end_headers()
                        return
                    else:
                        raw = json.dumps([]).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), PartialFailHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            site = f"http://127.0.0.1:{srv.server_address[1]}"
            ops = PublishOpStore(out_dir / "pf.db")
            try:
                ops.inspect_or_claim(
                    operation_id="wpop_partial_fail_01",
                    site_url=site,
                    slug=bundle["slug"],
                    bundle_sha256=bundle["artifacts"]["bundle_sha256"],
                    status="draft",
                    lease_s=0.0,
                )
                ops.mark_state("wpop_partial_fail_01", state="ambiguous", error="prior_drop")
                r1 = publish_wordpress_rest(
                    bundle=bundle,
                    site_url=site,
                    username="mark",
                    app_password="pw",
                    status="draft",
                    dry_run=False,
                    allow_http_loopback=True,
                    ops_store=ops,
                    operation_id="wpop_partial_fail_01",
                )
                self.assertFalse(r1["ok"])
                self.assertEqual(r1["state"], "ambiguous")
                self.assertEqual(posts_seen["count"], 0)

                mode["fail"] = "users_me"
                r2 = reconcile_wordpress_operation(
                    ops_store=ops,
                    operation_id="wpop_partial_fail_01",
                    username="mark",
                    app_password="pw",
                    allow_http_loopback=True,
                )
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["state"], "ambiguous")
                self.assertEqual(posts_seen["count"], 0)
                # CAS version check prevents stale concurrent retry B' from claiming after B mutated row
                snap = ops.get_operation("wpop_partial_fail_01")
                assert snap is not None
                tok_b = ops.claim_for_retry(
                    "wpop_partial_fail_01", expected_version=snap["version"], lease_s=60.0
                )
                self.assertIsNotNone(tok_b)
                ops.mark_state(
                    "wpop_partial_fail_01",
                    state="ambiguous",
                    error="b_dropped",
                    lease_token=tok_b,
                )
                self.assertIsNone(
                    ops.claim_for_retry(
                        "wpop_partial_fail_01", expected_version=snap["version"], lease_s=60.0
                    )
                )
            finally:
                ops.close()
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
