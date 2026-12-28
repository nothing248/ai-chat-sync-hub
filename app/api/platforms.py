"""平台概览与卡片统计 API"""
from __future__ import annotations

from fastapi import APIRouter

from app.db import get_conn, today_str
from app.platforms import list_platform_defs

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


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
                        "today_added": today_added,
                        "today_updated": today_updated,
                    },
                    "last_run": dict(last_run) if last_run else None,
                }
            )

    return {"platforms": result}
