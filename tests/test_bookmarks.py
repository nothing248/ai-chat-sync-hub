"""Unit & integration tests for Fetch bookmark import (parsing, dedup, local fake-server probing, commit & reprobe)."""
from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import app.config as cfg
import app.db as db_mod
from app.platforms import bookmarks as bm


class _FakeBookmarkHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def _send_html(self, code: int, body: str, headers: dict[str, str] | None = None) -> None:
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def do_HEAD(self):  # noqa: N802
        if self.path == "/alive":
            self._send_html(200, "")
        elif self.path == "/head-denied":
            self._send_html(405, "")
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/target")
            self.end_headers()
        elif self.path == "/target":
            self._send_html(200, "")
        elif self.path == "/flaky":
            status = getattr(self.server, "flaky_status", 200)
            self._send_html(status, "")
        elif self.path == "/to-login":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
        elif self.path == "/blocked":
            self._send_html(403, "")
        elif self.path == "/cf":
            self._send_html(503, "")
        elif self.path == "/dead":
            self._send_html(404, "")
        elif self.path == "/drift":
            self._send_html(200, "")
        else:
            self._send_html(404, "")

    def do_GET(self):  # noqa: N802
        if self.path == "/alive":
            self._send_html(200, "<html><head><title>Python Asyncio Guide</title></head><body>OK</body></html>")
        elif self.path == "/head-denied":
            self._send_html(200, "<html><head><title>Range Fallback Page</title></head><body>Hello</body></html>")
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/target")
            self.end_headers()
        elif self.path == "/target":
            self._send_html(200, "<html><head><title>Moved Article Target</title></head><body>Moved</body></html>")
        elif self.path == "/to-login":
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
        elif self.path == "/login":
            self._send_html(200, "<html><head><title>Sign in to Example</title></head><body>Login</body></html>")
        elif self.path == "/blocked":
            self._send_html(403, "<html><head><title>403 Forbidden</title></head><body>Denied</body></html>")
        elif self.path == "/cf":
            self._send_html(503, "<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>")
        elif self.path == "/dead":
            self._send_html(404, "<html><head><title>Not Found</title></head><body>Missing</body></html>")
        elif self.path == "/drift":
            self._send_html(200, "<html><head><title>Buy Cheap Sneakers Online Store</title></head><body>Shop</body></html>")
        elif self.path == "/flaky":
            status = getattr(self.server, "flaky_status", 200)
            title = "Flaky Alive" if status == 200 else "Gone"
            self._send_html(status, f"<html><head><title>{title}</title></head><body>x</body></html>")
        else:
            self._send_html(404, "")


