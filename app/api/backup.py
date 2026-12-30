"""全部数据备份与恢复 API（数据库 + Cookie + Markdown 会话）"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app import __version__
from app.config import COOKIES_DIR, DATA_DIR, DB_PATH, DEFAULT_STORAGE_ROOT, ensure_dirs
from app.db import get_all_settings
from app.logging_util import log_event
from app.remote_backup import (
    RemoteBackupError,
    build_candidate_config,
    decrypt_backup_bytes,
    get_public_remote_backup_config,
    get_s3_client,
    is_encrypted_backup,
    list_remote_backups,
    load_remote_backup_config,
    run_remote_backup_async,
    save_remote_backup_config,
)

router = APIRouter(prefix="/api/backup", tags=["backup"])


def _get_storage_root() -> Path:
    settings = get_all_settings()
    return Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT)).expanduser().resolve()


def _is_safe_zip_member(name: str) -> bool:
    if not name or name.startswith("/") or name.startswith("\\"):
        return False
    p = PurePosixPath(name.replace("\\", "/"))
    return ".." not in p.parts


def _snapshot_sqlite(src: Path, dst: Path) -> None:
    src_conn = sqlite3.connect(str(src), timeout=30)
    dst_conn = sqlite3.connect(str(dst), timeout=30)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def build_full_backup_zip() -> tuple[bytes, str, int, int]:
    """Build full backup zip archive in memory. Returns (zip_bytes, filename, cookie_count, export_count)."""
    ensure_dirs()
    storage_root = _get_storage_root()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    buf = io.BytesIO()
    cookie_count = 0
    export_count = 0

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        if DB_PATH.exists():
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
                tmp_db = Path(tf.name)
            try:
                _snapshot_sqlite(DB_PATH, tmp_db)
                zf.write(tmp_db, arcname="dashboard.db")
            finally:
                tmp_db.unlink(missing_ok=True)

        if COOKIES_DIR.exists():
            for p in COOKIES_DIR.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(COOKIES_DIR).as_posix()
                    zf.write(p, arcname=f"cookies/{rel}")
                    cookie_count += 1

        if storage_root.exists():
            for p in storage_root.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(storage_root).as_posix()
                    zf.write(p, arcname=f"exports/{rel}")
                    export_count += 1

        manifest = {
            "app": "gemini-sync-dashboard",
            "version": __version__,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "storage_root": str(storage_root),
            "cookie_files": cookie_count,
            "export_files": export_count,
            "has_db": DB_PATH.exists(),
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

    filename = f"gemini-dashboard-backup-{ts}.zip"
    return buf.getvalue(), filename, cookie_count, export_count


@router.get("/export")
def export_full_backup():
    raw_zip, filename, cookie_count, export_count = build_full_backup_zip()
    log_event("INFO", "backup", f"导出全部数据备份包 {filename}（cookie={cookie_count}, exports={export_count}）", event_code="backup_exported", event_params={"file": filename, "cookies": cookie_count, "exports": export_count})
    return StreamingResponse(
        io.BytesIO(raw_zip),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def restore_from_zip_bytes(raw: bytes) -> dict[str, Any]:
    """Validate and restore full backup from zip bytes, creating a rollback snapshot first."""
    ensure_dirs()
    if not raw:
        raise HTTPException(status_code=400, detail="上传的备份包为空")
    if len(raw) > 512 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="备份包过大（限制 512MB）")

    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), mode="r")
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="不是有效的 ZIP 备份包") from exc

    with zf:
        names = zf.namelist()
        for n in names:
            if not _is_safe_zip_member(n):
                raise HTTPException(status_code=400, detail=f"备份包包含不安全路径: {n}")

        has_db = "dashboard.db" in names
        has_manifest = "manifest.json" in names
        if not has_db and not has_manifest:
            raise HTTPException(status_code=400, detail="无效的备份包：缺少 dashboard.db 或 manifest.json")

        # 恢复前生成回滚快照
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        snapshot_dir = DATA_DIR / f"backup_before_restore_{ts}"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        if DB_PATH.exists():
            _snapshot_sqlite(DB_PATH, snapshot_dir / "dashboard.db")
        if COOKIES_DIR.exists():
            shutil.copytree(COOKIES_DIR, snapshot_dir / "cookies", dirs_exist_ok=True)

        restored_db = False
        restored_cookies = 0
        restored_exports = 0
        storage_root = _get_storage_root()
        storage_root.mkdir(parents=True, exist_ok=True)

        if has_db:
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
                tmp_db = Path(tf.name)
            try:
                tmp_db.write_bytes(zf.read("dashboard.db"))
                # 简单校验 SQLite 合法性
                chk = sqlite3.connect(str(tmp_db))
                try:
                    chk.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
                finally:
                    chk.close()
                _snapshot_sqlite(tmp_db, DB_PATH)
                restored_db = True
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"数据库恢复失败: {exc}") from exc
            finally:
                tmp_db.unlink(missing_ok=True)

        for n in names:
            if n.endswith("/"):
                continue
            if n.startswith("cookies/"):
                rel = n[len("cookies/") :]
                target = COOKIES_DIR / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(n))
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
                restored_cookies += 1
            elif n.startswith("exports/"):
                rel = n[len("exports/") :]
                target = storage_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(n))
                restored_exports += 1

        try:
            os.chmod(COOKIES_DIR, 0o700)
        except OSError:
            pass

    log_event(
        "INFO",
        "backup",
        f"备份恢复完成: db={restored_db}, cookies={restored_cookies}, exports={restored_exports}, rollback={snapshot_dir.name}",
        event_code="backup_restored",
        event_params={
            "db": restored_db,
            "cookies": restored_cookies,
            "exports": restored_exports,
            "rollback": snapshot_dir.name,
        },
    )
    return {
        "ok": True,
        "restored_db": restored_db,
        "restored_cookies": restored_cookies,
        "restored_exports": restored_exports,
        "rollback_snapshot": str(snapshot_dir),
        "rollback_snapshot_name": snapshot_dir.name,
        "message_code": "backup_restored",
        "message_params": {
            "cookies": restored_cookies,
            "exports": restored_exports,
            "snapshot": snapshot_dir.name,
        },
    }


@router.post("/restore")
async def restore_full_backup(file: UploadFile = File(...)):
    raw = await file.read()
    return restore_from_zip_bytes(raw)


# --- Remote R2/S3 Backup API ---


class RemoteBackupConfigUpdate(BaseModel):
    enabled: bool | None = None
    endpoint: str | None = None
    region: str | None = None
    bucket: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    prefix: str | None = None
    retain_count: int | None = None
    interval_hours: int | None = None
    passphrase: str | None = None
    clear_credentials: bool = False
    clear_passphrase: bool = False
    test_connection: bool = True


class RemoteBackupRestoreRequest(BaseModel):
    key: str
    passphrase: str | None = None


def _remote_err(exc: RemoteBackupError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": exc.code, "message": exc.message, "params": exc.params},
    )


@router.get("/remote/config")
def get_remote_backup_config_api():
    return get_public_remote_backup_config()


@router.put("/remote/config")
def update_remote_backup_config_api(payload: RemoteBackupConfigUpdate):
    try:
        candidate = build_candidate_config(payload.model_dump(exclude_unset=True))
    except RemoteBackupError as exc:
        raise _remote_err(exc) from exc

    tested = False
    if payload.test_connection and candidate.is_complete:
        try:
            get_s3_client(candidate).head_bucket()
            tested = True
        except RemoteBackupError as exc:
            log_event(
                "WARNING",
                "remote_backup",
                f"Remote backup connectivity test failed during save ({exc.code})",
                event_code="remote_backup_test_failed",
                event_params={"error": exc.code},
            )
            raise _remote_err(exc) from exc

    save_remote_backup_config(candidate)
    pub = get_public_remote_backup_config()
    log_event(
        "INFO",
        "remote_backup",
        f"Remote backup config updated (enabled={candidate.enabled}, bucket={candidate.bucket}, tested={tested})",
        event_code="remote_backup_config_updated",
        event_params={
            "enabled": candidate.enabled,
            "bucket": candidate.bucket,
            "retain": candidate.retain_count,
            "interval_hours": candidate.interval_hours,
            "has_passphrase": pub["has_passphrase"],
        },
    )
    return {"ok": True, "tested": tested, **pub}


@router.post("/remote/test")
def test_remote_backup_api():
    cfg = load_remote_backup_config()
    if not cfg.is_complete:
        raise _remote_err(RemoteBackupError("remote_backup_not_configured", "Remote backup is not configured"))
    try:
        get_s3_client(cfg).head_bucket()
    except RemoteBackupError as exc:
        log_event(
            "WARNING",
            "remote_backup",
            f"Remote backup connectivity test failed ({exc.code})",
            event_code="remote_backup_test_failed",
            event_params={"error": exc.code},
        )
        raise _remote_err(exc) from exc
    log_event(
        "INFO",
        "remote_backup",
        f"Remote backup connectivity test succeeded (bucket={cfg.bucket})",
        event_code="remote_backup_test_ok",
        event_params={"bucket": cfg.bucket},
    )
    return {"ok": True, "bucket": cfg.bucket, "message_code": "remote_backup_test_ok"}


@router.post("/remote/run")
async def run_remote_backup_api():
    try:
        res = await run_remote_backup_async(build_zip_fn=build_full_backup_zip, trigger_type="manual")
    except RemoteBackupError as exc:
        raise _remote_err(exc) from exc
    return {
        **res,
        "last_backup": get_public_remote_backup_config()["last_backup"],
        "message_code": "remote_backup_ok",
        "message_params": {"filename": res["filename"], "size": res["size"]},
    }


@router.get("/remote/list")
def list_remote_backups_api():
    try:
        items = list_remote_backups()
    except RemoteBackupError as exc:
        raise _remote_err(exc) from exc
    return {"ok": True, "items": items}


@router.post("/remote/restore")
def restore_remote_backup_api(payload: RemoteBackupRestoreRequest):
    cfg = load_remote_backup_config()
    if not cfg.is_complete:
        raise _remote_err(RemoteBackupError("remote_backup_not_configured", "Remote backup is not configured"))

    key = (payload.key or "").strip()
    if not key or ".." in PurePosixPath(key.replace("\\", "/")).parts:
        raise _remote_err(RemoteBackupError("remote_backup_invalid_key", "Invalid remote backup key"))

    try:
        raw = get_s3_client(cfg).get_object(key)
        if is_encrypted_backup(raw) or key.endswith(".enc"):
            passphrase = payload.passphrase if payload.passphrase else cfg.passphrase
            raw = decrypt_backup_bytes(raw, passphrase)
        res = restore_from_zip_bytes(raw)
    except RemoteBackupError as exc:
        log_event(
            "ERROR",
            "remote_backup",
            f"Remote backup restore failed ({exc.code})",
            event_code="remote_backup_restore_failed",
            event_params={"error": exc.code},
        )
        raise _remote_err(exc) from exc
    except HTTPException as exc:
        log_event(
            "ERROR",
            "remote_backup",
            f"Remote backup restore failed (HTTP {exc.status_code})",
            event_code="remote_backup_restore_failed",
            event_params={"error": f"http_{exc.status_code}"},
        )
        raise

    log_event(
        "INFO",
        "remote_backup",
        f"Remote backup restored from {key} (rollback={res['rollback_snapshot_name']})",
        event_code="remote_backup_restored",
        event_params={"key": key, "rollback": res["rollback_snapshot_name"]},
    )
    return {**res, "restored_from_key": key}
