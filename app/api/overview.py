"""1. 总览 API"""
from __future__ import annotations

from fastapi import APIRouter

from app.db import get_conn, today_str
from app.sync_engine import sync_state

router = APIRouter(prefix="/api/overview", tags=["overview"])


@router.get("")
def get_overview():
    today = today_str()
    with get_conn() as conn:
        acc_total = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        acc_enabled = conn.execute("SELECT COUNT(*) FROM accounts WHERE enabled = 1").fetchone()[0]
        acc_with_cookie = conn.execute("SELECT COUNT(*) FROM accounts WHERE cookie_count > 0").fetchone()[0]
        acc_valid = conn.execute("SELECT COUNT(*) FROM accounts WHERE cookie_status = 'valid'").fetchone()[0]
        acc_error = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE cookie_status IN ('invalid', 'error') OR last_sync_status = 'failed'"
        ).fetchone()[0]

        conv_total = conn.execute("SELECT COUNT(*) FROM conversations WHERE (deleted_at IS NULL OR deleted_at = '')").fetchone()[0]
        today_added = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE (deleted_at IS NULL OR deleted_at = '') AND substr(first_synced_at, 1, 10) = ?",
            (today,),
        ).fetchone()[0]
        today_updated = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE (deleted_at IS NULL OR deleted_at = '') AND change_status = 'updated' AND substr(last_synced_at, 1, 10) = ?",
            (today,),
        ).fetchone()[0]

        failed_runs_today = conn.execute(
            "SELECT COUNT(*) FROM sync_runs WHERE status = 'failed' AND substr(started_at, 1, 10) = ?",
            (today,),
        ).fetchone()[0]

        recent_runs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 10"
            ).fetchall()
        ]

    # 空状态三步向导完成度
    wizard = {
        "show": acc_total == 0 or acc_with_cookie == 0 or conv_total == 0,
        "step1_account_added": acc_total > 0,
        "step2_cookie_uploaded": acc_with_cookie > 0,
        "step3_first_synced": conv_total > 0,
    }

    return {
        "accounts_total": acc_total,
        "accounts_enabled": acc_enabled,
        "accounts_valid": acc_valid,
        "conversations_total": conv_total,
        "today_added": today_added,
        "today_updated": today_updated,
        "errors_count": acc_error + failed_runs_today,
        "recent_runs": recent_runs,
        "sync_running": sync_state["running"],
        "sync_message": sync_state["last_message"],
        "wizard": wizard,
    }
