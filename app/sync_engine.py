"""Gemini 多账号会话同步引擎（httpx CookieJar 提取 SNlM0e + 分页抓取）"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import COOKIES_DIR, DEFAULT_STORAGE_ROOT, ensure_dirs
from app.db import get_all_settings, get_conn, now_str
from app.logging_util import log_event
from app.notify import send_telegram_message

# 保护 GeminiClient._init_rpc 补丁，防止并发串号
_init_patch_lock = asyncio.Lock()
# 保证同一时间只跑一个同步任务，避免重复写入
_sync_run_lock = asyncio.Lock()

# 实时运行状态
sync_state: dict[str, Any] = {
    "running": False,
    "trigger_type": "",
    "current_account": "",
    "accounts_done": 0,
    "accounts_total": 0,
    "current_progress": 0,
    "current_total": 0,
    "batch_current": 0,
    "batch_total": 0,
    "started_at": "",
    "last_message": "空闲",
    "last_message_code": "idle",
    "last_message_params": {},
    "stop_requested": False,
}


def sanitize_filename(name: str, fallback: str = "untitled") -> str:
    safe = re.sub(r"[^\w\- ]+", "_", (name or "").strip(), flags=re.UNICODE)
    safe = re.sub(r"\s+", "_", safe).strip("._ ")
    return safe[:60] if safe else fallback


def sanitize_account_dir(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", (name or "").strip()).strip("._")
    return safe or "account"


def validate_cookie_payload(raw_bytes: bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"cookie 文件不是合法的 UTF-8 JSON: {exc}") from exc
    if not isinstance(data, list) or len(data) == 0:
        raise ValueError("cookie JSON 必须是非空列表格式")
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx + 1} 条 cookie 不是对象")
        name = item.get("name")
        value = item.get("value")
        domain = item.get("domain")
        if not name or value is None or not domain:
            raise ValueError(f"第 {idx + 1} 条 cookie 缺少 name/value/domain 字段")
        cleaned.append(
            {
                "name": str(name),
                "value": str(value),
                "domain": str(domain),
                "path": str(item.get("path") or "/"),
                "secure": bool(item.get("secure", False)),
            }
        )
    return cleaned


def save_cookie_file(account_name: str, raw_bytes: bytes) -> tuple[str, int]:
    ensure_dirs()
    cleaned = validate_cookie_payload(raw_bytes)
    safe_name = sanitize_account_dir(account_name)
    path = COOKIES_DIR / f"{safe_name}.json"
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    return str(path), len(cleaned)


def load_cookie_data_and_jar(cookie_path: str) -> tuple[list[dict[str, Any]], httpx.Cookies]:
    p = Path(cookie_path)
    if not p.exists():
        raise FileNotFoundError("cookie 文件不存在")
    data = json.loads(p.read_text(encoding="utf-8"))
    jar = httpx.Cookies()
    for c in data:
        jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
    return data, jar


async def check_cookie_validity(cookie_path: str) -> dict[str, Any]:
    """请求 gemini.google.com/app 检查 SNlM0e token 是否存在"""
    try:
        _, jar = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {
            "valid": False,
            "status": "missing",
            "message": str(exc),
            "message_code": "cookie_read_error",
            "message_params": {"error": str(exc)},
            "token": "",
        }

    try:
        async with httpx.AsyncClient(cookies=jar, timeout=30, follow_redirects=True) as hc:
            r = await hc.get("https://gemini.google.com/app")
        m = re.search(r'"SNlM0e":\s*"(.*?)"', r.text)
        if not m:
            return {
                "valid": False,
                "status": "invalid",
                "message": f"未检测到 SNlM0e token（HTTP {r.status_code}，可能已失效或访客模式）",
                "message_code": "cookie_no_snlm0e",
                "message_params": {"status": r.status_code},
                "token": "",
            }
        return {
            "valid": True,
            "status": "valid",
            "message": f"Cookie 有效（HTTP {r.status_code}，已检测到 SNlM0e）",
            "message_code": "cookie_valid_snlm0e",
            "message_params": {"status": r.status_code},
            "token": m.group(1),
        }
    except Exception as exc:
        return {
            "valid": False,
            "status": "error",
            "message": f"检测请求异常: {exc}",
            "message_code": "cookie_check_error",
            "message_params": {"error": str(exc)},
            "token": "",
        }


async def check_and_record_account_cookie(account_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise ValueError("账号不存在")

    checked_at = now_str()
    platform = row["platform"] if "platform" in row.keys() and row["platform"] else "gemini"
    from app.platforms import is_cli_platform

    if is_cli_platform(platform):
        res = {
            "valid": True,
            "status": "valid",
            "message": "Agent CLI 平台无需 Cookie（使用本地发现或 SSH 拉取）",
            "message_code": "cookie_cli_not_needed",
            "message_params": {},
        }
    elif platform == "github":
        from app.platforms.github_stars import check_github_account

        res = await check_github_account(row["cookie_path"])
    elif platform == "webdav":
        res = {
            "valid": True,
            "status": "valid",
            "message": "WebDAV endpoint active (Basic Auth)",
            "message_code": "cookie_webdav_not_needed",
            "message_params": {},
        }
    elif not row["cookie_path"] or not Path(row["cookie_path"]).exists():
        res = {
            "valid": False,
            "status": "missing",
            "message": "尚未上传 cookie 文件",
            "message_code": "cookie_missing",
            "message_params": {},
        }
    elif platform == "ai_mode":
        from app.platforms.ai_mode import probe_google_login

        _, jar = load_cookie_data_and_jar(row["cookie_path"])
        raw = await probe_google_login(jar)
        res = {"valid": raw["valid"], "status": raw["status"], "message": raw["message"]}
    elif platform == "chatgpt":
        from app.platforms.chatgpt import probe_chatgpt_session

        raw = await probe_chatgpt_session(row["cookie_path"])
        res = {"valid": raw["valid"], "status": raw["status"], "message": raw["message"]}
    elif platform == "claude_web":
        from app.platforms.claude_web import probe_claude_session

        raw = await probe_claude_session(row["cookie_path"])
        res = {"valid": raw["valid"], "status": raw["status"], "message": raw["message"]}
    else:
        raw = await check_cookie_validity(row["cookie_path"])
        res = {"valid": raw["valid"], "status": raw["status"], "message": raw["message"]}

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE accounts
            SET cookie_status = ?, cookie_checked_at = ?, cookie_message = ?, updated_at = ?
            WHERE id = ?
            """,
            (res["status"], checked_at, res["message"], checked_at, account_id),
        )

    log_event(
        "INFO" if res["valid"] else "WARNING",
        "cookie",
        f"账号 {row['name']} cookie 检测结果: {res['status']} - {res['message']}",
        event_code="cookie_checked",
        event_params={"account": row["name"], "status": res["status"], "detail": res.get("message", "")},
    )
    if res["status"] == "invalid":
        await send_telegram_message(
            f"[Gemini同步看板] Cookie 失效告警\n账号: {row['name']}\n原因: {res['message']}",
            event_type="cookie_invalid",
        )
    return {**res, "checked_at": checked_at, "account_id": account_id, "account_name": row["name"]}


