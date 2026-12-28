"""平台概览与卡片统计 API"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import get_conn, today_str
from app.platforms import list_platform_defs

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


class BackfillRequest(BaseModel):
    account_id: int
    max_items: int | None = None
    delay_seconds: float | None = None


@router.post("/ai_mode/backfill")
async def trigger_aimode_backfill(payload: BackfillRequest):
    from app.platforms.ai_mode import backfill_aimode_replies
    from app.sync_engine import sync_state

    if sync_state["running"]:
        raise HTTPException(status_code=409, detail="当前已有同步或回填任务正在运行")
    asyncio.create_task(
        backfill_aimode_replies(
            account_id=payload.account_id,
            max_items=payload.max_items,
            delay_seconds=payload.delay_seconds,
        )
    )
    return {"ok": True, "message": "已启动 AI Mode 模型回复后台回填任务"}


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
                "SELECT COUNT(*) FROM conversations WHERE platform = ?", (pid,)
            ).fetchone()[0]
            if pid == "ai_mode":
                complete_count = conn.execute(
                    "SELECT COUNT(*) FROM conversations WHERE platform = ? AND extra_meta LIKE '%\"has_model_reply\": true%'",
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
