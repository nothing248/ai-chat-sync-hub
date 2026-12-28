"""3. 同步管理 API"""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import get_all_settings, get_conn, set_settings
from app.logging_util import log_event
from app.platforms import is_valid_platform
from app.sync_engine import run_sync_job, sync_state

router = APIRouter(prefix="/api/sync", tags=["sync"])


class TriggerRequest(BaseModel):
    account_id: int | None = None
    platform: str | None = None
    max_items: int | None = None


class ScheduleUpdate(BaseModel):
    enabled: bool
    time: str


class AccountScheduleUpdate(BaseModel):
    enabled: bool | None = None
    time: str = ""


def _resolve_effective_schedule(row: dict, global_enabled: bool, global_time: str) -> dict:
    raw_en = row.get("schedule_enabled")
    raw_time = (row.get("schedule_time") or "").strip()
    eff_enabled = global_enabled if raw_en is None else bool(raw_en)
    eff_time = raw_time or global_time
    return {
        "account_id": row["id"],
        "account_name": row["name"],
        "platform": row.get("platform") or "gemini",
        "account_enabled": bool(row.get("enabled", 1)),
        "schedule_enabled": None if raw_en is None else bool(raw_en),
        "schedule_time": raw_time,
        "last_scheduled_date": (row.get("last_scheduled_date") or "").strip(),
        "effective_enabled": eff_enabled,
        "effective_time": eff_time,
        "is_override": (raw_en is not None) or bool(raw_time),
    }