async def _fetch_all_chats(client: Any) -> list[Any]:
    """LIST_CONVERSATIONS 分页：flag1 置顶40，flag0 最近100/页游标分页"""
    import orjson as ojson
    from gemini_webapi.constants import GRPC
    from gemini_webapi.types import ChatInfo, RPCData
    from gemini_webapi.utils import extract_json_from_response, get_nested_value

    seen: set[str] = set()
    chats: list[ChatInfo] = []
    for flag in (1, 0):
        cursor = None
        for _ in range(50):
            resp = await client._batch_execute(
                [
                    RPCData(
                        rpcid=GRPC.LIST_CONVERSATIONS,
                        payload=ojson.dumps([100, cursor, [flag, None, 1]]).decode(),
                    )
                ]
            )
            cnt = 0
            for part in extract_json_from_response(resp.text):
                body = get_nested_value(part, [2])
                if not body:
                    continue
                b = ojson.loads(body)
                if not (isinstance(b, list) and len(b) == 3 and isinstance(b[2], list)):
                    continue
                cursor = b[1]
                for ch in b[2]:
                    cnt += 1
                    cid = ch[0]
                    if cid in seen:
                        continue
                    seen.add(cid)
                    ts = (
                        ch[5][0] + ch[5][1] / 1e9
                        if len(ch) > 5 and isinstance(ch[5], list) and len(ch[5]) >= 2
                        else 0.0
                    )
                    chats.append(
                        ChatInfo(
                            cid=cid,
                            title=ch[1] if len(ch) > 1 else "",
                            is_pinned=bool(ch[2]) if len(ch) > 2 else False,
                            timestamp=ts,
                        )
                    )
            if not cnt or not cursor:
                break
    return chats


