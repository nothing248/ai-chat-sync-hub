"""Unit and integration tests for R2/S3 remote backup (offline, fake S3 client)."""
from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, db, remote_backup
from app.api import backup as backup_api


class FakeS3Client:
    """In-memory S3-compatible client simulating R2/S3 semantics."""

    def __init__(self, *, store: dict[str, dict] | None = None, fail_head: remote_backup.RemoteBackupError | None = None, fail_put: remote_backup.RemoteBackupError | None = None) -> None:
        self.store = store if store is not None else {}
        self.fail_head = fail_head
        self.fail_put = fail_put
        self.head_calls = 0
        self.put_calls = 0
        self.delete_calls: list[str] = []

    def head_bucket(self) -> None:
        self.head_calls += 1
        if self.fail_head:
            raise self.fail_head

    def put_object(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.put_calls += 1
        if self.fail_put:
            raise self.fail_put
        self.store[key] = {
            "data": data,
            "size": len(data),
            "content_type": content_type,
            "last_modified": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }

    def get_object(self, key: str) -> bytes:
        if key not in self.store:
            raise remote_backup.RemoteBackupError(
                "remote_backup_object_not_found",
                f"Object not found: {key}",
                params={"status": 404, "action": "get_object"},
                status_code=404,
            )
        return self.store[key]["data"]

    def delete_object(self, key: str) -> None:
        self.delete_calls.append(key)
        self.store.pop(key, None)

    def list_objects(self, prefix: str = "") -> list[dict]:
        out = []
        for k, v in self.store.items():
            if not prefix or k.startswith(prefix):
                out.append(
                    {
                        "key": k,
                        "size": v["size"],
                        "last_modified": v["last_modified"],
                    }
                )
        return out


class RemoteBackupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.data_dir = self.tmp_dir / "data"
        self.cookies_dir = self.data_dir / "cookies"
        self.storage_root = self.data_dir / "exports"
        self.db_path = self.data_dir / "dashboard.db"

        self._patches = [
            mock.patch.object(config, "DATA_DIR", self.data_dir),
            mock.patch.object(config, "COOKIES_DIR", self.cookies_dir),
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "LOG_FILE", self.data_dir / "dashboard.log"),
            mock.patch.object(config, "DEFAULT_STORAGE_ROOT", self.storage_root),
            mock.patch.object(db, "DB_PATH", self.db_path),
            mock.patch.object(backup_api, "DATA_DIR", self.data_dir),
            mock.patch.object(backup_api, "COOKIES_DIR", self.cookies_dir),
            mock.patch.object(backup_api, "DB_PATH", self.db_path),
            mock.patch.object(backup_api, "DEFAULT_STORAGE_ROOT", self.storage_root),
        ]
        for p in self._patches:
            p.start()

        db.init_db()
        db.set_settings({"storage_root": str(self.storage_root)})
        self.cookies_dir.mkdir(parents=True, exist_ok=True)
        self.storage_root.mkdir(parents=True, exist_ok=True)
        (self.cookies_dir / "acc1.json").write_text('[{"name":"SID","value":"secret-cookie-val"}]', encoding="utf-8")
        (self.storage_root / "gemini" / "hello.md").parent.mkdir(parents=True, exist_ok=True)
        (self.storage_root / "gemini" / "hello.md").write_text("# Hello Backup", encoding="utf-8")

        self.store: dict[str, dict] = {}
        self.fake_s3 = FakeS3Client(store=self.store)
        self._s3_patch = mock.patch.object(remote_backup, "_client_factory", lambda _cfg: self.fake_s3)
        self._s3_patch.start()

        app = FastAPI()
        app.include_router(backup_api.router)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self._s3_patch.stop()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _save_valid_config(self, **overrides) -> dict:
        payload = {
            "enabled": True,
            "endpoint": "https://fake-account.r2.cloudflarestorage.com",
            "region": "auto",
            "bucket": "private-backups",
            "prefix": "hub-backups",
            "access_key_id": "AKIAEXAMPLE123456",
            "secret_access_key": "SUPERSECRETKEYVALUE987654",
            "retain_count": 3,
            "interval_hours": 12,
            "test_connection": True,
        }
        payload.update(overrides)
        resp = self.client.put("/api/backup/remote/config", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_sigv4_signing_and_url_encoding(self) -> None:
        cfg = remote_backup.RemoteBackupConfig(
            endpoint="https://example.r2.cloudflarestorage.com",
            region="auto",
            bucket="my-bucket",
            access_key_id="AKIDTEST",
            secret_access_key="SECRETTEST",
        )
        captured: dict[str, httpx.Request] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["req"] = request
            return httpx.Response(200, text="")

        s3 = remote_backup.S3Client(cfg, transport=httpx.MockTransport(handler))
        s3.put_object("prefix/backup file.zip", b"hello-s3", content_type="application/zip")
        req = captured["req"]
        self.assertEqual(req.method, "PUT")
        self.assertIn("backup%20file.zip", str(req.url))
        self.assertTrue(req.headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDTEST/"))
        self.assertIn("x-amz-date", req.headers)
        self.assertIn("x-amz-content-sha256", req.headers)

    def test_encryption_roundtrip_and_wrong_passphrase(self) -> None:
        plain = b"PK\x03\x04fake-zip-content" * 100
        enc = remote_backup.encrypt_backup_bytes(plain, "correct-horse-battery-staple")
        self.assertTrue(remote_backup.is_encrypted_backup(enc))
        self.assertNotIn(b"fake-zip-content", enc)
        self.assertEqual(remote_backup.decrypt_backup_bytes(enc, "correct-horse-battery-staple"), plain)
        with self.assertRaises(remote_backup.RemoteBackupError) as ctx:
            remote_backup.decrypt_backup_bytes(enc, "wrong-password")
        self.assertEqual(ctx.exception.code, "remote_backup_decrypt_failed")

    def test_config_masking_and_secret_not_leaked(self) -> None:
        data = self._save_valid_config(passphrase="MY_TOP_SECRET_PASSPHRASE")
        raw_text = repr(data)
        self.assertNotIn("AKIAEXAMPLE123456", raw_text)
        self.assertNotIn("SUPERSECRETKEYVALUE987654", raw_text)
        self.assertNotIn("MY_TOP_SECRET_PASSPHRASE", raw_text)
        self.assertTrue(data["has_access_key_id"])
        self.assertTrue(data["has_secret_access_key"])
        self.assertTrue(data["has_passphrase"])
        self.assertTrue(data["tested"])
        self.assertEqual(data["prefix"], "hub-backups/")

        # GET endpoint also masks secrets
        get_resp = self.client.get("/api/backup/remote/config")
        self.assertEqual(get_resp.status_code, 200)
        g = get_resp.json()
        self.assertNotIn("SUPERSECRETKEYVALUE987654", get_resp.text)
        self.assertNotIn("MY_TOP_SECRET_PASSPHRASE", get_resp.text)
        self.assertEqual(g["secret_access_key_masked"], "********")
        self.assertEqual(g["passphrase_masked"], "********")

        # Partial update without secret fields keeps existing secrets
        upd = self.client.put("/api/backup/remote/config", json={"retain_count": 5, "test_connection": False})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["retain_count"], 5)
        self.assertTrue(upd.json()["has_secret_access_key"])
        self.assertTrue(upd.json()["has_passphrase"])

    def test_head_bucket_failure_blocks_save(self) -> None:
        self._save_valid_config(bucket="old-bucket")
        self.fake_s3.fail_head = remote_backup.RemoteBackupError(
            "remote_backup_auth_failed", "Forbidden", params={"status": 403}, status_code=403
        )
        resp = self.client.put(
            "/api/backup/remote/config",
            json={"bucket": "bad-bucket", "test_connection": True},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"]["code"], "remote_backup_auth_failed")
        # Previous valid bucket remains intact
        cfg = self.client.get("/api/backup/remote/config").json()
        self.assertEqual(cfg["bucket"], "old-bucket")

    def test_upload_list_prune_and_ignore_foreign_files(self) -> None:
        self._save_valid_config(retain_count=2)
        # Seed 3 older managed backups + 1 unrelated file + 1 other prefix file
        self.store["hub-backups/gemini-dashboard-backup-20260101_000001.zip"] = {"data": b"old1", "size": 4, "last_modified": "2026-01-01T00:00:01.000Z"}
        self.store["hub-backups/gemini-dashboard-backup-20260102_000002.zip"] = {"data": b"old2", "size": 4, "last_modified": "2026-01-02T00:00:02.000Z"}
        self.store["hub-backups/notes.txt"] = {"data": b"keep", "size": 4, "last_modified": "2026-01-01T00:00:00.000Z"}
        self.store["other-prefix/gemini-dashboard-backup-20260101_000001.zip"] = {"data": b"keep2", "size": 5, "last_modified": "2026-01-01T00:00:01.000Z"}

        run_resp = self.client.post("/api/backup/remote/run")
        self.assertEqual(run_resp.status_code, 200, run_resp.text)
        res = run_resp.json()
        self.assertTrue(res["ok"])
        self.assertFalse(res["encrypted"])
        self.assertEqual(res["pruned"], 1)
        self.assertIn("hub-backups/notes.txt", self.store)
        self.assertIn("other-prefix/gemini-dashboard-backup-20260101_000001.zip", self.store)
        self.assertNotIn("hub-backups/gemini-dashboard-backup-20260101_000001.zip", self.store)

        # Uploaded archive is a valid zip containing expected entries
        uploaded_bytes = self.store[res["key"]]["data"]
        with zipfile.ZipFile(io.BytesIO(uploaded_bytes), "r") as zf:
            names = zf.namelist()
            self.assertIn("dashboard.db", names)
            self.assertIn("manifest.json", names)
            self.assertIn("cookies/acc1.json", names)
            self.assertIn("exports/gemini/hello.md", names)

        # List endpoint returns newest first (2 managed backups)
        lst = self.client.get("/api/backup/remote/list").json()["items"]
        self.assertEqual(len(lst), 2)
        self.assertEqual(lst[0]["key"], res["key"])

    def test_encrypted_backup_and_restore_full_flow(self) -> None:
        self._save_valid_config(passphrase="my-enc-passphrase-123")
        run_resp = self.client.post("/api/backup/remote/run")
        self.assertEqual(run_resp.status_code, 200, run_resp.text)
        key = run_resp.json()["key"]
        self.assertTrue(key.endswith(".zip.enc"))
        self.assertTrue(run_resp.json()["encrypted"])

        # Raw object in S3 is encrypted (not a plain zip)
        raw_obj = self.store[key]["data"]
        self.assertTrue(remote_backup.is_encrypted_backup(raw_obj))

        # Mutate local data so we can prove restore brings it back
        (self.storage_root / "gemini" / "hello.md").write_text("# OVERWRITTEN", encoding="utf-8")
        (self.cookies_dir / "acc1.json").unlink()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO settings (key, value) VALUES ('marker', 'after_backup')")

        # Restore with wrong passphrase fails cleanly
        bad_restore = self.client.post("/api/backup/remote/restore", json={"key": key, "passphrase": "wrong"})
        self.assertEqual(bad_restore.status_code, 400)
        self.assertEqual(bad_restore.json()["detail"]["code"], "remote_backup_decrypt_failed")

        # Restore with saved passphrase succeeds
        ok_restore = self.client.post("/api/backup/remote/restore", json={"key": key})
        self.assertEqual(ok_restore.status_code, 200, ok_restore.text)
        r = ok_restore.json()
        self.assertTrue(r["ok"])
        self.assertTrue(r["restored_db"])
        self.assertEqual(r["restored_cookies"], 1)
        self.assertEqual(r["restored_exports"], 1)
        self.assertTrue((self.data_dir / r["rollback_snapshot_name"]).exists())

        # Verify restored files & cookie 600 mode
        self.assertEqual((self.storage_root / "gemini" / "hello.md").read_text(encoding="utf-8"), "# Hello Backup")
        cookie_file = self.cookies_dir / "acc1.json"
        self.assertTrue(cookie_file.exists())
        mode = oct(os.stat(cookie_file).st_mode & 0o777)
        self.assertEqual(mode, "0o600")

        # Verify DB restored (marker gone)
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute("SELECT value FROM settings WHERE key='marker'").fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()

    def test_failed_backup_records_status_without_leaking_secrets(self) -> None:
        self._save_valid_config()
        self.fake_s3.fail_put = remote_backup.RemoteBackupError(
            "remote_backup_http_error",
            "S3 put_object failed (HTTP 500)",
            params={"status": 500, "action": "put_object"},
            status_code=500,
        )
        resp = self.client.post("/api/backup/remote/run")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"]["code"], "remote_backup_http_error")

        cfg = self.client.get("/api/backup/remote/config").json()
        last = cfg["last_backup"]
        self.assertEqual(last["status"], "failed")
        self.assertEqual(last["error_code"], "remote_backup_http_error")
        self.assertTrue(last["last_at"])
        self.assertNotIn("SUPERSECRETKEYVALUE987654", repr(last))

    def test_legacy_export_and_restore_still_work(self) -> None:
        exp_resp = self.client.get("/api/backup/export")
        self.assertEqual(exp_resp.status_code, 200)
        self.assertEqual(exp_resp.headers["content-type"], "application/zip")
        zip_bytes = exp_resp.content
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertIn("dashboard.db", zf.namelist())
            self.assertIn("manifest.json", zf.namelist())

        (self.storage_root / "gemini" / "hello.md").write_text("# CHANGED", encoding="utf-8")
        rst_resp = self.client.post(
            "/api/backup/restore",
            files={"file": ("backup.zip", zip_bytes, "application/zip")},
        )
        self.assertEqual(rst_resp.status_code, 200, rst_resp.text)
        self.assertTrue(rst_resp.json()["ok"])
        self.assertEqual((self.storage_root / "gemini" / "hello.md").read_text(encoding="utf-8"), "# Hello Backup")


if __name__ == "__main__":
    unittest.main()
