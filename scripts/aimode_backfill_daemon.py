#!/usr/bin/env python3
"""Google AI Mode 独立后台分批回填守护进程。

特点：
- 独立于看板 Web 服务进程运行（setsid/nohup 或 start_new_session）。
- 每批最多处理 batch_size 条（默认 25），单条间隔 delay 秒（默认 2.5s）。
- 遇 SG_SS/js/bg/ JS 挑战、HTTP 429 或完成一批后自动冷却 cooldown_min 分钟（默认 25 分钟）再续传，直到全部完整。
- 实时状态落盘至 data/aimode_backfill_state.json，支持停止标记文件 data/aimode_backfill.stop。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.config import DATA_DIR, DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn, now_str
from app.logging_util import log_event
from app.platforms.ai_mode import (
    AIM_BASE,
    DEFAULT_HEADERS,
    _save_aimode_ledger,
    _strip_xssi_json,
    _write_aimode_markdown,
    fetch_thread_full_turns,
    parse_thread_item,
    probe_google_login,
)
from app.sync_engine import load_cookie_data_and_jar

STATE_FILE = DATA_DIR / "aimode_backfill_state.json"
PID_FILE = DATA_DIR / "aimode_backfill.pid"
STOP_FILE = DATA_DIR / "aimode_backfill.stop"

_should_exit = False


def _handle_sig(_signum, _frame) -> None:
    global _should_exit
    _should_exit = True


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _get_counts(account_id: int) -> tuple[int, int, int, float]:
    with get_conn() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND platform = 'ai_mode'",
            (account_id,),
        ).fetchone()[0]
        complete = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND platform = 'ai_mode' AND extra_meta LIKE '%\"has_model_reply\": true%' AND extra_meta LIKE '%\"citations_granularity\": \"turn\"%'",
            (account_id,),
        ).fetchone()[0]
    incomplete = max(0, total - complete)
    rate = round((complete / total) * 100, 1) if total > 0 else 100.0
    return total, complete, incomplete, rate


def _write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = _utc_now()
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _stop_requested() -> bool:
    return _should_exit or STOP_FILE.exists()


async def _sleep_with_stop(seconds: float) -> bool:
    """可被 stop 标记中断的休眠，返回 True 表示收到停止请求。"""
    end = asyncio.get_event_loop().time() + max(0.0, seconds)
    while asyncio.get_event_loop().time() < end:
        if _stop_requested():
            return True
        await asyncio.sleep(min(2.0, max(0.1, end - asyncio.get_event_loop().time())))
    return _stop_requested()


async def run_daemon(account_id: int, batch_size: int, delay: float, cooldown_min: int) -> None:
    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    STOP_FILE.unlink(missing_ok=True)
    PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")

    cooldown_sec = max(60, cooldown_min * 60)
    total, complete, incomplete, rate = _get_counts(account_id)
    state: dict[str, Any] = {
        "running": True,
        "pid": os.getpid(),
        "account_id": account_id,
        "status": "starting",
        "batch_size": batch_size,
        "delay_seconds": delay,
        "cooldown_minutes": cooldown_min,
        "batch_num": 0,
        "total_conversations": total,
        "complete_count": complete,
        "incomplete_count": incomplete,
        "completeness_rate": rate,
        "filled_total": 0,
        "failed_total": 0,
        "last_stop_reason": "",
        "cooldown_until": "",
        "last_title": "",
        "started_at": _utc_now(),
        "message": f"守护进程已启动（PID {os.getpid()}），每批 {batch_size} 条、间隔 {delay}s、冷却 {cooldown_min} 分钟",
    }
    _write_state(state)
    print(f"[{_utc_now()}] START daemon pid={os.getpid()} account={account_id} total={total} complete={complete} incomplete={incomplete}", flush=True)

    try:
        while not _stop_requested():
            with get_conn() as conn:
                acc = conn.execute(
                    "SELECT * FROM accounts WHERE id = ? AND platform = 'ai_mode'", (account_id,)
                ).fetchone()
            if not acc or not acc["cookie_path"] or not Path(acc["cookie_path"]).exists():
                state.update({"status": "error", "message": "AI Mode 账号或 Cookie 文件不存在"})
                _write_state(state)
                break

            account_name = acc["name"]
            settings = get_all_settings()
            storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))

            with get_conn() as conn:
                rows = conn.execute(
                    "SELECT id, cid, file_path, extra_meta FROM conversations WHERE account_id = ? AND platform = 'ai_mode' ORDER BY remote_timestamp DESC",
                    (account_id,),
                ).fetchall()

            need_cids: dict[str, dict[str, Any]] = {}
            for r in rows:
                meta = {}
                try:
                    meta = json.loads(r["extra_meta"] or "{}")
                except Exception:
                    pass
                if not meta.get("has_model_reply") or meta.get("citations_granularity") != "turn":
                    need_cids[r["cid"]] = dict(r)

            total, complete, incomplete, rate = _get_counts(account_id)
            state.update(
                {
                    "total_conversations": total,
                    "complete_count": complete,
                    "incomplete_count": incomplete,
                    "completeness_rate": rate,
                    "cooldown_until": "",
                }
            )

            if not need_cids:
                state.update(
                    {
                        "running": False,
                        "status": "completed",
                        "message": f"全部 {total} 条 AI Mode 会话已完整同步（100%）",
                    }
                )
                _write_state(state)
                print(f"[{_utc_now()}] COMPLETED all {total} conversations!", flush=True)
                break

            state["batch_num"] += 1
            state["status"] = "running"
            state["message"] = f"第 {state['batch_num']} 批开始：待回填 {len(need_cids)} 条"
            _write_state(state)

            _, jar = load_cookie_data_and_jar(acc["cookie_path"])
            probe = await probe_google_login(jar)
            if not probe["valid"]:
                state.update(
                    {
                        "running": False,
                        "status": "cookie_invalid",
                        "last_stop_reason": "cookie_invalid",
                        "message": f"登录态失效，已暂停：{probe['message']}",
                    }
                )
                _write_state(state)
                log_event("ERROR", "ai_mode_daemon", state["message"])
                print(f"[{_utc_now()}] STOP cookie_invalid: {probe['message']}", flush=True)
                break

            # 拉取 ListThreads 获取最新 mtid -> mstk 映射
            thread_map: dict[str, dict[str, Any]] = {}
            page_token: str | None = None
            hit_stop_reason = ""
            batch_filled = 0
            batch_failed = 0

            async with httpx.AsyncClient(
                cookies=jar, headers=DEFAULT_HEADERS, timeout=30, follow_redirects=True
            ) as client:
                for _ in range(25):
                    if _stop_requested():
                        break
                    reqpld = [None, 50, 0] if not page_token else [None, 50, 0, None, page_token]
                    try:
                        resp = await client.get(
                            f"{AIM_BASE}/ListThreads",
                            params={"reqpld": json.dumps(reqpld, separators=(",", ":"))},
                        )
                    except Exception as exc:
                        print(f"[{_utc_now()}] ListThreads err: {exc}", flush=True)
                        break
                    if resp.status_code == 429:
                        hit_stop_reason = "rate_limit"
                        break
                    if resp.status_code != 200:
                        break
                    payload = _strip_xssi_json(resp.text)
                    raw_items = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], list) else []
                    if not raw_items:
                        break
                    for raw_item in raw_items:
                        parsed = parse_thread_item(raw_item)
                        if parsed and parsed["cid"] in need_cids:
                            thread_map[parsed["cid"]] = parsed
                    page_token = payload[5] if len(payload) > 5 and isinstance(payload[5], str) and payload[5] else None
                    if not page_token or len(thread_map) >= batch_size * 2:
                        break
                    await asyncio.sleep(1.5)

                targets = sorted(thread_map.values(), key=lambda x: x["updated_ts"], reverse=True)[:batch_size]
                if not hit_stop_reason and not targets:
                    hit_stop_reason = "no_targets"

                for idx, thread in enumerate(targets, start=1):
                    if _stop_requested():
                        break
                    state["last_title"] = thread["title"]
                    state["message"] = f"第 {state['batch_num']} 批 {idx}/{len(targets)}：{thread['title'][:28]}"
                    _write_state(state)

                    try:
                        turns, should_stop, stop_reason = await fetch_thread_full_turns(client, thread, delay=delay)
                        if should_stop:
                            hit_stop_reason = stop_reason or "js_challenge"
                            print(f"[{_utc_now()}] batch={state['batch_num']} [{idx}/{len(targets)}] STOP ({hit_stop_reason})", flush=True)
                            break
                        if not turns:
                            batch_failed += 1
                            state["failed_total"] += 1
                            print(f"[{_utc_now()}] batch={state['batch_num']} [{idx}/{len(targets)}] SKIP {thread['title'][:32]}", flush=True)
                            if await _sleep_with_stop(delay):
                                break
                            continue

                        old_row = need_cids[thread["cid"]]
                        file_path, turn_count, conv_date, has_model_reply, sources_count = _write_aimode_markdown(
                            storage_root, account_name, thread, turns=turns
                        )
                        if old_row.get("file_path") and old_row["file_path"] != file_path:
                            try:
                                Path(old_row["file_path"]).unlink(missing_ok=True)
                            except OSError:
                                pass
                        meta = json.dumps(
                            {
                                "mtid": thread["mtid"],
                                "has_followup": thread["has_followup"],
                                "has_model_reply": has_model_reply,
                                "citations_clean": True,
                                "citations_granularity": "turn",
                                "sources_count": sources_count,
                            },
                            ensure_ascii=False,
                        )
                        ts_now = now_str()
                        with get_conn() as conn:
                            conn.execute(
                                """
                                UPDATE conversations
                                SET title=?, remote_timestamp=?, conv_date=?, file_path=?,
                                    turn_count=?, change_status='updated', extra_meta=?, last_synced_at=?
                                WHERE id=?
                                """,
                                (
                                    thread["title"],
                                    thread["updated_ts"],
                                    conv_date,
                                    file_path,
                                    turn_count,
                                    meta,
                                    ts_now,
                                    old_row["id"],
                                ),
                            )
                        batch_filled += 1
                        state["filled_total"] += 1
                        total, complete, incomplete, rate = _get_counts(account_id)
                        state.update(
                            {
                                "total_conversations": total,
                                "complete_count": complete,
                                "incomplete_count": incomplete,
                                "completeness_rate": rate,
                                "message": f"第 {state['batch_num']} 批 {idx}/{len(targets)} 已完成 {complete}/{total} ({rate}%)",
                            }
                        )
                        _write_state(state)
                        print(
                            f"[{_utc_now()}] batch={state['batch_num']} [{idx}/{len(targets)}] OK turns={turn_count} src={sources_count} complete={complete}/{total} ({rate}%) | {thread['title'][:30]}",
                            flush=True,
                        )
                    except Exception as exc:
                        batch_failed += 1
                        state["failed_total"] += 1
                        print(f"[{_utc_now()}] batch={state['batch_num']} [{idx}/{len(targets)}] ERR {exc}", flush=True)

                    if await _sleep_with_stop(delay + random.uniform(0.15, 0.55)):
                        break

                _save_aimode_ledger(storage_root, account_name, account_id)

            if _stop_requested():
                break

            total, complete, incomplete, rate = _get_counts(account_id)
            if incomplete == 0:
                state.update(
                    {
                        "running": False,
                        "status": "completed",
                        "total_conversations": total,
                        "complete_count": complete,
                        "incomplete_count": incomplete,
                        "completeness_rate": rate,
                        "message": f"全部 {total} 条 AI Mode 会话已完整同步（100%）",
                    }
                )
                _write_state(state)
                break

            reason = hit_stop_reason or f"batch_{batch_size}_done"
            until_dt = datetime.now(timezone.utc) + timedelta(seconds=cooldown_sec)
            state.update(
                {
                    "status": "cooling",
                    "last_stop_reason": reason,
                    "cooldown_until": until_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
                    "total_conversations": total,
                    "complete_count": complete,
                    "incomplete_count": incomplete,
                    "completeness_rate": rate,
                    "message": f"第 {state['batch_num']} 批完成（+{batch_filled}，原因={reason}），冷却 {cooldown_min} 分钟后自动续传",
                }
            )
            _write_state(state)
            print(
                f"[{_utc_now()}] COOLING {cooldown_min}m reason={reason} batch_filled={batch_filled} batch_failed={batch_failed} complete={complete}/{total} ({rate}%)",
                flush=True,
            )
            if await _sleep_with_stop(cooldown_sec):
                break
    finally:
        if state.get("status") != "completed" and state.get("status") != "cookie_invalid":
            state["running"] = False
            if _stop_requested():
                state["status"] = "stopped"
                state["message"] = f"已收到停止信号（当前完整 {state['complete_count']}/{state['total_conversations']}，{state['completeness_rate']}%）"
        _write_state(state)
        STOP_FILE.unlink(missing_ok=True)
        try:
            PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        print(f"[{_utc_now()}] EXIT daemon status={state.get('status')} complete={state.get('complete_count')}/{state.get('total_conversations')}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Mode 分批冷却后台回填守护进程")
    parser.add_argument("--account-id", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--delay", type=float, default=2.5)
    parser.add_argument("--cooldown-min", type=int, default=25)
    args = parser.parse_args()
    asyncio.run(run_daemon(args.account_id, args.batch_size, args.delay, args.cooldown_min))


if __name__ == "__main__":
    main()