def _format_conv_date(timestamp: float) -> str:
    if timestamp and timestamp > 0:
        try:
            return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _write_markdown(
    storage_root: Path,
    account_name: str,
    chat: Any,
    hist: Any,
) -> tuple[str, int, str]:
    conv_date = _format_conv_date(float(chat.timestamp or 0.0))
    account_dir = storage_root / "gemini" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(chat.title, fallback=chat.cid[-8:])
    cid_tail = (chat.cid or "")[-8:]
    filename = f"{conv_date}_{safe_title}_{cid_tail}.md"
    filepath = account_dir / filename

    ts_float = float(chat.timestamp or 0.0)
    ts_iso = (
        datetime.fromtimestamp(ts_float, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if ts_float > 0
        else ""
    )

    lines = [
        f"# {chat.title or '无标题会话'}",
        "",
        f"- cid: {chat.cid}",
        f"- timestamp: {ts_float}",
        f"- updated_at: {ts_iso}",
        f"- account: {account_name}",
        f"- is_pinned: {bool(chat.is_pinned)}",
        "",
        "---",
        "",
    ]

    turns = list(reversed(hist.turns)) if hist and getattr(hist, "turns", None) else []
    for t in turns:
        role = getattr(t, "role", "") or "unknown"
        text = getattr(t, "text", "") or ""
        if not text and getattr(t, "candidates", None):
            text = t.candidates[0].text if t.candidates else ""
        lines += [f"## {role}", "", text, ""]

    filepath.write_text("\n".join(lines), encoding="utf-8")
    return str(filepath), len(turns), conv_date


def _save_account_ledger(storage_root: Path, account_name: str, account_id: int) -> None:
    account_dir = storage_root / "gemini" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cid, remote_timestamp, title, file_path, last_synced_at FROM conversations WHERE account_id = ? AND platform = 'gemini'",
            (account_id,),
        ).fetchall()
    ledger = {
        r["cid"]: {
            "timestamp": r["remote_timestamp"],
            "title": r["title"],
            "file_path": r["file_path"],
            "last_synced_at": r["last_synced_at"],
        }
        for r in rows
    }
    (account_dir / "ledger.json").write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
    )


ERROR_CATEGORY_LABELS = {
    "cookie_invalid": "Cookie 失效",
    "missing_cookie": "缺少 Cookie",
    "network_timeout": "网络超时",
    "rate_limit": "请求限流",
    "parse_error": "解析异常",
    "unknown": "未知错误",
}


def classify_sync_error(exc_or_msg: Exception | str) -> str:
    msg = str(exc_or_msg).lower()
    if any(k in msg for k in ("尚未上传 cookie", "cookie 文件不存在", "missing")):
        return "missing_cookie"
    if any(k in msg for k in ("snlm0e", "401", "unauthorized", "guest", "已失效", "访客模式", "cookie")):
        return "cookie_invalid"
    if any(k in msg for k in ("429", "rate limit", "too many requests", "quota")):
        return "rate_limit"
    if any(k in msg for k in ("timeout", "timed out", "connect", "connection", "dns", "ssl", "network", "eof")):
        return "network_timeout"
    if any(k in msg for k in ("json", "decode", "parse", "keyerror", "indexerror", "valueerror")):
        return "parse_error"
    return "unknown"


async def _retry_async(fn, max_retries: int, label: str):
    """对可恢复异常进行指数退避自动重试；Cookie 失效/缺失直接快速失败"""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except Exception as exc:
            last_exc = exc
            cat = classify_sync_error(exc)
            if cat in ("cookie_invalid", "missing_cookie") or attempt >= max_retries:
                raise
            wait = min(8.0, 1.5 * (2**attempt))
            log_event(
                "WARNING",
                "sync",
                f"{label} 失败（第 {attempt + 1}/{max_retries + 1} 次，分类={cat}），{wait:.1f}s 后重试: {exc}",
                event_code="sync_retry",
                event_params={"label": label, "attempt": attempt + 1, "max_attempts": max_retries + 1, "category": cat, "wait": round(wait, 1), "error": str(exc)},
            )
            await asyncio.sleep(wait)
    assert last_exc is not None
    raise last_exc


