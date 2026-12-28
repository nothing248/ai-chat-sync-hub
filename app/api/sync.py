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


@router.get("/status")
def get_status():
    settings = get_all_settings()
    return {
        "state": dict(sync_state),
        "schedule": {
            "enabled": settings.get("schedule_enabled", "false") == "true",
            "time": settings.get("schedule_time", "03:00"),
            "last_scheduled_date": settings.get("last_scheduled_date", ""),
        },
    }


@router.post("/trigger")
async def trigger_sync(payload: TriggerRequest):
    if sync_state["running"]:
        raise HTTPException(status_code=409, detail="当前已有同步任务正在运行")

    platform = payload.platform if is_valid_platform(payload.platform) else None
    if payload.account_id is not None:
        with get_conn() as conn:
            row = conn.execute("SELECT id, name, platform FROM accounts WHERE id = ?", (payload.account_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        target_label = f"账号 {row['name']} ({row['platform'] or 'gemini'})"
    elif platform:
        target_label = f"平台 {platform} 全部启用账号"
    else:
        target_label = "全部启用账号"

    log_event("INFO", "sync", f"收到手动同步请求: {target_label}")
    asyncio.create_task(
        run_sync_job(
            account_id=payload.account_id,
            platform=platform,
            trigger_type="manual",
            max_items=payload.max_items,
        )
    )
    return {"ok": True, "message": f"已启动后台同步任务（{target_label}）"}


@router.post("/stop")
def stop_sync():
    if not sync_state["running"]:
        return {"ok": True, "message": "当前无运行中的同步任务"}
    sync_state["stop_requested"] = True
    log_event("WARNING", "sync", "已发出停止同步请求，将在当前会话完成后中止")
    return {"ok": True, "message": "已发送停止信号"}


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
    log_event("INFO", "scheduler", f"更新定时计划: enabled={payload.enabled}, time={t}")
    return {"ok": True, "schedule": {"enabled": payload.enabled, "time": t}}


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