class BookmarkImportTestCase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeBookmarkHandler)
        cls.httpd.flaky_status = 200
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "dashboard.db"
        self.storage_root = self.tmp_path / "exports"
        self.storage_root.mkdir(parents=True, exist_ok=True)
        self.patchers = [
            mock.patch.object(cfg, "DATA_DIR", self.tmp_path),
            mock.patch.object(cfg, "DB_PATH", self.db_path),
            mock.patch.object(cfg, "DEFAULT_STORAGE_ROOT", self.storage_root),
            mock.patch.object(db_mod, "DB_PATH", self.db_path),
            mock.patch.object(bm, "DEFAULT_STORAGE_ROOT", self.storage_root),
        ]
        for p in self.patchers:
            p.start()
        db_mod.init_db()
        db_mod.set_settings({"storage_root": str(self.storage_root)})

    def tearDown(self) -> None:
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def test_canonicalize_url_conservative(self) -> None:
        self.assertEqual(
            bm.canonicalize_url("HTTPS://Example.COM:443/docs/page/?utm_source=tw&b=2&a=1&fbclid=xyz#section"),
            "https://example.com/docs/page?a=1&b=2",
        )
        # Preserve meaningful query params like id, q, page
        self.assertEqual(
            bm.canonicalize_url("http://example.com:80/search?q=python&id=42&utm_medium=email"),
            "http://example.com/search?id=42&q=python",
        )
        # Root path keeps slash
        self.assertEqual(bm.canonicalize_url("https://example.com"), "https://example.com/")
        self.assertEqual(bm.canonicalize_url("https://example.com/"), "https://example.com/")

    def test_canonicalize_url_hash_routes_vs_anchors(self) -> None:
        # SPA hash routes (#/...) must be preserved so distinct pages never collapse
        u1 = bm.canonicalize_url("https://lanhuapp.com/web/#/item?tid=111&teamId=aaa")
        u2 = bm.canonicalize_url("https://lanhuapp.com/web/#/item?tid=222&teamId=bbb")
        u3 = bm.canonicalize_url("https://lanhuapp.com/web/#/item")
        self.assertEqual(u1, "https://lanhuapp.com/web/#/item?tid=111&teamId=aaa")
        self.assertNotEqual(u1, u2)
        self.assertNotEqual(u1, u3)

        # Plain anchor fragments (#section) still collapse together
        self.assertEqual(
            bm.canonicalize_url("https://example.com/guide#intro"),
            bm.canonicalize_url("https://example.com/guide#summary"),
        )
        # Tracking params still collapse together
        self.assertEqual(
            bm.canonicalize_url("https://example.com/post?id=7&utm_source=a&utm_campaign=b"),
            bm.canonicalize_url("https://example.com/post?id=7"),
        )
        # Tracking params dropped even when a hash route is present
        self.assertEqual(
            bm.canonicalize_url("https://tagmanager.google.com/?utm_source=x#/container/accounts/1/containers/2"),
            "https://tagmanager.google.com/#/container/accounts/1/containers/2",
        )

    def test_parse_netscape_bookmarks_and_skip_non_http(self) -> None:
        sample_html = """<!DOCTYPE NETSCAPE-Bookmark-file-1>
<DL><p>
  <DT><H3 ADD_DATE="1600000000">Tech</H3>
  <DL><p>
    <DT><H3 ADD_DATE="1600000001">AI</H3>
    <DL><p>
      <DT><A HREF="https://example.com/a?utm_source=x" ADD_DATE="1609459200">Article A</A>
      <DT><A HREF="https://example.com/a/" ADD_DATE="1609459201">Article A Dup</A>
    </DL><p>
    <DT><A HREF="javascript:(()=>{alert(1)})()" ADD_DATE="1609459202">Bookmarklet</A>
    <DT><A HREF="file:///tmp/local.html" ADD_DATE="1609459203">Local File</A>
    <DT><A HREF="http://sub.example.org/b" ADD_DATE="1577836800">Article B</A>
  </DL><p>
</DL><p>"""
        parsed = bm.parse_netscape_bookmarks(sample_html)
        self.assertEqual(parsed["total_raw"], 5)
        self.assertEqual(parsed["skipped_non_http"], 2)
        self.assertEqual(parsed["skipped_reasons"], {"javascript": 1, "file": 1})
        self.assertEqual(len(parsed["items"]), 3)
        self.assertEqual(parsed["items"][0]["folder"], "Tech / AI")
        self.assertEqual(parsed["items"][0]["add_year"], "2021")
        self.assertEqual(parsed["items"][2]["folder"], "Tech")
        self.assertEqual(parsed["items"][2]["add_year"], "2020")

        job = bm.create_import_job(sample_html, filename="sample.html")
        self.assertEqual(job["total_raw"], 5)
        self.assertEqual(job["skipped_non_http"], 2)
        self.assertEqual(job["unique_count"], 2)
        self.assertEqual(job["file_duplicates"], 1)
        self.assertEqual(job["existing_duplicates"], 0)
        self.assertEqual(job["new_count"], 2)

    async def test_probe_classifications_against_local_server(self) -> None:
        cases = [
            (f"{self.base}/alive", "Python Asyncio Guide", "alive", False),
            (f"{self.base}/head-denied", "Range Fallback Page", "alive", False),
            (f"{self.base}/redirect", "Moved Article Target", "redirect", False),
            (f"{self.base}/to-login", "Private Dashboard", "blocked", False),
            (f"{self.base}/blocked", "Protected Doc", "blocked", False),
            (f"{self.base}/cf", "Cloudflare Protected", "blocked", False),
            (f"{self.base}/dead", "Missing Page", "dead", False),
            (f"{self.base}/drift", "Original Kubernetes Networking Notes", "alive", True),
        ]
        for url, title, expected_status, expected_drift in cases:
            res = await bm.probe_single_url(url, title, timeout_seconds=5.0)
            self.assertEqual(res["probe_status"], expected_status, f"url={url} got={res}")
            self.assertEqual(bool(res["title_drift"]), expected_drift, f"url={url} got={res}")
            self.assertTrue(res["probe_checked_at"])

    async def test_commit_idempotent_reimport_and_reprobe(self) -> None:
        html_doc = f"""<!DOCTYPE NETSCAPE-Bookmark-file-1>
<DL><p>
  <DT><H3>Saved</H3>
  <DL><p>
    <DT><A HREF="{self.base}/flaky" ADD_DATE="1609459200">Flaky Alive</A>
    <DT><A HREF="{self.base}/dead" ADD_DATE="1609459200">Dead Link</A>
  </DL><p>
</DL><p>"""
        job1 = bm.create_import_job(html_doc, filename="b1.html")
        self.assertEqual(job1["new_count"], 2)
        self.assertEqual(job1["existing_duplicates"], 0)

        # Save both as metadata stubs (no external network fetch)
        commit_res = bm.commit_import_job(job1["id"], [], save_unselected_metadata=True)
        self.assertEqual(commit_res["meta_saved"], 2)

        # Re-importing the exact same file must be idempotent
        job2 = bm.create_import_job(html_doc, filename="b1.html")
        self.assertEqual(job2["unique_count"], 2)
        self.assertEqual(job2["existing_duplicates"], 2)
        self.assertEqual(job2["new_count"], 0)

        # Verify metadata stub stored and searchable in conversations
        with db_mod.get_conn() as conn:
            row = conn.execute(
                "SELECT id, extra_meta FROM conversations WHERE platform='web_fetch' AND title='Flaky Alive'"
            ).fetchone()
        self.assertIsNotNone(row)
        conv_id = int(row["id"])
        meta = json.loads(row["extra_meta"])
        self.assertTrue(meta["bookmark_only"])
        self.assertEqual(meta["folder"], "Saved")

        # Re-probe: alive -> dead change should be tracked
        self.httpd.flaky_status = 200
        rp1 = await bm.reprobe_conversations([conv_id], timeout_seconds=5)
        self.assertEqual(rp1["items"][0]["probe_status"], "alive")

        self.httpd.flaky_status = 404
        rp2 = await bm.reprobe_conversations([conv_id], timeout_seconds=5)
        self.assertEqual(rp2["changed"], 1)
        self.assertEqual(rp2["items"][0]["prev_probe_status"], "alive")
        self.assertEqual(rp2["items"][0]["probe_status"], "dead")
        self.assertTrue(rp2["items"][0]["probe_changed"])

    def test_real_bookmark_sample_parse_counts(self) -> None:
        sample_path = Path("/home/dev/workspace/misc/bookmarks/bookmarks_2026_12_15.html")
        if not sample_path.exists():
            self.skipTest("real bookmark sample not present")
        raw_html = sample_path.read_text(encoding="utf-8", errors="replace")
        job = bm.create_import_job(raw_html, filename=sample_path.name)
        self.assertEqual(job["total_raw"], 1517)
        self.assertEqual(job["skipped_non_http"], 2)
        self.assertGreater(job["unique_count"], 1400)
        self.assertEqual(
            job["total_raw"],
            job["skipped_non_http"] + job["unique_count"] + job["file_duplicates"],
        )


if __name__ == "__main__":
    unittest.main()