async def sync_single_account(
    account_id: int,
    trigger_type: str = "manual",
    max_items: int | None = None,
) -> dict[str, Any]:
    """同步单个账号；内部捕获异常实现单账号失败隔离"""
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        return {"ok": False, "error": "账号不存在", "account_id": account_id}

    account_name = acc["name"]
    started_at = now_str()
    sync_state["current_account"] = account_name
    sync_state["current_progress"] = 0
    sync_state["current_total"] = 0
    sync_state["last_message"] = f"正在校验账号 {account_name} 的 cookie..."

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
            VALUES ('gemini', ?, ?, ?, 'running', ?)
            """,
            (account_id, account_name, trigger_type, started_at),
        )
        run_id = cur.lastrowid

    log_event("INFO", "sync", f"开始同步账号 {account_name} (trigger={trigger_type}, run_id={run_id})", event_code="sync_account_started", event_params={"platform": "gemini", "account": account_name, "trigger": trigger_type, "run_id": run_id})

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)
    delay = max(0.0, float(settings.get("sync_delay_seconds") or 0.5))
    max_retries = max(0, min(5, int(settings.get("sync_max_retries") or 2)))

    added = 0
    updated = 0
    unchanged = 0
    failed = 0
    total_found = 0
    error_category = ""
    error_message = ""
    status = "success"

    try:
        cookie_path = acc["cookie_path"]
        if not cookie_path or not Path(cookie_path).exists():
            raise RuntimeError("尚未上传 cookie 文件")

        check = await check_cookie_validity(cookie_path)
        checked_at = now_str()
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE accounts
                SET cookie_status = ?, cookie_checked_at = ?, cookie_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (check["status"], checked_at, check["message"], checked_at, account_id),
            )
        if not check["valid"]:
            raise RuntimeError(check["message"])

        token = check["token"]
        data, _ = load_cookie_data_and_jar(cookie_path)

        from curl_cffi.requests import Cookies
        from gemini_webapi import GeminiClient

        full = Cookies()
        for c in data:
            full.set(
                c["name"],
                c["value"],
                domain=c["domain"],
                path=c.get("path", "/"),
                secure=bool(c.get("secure")),
            )

        sync_state["last_message"] = f"正在初始化 {account_name} 的 Gemini 客户端..."
        async with _init_patch_lock:
            orig_init_rpc = GeminiClient._init_rpc

            async def patched_init_rpc(self):
                self.access_token = token
                for c in data:
                    if c["domain"] in (".google.com", "gemini.google.com"):
                        self.client.cookies.set(
                            c["name"],
                            c["value"],
                            domain=c["domain"],
                            path=c.get("path", "/"),
                            secure=bool(c.get("secure")),
                        )
                return await orig_init_rpc(self)

            GeminiClient._init_rpc = patched_init_rpc
            try:
                client = GeminiClient(cookies=full)
                await client.init(timeout=60, auto_refresh=False)
            finally:
                GeminiClient._init_rpc = orig_init_rpc

        sync_state["last_message"] = f"正在拉取 {account_name} 的会话列表..."
        chats = await _fetch_all_chats(client)
        total_found = len(chats)
        if max_items and max_items > 0:
            chats = chats[:max_items]
        sync_state["current_total"] = len(chats)
        log_event("INFO", "sync", f"账号 {account_name} 发现 {total_found} 个会话，本次待检查 {len(chats)} 个", event_code="sync_discovered", event_params={"account": account_name, "total": total_found, "pending": len(chats)})

        from app.db import get_blocklisted_cids

        blocklisted = get_blocklisted_cids("gemini", account_id)

        with get_conn() as conn:
            rows = conn.execute(
                "SELECT cid, remote_timestamp, file_path FROM conversations WHERE account_id = ?",
                (account_id,),
            ).fetchall()
        existing_map = {r["cid"]: dict(r) for r in rows}

        for idx, ch in enumerate(chats, start=1):
            if sync_state.get("stop_requested"):
                status = "partial"
                error_message = "收到停止请求，已中止剩余会话"
                log_event("WARNING", "sync", f"账号 {account_name} 同步被手动中止 ({idx - 1}/{len(chats)})", event_code="sync_aborted", event_params={"account": account_name, "done": idx - 1, "total": len(chats)})
                break

            sync_state["current_progress"] = idx
            sync_state["last_message"] = f"同步 {account_name}: {idx}/{len(chats)} - {ch.title or ch.cid}"

            if (ch.cid or "").lower() in blocklisted:
                unchanged += 1
                continue

            old = existing_map.get(ch.cid)
            new_ts = float(ch.timestamp or 0.0)
            old_ts = float(old["remote_timestamp"]) if old else -1.0
            old_path = old["file_path"] if old else ""
            file_exists = bool(old_path and Path(old_path).exists())

            if old and file_exists and new_ts <= old_ts + 1e-6:
                unchanged += 1
                continue

            change_status = "updated" if old else "new"
            try:
                hist = await _retry_async(
                    lambda cid=ch.cid: client.read_chat(cid, limit=100),
                    max_retries=max_retries,
                    label=f"账号 {account_name} 会话 {ch.cid}",
                )
                file_path, turn_count, conv_date = _write_markdown(storage_root, account_name, ch, hist)
                # 标题或日期变化导致旧路径不同时清理旧文件
                if old_path and old_path != file_path:
                    try:
                        Path(old_path).unlink(missing_ok=True)
                    except OSError:
                        pass

                ts_now = now_str()
                with get_conn() as conn:
                    conn.execute(
                        """
                        INSERT INTO conversations (
                            platform, account_id, cid, title, is_pinned, remote_timestamp,
                            conv_date, file_path, turn_count, change_status,
                            first_synced_at, last_synced_at
                        ) VALUES ('gemini', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account_id, cid) DO UPDATE SET
                            title = excluded.title,
                            is_pinned = excluded.is_pinned,
                            remote_timestamp = excluded.remote_timestamp,
                            conv_date = excluded.conv_date,
                            file_path = excluded.file_path,
                            turn_count = excluded.turn_count,
                            change_status = excluded.change_status,
                            last_synced_at = excluded.last_synced_at
                        """,
                        (
                            account_id,
                            ch.cid,
                            ch.title or "",
                            1 if ch.is_pinned else 0,
                            new_ts,
                            conv_date,
                            file_path,
                            turn_count,
                            change_status,
                            ts_now,
                            ts_now,
                        ),
                    )
                if change_status == "new":
                    added += 1
                else:
                    updated += 1
            except Exception as exc:
                failed += 1
                log_event("ERROR", "sync", f"账号 {account_name} 抓取会话失败 ({ch.cid}): {exc}", event_code="sync_item_failed", event_params={"account": account_name, "cid": ch.cid, "error": str(exc)})

            if delay > 0:
                await asyncio.sleep(delay)

        _save_account_ledger(storage_root, account_name, account_id)

        if failed > 0 and status == "success":
            status = "partial"
            error_category = error_category or "unknown"
            error_message = f"{failed} 个会话抓取失败（已重试 {max_retries} 次），详情见日志"

    except Exception as exc:
        status = "failed"
        error_message = str(exc)
        error_category = classify_sync_error(error_message)
        cat_label = ERROR_CATEGORY_LABELS.get(error_category, error_category)
        log_event("ERROR", "sync", f"账号 {account_name} 同步失败 [{error_category}/{cat_label}]: {error_message}", event_code="sync_account_failed", event_params={"account": account_name, "category": error_category, "error": error_message})
        if error_category == "cookie_invalid":
            await send_telegram_message(
                f"[Gemini同步看板] Cookie 失效告警\n账号: {account_name}\n分类: {cat_label}\n原因: {error_message}",
                event_type="cookie_invalid",
            )
        else:
            await send_telegram_message(
                f"[Gemini同步看板] 同步失败告警\n账号: {account_name}\n分类: {cat_label}\n原因: {error_message}",
                event_type="failure",
            )

    finished_at = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET status = ?, finished_at = ?, total_found = ?,
                added_count = ?, updated_count = ?, unchanged_count = ?,
                failed_count = ?, error_category = ?, error_message = ?
            WHERE id = ?
            """,
            (
                status,
                finished_at,
                total_found,
                added,
                updated,
                unchanged,
                failed,
                error_category,
                error_message,
                run_id,
            ),
        )
        conn.execute(
            "UPDATE accounts SET last_sync_at = ?, last_sync_status = ?, updated_at = ? WHERE id = ?",
            (finished_at, status, finished_at, account_id),
        )

    log_event(
        "INFO" if status == "success" else "WARNING",
        "sync",
        f"账号 {account_name} 同步结束 ({status}): 新增 {added}, 变更 {updated}, 未变 {unchanged}, 失败 {failed}, 列表总数 {total_found}",
            event_code="sync_account_finished",
            event_params={"platform": "gemini", "account": account_name, "status": status, "added": added, "updated": updated, "unchanged": unchanged, "failed": failed, "total": total_found},
    )

    return {
        "ok": status in ("success", "partial"),
        "run_id": run_id,
        "account_id": account_id,
        "account_name": account_name,
        "status": status,
        "total_found": total_found,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "failed": failed,
        "error_category": error_category,
        "error_message": error_message,
    }


