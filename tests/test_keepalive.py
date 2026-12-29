from __future__ import annotations

import importlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import app.config as app_config
import app.db as app_db
import app.keepalive as keepalive
import app.logging_util as logging_util


class _FakeHeaders:
    def __init__(self, single: dict[str, str] | None = None, set_cookies: list[str] | None = None):
        self._single = {k.lower(): v for k, v in (single or {}).items()}
        self._set_cookies = list(set_cookies or [])

    def get(self, key: str, default=None):
        k = key.lower()
        if k == "set-cookie":
            return self._set_cookies
        return self._single.get(k, default)

    def get_list(self, key: str):
        if key.lower() == "set-cookie":
            return list(self._set_cookies)
        v = self._single.get(key.lower())
        return [v] if v is not None else []


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "", headers: _FakeHeaders | None = None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or _FakeHeaders()


class _FakeSession:
    def __init__(self, post_resp: _FakeResponse, get_resps: dict[str, _FakeResponse]):
        self.post_resp = post_resp
        self.get_resps = get_resps
        self.calls: list[dict] = []
        self.closed = False

    async def post(self, url: str, **kwargs):
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self.post_resp

    async def get(self, url: str, **kwargs):
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self.get_resps[url]

    async def close(self):
        self.closed = True

    async def aclose(self):
        self.closed = True


class KeepaliveTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.data_dir = self.tmp / "data"
        self.cookies_dir = self.data_dir / "cookies"
        self.cookies_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "dashboard.db"
        self.log_file = self.data_dir / "dashboard.log"

        self._orig_db_path = app_db.DB_PATH
        self._orig_data_dir = app_config.DATA_DIR
        self._orig_log_file = logging_util.LOG_FILE
        app_db.DB_PATH = self.db_path
        app_config.DATA_DIR = self.data_dir
        logging_util.LOG_FILE = self.log_file
        app_db.init_db()
        keepalive._consecutive_failures.clear()

    def tearDown(self) -> None:
        app_db.DB_PATH = self._orig_db_path
        app_config.DATA_DIR = self._orig_data_dir
        logging_util.LOG_FILE = self._orig_log_file
        keepalive._consecutive_failures.clear()
        self._tmpdir.cleanup()

    def _write_cookies(self, name: str, items: list[dict]) -> str:
        p = self.cookies_dir / name
        p.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(p, 0o600)
        return str(p)

    def _insert_account(self, name: str, platform: str, cookie_path: str) -> int:
        ts = app_db.now_str()
        with app_db.get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO accounts (name, platform, cookie_path, enabled, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                """,
                (name, platform, cookie_path, ts, ts),
            )
            return int(cur.lastrowid)

    def test_persist_set_cookies_normalizes_and_dedups_google_domains(self) -> None:
        cp = self._write_cookies(
            "google.json",
            [
                {"name": "SID", "value": "val_sg", "domain": ".google.com.sg", "path": "/", "secure": True},
                {"name": "SID", "value": "val_hk", "domain": ".google.com.hk", "path": "/", "secure": True},
                {"name": "SIDCC", "value": "old_nodot", "domain": "google.com", "path": "/", "secure": False},
                {"name": "SIDCC", "value": "old_dot", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "old_ts", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "NID", "value": "old_nid", "domain": ".google.com", "path": "/", "secure": True},
            ],
        )
        headers = _FakeHeaders(
            set_cookies=[
                "__Secure-1PSIDTS=new_ts_secret; Domain=google.com; Path=/; Secure; HttpOnly",
                "SIDCC=new_sidcc_secret; Domain=google.com; Path=/; Secure",
                "__Secure-3PSIDTS=deleted; Domain=.google.com; Path=/; Secure",
                "NID=should_ignore; Domain=.google.com; Path=/; Secure",
            ]
        )

        changed = keepalive.persist_set_cookies(cp, headers, default_domain=".google.com", provider="google")
        self.assertEqual(sorted(changed), ["SIDCC", "__Secure-1PSIDTS"])

        mode = stat.S_IMODE(Path(cp).stat().st_mode)
        self.assertEqual(mode, 0o600)

        saved = json.loads(Path(cp).read_text(encoding="utf-8"))
        sidcc_dot = [c for c in saved if c["name"] == "SIDCC"]
        self.assertEqual(len(sidcc_dot), 1)
        self.assertEqual(sidcc_dot[0]["domain"], ".google.com")
        self.assertEqual(sidcc_dot[0]["value"], "new_sidcc_secret")

        ts_entries = [c for c in saved if c["name"] == "__Secure-1PSIDTS"]
        self.assertEqual(len(ts_entries), 1)
        self.assertEqual(ts_entries[0]["domain"], ".google.com")
        self.assertEqual(ts_entries[0]["value"], "new_ts_secret")
        self.assertTrue(ts_entries[0]["secure"])

        # Independent ccTLDs must remain untouched
        sid_domains = sorted(c["domain"] for c in saved if c["name"] == "SID")
        self.assertEqual(sid_domains, [".google.com.hk", ".google.com.sg"])

        # Non-allowlisted cookie must not be overwritten
        nid = [c for c in saved if c["name"] == "NID"][0]
        self.assertEqual(nid["value"], "old_nid")

    def test_build_deduped_google_cookies_keeps_distinct_domains(self) -> None:
        raw = [
            {"name": "SID", "value": "sg", "domain": ".google.com.sg", "path": "/", "secure": True},
            {"name": "SID", "value": "old", "domain": "google.com", "path": "/", "secure": True},
            {"name": "SID", "value": "new", "domain": ".google.com", "path": "/", "secure": True},
            {"name": "__Secure-1PSIDTS", "value": "acc", "domain": "accounts.google.com", "path": "/", "secure": True},
        ]
        deduped = keepalive._build_deduped_google_cookies(raw)
        self.assertEqual(len(deduped), 3)
        by_dom = {(c["name"], c["domain"]): c["value"] for c in deduped}
        self.assertEqual(by_dom[("SID", ".google.com")], "new")
        self.assertEqual(by_dom[("SID", ".google.com.sg")], "sg")
        self.assertEqual(by_dom[("__Secure-1PSIDTS", "accounts.google.com")], "acc")

    def test_evaluate_google_probe_prevents_false_positive(self) -> None:
        self.assertEqual(keepalive._evaluate_google_probe(True, True), "valid")
        self.assertEqual(keepalive._evaluate_google_probe(None, True), "valid")
        self.assertEqual(keepalive._evaluate_google_probe(False, False), "invalid")
        # Regression: myaccount=200 but gemini has no SNlM0e must NOT be treated as valid
        self.assertEqual(keepalive._evaluate_google_probe(True, False), "error")
        # Safari subset cookies: gemini valid + RotateCookies 200 but myaccount redirects -> valid (gemini_only_valid)
        self.assertEqual(keepalive._evaluate_google_probe(False, True, rc_status=200), "valid")
        self.assertEqual(keepalive._evaluate_google_probe(False, True, rc_status=401), "error")
        self.assertEqual(keepalive._evaluate_google_probe(None, None), "error")

    def test_redirect_path_summary_and_login_detection(self) -> None:
        self.assertEqual(
            keepalive._summarize_redirect_path("https://myaccount.google.com/intro?secret_token=XYZ&hl=zh"),
            "/intro",
        )
        self.assertTrue(keepalive._is_google_login_redirect("https://myaccount.google.com/intro?hl=en"))
        self.assertTrue(keepalive._is_google_login_redirect("https://accounts.google.com/ServiceLogin?continue=foo"))
        # Query parameter containing /intro must NOT trigger false negative
        self.assertFalse(
            keepalive._is_google_login_redirect("https://myaccount.google.com/security?continue=https://myaccount.google.com/intro")
        )

    async def test_gemini_valid_with_myaccount_redirect_marks_valid_and_keeps_diag(self) -> None:
        cp = self._write_cookies(
            "safari_subset.json",
            [
                {"name": "__Secure-1PSID", "value": "SAF_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "SAF_TS_0", "domain": ".google.com", "path": "/", "secure": True},
            ],
        )
        acc_id = self._insert_account("safari-gemini", "gemini", cp)
        fake_session = _FakeSession(
            post_resp=_FakeResponse(
                200,
                headers=_FakeHeaders(set_cookies=["__Secure-1PSIDTS=SAF_TS_1; Domain=.google.com; Path=/; Secure"]),
            ),
            get_resps={
                "https://myaccount.google.com/": _FakeResponse(
                    302,
                    headers=_FakeHeaders(single={"location": "https://myaccount.google.com/intro?secret=SHOULD_NOT_LEAK"}),
                ),
                "https://gemini.google.com/app": _FakeResponse(200, '{"SNlM0e":"tok123"}'),
            },
        )
        with (
            patch.object(keepalive, "_create_google_session", AsyncMock(return_value=(fake_session, {}, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            results = await keepalive.run_keepalive_once(min_interval_seconds=0)

        self.assertEqual(len(results), 1)
        r = results[0]
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "valid")
        self.assertEqual(r["reason"], "gemini_only_valid")
        self.assertFalse(r["myaccount_valid"])
        self.assertTrue(r["gemini_valid"])
        self.assertEqual(r["myaccount_redirect"], "/intro")
        self.assertTrue(r["psidts_rotated"])
        self.assertNotIn("SHOULD_NOT_LEAK", json.dumps(r, ensure_ascii=False))

        with app_db.get_conn() as conn:
            row = conn.execute("SELECT cookie_status, cookie_checked_at, cookie_message FROM accounts WHERE id=?", (acc_id,)).fetchone()
        self.assertEqual(row["cookie_status"], "valid")
        self.assertTrue(row["cookie_checked_at"])
        self.assertIn("/intro", row["cookie_message"])

    async def test_warn_branch_logs_psidts_rotated_and_updates_checked_at(self) -> None:
        cp = self._write_cookies(
            "warn_err.json",
            [{"name": "__Secure-1PSID", "value": "ERR_PSID", "domain": ".google.com", "path": "/", "secure": True}],
        )
        acc_id = self._insert_account("err-acc", "gemini", cp)
        fake_session = _FakeSession(
            post_resp=_FakeResponse(
                200,
                headers=_FakeHeaders(set_cookies=["__Secure-1PSIDTS=ERR_TS_NEW; Domain=.google.com; Path=/; Secure"]),
            ),
            get_resps={
                "https://myaccount.google.com/": _FakeResponse(200, "ok"),
                "https://gemini.google.com/app": _FakeResponse(200, "<html>guest</html>"),
            },
        )
        logged_events: list[tuple[str, dict]] = []
        orig_log_event = keepalive.log_event

        def _capture_log(level, source, message, *, event_code="", event_params=None):
            logged_events.append((event_code, dict(event_params or {})))
            return orig_log_event(level, source, message, event_code=event_code, event_params=event_params)

        with (
            patch.object(keepalive, "log_event", side_effect=_capture_log),
            patch.object(keepalive, "_create_google_session", AsyncMock(return_value=(fake_session, {}, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            await keepalive.run_keepalive_once(min_interval_seconds=0)

        warn_events = [p for code, p in logged_events if code == "keepalive_warn"]
        self.assertEqual(len(warn_events), 1)
        self.assertEqual(warn_events[0]["psidts_rotated"], "true")
        self.assertEqual(warn_events[0]["rotated"], "__Secure-1PSIDTS")
        self.assertIn("myaccount_redirect", warn_events[0])

        with app_db.get_conn() as conn:
            row = conn.execute("SELECT cookie_status, cookie_checked_at, cookie_message FROM accounts WHERE id=?", (acc_id,)).fetchone()
        self.assertNotEqual(row["cookie_status"], "invalid")
        self.assertTrue(row["cookie_checked_at"])
        self.assertIn("psidts_rotated=True", row["cookie_message"])

    async def test_rotate_google_cookies_psidts_and_headers(self) -> None:
        cp = self._write_cookies(
            "g.json",
            [
                {"name": "__Secure-1PSID", "value": "SECRET_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "OLD_TS", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDRTS", "value": "SECRET_RTS", "domain": ".google.com", "path": "/", "secure": True},
            ],
        )
        fake_session = _FakeSession(
            post_resp=_FakeResponse(
                200,
                headers=_FakeHeaders(
                    set_cookies=[
                        "__Secure-1PSIDTS=NEW_TS_VALUE; Domain=.google.com; Path=/; Secure; HttpOnly",
                        "SIDCC=NEW_SIDCC_VALUE; Domain=.google.com; Path=/; Secure",
                    ]
                ),
            ),
            get_resps={
                "https://myaccount.google.com/": _FakeResponse(200, "ok"),
                "https://gemini.google.com/app": _FakeResponse(200, '{"SNlM0e":"tok123"}'),
            },
        )
        rc_headers = {
            "Content-Type": "application/json",
            "Origin": "https://accounts.google.com",
        }
        with (
            patch.object(keepalive, "_create_google_session", AsyncMock(return_value=(fake_session, rc_headers, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            res = await keepalive.rotate_google_cookies(cp)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "valid")
        self.assertEqual(res["client"], "curl_cffi")
        self.assertTrue(res["psidts_rotated"])
        self.assertTrue(res["has_psidrts"])
        self.assertEqual(res["rotated"], ["SIDCC", "__Secure-1PSIDTS"])
        self.assertTrue(fake_session.closed)

        # Ensure no cookie values leak in message or result dict
        serialized = json.dumps(res, ensure_ascii=False)
        for secret in ("SECRET_PSID", "OLD_TS", "NEW_TS_VALUE", "NEW_SIDCC_VALUE", "SECRET_RTS"):
            self.assertNotIn(secret, serialized)

        post_call = fake_session.calls[0]
        self.assertEqual(post_call["method"], "POST")
        self.assertEqual(post_call["url"], "https://accounts.google.com/RotateCookies")
        self.assertEqual(post_call["data"], '[000,"-0000000000000000000"]')
        self.assertEqual(post_call["headers"]["Origin"], "https://accounts.google.com")

    async def test_rotate_google_cookies_false_positive_does_not_reset_fail_count(self) -> None:
        cp = self._write_cookies(
            "g2.json",
            [{"name": "__Secure-1PSID", "value": "SECRET_PSID", "domain": ".google.com", "path": "/", "secure": True}],
        )
        keepalive._set_fail_count(cp, 1)
        fake_session = _FakeSession(
            post_resp=_FakeResponse(200, headers=_FakeHeaders(set_cookies=[])),
            get_resps={
                "https://myaccount.google.com/": _FakeResponse(200, "ok"),
                "https://gemini.google.com/app": _FakeResponse(200, "<html>guest</html>"),
            },
        )
        with (
            patch.object(keepalive, "_create_google_session", AsyncMock(return_value=(fake_session, {}, "httpx"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            res = await keepalive.rotate_google_cookies(cp)

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "error")
        self.assertFalse(res["psidts_rotated"])
        self.assertEqual(keepalive._get_fail_count(cp), 1)

    async def test_alert_deduplication_recovery_and_restart_persistence(self) -> None:
        cp = self._write_cookies(
            "g_alert.json",
            [{"name": "__Secure-1PSID", "value": "VAL", "domain": ".google.com", "path": "/", "secure": True}],
        )
        self._insert_account("nick-gemini", "gemini", cp)

        def _fake_invalid(path: str):
            async def _inner(_cp: str):
                fails = keepalive._get_fail_count(_cp) + 1
                keepalive._set_fail_count(_cp, fails)
                return {
                    "ok": False,
                    "provider": "google",
                    "status": "invalid",
                    "client": "curl_cffi",
                    "rotated": [],
                    "rc_status": 200,
                    "psidts_rotated": False,
                    "consecutive_failures": fails,
                    "myaccount_valid": False,
                    "gemini_valid": False,
                    "message": f"invalid #{fails}",
                }

            return _inner(path)

        async def _fake_valid(_cp: str):
            keepalive._set_fail_count(_cp, 0)
            return {
                "ok": True,
                "provider": "google",
                "status": "valid",
                "client": "curl_cffi",
                "rotated": ["__Secure-1PSIDTS"],
                "rc_status": 200,
                "psidts_rotated": True,
                "myaccount_valid": True,
                "gemini_valid": True,
                "message": "valid",
            }

        tg_mock = AsyncMock(return_value={"ok": True})
        with (
            patch.object(keepalive, "send_telegram_message", tg_mock),
            patch.dict(keepalive.KEEPALIVE_PROVIDERS, {"google": _fake_invalid}),
        ):
            # 1st failure: threshold not reached -> no alert
            await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertEqual(tg_mock.await_count, 0)

            # 2nd failure: alert sent once
            r2 = await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertEqual(tg_mock.await_count, 1)
            self.assertTrue(r2[0]["alert_sent"])

            # 3rd failure: suppressed
            r3 = await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertEqual(tg_mock.await_count, 1)
            self.assertTrue(r3[0]["alert_suppressed"])

            # Simulate service restart (clear in-memory cache)
            keepalive._consecutive_failures.clear()
            r4 = await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertEqual(tg_mock.await_count, 1)
            self.assertTrue(r4[0]["alert_suppressed"])

        # Recovery clears alert flag
        with (
            patch.object(keepalive, "send_telegram_message", tg_mock),
            patch.dict(keepalive.KEEPALIVE_PROVIDERS, {"google": _fake_valid}),
        ):
            await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertFalse(keepalive._is_alerted(cp))

        # Failing again after recovery sends a new alert once
        with (
            patch.object(keepalive, "send_telegram_message", tg_mock),
            patch.dict(keepalive.KEEPALIVE_PROVIDERS, {"google": _fake_invalid}),
        ):
            await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertEqual(tg_mock.await_count, 1)
            await keepalive.run_keepalive_once(min_interval_seconds=0)
            self.assertEqual(tg_mock.await_count, 2)

        # Uploading a new cookie resets fail count, last ts, and alert flag
        keepalive.reset_keepalive_state(cp)
        self.assertEqual(keepalive._get_fail_count(cp), 0)
        self.assertEqual(keepalive._get_last_ts(cp), 0.0)
        self.assertFalse(keepalive._is_alerted(cp))

    async def test_min_interval_matches_ten_minute_schedule(self) -> None:
        cp = self._write_cookies(
            "g_interval.json",
            [{"name": "__Secure-1PSID", "value": "VAL", "domain": ".google.com", "path": "/", "secure": True}],
        )
        self._insert_account("nick-gemini-2", "gemini", cp)
        # Last run was 600s (10 min) ago; default min_interval_seconds (540s) must allow running
        now_ts = keepalive.datetime.now().timestamp()
        keepalive._set_last_ts(cp, now_ts - 600)

        mock_handler = AsyncMock(
            return_value={
                "ok": True,
                "provider": "google",
                "status": "valid",
                "client": "curl_cffi",
                "rotated": [],
                "rc_status": 200,
                "psidts_rotated": False,
                "message": "ok",
            }
        )
        with patch.dict(keepalive.KEEPALIVE_PROVIDERS, {"google": mock_handler}):
            res = await keepalive.run_keepalive_once()
        self.assertEqual(len(res), 1)
        mock_handler.assert_awaited_once()

    async def test_chatgpt_and_claude_providers_dispatched(self) -> None:
        cp_gpt = self._write_cookies("gpt.json", [{"name": "oai-did", "value": "1", "domain": ".chatgpt.com", "path": "/", "secure": True}])
        cp_claude = self._write_cookies("claude.json", [{"name": "sessionKey", "value": "1", "domain": ".claude.ai", "path": "/", "secure": True}])
        self._insert_account("gpt-acc", "chatgpt", cp_gpt)
        self._insert_account("claude-acc", "claude_web", cp_claude)

        gpt_mock = AsyncMock(return_value={"ok": True, "provider": "chatgpt", "status": "valid", "rotated": [], "message": "ok"})
        claude_mock = AsyncMock(return_value={"ok": True, "provider": "claude_web", "status": "valid", "rotated": [], "message": "ok"})
        with patch.dict(keepalive.KEEPALIVE_PROVIDERS, {"chatgpt": gpt_mock, "claude_web": claude_mock}):
            res = await keepalive.run_keepalive_once(min_interval_seconds=0)
        self.assertEqual(len(res), 2)
        gpt_mock.assert_awaited_once_with(cp_gpt)
        claude_mock.assert_awaited_once_with(cp_claude)

    async def test_upload_cookie_detects_dbsc_and_warns_without_value_leak(self) -> None:
        from io import BytesIO

        from fastapi import UploadFile

        import app.api.accounts as accounts_api

        acc_id = self._insert_account("nick-dbsc", "gemini", "")
        payload = json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "TOP_SECRET_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDRTS", "value": "TOP_SECRET_1RTS", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-3PSIDRTS", "value": "TOP_SECRET_3RTS", "domain": ".google.com", "path": "/", "secure": True},
            ]
        ).encode("utf-8")
        up = UploadFile(filename="cookies.json", file=BytesIO(payload))

        with patch.object(accounts_api, "save_cookie_file", return_value=(str(self.cookies_dir / "dbsc.json"), 3)):
            res = await accounts_api.upload_cookie(acc_id, file=up)

        self.assertTrue(res["ok"])
        self.assertTrue(res["has_psidrts"])
        self.assertEqual(res["dbsc_cookie_names"], ["__Secure-1PSIDRTS", "__Secure-3PSIDRTS"])
        self.assertEqual(res["warning_code"], "cookie_dbsc_bound")
        self.assertEqual(res["warning_params"]["cookies"], "__Secure-1PSIDRTS,__Secure-3PSIDRTS")
        self.assertIn("Firefox", res["warning"])
        self.assertIn("1-2", res["account"]["cookie_message"])

        serialized = json.dumps(res, ensure_ascii=False)
        for secret in ("TOP_SECRET_PSID", "TOP_SECRET_1RTS", "TOP_SECRET_3RTS"):
            self.assertNotIn(secret, serialized)

    async def test_upload_cookie_without_dbsc_has_no_warning(self) -> None:
        from io import BytesIO

        from fastapi import UploadFile

        import app.api.accounts as accounts_api

        acc_id = self._insert_account("nick-clean", "gemini", "")
        payload = json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "CLEAN_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "CLEAN_TS", "domain": ".google.com", "path": "/", "secure": True},
            ]
        ).encode("utf-8")
        up = UploadFile(filename="cookies.json", file=BytesIO(payload))

        with patch.object(accounts_api, "save_cookie_file", return_value=(str(self.cookies_dir / "clean.json"), 2)):
            res = await accounts_api.upload_cookie(acc_id, file=up)

        self.assertTrue(res["ok"])
        self.assertFalse(res["has_psidrts"])
        self.assertEqual(res["dbsc_cookie_names"], [])
        self.assertNotIn("warning_code", res)
        self.assertEqual(res["account"]["cookie_message"], "已上传，待检测")

    async def test_keepalive_invalid_distinguishes_dbsc_vs_standard(self) -> None:
        cp_dbsc = self._write_cookies(
            "g_dbsc_inv.json",
            [
                {"name": "__Secure-1PSID", "value": "S1", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDRTS", "value": "SR1", "domain": ".google.com", "path": "/", "secure": True},
            ],
        )
        cp_std = self._write_cookies(
            "g_std_inv.json",
            [{"name": "__Secure-1PSID", "value": "S2", "domain": ".google.com", "path": "/", "secure": True}],
        )
        self._insert_account("dbsc-acc", "gemini", cp_dbsc)
        self._insert_account("std-acc", "gemini", cp_std)

        def _make_invalid_session():
            return _FakeSession(
                post_resp=_FakeResponse(200, headers=_FakeHeaders(set_cookies=[])),
                get_resps={
                    "https://myaccount.google.com/": _FakeResponse(302, headers=_FakeHeaders(single={"location": "https://myaccount.google.com/intro"})),
                    "https://gemini.google.com/app": _FakeResponse(200, "<html>guest</html>"),
                },
            )

        with (
            patch.object(keepalive, "_create_google_session", AsyncMock(side_effect=lambda _c: (_make_invalid_session(), {}, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            res_dbsc = await keepalive.rotate_google_cookies(cp_dbsc)
            res_std = await keepalive.rotate_google_cookies(cp_std)

        self.assertTrue(res_dbsc["has_psidrts"])
        self.assertEqual(res_dbsc["dbsc_cookie_names"], ["__Secure-1PSIDRTS"])
        self.assertEqual(res_dbsc["reason"], "dbsc_bound")
        self.assertIn("DBSC", res_dbsc["message"])
        self.assertIn("Firefox", res_dbsc["message"])

        self.assertFalse(res_std["has_psidrts"])
        self.assertEqual(res_std["dbsc_cookie_names"], [])
        self.assertEqual(res_std["reason"], "standard")
        self.assertNotIn("DBSC", res_std["message"])

        # Trigger 2nd failure via run_keepalive_once to verify keepalive_invalid_dbsc event logging
        tg_mock = AsyncMock(return_value={"ok": True})
        logged_events: list[tuple[str, dict]] = []
        orig_log_event = keepalive.log_event

        def _capture_log(level, source, message, *, event_code="", event_params=None):
            logged_events.append((event_code, dict(event_params or {})))
            return orig_log_event(level, source, message, event_code=event_code, event_params=event_params)

        with (
            patch.object(keepalive, "send_telegram_message", tg_mock),
            patch.object(keepalive, "log_event", side_effect=_capture_log),
            patch.object(keepalive, "_create_google_session", AsyncMock(side_effect=lambda _c: (_make_invalid_session(), {}, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            await keepalive.run_keepalive_once(min_interval_seconds=0)

        dbsc_events = [p for code, p in logged_events if code == "keepalive_invalid_dbsc"]
        self.assertEqual(len(dbsc_events), 1)
        self.assertEqual(dbsc_events[0]["cookies"], "__Secure-1PSIDRTS")
        self.assertEqual(dbsc_events[0]["accounts"], "dbsc-acc")

        sent_events = [p for code, p in logged_events if code == "keepalive_alert_sent"]
        by_acc = {p["accounts"]: p for p in sent_events}
        self.assertEqual(by_acc["dbsc-acc"]["reason"], "dbsc_bound")
        self.assertEqual(by_acc["dbsc-acc"]["has_psidrts"], "true")
        self.assertEqual(by_acc["std-acc"]["reason"], "standard")
        self.assertEqual(by_acc["std-acc"]["has_psidrts"], "false")

    def test_compute_google_session_fingerprint_stable_and_distinct(self) -> None:
        base_a = [
            {"name": "__Secure-1PSID", "value": "PSID_A", "domain": ".google.com", "path": "/", "secure": True},
            {"name": "SID", "value": "SID_A", "domain": ".google.com", "path": "/", "secure": True},
            {"name": "__Secure-1PSIDTS", "value": "TS_1", "domain": ".google.com", "path": "/", "secure": True},
        ]
        # Same account, rotated PSIDTS and extra cookies (simulating 54 vs 59 entries)
        same_a_rotated = [
            {"name": "__Secure-1PSID", "value": "PSID_A", "domain": "google.com", "path": "/", "secure": True},
            {"name": "SID", "value": "SID_A", "domain": ".google.com", "path": "/", "secure": True},
            {"name": "__Secure-1PSIDTS", "value": "TS_2", "domain": ".google.com", "path": "/", "secure": True},
            {"name": "PREF", "value": "extra_pref", "domain": ".google.com", "path": "/", "secure": True},
        ]
        diff_b = [
            {"name": "__Secure-1PSID", "value": "PSID_B", "domain": ".google.com", "path": "/", "secure": True},
            {"name": "SID", "value": "SID_B", "domain": ".google.com", "path": "/", "secure": True},
        ]
        incomplete = [
            {"name": "PREF", "value": "only_pref", "domain": ".google.com", "path": "/", "secure": True},
        ]
        fp_a1 = keepalive.compute_google_session_fingerprint(base_a)
        fp_a2 = keepalive.compute_google_session_fingerprint(same_a_rotated)
        fp_b = keepalive.compute_google_session_fingerprint(diff_b)
        self.assertTrue(fp_a1)
        self.assertEqual(fp_a1, fp_a2)
        self.assertNotEqual(fp_a1, fp_b)
        self.assertEqual(keepalive.compute_google_session_fingerprint(incomplete), "")

    async def test_upload_same_google_session_shares_single_cookie_file(self) -> None:
        from io import BytesIO

        from fastapi import UploadFile

        import app.api.accounts as accounts_api
        import app.sync_engine as sync_engine

        gemini_id = self._insert_account("gemini-safari", "gemini", "")
        aimode_id = self._insert_account("aimode-safari", "ai_mode", "")

        p1 = json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "SHARED_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "SID", "value": "SHARED_SID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "TS_INIT", "domain": ".google.com", "path": "/", "secure": True},
            ]
        ).encode("utf-8")
        p2 = json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "SHARED_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "SID", "value": "SHARED_SID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "TS_INIT", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "PREF", "value": "EXTRA_ITEM", "domain": ".google.com", "path": "/", "secure": True},
            ]
        ).encode("utf-8")

        orig_cookies_dir = sync_engine.COOKIES_DIR
        sync_engine.COOKIES_DIR = self.cookies_dir
        try:
            r1 = await accounts_api.upload_cookie(gemini_id, file=UploadFile(filename="g.json", file=BytesIO(p1)))
            r2 = await accounts_api.upload_cookie(aimode_id, file=UploadFile(filename="a.json", file=BytesIO(p2)))
        finally:
            sync_engine.COOKIES_DIR = orig_cookies_dir

        self.assertTrue(r1["ok"])
        self.assertFalse(r1["shared_cookie"])
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["shared_cookie"])
        self.assertEqual(r2["shared_with_accounts"], ["gemini-safari"])
        self.assertNotIn("SHARED_PSID", json.dumps(r2, ensure_ascii=False))
        self.assertNotIn("SHARED_SID", json.dumps(r2, ensure_ascii=False))

        with app_db.get_conn() as conn:
            rows = conn.execute("SELECT id, name, cookie_path FROM accounts WHERE id IN (?, ?) ORDER BY id", (gemini_id, aimode_id)).fetchall()
        self.assertEqual(rows[0]["cookie_path"], rows[1]["cookie_path"])
        shared_path = rows[0]["cookie_path"]
        self.assertEqual(stat.S_IMODE(Path(shared_path).stat().st_mode), 0o600)
        self.assertEqual(len(list(self.cookies_dir.glob("*.json"))), 1)

        # Simulate two rotation rounds: handler must run only ONCE per round, both accounts stay valid
        call_count = 0

        def _make_round_session():
            nonlocal call_count
            call_count += 1
            return _FakeSession(
                post_resp=_FakeResponse(
                    200,
                    headers=_FakeHeaders(set_cookies=[f"__Secure-1PSIDTS=TS_ROUND_{call_count}; Domain=.google.com; Path=/; Secure"]),
                ),
                get_resps={
                    "https://myaccount.google.com/": _FakeResponse(200, "ok"),
                    "https://gemini.google.com/app": _FakeResponse(200, '{"SNlM0e":"tok"}'),
                },
            )

        with (
            patch.object(keepalive, "_create_google_session", AsyncMock(side_effect=lambda _c: (_make_round_session(), {}, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            res_r1 = await keepalive.run_keepalive_once(min_interval_seconds=0)
            res_r2 = await keepalive.run_keepalive_once(min_interval_seconds=0)

        self.assertEqual(call_count, 2)  # exactly 1 call per round
        self.assertEqual(len(res_r1), 1)
        self.assertEqual(len(res_r2), 1)
        self.assertTrue(res_r1[0]["psidts_rotated"])
        self.assertTrue(res_r2[0]["psidts_rotated"])
        with app_db.get_conn() as conn:
            statuses = [r["cookie_status"] for r in conn.execute("SELECT cookie_status FROM accounts WHERE id IN (?, ?)", (gemini_id, aimode_id)).fetchall()]
        self.assertEqual(statuses, ["valid", "valid"])

    async def test_upload_different_google_accounts_not_merged(self) -> None:
        from io import BytesIO

        from fastapi import UploadFile

        import app.api.accounts as accounts_api
        import app.sync_engine as sync_engine

        acc1 = self._insert_account("google-user-a", "gemini", "")
        acc2 = self._insert_account("google-user-b", "ai_mode", "")

        p1 = json.dumps(
            [{"name": "__Secure-1PSID", "value": "USER_A_PSID", "domain": ".google.com", "path": "/", "secure": True}]
        ).encode("utf-8")
        p2 = json.dumps(
            [{"name": "__Secure-1PSID", "value": "USER_B_PSID", "domain": ".google.com", "path": "/", "secure": True}]
        ).encode("utf-8")

        orig_cookies_dir = sync_engine.COOKIES_DIR
        sync_engine.COOKIES_DIR = self.cookies_dir
        try:
            r1 = await accounts_api.upload_cookie(acc1, file=UploadFile(filename="a.json", file=BytesIO(p1)))
            r2 = await accounts_api.upload_cookie(acc2, file=UploadFile(filename="b.json", file=BytesIO(p2)))
        finally:
            sync_engine.COOKIES_DIR = orig_cookies_dir

        self.assertFalse(r1["shared_cookie"])
        self.assertFalse(r2["shared_cookie"])
        self.assertNotEqual(r1["session_fingerprint"], r2["session_fingerprint"])
        with app_db.get_conn() as conn:
            rows = conn.execute("SELECT cookie_path FROM accounts WHERE id IN (?, ?) ORDER BY id", (acc1, acc2)).fetchall()
        self.assertNotEqual(rows[0]["cookie_path"], rows[1]["cookie_path"])

    async def test_keepalive_dedups_legacy_duplicate_files_and_syncs_rotation(self) -> None:
        cp1 = self._write_cookies(
            "legacy_gemini.json",
            [
                {"name": "__Secure-1PSID", "value": "LEG_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "LEG_TS_0", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "SIDCC", "value": "LEG_SIDCC_0", "domain": ".google.com", "path": "/", "secure": True},
            ],
        )
        cp2 = self._write_cookies(
            "legacy_aimode.json",
            [
                {"name": "__Secure-1PSID", "value": "LEG_PSID", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "LEG_TS_0", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "SIDCC", "value": "LEG_SIDCC_0", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "PREF", "value": "extra", "domain": ".google.com", "path": "/", "secure": True},
            ],
        )
        # Ensure distinct mtimes so primary selection is deterministic
        os.utime(cp1, (1000, 1000))
        os.utime(cp2, (2000, 2000))

        acc1 = self._insert_account("legacy-g", "gemini", cp1)
        acc2 = self._insert_account("legacy-a", "ai_mode", cp2)

        call_count = 0

        def _make_round_session():
            nonlocal call_count
            call_count += 1
            return _FakeSession(
                post_resp=_FakeResponse(
                    200,
                    headers=_FakeHeaders(
                        set_cookies=[
                            f"__Secure-1PSIDTS=LEG_TS_{call_count}; Domain=.google.com; Path=/; Secure",
                            f"SIDCC=LEG_SIDCC_{call_count}; Domain=.google.com; Path=/; Secure",
                        ]
                    ),
                ),
                get_resps={
                    "https://myaccount.google.com/": _FakeResponse(200, "ok"),
                    "https://gemini.google.com/app": _FakeResponse(200, '{"SNlM0e":"tok"}'),
                },
            )

        with (
            patch.object(keepalive, "_create_google_session", AsyncMock(side_effect=lambda _c: (_make_round_session(), {}, "curl_cffi"))),
            patch.object(keepalive.asyncio, "sleep", AsyncMock(return_value=None)),
        ):
            r1 = await keepalive.run_keepalive_once(min_interval_seconds=0)
            r2 = await keepalive.run_keepalive_once(min_interval_seconds=0)

        self.assertEqual(call_count, 2)  # 1 rotation per round, NOT 2
        self.assertEqual(len(r1), 1)
        self.assertEqual(r1[0]["deduped_files"], 2)
        self.assertEqual(sorted(r2[0]["synced_peer_fields"]), ["SIDCC", "__Secure-1PSIDTS"])

        # Both legacy files must hold the latest rotated values and keep 0o600
        for p in (cp1, cp2):
            self.assertEqual(stat.S_IMODE(Path(p).stat().st_mode), 0o600)
            data = {c["name"]: c["value"] for c in json.loads(Path(p).read_text(encoding="utf-8"))}
            self.assertEqual(data["__Secure-1PSIDTS"], "LEG_TS_2")
            self.assertEqual(data["SIDCC"], "LEG_SIDCC_2")

        with app_db.get_conn() as conn:
            statuses = [r["cookie_status"] for r in conn.execute("SELECT cookie_status FROM accounts WHERE id IN (?, ?)", (acc1, acc2)).fetchall()]
        self.assertEqual(statuses, ["valid", "valid"])


if __name__ == "__main__":
    unittest.main()
