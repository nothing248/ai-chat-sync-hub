"""轻量每日定时同步调度器"""
from __future__ import annotations

import asyncio
from datetime import datetime

from app.db import get_all_settings, set_settings
from app.logging_util import log_event
from app.sync_engine import run_sync_job, sync_state


async def scheduler_loop(stop_event: asyncio.Event) -> None:
    log_event("INFO", "scheduler", "定时同步与 Cookie 保活调度器已启动（使用服务器本地时间）")
    last_keepalive_ts = 0.0
    while not stop_event.is_set():
        try:
            settings = get_all_settings()
            enabled = settings.get("schedule_enabled", "false") == "true"
            schedule_time = (settings.get("schedule_time") or "03:00").strip()
            last_date = (settings.get("last_scheduled_date") or "").strip()

            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")

            if enabled and last_date != today and hhmm == schedule_time and not sync_state["running"]:
                set_settings({"last_scheduled_date": today})
                log_event("INFO", "scheduler", f"到达定时计划 {schedule_time}，触发全量同步")
                asyncio.create_task(run_sync_job(account_id=None, trigger_type="scheduled"))

            # 轻量 Cookie 保活心跳（按 keepalive_interval_minutes 执行，默认 30 分钟）
            ka_enabled = settings.get("keepalive_enabled", "true") == "true"
            ka_interval = max(10, int(settings.get("keepalive_interval_minutes") or 30)) * 60
            now_epoch = now.timestamp()
            if ka_enabled and not sync_state["running"] and (now_epoch - last_keepalive_ts) >= ka_interval:
                last_keepalive_ts = now_epoch
                from app.keepalive import run_keepalive_once

                asyncio.create_task(run_keepalive_once())
        except Exception as exc:
            log_event("ERROR", "scheduler", f"调度器异常: {exc}")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            pass
    log_event("INFO", "scheduler", "定时同步调度器已停止")