async def _sync_cli_account_job(account_id: int, trigger_type: str = "manual") -> dict[str, Any]:
    """执行 Agent CLI 账号同步（完全跳过 Cookie 校验，支持 local / ssh 两种来源）。"""
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        return {"ok": False, "error": "账号不存在", "account_id": account_id}

    keys = acc.keys()
    plat = acc["platform"] if "platform" in keys and acc["platform"] else "gemini"
    account_name = acc["name"]
    source_mode = acc["source_mode"] if "source_mode" in keys and acc["source_mode"] else "local"
    remote_host_id = acc["remote_host_id"] if "remote_host_id" in keys else None

    started_at = now_str()
    sync_state["current_account"] = f"{account_name} ({plat})"
    sync_state["current_progress"] = 0
    sync_state["current_total"] = 1
    sync_state["last_message"] = (
        f"正在通过 SSH 拉取 {account_name} ({plat})..."
        if source_mode == "ssh"
        else f"正在本地发现同步 {account_name} ({plat})..."
    )

    added = updated = unchanged = failed = total_found = 0
    error_message = ""
    status = "success"

    try:
        if source_mode == "ssh":
            if not remote_host_id:
                raise RuntimeError("该 SSH 账号尚未关联全局 SSH 主机")
            from app.api.cli_sync import sync_remote_host

            res = await asyncio.to_thread(sync_remote_host, int(remote_host_id))
            imp = res.get("import_result") or {}
            total_found = int(imp.get("total_found") or 0)
            added = int(imp.get("added") or 0)
            updated = int(imp.get("updated") or 0)
            unchanged = int(imp.get("unchanged") or 0)
            failed = int(imp.get("failed") or 0)
            pull_errors = res.get("pull_errors") or []
            if pull_errors or failed > 0:
                status = "partial"
                error_message = "; ".join(str(x) for x in pull_errors[:2]) or f"{failed} 个会话导入失败"
        else:
            from app.platforms.cli_sync import import_cli_sessions

            res = await asyncio.to_thread(
                import_cli_sessions,
                base_home=Path.home(),
                device="local",
                platforms=[plat],
                trigger_type=trigger_type,
            )
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "本地 CLI 导入任务冲突")
            total_found = int(res.get("total_found") or 0)
            added = int(res.get("added") or 0)
            updated = int(res.get("updated") or 0)
            unchanged = int(res.get("unchanged") or 0)
            failed = int(res.get("failed") or 0)
            if failed > 0:
                status = "partial"
                error_message = f"{failed} 个会话导入失败"
    except Exception as exc:
        status = "failed"
        error_message = str(exc)
        log_event("ERROR", "cli_sync", f"Agent CLI 账号 {account_name} [{plat}] 同步失败: {error_message}", event_code="cli_sync_failed", event_params={"account": account_name, "platform": plat, "error": error_message})

    finished_at = now_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET last_sync_at = ?, last_sync_status = ?, updated_at = ? WHERE id = ?",
            (finished_at, status, finished_at, account_id),
        )
        # SSH 来源补充一条同步记录便于统一查看
        if source_mode == "ssh" or status == "failed":
            conn.execute(
                """
                INSERT INTO sync_runs (
                    platform, account_id, account_name, trigger_type, status, started_at, finished_at,
                    total_found, added_count, updated_count, unchanged_count, failed_count,
                    error_category, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                """,
                (
                    plat,
                    account_id,
                    account_name,
                    trigger_type,
                    status,
                    started_at,
                    finished_at,
                    total_found,
                    added,
                    updated,
                    unchanged,
                    failed,
                    error_message,
                ),
            )

    sync_state["current_progress"] = 1
    log_event(
        "INFO" if status == "success" else "WARNING",
        "cli_sync",
        f"Agent CLI 账号 {account_name} [{plat}] ({source_mode}) 同步结束 ({status}): 新增 {added}, 更新 {updated}, 未变 {unchanged}, 失败 {failed}",
        event_code="cli_sync_finished",
        event_params={"account": account_name, "platform": plat, "source": source_mode, "status": status, "added": added, "updated": updated, "unchanged": unchanged, "failed": failed, "total": total_found},
    )
    return {
        "ok": status in ("success", "partial"),
        "platform": plat,
        "account_id": account_id,
        "account_name": account_name,
        "source_mode": source_mode,
        "status": status,
        "total_found": total_found,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "failed": failed,
        "error_message": error_message,
    }


