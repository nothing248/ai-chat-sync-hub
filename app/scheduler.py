"""轻量每日定时同步调度器"""
from __future__ import annotations

import asyncio
from datetime import datetime

from app.db import get_all_settings, get_conn, set_settings
from app.logging_util import log_event
from app.sync_engine import run_sync_job, sync_state


def get_due_scheduled_account_ids(today: str, hhmm: str) -> list[tuple[int, str, str]]:
    """计算当前分钟到达定时计划的启用账号列表 [(account_id, name, eff_time), ...]"""
    settings = get_all_settings()
    global_enabled = settings.get("schedule_enabled", "false") == "true"
    global_time = (settings.get("schedule_time") or "03:00").strip()

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, name, schedule_enabled, schedule_time, last_scheduled_date
            FROM accounts
            WHERE enabled = 1
            ORDER BY id ASC
            """
        ).fetchall()

    due: list[tuple[int, str, str]] = []
    for r in rows:
        raw_en = r["schedule_enabled"]
        eff_enabled = global_enabled if raw_en is None else bool(raw_en)
        eff_time = (r["schedule_time"] or "").strip() or global_time
        last_date = (r["last_scheduled_date"] or "").strip()
        if eff_enabled and last_date != today and eff_time == hhmm:
            due.append((int(r["id"]), r["name"], eff_time))
    return due


async def scheduler_loop(stop_event: asyncio.Event) -> None:
    log_event(
        "INFO",
        "scheduler",
        "定时同步与 Cookie 保活调度器已启动（支持按账号独立定时，使用服务器本地时间）",
        event_code="scheduler_started",
    )
    while not stop_event.is_set():
        try:
            settings = get_all_settings()
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")

            if not sync_state["running"]:
                due = get_due_scheduled_account_ids(today, hhmm)
                if due:
                    target_id, target_name, eff_time = due[0]
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE accounts SET last_scheduled_date = ? WHERE id = ?",
                            (today, target_id),
                        )
                    log_event(
                        "INFO",
                        "scheduler",
                        f"账号 {target_name} 到达定时计划 {eff_time}，触发单账号同步",
                        event_code="scheduler_triggered",
                        event_params={"account": target_name, "time": eff_time},
                    )
                    asyncio.create_task(run_sync_job(account_id=target_id, trigger_type="scheduled"))

            # 轻量 Cookie 保活心跳（默认 10 分钟，下限 9 分钟匹配 Google 1PSIDTS 续期窗口；持久化 last_keepalive_ts 防重启连打）
            ka_enabled = settings.get("keepalive_enabled", "true") == "true"
            ka_interval = max(9, int(settings.get("keepalive_interval_minutes") or 10)) * 60
            try:
                last_ka_ts = float(settings.get("last_keepalive_ts") or 0.0)
            except (TypeError, ValueError):
                last_ka_ts = 0.0
            now_epoch = now.timestamp()
            if ka_enabled and not sync_state["running"] and (now_epoch - last_ka_ts) >= ka_interval:
                set_settings({"last_keepalive_ts": str(now_epoch)})
                from app.keepalive import run_keepalive_once

                asyncio.create_task(run_keepalive_once(min_interval_seconds=max(60, ka_interval - 30)))
        except Exception as exc:
            log_event(
                "ERROR",
                "scheduler",
                f"调度器异常: {exc}",
                event_code="scheduler_error",
                event_params={"error": str(exc)},
            )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            pass
    log_event("INFO", "scheduler", "定时同步调度器已停止", event_code="scheduler_stopped")