@router.get("/status")
def get_status(platform: str | None = None):
    settings = get_all_settings()
    global_enabled = settings.get("schedule_enabled", "false") == "true"
    global_time = (settings.get("schedule_time") or "03:00").strip()
    with get_conn() as conn:
        if is_valid_platform(platform):
            rows = conn.execute(
                "SELECT id, name, platform, enabled, schedule_enabled, schedule_time, last_scheduled_date FROM accounts WHERE platform = ? ORDER BY id ASC",
                (platform,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, name, platform, enabled, schedule_enabled, schedule_time, last_scheduled_date FROM accounts ORDER BY id ASC"
            ).fetchall()
    account_schedules = [
        _resolve_effective_schedule(dict(r), global_enabled, global_time) for r in rows
    ]
    return {
        "state": dict(sync_state),
        "schedule": {
            "enabled": global_enabled,
            "time": global_time,
            "last_scheduled_date": settings.get("last_scheduled_date", ""),
        },
        "account_schedules": account_schedules,
    }


@router.post("/trigger")
async def trigger_sync(payload: TriggerRequest):
    if sync_state["running"]:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "sync_already_running",
                "message": "当前已有同步任务正在运行",
                "params": {},
            },
        )

    platform = payload.platform if is_valid_platform(payload.platform) else None
    if payload.account_id is not None:
        with get_conn() as conn:
            row = conn.execute("SELECT id, name, platform FROM accounts WHERE id = ?", (payload.account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        target_label = f"account {row['name']} ({row['platform'] or 'gemini'})"
    elif platform:
        target_label = f"platform {platform} (all enabled)"
    else:
        target_label = "all enabled accounts"

    log_event(
        "INFO",
        "sync",
        f"Manual sync requested: {target_label}",
        event_code="sync_manual_requested",
        event_params={"target": target_label},
    )
    asyncio.create_task(
        run_sync_job(
            account_id=payload.account_id,
            platform=platform,
            trigger_type="manual",
            max_items=payload.max_items,
        )
    )
    return {
        "ok": True,
        "message": f"已启动后台同步任务（{target_label}）",
        "message_code": "sync_started",
        "message_params": {"target": target_label},
    }


@router.post("/pause")
def pause_sync():
    if not sync_state["running"]:
        return {
            "ok": True,
            "message": "当前无运行中的同步任务",
            "message_code": "sync_no_running_task",
            "message_params": {},
        }
    if not sync_state.get("paused"):
        sync_state["paused"] = True
        log_event(
            "INFO",
            "sync",
            "Pause sync requested; waiting for resume or stop",
            event_code="sync_pause_requested",
        )
    return {
        "ok": True,
        "message": "已暂停同步任务",
        "message_code": "sync_paused",
        "message_params": {},
    }


@router.post("/resume")
def resume_sync():
    if not sync_state["running"]:
        return {
            "ok": True,
            "message": "当前无运行中的同步任务",
            "message_code": "sync_no_running_task",
            "message_params": {},
        }
    if sync_state.get("paused"):
        sync_state["paused"] = False
        log_event(
            "INFO",
            "sync",
            "Sync resumed",
            event_code="sync_resumed",
        )
    return {
        "ok": True,
        "message": "已恢复同步任务",
        "message_code": "sync_resumed",
        "message_params": {},
    }


@router.post("/stop")
def stop_sync():
    if not sync_state["running"]:
        return {
            "ok": True,
            "message": "当前无运行中的同步任务",
            "message_code": "sync_no_running_task",
            "message_params": {},
        }
    sync_state["stop_requested"] = True
    sync_state["paused"] = False
    log_event(
        "WARNING",
        "sync",
        "已发出停止同步请求，将在当前会话完成后中止",
        event_code="sync_stop_requested",
    )
    return {
        "ok": True,
        "message": "已发送停止信号",
        "message_code": "sync_stop_sent",
        "message_params": {},
    }


@router.put("/schedule")
def update_schedule(payload: ScheduleUpdate):
    t = payload.time.strip()
    if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", t):
        raise HTTPException(status_code=400, detail="时间格式必须为 HH:MM（24小时制）")
    set_settings(
        {
            "schedule_enabled": "true" if payload.enabled else "false",
            "schedule_time": t,
        }
    )
    log_event("INFO", "scheduler", f"更新全局默认定时计划: enabled={payload.enabled}, time={t}", event_code="schedule_global_updated", event_params={"enabled": payload.enabled, "time": t})
    return {"ok": True, "schedule": {"enabled": payload.enabled, "time": t}}


@router.put("/accounts/{account_id}/schedule")
def update_account_schedule(account_id: int, payload: AccountScheduleUpdate):
    t = (payload.time or "").strip()
    if t and not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", t):
        raise HTTPException(status_code=400, detail="时间格式必须为 HH:MM（24小时制），或留空跟随全局")
    en_val = None if payload.enabled is None else (1 if payload.enabled else 0)
    with get_conn() as conn:
        row = conn.execute("SELECT id, name, platform FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        conn.execute(
            "UPDATE accounts SET schedule_enabled = ?, schedule_time = ? WHERE id = ?",
            (en_val, t, account_id),
        )
        updated = conn.execute(
            "SELECT id, name, platform, enabled, schedule_enabled, schedule_time, last_scheduled_date FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
    settings = get_all_settings()
    global_enabled = settings.get("schedule_enabled", "false") == "true"
    global_time = (settings.get("schedule_time") or "03:00").strip()
    resolved = _resolve_effective_schedule(dict(updated), global_enabled, global_time)
    mode_desc = "跟随全局" if en_val is None else ("独立开启" if en_val == 1 else "独立停用")
    log_event("INFO", "scheduler", f"更新账号 [{row['platform']}] {row['name']} 独立定时计划: {mode_desc}, time={t or '跟随全局'}", event_code="schedule_account_updated", event_params={"platform": row["platform"], "account": row["name"], "time": t or "global"})
    return {"ok": True, "account_schedule": resolved}


@router.get("/history")
def get_history(platform: str | None = None, limit: int = 50):
    safe_limit = max(1, min(limit, 200))
    with get_conn() as conn:
        if is_valid_platform(platform):
            rows = conn.execute(
                "SELECT * FROM sync_runs WHERE platform = ? ORDER BY id DESC LIMIT ?",
                (platform, safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (safe_limit,)
            ).fetchall()
    return {"history": [dict(r) for r in rows]}