async def run_sync_job(
    account_id: int | None = None,
    platform: str | None = None,
    trigger_type: str = "manual",
    max_items: int | None = None,
) -> list[dict[str, Any]]:
    """执行单账号、单平台或全部启用账号同步任务（按 platform 分发引擎）"""
    if _sync_run_lock.locked():
        log_event("WARNING", "sync", "已有同步任务在运行中，跳过重复触发", event_code="sync_skip_running")
        return []

    async with _sync_run_lock:
        with get_conn() as conn:
            if account_id is not None:
                rows = conn.execute(
                    "SELECT id, platform FROM accounts WHERE id = ?", (account_id,)
                ).fetchall()
            elif platform:
                rows = conn.execute(
                    "SELECT id, platform FROM accounts WHERE enabled = 1 AND platform = ? ORDER BY id ASC",
                    (platform,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, platform FROM accounts WHERE enabled = 1 ORDER BY id ASC"
                ).fetchall()
        targets = [(r["id"], r["platform"] or "gemini") for r in rows]

        sync_state.update(
            {
                "running": True,
                "trigger_type": trigger_type,
                "current_account": "",
                "accounts_done": 0,
                "accounts_total": len(targets),
                "current_progress": 0,
                "current_total": 0,
                "batch_current": 0,
                "batch_total": 0,
                "started_at": now_str(),
                "last_message": "准备同步..." if targets else "没有可同步的启用账号",
                "stop_requested": False,
            }
        )

        from app.platforms import is_cli_platform

        results: list[dict[str, Any]] = []
        try:
            for idx, (aid, plat) in enumerate(targets):
                if sync_state.get("stop_requested"):
                    break
                if plat == "ai_mode":
                    from app.platforms.ai_mode import sync_aimode_account

                    res = await sync_aimode_account(aid, trigger_type=trigger_type, max_items=max_items)
                elif plat == "github":
                    from app.platforms.github_stars import sync_github_account

                    with get_conn() as conn:
                        gh_row = conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
                    res = await sync_github_account(
                        dict(gh_row),
                        trigger_type=trigger_type,
                        max_items=max_items,
                        sync_state=sync_state,
                    )
                elif plat == "webdav":
                    from app.platforms.webdav_notes import scan_webdav_account

                    res = scan_webdav_account(aid, trigger_type=trigger_type)
                elif plat == "chatgpt":
                    from app.platforms.chatgpt import sync_chatgpt_account

                    res = await sync_chatgpt_account(aid, trigger_type=trigger_type, max_items=max_items)
                elif plat == "claude_web":
                    from app.platforms.claude_web import sync_claude_web_account

                    res = await sync_claude_web_account(aid, trigger_type=trigger_type, max_items=max_items)
                elif is_cli_platform(plat):
                    res = await _sync_cli_account_job(aid, trigger_type=trigger_type)
                else:
                    res = await sync_single_account(aid, trigger_type=trigger_type, max_items=max_items)
                results.append(res)
                sync_state["accounts_done"] = idx + 1

            if results:
                lines = [f"[多平台同步看板] 同步汇总 ({trigger_type})"]
                for r in results:
                    if "status" in r:
                        lines.append(
                            f"- [{r.get('platform', 'gemini')}] {r['account_name']}: {r['status']} (新增{r['added']}/变更{r['updated']}/未变{r['unchanged']}/失败{r['failed']})"
                        )
                        if r.get("error_message"):
                            lines.append(f"  原因: {r['error_message'][:120]}")
                await send_telegram_message("\n".join(lines), event_type="summary")
        finally:
            sync_state.update(
                {
                    "running": False,
                    "current_account": "",
                    "batch_current": 0,
                    "batch_total": 0,
                    "last_message": "空闲",
                    "last_message_code": "idle",
                    "last_message_params": {},
                    "stop_requested": False,
                }
            )
        return results
