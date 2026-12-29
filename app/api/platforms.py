"""平台概览与卡片统计 API"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.config import BASE_DIR, DATA_DIR
from app.db import get_conn, today_str
from app.platforms import list_platform_defs

router = APIRouter(prefix="/api/platforms", tags=["platforms"])

BACKFILL_STATE_FILE = DATA_DIR / "aimode_backfill_state.json"
BACKFILL_PID_FILE = DATA_DIR / "aimode_backfill.pid"
BACKFILL_STOP_FILE = DATA_DIR / "aimode_backfill.stop"
BACKFILL_LOG_FILE = DATA_DIR / "aimode_backfill.log"
BACKFILL_SCRIPT = BASE_DIR / "scripts" / "aimode_backfill_daemon.py"


class BackfillRequest(BaseModel):
    account_id: int | None = None
    batch_size: int = 25
    delay_seconds: float = 2.5
    cooldown_minutes: int = 25


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_backfill_status(account_id: int | None = None) -> dict:
    state: dict = {}
    if BACKFILL_STATE_FILE.exists():
        try:
            state = json.loads(BACKFILL_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    pid = None
    if BACKFILL_PID_FILE.exists():
        try:
            pid = int(BACKFILL_PID_FILE.read_text(encoding="utf-8").strip())
        except Exception:
            pid = None
    if not pid and isinstance(state.get("pid"), int):
        pid = state.get("pid")
    alive = _pid_alive(pid)

    with get_conn() as conn:
        if account_id:
            total = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND platform = 'ai_mode'",
                (account_id,),
            ).fetchone()[0]
            complete = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND platform = 'ai_mode' AND extra_meta LIKE '%\"has_model_reply\": true%' AND extra_meta LIKE '%\"citations_granularity\": \"turn\"%'",
                (account_id,),
            ).fetchone()[0]
        else:
            total = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE platform = 'ai_mode'"
            ).fetchone()[0]
            complete = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE platform = 'ai_mode' AND extra_meta LIKE '%\"has_model_reply\": true%' AND extra_meta LIKE '%\"citations_granularity\": \"turn\"%'",
            ).fetchone()[0]
    incomplete = max(0, total - complete)
    rate = round((complete / total) * 100, 1) if total > 0 else 100.0

    status = state.get("status") or "idle"
    if not alive and status in ("starting", "running", "cooling"):
        status = "idle"

    return {
        "running": alive,
        "pid": pid if alive else None,
        "status": status,
        "batch_num": state.get("batch_num", 0),
        "batch_size": state.get("batch_size", 25),
        "delay_seconds": state.get("delay_seconds", 2.5),
        "cooldown_minutes": state.get("cooldown_minutes", 25),
        "cooldown_until": state.get("cooldown_until", ""),
        "last_stop_reason": state.get("last_stop_reason", ""),
        "last_title": state.get("last_title", ""),
        "filled_total": state.get("filled_total", 0),
        "failed_total": state.get("failed_total", 0),
        "total_conversations": total,
        "complete_count": complete,
        "incomplete_count": incomplete,
        "completeness_rate": rate,
        "updated_at": state.get("updated_at", ""),
        "message": state.get("message", "空闲" if incomplete > 0 else "全部完整"),
        "message_code": state.get("message_code") or ("idle" if incomplete > 0 else "backfill_all_complete"),
        "message_params": state.get("message_params") or {"total": total},
    }


def maybe_resume_aimode_backfill() -> bool:
    """服务启动时检查是否存在未完成的自动恢复回填任务；若存在且未手动停止，自动拉起守护进程。"""
    if BACKFILL_STOP_FILE.exists() or not BACKFILL_STATE_FILE.exists():
        return False
    try:
        state = json.loads(BACKFILL_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not state.get("auto_resume") or state.get("status") not in ("cooling", "starting", "running"):
        return False
    cur = _read_backfill_status(account_id=state.get("account_id"))
    if cur["running"] or cur["incomplete_count"] == 0:
        return False
    account_id = int(state.get("account_id") or 0)
    if account_id <= 0:
        return False
    req = BackfillRequest(
        account_id=account_id,
        batch_size=int(state.get("batch_size") or 25),
        delay_seconds=float(state.get("delay_seconds") or 2.5),
        cooldown_minutes=int(state.get("cooldown_minutes") or 25),
    )
    trigger_aimode_backfill(req)
    return True


@router.get("/ai_mode/backfill/status")
def get_aimode_backfill_status(account_id: int | None = None):
    return _read_backfill_status(account_id=account_id)


@router.post("/ai_mode/backfill")
def trigger_aimode_backfill(payload: BackfillRequest):
    cur = _read_backfill_status(account_id=payload.account_id)
    if cur["running"]:
        return {
            "ok": True,
            "already_running": True,
            "message": "回填守护进程已在运行中",
            "message_code": "backfill_already_running",
            "message_params": {},
            "state": cur,
        }

    target_id = payload.account_id
    if not target_id:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM accounts WHERE platform = 'ai_mode' AND enabled = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到启用的 AI Mode 账号")
        target_id = row["id"]

    BACKFILL_STOP_FILE.unlink(missing_ok=True)
    BACKFILL_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    log_fp = open(BACKFILL_LOG_FILE, "a", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(BASE_DIR)}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            str(BACKFILL_SCRIPT),
            "--account-id",
            str(target_id),
            "--batch-size",
            str(max(1, min(payload.batch_size, 50))),
            "--delay",
            str(max(1.0, min(payload.delay_seconds, 30.0))),
            "--cooldown-min",
            str(max(1, min(payload.cooldown_minutes, 120))),
        ],
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=env,
        cwd=str(BASE_DIR),
        start_new_session=True,
        close_fds=True,
    )
    BACKFILL_PID_FILE.write_text(f"{proc.pid}\n", encoding="utf-8")
    return {
        "ok": True,
        "pid": proc.pid,
        "message": f"已启动独立回填守护进程（PID {proc.pid}，每批 {payload.batch_size} 条、间隔 {payload.delay_seconds}s、冷却 {payload.cooldown_minutes} 分钟）",
        "message_code": "backfill_started",
        "message_params": {
            "pid": proc.pid,
            "batch_size": payload.batch_size,
            "delay": payload.delay_seconds,
            "cooldown_min": payload.cooldown_minutes,
        },
    }


@router.post("/ai_mode/backfill/stop")
def stop_aimode_backfill():
    cur = _read_backfill_status()
    if not cur["running"]:
        return {
            "ok": True,
            "message": "当前无运行中的回填守护进程",
            "message_code": "backfill_not_running",
            "message_params": {},
        }
    BACKFILL_STOP_FILE.write_text("stop\n", encoding="utf-8")
    return {
        "ok": True,
        "message": "已发送停止信号，守护进程将在当前请求结束后退出",
        "message_code": "backfill_stop_sent",
        "message_params": {},
    }


@router.get("")
def list_platforms():
    today = today_str()
    defs = list_platform_defs()
    result = []

    with get_conn() as conn:
        for pdef in defs:
            pid = pdef["id"]
            acc_total = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE platform = ?", (pid,)
            ).fetchone()[0]
            acc_enabled = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE platform = ? AND enabled = 1", (pid,)
            ).fetchone()[0]
            acc_valid = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE platform = ? AND cookie_status = 'valid'",
                (pid,),
            ).fetchone()[0]
            acc_error = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE platform = ? AND (cookie_status IN ('invalid', 'error') OR last_sync_status = 'failed')",
                (pid,),
            ).fetchone()[0]
            conv_total = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE platform = ? AND (deleted_at IS NULL OR deleted_at = '')", (pid,)
            ).fetchone()[0]
            if pid == "ai_mode":
                complete_count = conn.execute(
                    "SELECT COUNT(*) FROM conversations WHERE platform = ? AND (deleted_at IS NULL OR deleted_at = '') AND extra_meta LIKE '%\"has_model_reply\": true%'",
                    (pid,),
                ).fetchone()[0]
            elif pid == "files":
                complete_count = conn.execute(
                    "SELECT COUNT(*) FROM conversations WHERE platform = ? AND (deleted_at IS NULL OR deleted_at = '') AND extra_meta LIKE '%\"conversion_status\": \"success\"%'",
                    (pid,),
                ).fetchone()[0]
            else:
                complete_count = conv_total
            incomplete_count = max(0, conv_total - complete_count)
            completeness_rate = round((complete_count / conv_total) * 100, 1) if conv_total > 0 else 100.0
            today_added = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE platform = ? AND substr(first_synced_at, 1, 10) = ?",
                (pid, today),
            ).fetchone()[0]
            today_updated = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE platform = ? AND change_status = 'updated' AND substr(last_synced_at, 1, 10) = ?",
                (pid, today),
            ).fetchone()[0]
            last_run = conn.execute(
                "SELECT id, account_name, status, started_at, finished_at, added_count, updated_count, failed_count, error_category FROM sync_runs WHERE platform = ? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()

            result.append(
                {
                    **pdef,
                    "stats": {
                        "accounts_total": acc_total,
                        "accounts_enabled": acc_enabled,
                        "accounts_valid": acc_valid,
                        "accounts_error": acc_error,
                        "conversations_total": conv_total,
                        "complete_count": complete_count,
                        "incomplete_count": incomplete_count,
                        "completeness_rate": completeness_rate,
                        "today_added": today_added,
                        "today_updated": today_updated,
                    },
                    "last_run": dict(last_run) if last_run else None,
                }
            )

    return {"platforms": result}
