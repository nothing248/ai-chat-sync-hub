"""Claude 网页版（claude.ai）会话同步与官方 Data Export 导入引擎

设计说明：
1. 官方 Data Export 导入（主力，零风控、100% 离线完整）：
   - 支持 .zip（含 conversations.json 或分片）及直接上传 conversations.json（兼容 UTF-8 BOM）。
   - 字段：uuid / name / created_at / updated_at / chat_messages[]（sender: human -> user, assistant -> model）。
   - 幂等增量去重：按 cid=claude_web_<uuid> 与 updated_ts 判定，尊重 deleted_blocklist。
2. 网页内部接口增量同步（可选补充）：
   - GET https://claude.ai/api/organizations -> 获取组织 uuid
   - GET https://claude.ai/api/organizations/{org_uuid}/chat_conversations -> 列表（按 updated_at 降序增量早停）
   - GET https://claude.ai/api/organizations/{org_uuid}/chat_conversations/{conv_uuid} -> 详情
   - 优先使用 curl_cffi 浏览器指纹会话（未安装降级 httpx），遇 Cloudflare 挑战（HTTP 403/503/cf-mitigated）或 429 立即安全停止，不绕过任何验证。
   - 日志与 API 严禁输出任何 Cookie 值或 sessionKey。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_blocklisted_cids, get_conn, now_str
from app.logging_util import log_event
from app.notify import send_telegram_message

CLAUDE_BASE = "https://claude.ai"
CLAUDE_ORGS_URL = f"{CLAUDE_BASE}/api/organizations"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": f"{CLAUDE_BASE}/",
    "Accept": "application/json",
}


def _ts_to_float(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val.strip():
        try:
            return float(val)
        except ValueError:
            try:
                return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0
    return 0.0


def _ts_to_date(ts: float) -> str:
    if ts > 0:
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _ts_to_iso(ts: float) -> str:
    if ts > 0:
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (OSError, OverflowError, ValueError):
            pass
    return ""


def _is_cloudflare_challenge(status_code: int, headers: Any, body_text: str) -> bool:
    if status_code not in (403, 503):
        return False
    cf_mitigated = ""
    try:
        cf_mitigated = str(headers.get("cf-mitigated", "")).lower()
    except Exception:
        pass
    if "challenge" in cf_mitigated:
        return True
    low = (body_text or "").lower()[:4000]
    return any(
        marker in low
        for marker in (
            "just a moment",
            "cf-browser-verification",
            "challenges.cloudflare.com",
            "turnstile",
            "attention required! | cloudflare",
        )
    )


def _extract_claude_message_text(msg: dict[str, Any]) -> str:
    """提取 Claude 单条消息可读文本（兼容 text 字符串与 content 块数组）。"""
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, list) and content:
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "").lower()
            if btype == "text":
                t = str(block.get("text") or "").strip()
                if t:
                    parts.append(t)
            elif btype in ("thinking", "redacted_thinking"):
                # 内部思考草稿默认不混入正文
                continue
            elif btype == "tool_use":
                name = str(block.get("name") or "tool")
                parts.append(f"> [工具调用: `{name}`]")
            elif btype == "tool_result":
                continue
    text = "\n\n".join(parts).strip()
    if not text:
        raw_text = str(msg.get("text") or "").strip()
        text = raw_text

    # 附加文件/附件名称占位（不泄露本地路径）
    att_notes: list[str] = []
    for att in msg.get("attachments") or []:
        if isinstance(att, dict):
            fn = str(att.get("file_name") or att.get("name") or "附件").strip()
            att_notes.append(f"[附件: {fn}]")
    for fobj in msg.get("files") or []:
        if isinstance(fobj, dict):
            fn = str(fobj.get("file_name") or fobj.get("name") or "文件").strip()
            att_notes.append(f"[文件: {fn}]")
    if att_notes:
        suffix = "\n".join(att_notes)
        text = f"{text}\n\n{suffix}".strip() if text else suffix
    return text


def parse_claude_conversation_messages(conv: dict[str, Any]) -> list[tuple[str, str]]:
    """解析 Claude 会话消息列表 -> [(role, markdown_text), ...]，role 统一为 user/model。"""
    raw_msgs = conv.get("chat_messages") or conv.get("messages") or []
    if not isinstance(raw_msgs, list):
        return []

    ordered = [m for m in raw_msgs if isinstance(m, dict)]
    # 有 created_at 时按时间升序排列，避免导出顺序乱序
    if any(m.get("created_at") for m in ordered):
        ordered.sort(key=lambda m: _ts_to_float(m.get("created_at")))

    turns: list[tuple[str, str]] = []
    for msg in ordered:
        sender = str(msg.get("sender") or msg.get("role") or "").lower()
        if sender in ("human", "user"):
            role = "user"
        elif sender in ("assistant", "model"):
            role = "model"
        else:
            continue
        text = _extract_claude_message_text(msg)
        if not text:
            continue
        if turns and turns[-1][0] == role:
            turns[-1] = (role, f"{turns[-1][1]}\n\n{text}")
        else:
            turns.append((role, text))
    return turns


def _resolve_claude_conv_id(conv: dict[str, Any]) -> str:
    for key in ("uuid", "id", "conversation_id"):
        val = conv.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    title = str(conv.get("name") or conv.get("title") or "").strip()
    created = str(conv.get("created_at") or "")
    seed = f"{title}|{created}|{len(conv.get('chat_messages') or [])}"
    if seed.strip("|0"):
        return f"exp_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:16]}"
    return ""


def write_claude_markdown(
    storage_root: Path,
    account_name: str,
    conv_uuid: str,
    title: str,
    created_ts: float,
    updated_ts: float,
    turns: list[tuple[str, str]],
    *,
    model_name: str = "",
    source: str = "export",
) -> tuple[str, int, str]:
    from app.sync_engine import sanitize_account_dir, sanitize_filename

    cid_full = f"claude_web_{conv_uuid}"
    tail = conv_uuid[-8:] if len(conv_uuid) >= 8 else conv_uuid
    conv_date = _ts_to_date(updated_ts or created_ts)
    account_dir = storage_root / "claude_web" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(title, fallback=tail)
    filepath = account_dir / f"{conv_date}_{safe_title}_{tail}.md"

    lines = [
        f"# {title or '无标题会话'}",
        "",
        "- platform: claude_web",
        f"- cid: {cid_full}",
        f"- uuid: {conv_uuid}",
        f"- timestamp: {updated_ts}",
        f"- created_at: {_ts_to_iso(created_ts)}",
        f"- updated_at: {_ts_to_iso(updated_ts)}",
        f"- account: {account_name}",
    ]
    if model_name:
        lines.append(f"- model: {model_name}")
    lines += [
        f"- source: {source}",
        f"- url: {CLAUDE_BASE}/chat/{conv_uuid}",
        "",
        "---",
        "",
    ]
    for role, text in turns:
        lines += [f"## {role}", "", text, ""]

    filepath.write_text("\n".join(lines), encoding="utf-8")
    return str(filepath), len(turns), conv_date


def save_claude_ledger(storage_root: Path, account_name: str, account_id: int) -> None:
    from app.sync_engine import sanitize_account_dir

    account_dir = storage_root / "claude_web" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cid, remote_timestamp, title, file_path, last_synced_at FROM conversations WHERE account_id = ? AND platform = 'claude_web'",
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


async def _create_claude_session(cookie_data: list[dict[str, Any]]):
    headers = dict(DEFAULT_HEADERS)
    try:
        from curl_cffi.requests import AsyncSession

        sess = AsyncSession(impersonate="chrome", headers=headers, timeout=30)
        for c in cookie_data:
            domain = str(c.get("domain") or "")
            if "claude.ai" in domain.lower() or "anthropic.com" in domain.lower():
                sess.cookies.set(c["name"], c["value"], domain=domain, path=c.get("path", "/"))
        return sess, headers, "curl_cffi"
    except ImportError:
        import httpx

        jar = httpx.Cookies()
        for c in cookie_data:
            jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
        sess = httpx.AsyncClient(cookies=jar, headers=headers, timeout=30, follow_redirects=True)
        return sess, headers, "httpx"


def _inspect_claude_cookies(cookie_data: list[dict[str, Any]]) -> dict[str, bool]:
    """脱敏检查 Claude Cookie 关键字段存在性（绝不读取或记录 value）。"""
    has_claude_domain = False
    has_session_key = False
    has_cf_clearance = False
    for c in cookie_data:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").lower()
        name = str(c.get("name") or "")
        if "claude.ai" in domain or "anthropic.com" in domain:
            has_claude_domain = True
        if name == "sessionKey" and ("claude.ai" in domain or not domain):
            has_session_key = True
        if name == "cf_clearance" and ("claude.ai" in domain or "anthropic.com" in domain):
            has_cf_clearance = True
    return {
        "has_claude_domain": has_claude_domain,
        "has_session_key": has_session_key,
        "has_cf_clearance": has_cf_clearance,
    }


async def _fetch_claude_orgs(
    session: Any,
    headers: dict[str, str],
    cookie_flags: dict[str, bool] | None = None,
) -> dict[str, Any]:
    flags = cookie_flags or {}
    if cookie_flags is not None and not flags.get("has_session_key"):
        hint = "（检测到不含 claude.ai 域名 Cookie，疑似误传了其他平台 Cookie）" if not flags.get("has_claude_domain") else ""
        return {
            "valid": False,
            "status": "invalid",
            "category": "cookie_invalid",
            "message": f"未检测到 claude.ai 的 sessionKey{hint}。请在已登录 https://claude.ai 的页面导出 JSON Cookie；或直接在同步页上传官方 Data Export（Settings → Privacy → Export Data）ZIP / conversations.json。",
            "orgs": [],
        }

    resp = await session.get(CLAUDE_ORGS_URL, headers=headers)
    status = resp.status_code
    body = resp.text or ""
    if _is_cloudflare_challenge(status, resp.headers, body):
        cf_tip = "Cookie 中未含 cf_clearance，可在浏览器重新导出含 cf_clearance 的 claude.ai Cookie" if not flags.get("has_cf_clearance") else "cf_clearance 可能已过期"
        return {
            "valid": False,
            "status": "error",
            "category": "rate_limit",
            "message": f"触发 Cloudflare 验证拦截（HTTP {status}，{cf_tip}），已安全停止。推荐直接在同步页上传官方 Data Export（Settings → Privacy → Export Data）ZIP / conversations.json。",
            "orgs": [],
        }
    if status == 429:
        return {
            "valid": False,
            "status": "error",
            "category": "rate_limit",
            "message": "Claude 接口触发 HTTP 429 限流，请稍后再试或改用官方 Data Export 导入。",
            "orgs": [],
        }
    if status in (401, 403):
        is_session_invalid = "account_session_invalid" in body or "Invalid authorization" in body
        if is_session_invalid:
            return {
                "valid": False,
                "status": "invalid",
                "category": "cookie_invalid",
                "message": "Claude sessionKey 无效或已过期（HTTP 403 account_session_invalid）。请重新登录 https://claude.ai 导出 Cookie；或直接在同步页上传官方 Data Export（Settings → Privacy → Export Data）离线导入。",
                "orgs": [],
            }
        return {
            "valid": False,
            "status": "invalid",
            "category": "cookie_invalid",
            "message": f"Claude 登录态已失效（HTTP {status}），请重新导出含 sessionKey 的 claude.ai Cookie，或改用官方 Data Export ZIP 导入。",
            "orgs": [],
        }
    if status != 200:
        return {
            "valid": False,
            "status": "error",
            "category": "unknown",
            "message": f"Claude /api/organizations 返回异常 HTTP {status}",
            "orgs": [],
        }
    try:
        orgs = json.loads(body)
    except Exception as exc:
        return {
            "valid": False,
            "status": "error",
            "category": "parse_error",
            "message": f"解析 /api/organizations 失败: {exc}",
            "orgs": [],
        }
    if not isinstance(orgs, list) or not orgs:
        return {
            "valid": False,
            "status": "invalid",
            "category": "cookie_invalid",
            "message": "未获取到 Claude 组织信息，请确认 Cookie 有效且包含 sessionKey。",
            "orgs": [],
        }
    return {
        "valid": True,
        "status": "valid",
        "category": "",
        "message": f"Claude 登录态有效（{len(orgs)} 个组织）",
        "orgs": orgs,
    }


async def probe_claude_session(cookie_path: str) -> dict[str, Any]:
    from app.sync_engine import load_cookie_data_and_jar

    try:
        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {"valid": False, "status": "missing", "message": str(exc)}

    session = None
    try:
        cookie_flags = _inspect_claude_cookies(cookie_data)
        if not cookie_flags["has_session_key"]:
            info = await _fetch_claude_orgs(None, {}, cookie_flags=cookie_flags)
            return {"valid": info["valid"], "status": info["status"], "message": info["message"]}
        session, headers, _ = await _create_claude_session(cookie_data)
        info = await _fetch_claude_orgs(session, headers, cookie_flags=cookie_flags)
        return {"valid": info["valid"], "status": info["status"], "message": info["message"]}
    except Exception as exc:
        return {"valid": False, "status": "error", "message": f"Claude 探活异常: {exc}"}
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass


async def sync_claude_web_account(
    account_id: int,
    trigger_type: str = "manual",
    max_items: int | None = None,
) -> dict[str, Any]:
    """同步单个 Claude 网页版账号（organizations -> chat_conversations -> detail，增量早停）。"""
    from app.sync_engine import classify_sync_error, load_cookie_data_and_jar, sync_state, wait_if_paused

    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        return {"ok": False, "error": "账号不存在", "account_id": account_id}

    account_name = acc["name"]
    started_at = now_str()
    sync_state["current_account"] = f"{account_name} (Claude Web)"
    sync_state["current_progress"] = 0
    sync_state["current_total"] = 0
    sync_state["last_message"] = f"正在探活 Claude Web 账号 {account_name}..."

    with get_conn() as conn:
        run_id = conn.execute(
            """
            INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
            VALUES ('claude_web', ?, ?, ?, 'running', ?)
            """,
            (account_id, account_name, trigger_type, started_at),
        ).lastrowid

    log_event("INFO", "claude_web", f"开始同步 Claude Web 账号 {account_name} (trigger={trigger_type}, run_id={run_id})", event_code="sync_account_started", event_params={"platform": "claude_web", "account": account_name, "trigger": trigger_type, "run_id": run_id})

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)
    delay = max(1.0, float(settings.get("claude_delay_seconds") or 2.0))

    added = updated = unchanged = failed = total_found = 0
    error_category = ""
    error_message = ""
    status = "success"
    session = None

    try:
        cookie_path = acc["cookie_path"]
        if not cookie_path or not Path(cookie_path).exists():
            raise RuntimeError("尚未上传 claude.ai Cookie 文件（也可在同步页直接导入官方 Data Export）")

        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
        cookie_flags = _inspect_claude_cookies(cookie_data)
        if not cookie_flags["has_session_key"]:
            probe = await _fetch_claude_orgs(None, {}, cookie_flags=cookie_flags)
            http_impl = "precheck"
        else:
            session, headers, http_impl = await _create_claude_session(cookie_data)
            probe = await _fetch_claude_orgs(session, headers, cookie_flags=cookie_flags)
        checked_at = now_str()
        with get_conn() as conn:
            conn.execute(
                "UPDATE accounts SET cookie_status=?, cookie_checked_at=?, cookie_message=?, updated_at=? WHERE id=?",
                (probe["status"], checked_at, probe["message"], checked_at, account_id),
            )
        if not probe["valid"]:
            error_category = probe.get("category") or classify_sync_error(probe["message"])
            raise RuntimeError(probe["message"])

        log_event("INFO", "claude_web", f"账号 {account_name} 探活成功（client={http_impl}）", event_code="probe_ok", event_params={"platform": "claude_web", "account": account_name, "client": http_impl})
        blocklisted = get_blocklisted_cids("claude_web", account_id)
        with get_conn() as conn:
            existing_rows = conn.execute(
                "SELECT cid, remote_timestamp, file_path FROM conversations WHERE account_id = ? AND platform = 'claude_web'",
                (account_id,),
            ).fetchall()
        existing_map = {r["cid"]: dict(r) for r in existing_rows}

        to_fetch: list[dict[str, Any]] = []
        seen_uuids: set[str] = set()
        for org in probe["orgs"]:
            org_uuid = str(org.get("uuid") or "").strip() if isinstance(org, dict) else ""
            if not org_uuid:
                continue
            resp = await session.get(f"{CLAUDE_ORGS_URL}/{org_uuid}/chat_conversations", headers=headers)
            if _is_cloudflare_challenge(resp.status_code, resp.headers, resp.text or ""):
                error_category = "rate_limit"
                error_message = "会话列表触发 Cloudflare 拦截，已安全停止。可改用官方 Data Export ZIP 导入。"
                status = "partial" if to_fetch else "failed"
                break
            if resp.status_code == 429:
                error_category = "rate_limit"
                error_message = "会话列表触发 HTTP 429 限流，已安全停止。"
                status = "partial" if to_fetch else "failed"
                break
            if resp.status_code != 200:
                continue
            items = json.loads(resp.text or "[]")
            if not isinstance(items, list):
                continue
            items.sort(key=lambda x: _ts_to_float(x.get("updated_at") or x.get("created_at")), reverse=True)
            for item in items:
                if not isinstance(item, dict):
                    continue
                cuuid = str(item.get("uuid") or "").strip()
                if not cuuid or cuuid in seen_uuids:
                    continue
                seen_uuids.add(cuuid)
                total_found += 1
                cid_full = f"claude_web_{cuuid}"
                if cid_full.lower() in blocklisted or cuuid.lower() in blocklisted:
                    unchanged += 1
                    continue
                created_ts = _ts_to_float(item.get("created_at"))
                updated_ts = _ts_to_float(item.get("updated_at")) or created_ts
                old = existing_map.get(cid_full)
                if old and old.get("file_path") and Path(old["file_path"]).exists():
                    if updated_ts <= float(old["remote_timestamp"] or 0.0) + 1e-6:
                        unchanged += 1
                        continue
                to_fetch.append({
                    "org_uuid": org_uuid,
                    "uuid": cuuid,
                    "cid": cid_full,
                    "title": str(item.get("name") or "").strip() or cuuid[-8:],
                    "created_ts": created_ts,
                    "updated_ts": updated_ts,
                })
                if max_items and max_items > 0 and len(to_fetch) >= max_items:
                    break

        sync_state["current_total"] = len(to_fetch)
        for idx, meta in enumerate(to_fetch, start=1):
            if await wait_if_paused(sync_state):
                status = "partial"
                error_message = "收到停止请求，已中止剩余会话"
                break
            sync_state["current_progress"] = idx
            sync_state["last_message"] = f"同步 Claude Web {account_name}: {idx}/{len(to_fetch)} - {meta['title'][:24]}"
            try:
                resp = await session.get(
                    f"{CLAUDE_ORGS_URL}/{meta['org_uuid']}/chat_conversations/{meta['uuid']}",
                    headers=headers,
                )
                if _is_cloudflare_challenge(resp.status_code, resp.headers, resp.text or ""):
                    error_category = "rate_limit"
                    error_message = "详情接口触发 Cloudflare 拦截，已安全停止。"
                    status = "partial"
                    break
                if resp.status_code == 429:
                    error_category = "rate_limit"
                    error_message = "详情接口触发 HTTP 429 限流，已安全停止。"
                    status = "partial"
                    break
                if resp.status_code != 200:
                    failed += 1
                    continue
                conv_data = json.loads(resp.text or "{}")
                turns = parse_claude_conversation_messages(conv_data)
                if not turns:
                    unchanged += 1
                    continue
                title = str(conv_data.get("name") or meta["title"]).strip() or meta["uuid"][-8:]
                created_ts = _ts_to_float(conv_data.get("created_at")) or meta["created_ts"]
                updated_ts = _ts_to_float(conv_data.get("updated_at")) or meta["updated_ts"]
                model_name = str(conv_data.get("model") or "").strip()

                old = existing_map.get(meta["cid"])
                change_status = "updated" if old else "new"
                file_path, turn_count, conv_date = write_claude_markdown(
                    storage_root, account_name, meta["uuid"], title, created_ts, updated_ts, turns,
                    model_name=model_name, source="web_api",
                )
                if old and old.get("file_path") and old["file_path"] != file_path:
                    try:
                        Path(old["file_path"]).unlink(missing_ok=True)
                    except OSError:
                        pass

                extra_meta = json.dumps({"uuid": meta["uuid"], "model": model_name, "source": "web_api"}, ensure_ascii=False)
                ts_now = now_str()
                with get_conn() as conn:
                    conn.execute(
                        """
                        INSERT INTO conversations (
                            platform, account_id, cid, title, is_pinned, remote_timestamp,
                            conv_date, file_path, turn_count, change_status, extra_meta,
                            first_synced_at, last_synced_at
                        ) VALUES ('claude_web', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account_id, cid) DO UPDATE SET
                            title=excluded.title, remote_timestamp=excluded.remote_timestamp,
                            conv_date=excluded.conv_date, file_path=excluded.file_path,
                            turn_count=excluded.turn_count, change_status=excluded.change_status,
                            extra_meta=excluded.extra_meta, last_synced_at=excluded.last_synced_at
                        """,
                        (account_id, meta["cid"], title, updated_ts, conv_date, file_path, turn_count, change_status, extra_meta, ts_now, ts_now),
                    )
                if change_status == "new":
                    added += 1
                else:
                    updated += 1
            except Exception as exc:
                failed += 1
                log_event("ERROR", "claude_web", f"账号 {account_name} 抓取会话失败 ({meta['uuid']}): {exc}", event_code="sync_item_failed", event_params={"account": account_name, "cid": meta["uuid"], "error": str(exc)})
            if idx < len(to_fetch):
                await asyncio.sleep(delay + random.uniform(0.2, 0.7))

        save_claude_ledger(storage_root, account_name, account_id)
        if failed > 0 and status == "success":
            status = "partial"
            error_message = f"{failed} 个会话抓取失败，详情见日志"
    except Exception as exc:
        status = "failed"
        error_message = str(exc)
        error_category = error_category or classify_sync_error(error_message)
        log_event("ERROR", "claude_web", f"账号 {account_name} 同步失败 [{error_category}]: {error_message}", event_code="sync_account_failed", event_params={"account": account_name, "category": error_category, "error": error_message})
        await send_telegram_message(
            f"[多平台同步看板] Claude Web 同步失败\n账号: {account_name}\n原因: {error_message[:200]}",
            event_type="cookie_invalid" if error_category == "cookie_invalid" else "failure",
        )
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass

    finished_at = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE sync_runs SET status=?, finished_at=?, total_found=?, added_count=?,
                updated_count=?, unchanged_count=?, failed_count=?, error_category=?, error_message=?
            WHERE id=?
            """,
            (status, finished_at, total_found, added, updated, unchanged, failed, error_category, error_message, run_id),
        )
        conn.execute(
            "UPDATE accounts SET last_sync_at=?, last_sync_status=?, updated_at=? WHERE id=?",
            (finished_at, status, finished_at, account_id),
        )

    log_event(
        "INFO" if status == "success" else "WARNING",
        "claude_web",
        f"账号 {account_name} Claude Web 同步结束 ({status}): 新增 {added}, 变更 {updated}, 未变 {unchanged}, 失败 {failed}, 列表总数 {total_found}",
        event_code="sync_account_finished",
        event_params={"platform": "claude_web", "account": account_name, "status": status, "added": added, "updated": updated, "unchanged": unchanged, "failed": failed, "total": total_found},
    )
    return {
        "ok": status in ("success", "partial"),
        "platform": "claude_web",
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


def _unwrap_claude_payload(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("chat_messages"), list) or isinstance(parsed.get("messages"), list):
            return [parsed]
        for key in ("conversations", "items", "data"):
            if isinstance(parsed.get(key), list):
                return [x for x in parsed[key] if isinstance(x, dict)]
    return []


def _load_claude_conversations_from_file(export_path: Path, filename: str = "") -> tuple[list[dict[str, Any]], str]:
    name_low = (filename or export_path.name).lower()
    if name_low.endswith(".json"):
        data = json.loads(export_path.read_text(encoding="utf-8-sig"))
        convs = _unwrap_claude_payload(data)
        if not convs:
            raise ValueError("JSON 文件不符合 Claude conversations.json 格式")
        return convs, export_path.name

    try:
        zf = zipfile.ZipFile(str(export_path), mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError("上传文件不是有效的 ZIP 压缩包") from exc

    with zf:
        entries = [
            n
            for n in zf.namelist()
            if not n.endswith("/")
            and re.search(r"(^|/)conversations(-\d+)?\.json$", n.replace("\\", "/"), flags=re.IGNORECASE)
        ]
        if not entries:
            raise ValueError("ZIP 中未找到 conversations.json（请确认是 Claude 官方导出包）")
        entries.sort()
        all_convs: list[dict[str, Any]] = []
        for entry in entries:
            parsed = json.loads(zf.read(entry).decode("utf-8-sig"))
            all_convs.extend(_unwrap_claude_payload(parsed))
        return all_convs, ", ".join(entries)


def import_claude_export_file(export_path: Path, account_id: int, filename: str = "") -> dict[str, Any]:
    """从 Claude 官方 Data Export (.zip) 或 conversations.json 增量导入会话。"""
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        raise ValueError("目标账号不存在")

    account_name = acc["name"]
    started_at = now_str()
    conversations, entry_name = _load_claude_conversations_from_file(export_path, filename=filename)
    if not conversations:
        raise ValueError("导出文件中未包含任何 Claude 会话")

    blocklisted = get_blocklisted_cids("claude_web", account_id)
    with get_conn() as conn:
        existing_rows = conn.execute(
            "SELECT cid, remote_timestamp, file_path FROM conversations WHERE account_id = ? AND platform = 'claude_web'",
            (account_id,),
        ).fetchall()
    existing_map = {r["cid"]: dict(r) for r in existing_rows}

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)

    added_count = updated_count = skipped_count = empty_count = failed_count = 0
    fail_samples: list[str] = []
    all_ts: list[float] = []
    added_ts: list[float] = []
    ts_now = now_str()

    for idx, conv in enumerate(conversations):
        cuuid = _resolve_claude_conv_id(conv)
        if not cuuid:
            failed_count += 1
            msg = f"第 {idx + 1} 条缺少可识别 uuid（keys={sorted(str(k) for k in conv.keys())[:8]}）"
            log_event("WARNING", "claude_web", f"导出解析跳过异常条目: {msg}", event_code="export_item_skipped", event_params={"platform": "claude_web", "error": msg})
            if len(fail_samples) < 2:
                fail_samples.append(msg)
            continue

        cid_full = f"claude_web_{cuuid}"
        if cid_full.lower() in blocklisted or cuuid.lower() in blocklisted:
            skipped_count += 1
            continue

        created_ts = _ts_to_float(conv.get("created_at"))
        updated_ts = _ts_to_float(conv.get("updated_at")) or created_ts
        if updated_ts > 0:
            all_ts.append(updated_ts)

        old = existing_map.get(cid_full)
        if old and old.get("file_path") and Path(old["file_path"]).exists():
            if updated_ts <= float(old["remote_timestamp"] or 0.0) + 1e-6:
                skipped_count += 1
                continue

        turns = parse_claude_conversation_messages(conv)
        if not turns:
            empty_count += 1
            continue

        title = str(conv.get("name") or conv.get("title") or "").strip() or cuuid[-8:]
        model_name = str(conv.get("model") or "").strip()
        change_status = "updated" if old else "new"
        try:
            file_path, turn_count, conv_date = write_claude_markdown(
                storage_root, account_name, cuuid, title, created_ts, updated_ts, turns,
                model_name=model_name, source="export",
            )
            if old and old.get("file_path") and old["file_path"] != file_path:
                try:
                    Path(old["file_path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            extra_meta = json.dumps({"uuid": cuuid, "model": model_name, "source": "export"}, ensure_ascii=False)
            with get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO conversations (
                        platform, account_id, cid, title, is_pinned, remote_timestamp,
                        conv_date, file_path, turn_count, change_status, extra_meta,
                        first_synced_at, last_synced_at
                    ) VALUES ('claude_web', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, cid) DO UPDATE SET
                        title=excluded.title, remote_timestamp=excluded.remote_timestamp,
                        conv_date=excluded.conv_date, file_path=excluded.file_path,
                        turn_count=excluded.turn_count, change_status=excluded.change_status,
                        extra_meta=excluded.extra_meta, last_synced_at=excluded.last_synced_at
                    """,
                    (account_id, cid_full, title, updated_ts, conv_date, file_path, turn_count, change_status, extra_meta, ts_now, ts_now),
                )
            existing_map[cid_full] = {"remote_timestamp": updated_ts, "file_path": file_path}
            if updated_ts > 0:
                added_ts.append(updated_ts)
            if change_status == "new":
                added_count += 1
            else:
                updated_count += 1
        except Exception as exc:
            failed_count += 1
            log_event("ERROR", "claude_web", f"导入 Claude 会话 {cuuid} 失败: {exc}", event_code="export_item_failed", event_params={"platform": "claude_web", "cid": cuuid, "error": str(exc)})

    save_claude_ledger(storage_root, account_name, account_id)

    finished_at = now_str()
    run_status = "success" if failed_count == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sync_runs (
                platform, account_id, account_name, trigger_type, status, started_at, finished_at,
                total_found, added_count, updated_count, unchanged_count, failed_count,
                error_category, error_message
            ) VALUES ('claude_web', ?, ?, 'takeout', ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                account_id, account_name, run_status, started_at, finished_at,
                len(conversations), added_count, updated_count, skipped_count, failed_count,
                f"{failed_count} 个失败" + (f"（{'; '.join(fail_samples)}）" if fail_samples else "") if failed_count else "",
            ),
        )

    all_ts.sort()
    added_ts.sort()
    result = {
        "ok": True,
        "platform": "claude_web",
        "account_id": account_id,
        "account_name": account_name,
        "json_entry": entry_name,
        "total_records": len(conversations),
        "takeout_sessions": len(conversations),
        "added_count": added_count,
        "updated_count": updated_count,
        "skipped_count": skipped_count,
        "empty_count": empty_count,
        "failed_count": failed_count,
        "time_range_min": _ts_to_iso(all_ts[0]) if all_ts else "",
        "time_range_max": _ts_to_iso(all_ts[-1]) if all_ts else "",
        "added_time_range_min": _ts_to_iso(added_ts[0]) if added_ts else "",
        "added_time_range_max": _ts_to_iso(added_ts[-1]) if added_ts else "",
    }
    log_event(
        "INFO", "claude_web",
        f"Claude Data Export 导入完成: 总数 {len(conversations)}, 新增 {added_count}, 变更 {updated_count}, 跳过 {skipped_count}, 空会话 {empty_count}, 失败 {failed_count}",
        event_code="export_import_done",
        event_params={"platform": "claude_web", "total": len(conversations), "added": added_count, "updated": updated_count, "skipped": skipped_count, "empty": empty_count, "failed": failed_count},
    )
    return result
