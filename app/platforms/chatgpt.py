"""ChatGPT 会话同步与官方 Data Export 导入引擎

设计说明：
1. 在线同步（chatgpt.com 内部接口）：
   - GET https://chatgpt.com/api/auth/session -> 使用 Cookie 获取短期 accessToken (JWT)
   - GET https://chatgpt.com/backend-api/conversations?offset=0&limit=100&order=updated -> 按 update_time 降序分页，支持增量早停
   - GET https://chatgpt.com/backend-api/conversation/{id} -> 拉取完整树形 mapping 结构
   - 遇 Cloudflare 挑战（HTTP 403 / cf-mitigated / Just a moment）或 HTTP 429 立即安全停止，不绕过任何验证或挑战。
   - 使用 curl_cffi 浏览器指纹兼容会话（如未安装则降级 httpx）。
   - 日志与 API 严禁输出任何 Cookie 值或 accessToken。
2. 离线导入（官方 Data Export .zip / conversations.json）：
   - 与在线详情结构完全一致（mapping + current_node 树形结构）。
   - 兼容新版分片文件（conversations-000.json 等）。
   - 统一输出为看板标准 Markdown（## user / ## model / ### 引用来源），写入 <storage_root>/chatgpt/<account>/。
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

CHATGPT_BASE = "https://chatgpt.com"
CHATGPT_SESSION_URL = f"{CHATGPT_BASE}/api/auth/session"
CHATGPT_LIST_URL = f"{CHATGPT_BASE}/backend-api/conversations"
CHATGPT_CONV_URL = f"{CHATGPT_BASE}/backend-api/conversation"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": f"{CHATGPT_BASE}/",
    "Accept": "application/json",
}

# 清理 ChatGPT 正文中的私有区引用控制字符（如 \ue200cite\ue202turn0search0\ue201）
_PUA_CITE_RE = re.compile(r"\ue200.*?\ue201", flags=re.S)
_PUA_STRAY_RE = re.compile(r"[\ue200-\ue2ff]+")
_SOURCE_URL_BAD_SUBSTRS = (
    "chatgpt.com/backend-api",
    "auth0.openai.com",
    "challenges.cloudflare.com",
)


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


def _clean_chatgpt_text(text: str) -> str:
    s = _PUA_CITE_RE.sub("", text or "")
    s = _PUA_STRAY_RE.sub("", s)
    return s.strip()


def _is_valid_source_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    low = u.lower()
    return not any(bad in low for bad in _SOURCE_URL_BAD_SUBSTRS)


def _extract_sources_from_metadata(metadata: dict[str, Any] | None) -> list[tuple[str, str]]:
    """从 ChatGPT 消息 metadata 中提取去重引用来源 [(title, url), ...]"""
    if not isinstance(metadata, dict):
        return []
    sources: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add(title: str, url: str) -> None:
        clean_url = (url or "").strip()
        if not _is_valid_source_url(clean_url) or clean_url in seen_urls:
            return
        clean_title = re.sub(r"\s+", " ", (title or "").strip())[:180] or clean_url
        seen_urls.add(clean_url)
        sources.append((clean_title, clean_url))

    for ref in metadata.get("content_references") or []:
        if not isinstance(ref, dict):
            continue
        for item in ref.get("items") or []:
            if isinstance(item, dict):
                _add(str(item.get("title") or item.get("attribution") or ""), str(item.get("url") or ""))
        if ref.get("url"):
            _add(str(ref.get("title") or ref.get("alt") or ""), str(ref.get("url") or ""))

    for cit in metadata.get("citations") or []:
        if not isinstance(cit, dict):
            continue
        cmeta = cit.get("metadata") if isinstance(cit.get("metadata"), dict) else {}
        url = str(cmeta.get("url") or cit.get("url") or "")
        title = str(cmeta.get("title") or cit.get("title") or "")
        _add(title, url)

    return sources


def _extract_message_content(message: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """解析单条 ChatGPT message 的正文与引用来源"""
    content = message.get("content")
    if not isinstance(content, dict):
        return "", []

    content_type = str(content.get("content_type") or "text")
    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    sources = _extract_sources_from_metadata(metadata)
    text = ""

    if content_type in ("text", "multimodal_text"):
        parts = content.get("parts") or []
        chunks: list[str] = []
        for p in parts:
            if isinstance(p, str):
                cleaned = _clean_chatgpt_text(p)
                if cleaned:
                    chunks.append(cleaned)
            elif isinstance(p, dict):
                pt = str(p.get("content_type") or "")
                if "image" in pt:
                    chunks.append("[图片附件]")
                elif p.get("text"):
                    cleaned = _clean_chatgpt_text(str(p["text"]))
                    if cleaned:
                        chunks.append(cleaned)
                else:
                    chunks.append(f"[{pt or '附件'}]")
        text = "\n\n".join(chunks).strip()
    elif content_type == "code":
        lang = str(content.get("language") or "").strip()
        code_body = str(content.get("text") or "").strip()
        if code_body:
            text = f"```{lang}\n{code_body}\n```"
    elif content_type == "tether_quote":
        quote_text = _clean_chatgpt_text(str(content.get("text") or ""))
        title = str(content.get("title") or "").strip()
        url = str(content.get("url") or "").strip()
        if url:
            sources.append((title or url, url))
        if quote_text:
            text = f"> {quote_text}"
    elif content_type == "reasoning_recap":
        # 简短思考耗时摘要不作为正文污染，跳过
        text = ""
    elif content_type == "thoughts":
        # 内部思考草稿默认不混入正文
        text = ""
    elif content_type == "execution_output":
        out = _clean_chatgpt_text(str(content.get("text") or ""))
        if out:
            text = f"```text\n{out[:2000]}\n```"
    else:
        raw_text = content.get("text")
        if isinstance(raw_text, str):
            text = _clean_chatgpt_text(raw_text)

    # 去重来源
    dedup_sources: list[tuple[str, str]] = []
    seen: set[str] = set()
    for st, su in sources:
        if su and su not in seen:
            seen.add(su)
            dedup_sources.append((st, su))

    return text, dedup_sources


def parse_chatgpt_conversation_tree(
    conv: dict[str, Any],
) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """解析 ChatGPT 树形 mapping（从 current_node 沿 parent 回溯再反转）。

    返回 [(role, markdown_text, sources), ...]，其中 role 统一为 "user" 或 "model"。
    """
    # 兼容部分导出中的平铺 messages 列表格式
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        raw_msgs = conv.get("messages")
        if not isinstance(raw_msgs, list) or not raw_msgs:
            return []
        turns_flat: list[tuple[str, str, list[tuple[str, str]]]] = []
        for msg in raw_msgs:
            if not isinstance(msg, dict):
                continue
            raw_role = str((msg.get("author") or {}).get("role") or msg.get("role") or "").lower()
            if raw_role == "user":
                role = "user"
            elif raw_role == "assistant":
                role = "model"
            else:
                continue
            if isinstance(msg.get("content"), dict):
                text, sources = _extract_message_content(msg)
            else:
                text = _clean_chatgpt_text(str(msg.get("content") or msg.get("text") or ""))
                sources = []
            if text:
                turns_flat.append((role, text, sources))
        return turns_flat

    node_chain: list[dict[str, Any]] = []
    curr_id = conv.get("current_node")
    visited: set[str] = set()

    while curr_id and isinstance(curr_id, str) and curr_id not in visited:
        visited.add(curr_id)
        node = mapping.get(curr_id)
        if not isinstance(node, dict):
            break
        node_chain.append(node)
        curr_id = node.get("parent")

    if node_chain:
        node_chain.reverse()
    else:
        # 兜底：当 current_node 缺失时按 create_time 升序遍历
        nodes = [n for n in mapping.values() if isinstance(n, dict)]
        nodes.sort(
            key=lambda n: _ts_to_float(
                (n.get("message") or {}).get("create_time") if isinstance(n.get("message"), dict) else 0.0
            )
        )
        node_chain = nodes

    turns: list[tuple[str, str, list[tuple[str, str]]]] = []
    for node in node_chain:
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        if metadata.get("is_visually_hidden_from_conversation"):
            continue

        raw_role = str((message.get("author") or {}).get("role") or "").lower()
        if raw_role == "user":
            role = "user"
        elif raw_role == "assistant":
            role = "model"
        else:
            # 跳过 system / tool 等内部角色，保持与 Gemini / AI Mode 统一的阅读体验
            continue

        text, sources = _extract_message_content(message)
        if not text:
            continue

        # 连续同角色（如 ChatGPT 分段 assistant 输出）合并到同一轮，避免碎片化标题
        if turns and turns[-1][0] == role:
            prev_role, prev_text, prev_sources = turns[-1]
            merged_sources = list(prev_sources)
            seen_urls = {u for _, u in merged_sources}
            for st, su in sources:
                if su not in seen_urls:
                    seen_urls.add(su)
                    merged_sources.append((st, su))
            turns[-1] = (prev_role, f"{prev_text}\n\n{text}", merged_sources)
        else:
            turns.append((role, text, sources))

    return turns


def write_chatgpt_markdown(
    storage_root: Path,
    account_name: str,
    conv_id: str,
    title: str,
    created_ts: float,
    updated_ts: float,
    turns: list[tuple[str, str, list[tuple[str, str]]]],
    *,
    model_slug: str = "",
    is_archived: bool = False,
    source: str = "web_api",
) -> tuple[str, int, str, int]:
    """写入统一格式的 ChatGPT Markdown 文件。

    返回 (file_path, turn_count, conv_date, total_sources)。
    """
    from app.sync_engine import sanitize_account_dir, sanitize_filename

    cid_full = f"chatgpt_{conv_id}"
    tail = conv_id[-8:] if len(conv_id) >= 8 else conv_id
    conv_date = _ts_to_date(updated_ts or created_ts)
    account_dir = storage_root / "chatgpt" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(title, fallback=tail)
    filepath = account_dir / f"{conv_date}_{safe_title}_{tail}.md"

    lines = [
        f"# {title or '无标题会话'}",
        "",
        "- platform: chatgpt",
        f"- cid: {cid_full}",
        f"- conversation_id: {conv_id}",
        f"- timestamp: {updated_ts}",
        f"- created_at: {_ts_to_iso(created_ts)}",
        f"- updated_at: {_ts_to_iso(updated_ts)}",
        f"- account: {account_name}",
    ]
    if model_slug:
        lines.append(f"- model: {model_slug}")
    lines += [
        f"- is_archived: {bool(is_archived)}",
        f"- source: {source}",
        f"- url: {CHATGPT_BASE}/c/{conv_id}",
        "",
        "---",
        "",
    ]

    turn_count = 0
    total_sources = 0
    for role, text, turn_sources in turns:
        lines += [f"## {role}", "", text, ""]
        turn_count += 1
        if role == "model" and turn_sources:
            lines += ["### 引用来源", ""]
            for st, su in turn_sources:
                lines.append(f"- [{st}]({su})")
            lines.append("")
            total_sources += len(turn_sources)

    filepath.write_text("\n".join(lines), encoding="utf-8")
    return str(filepath), turn_count, conv_date, total_sources


def save_chatgpt_ledger(storage_root: Path, account_name: str, account_id: int) -> None:
    from app.sync_engine import sanitize_account_dir

    account_dir = storage_root / "chatgpt" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cid, remote_timestamp, title, file_path, last_synced_at FROM conversations WHERE account_id = ? AND platform = 'chatgpt'",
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


def _cookie_dict_from_data(data: list[dict[str, Any]]) -> tuple[dict[str, str], str]:
    """提取 cookie dict 与可选的 oai-did 设备 ID"""
    cookies: dict[str, str] = {}
    device_id = ""
    for c in data:
        domain = str(c.get("domain") or "").lower()
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        if not name:
            continue
        if "chatgpt.com" in domain or "openai.com" in domain or not domain:
            cookies[name] = value
            if name == "oai-did" and value:
                device_id = value
    return cookies, device_id


async def _create_http_session(cookie_data: list[dict[str, Any]]):
    """优先使用 curl_cffi 浏览器指纹会话，未安装时降级为 httpx"""
    cookie_map, device_id = _cookie_dict_from_data(cookie_data)
    headers = dict(DEFAULT_HEADERS)
    if device_id:
        headers["oai-device-id"] = device_id

    try:
        from curl_cffi.requests import AsyncSession

        sess = AsyncSession(impersonate="chrome", headers=headers, timeout=30)
        for c in cookie_data:
            domain = str(c.get("domain") or "")
            if "chatgpt.com" in domain.lower() or "openai.com" in domain.lower():
                sess.cookies.set(
                    c["name"],
                    c["value"],
                    domain=domain,
                    path=c.get("path", "/"),
                )
        return sess, headers, "curl_cffi"
    except ImportError:
        import httpx

        jar = httpx.Cookies()
        for c in cookie_data:
            jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
        sess = httpx.AsyncClient(cookies=jar, headers=headers, timeout=30, follow_redirects=True)
        return sess, headers, "httpx"


async def _fetch_session_info(session: Any, headers: dict[str, str]) -> dict[str, Any]:
    """调用 /api/auth/session 获取 accessToken（不返回或打印完整 token）"""
    resp = await session.get(CHATGPT_SESSION_URL, headers=headers)
    status = resp.status_code
    body = resp.text or ""

    if _is_cloudflare_challenge(status, resp.headers, body):
        return {
            "valid": False,
            "status": "error",
            "category": "cloudflare_challenge",
            "message": "触发 Cloudflare 验证拦截（HTTP 403），已安全停止。可稍后重新导出含 cf_clearance 的 Cookie，或直接上传官方 Data Export ZIP / conversations.json 导入。",
            "access_token": "",
        }
    if status == 429:
        return {
            "valid": False,
            "status": "error",
            "category": "rate_limit",
            "message": "ChatGPT 会话检测触发 HTTP 429 限流，请稍后再试。",
            "access_token": "",
        }
    if status == 401:
        return {
            "valid": False,
            "status": "invalid",
            "category": "cookie_invalid",
            "message": "ChatGPT 登录态已失效（HTTP 401），请重新导出 chatgpt.com Cookie。",
            "access_token": "",
        }
    if status != 200:
        return {
            "valid": False,
            "status": "error",
            "category": "unknown",
            "message": f"ChatGPT /api/auth/session 返回异常 HTTP {status}",
            "access_token": "",
        }

    try:
        payload = json.loads(body)
    except Exception as exc:
        return {
            "valid": False,
            "status": "error",
            "category": "parse_error",
            "message": f"解析 /api/auth/session 响应失败: {exc}",
            "access_token": "",
        }

    access_token = str(payload.get("accessToken") or "").strip() if isinstance(payload, dict) else ""
    if not access_token:
        return {
            "valid": False,
            "status": "invalid",
            "category": "cookie_invalid",
            "message": "未获取到 accessToken，请确认 Cookie 包含 __Secure-next-auth.session-token 且未过期。",
            "access_token": "",
        }

    user_info = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    email = str(user_info.get("email") or "").strip()
    msg = f"ChatGPT 登录态有效（{email}）" if email else "ChatGPT 登录态有效（已获取 accessToken）"
    return {
        "valid": True,
        "status": "valid",
        "category": "",
        "message": msg,
        "access_token": access_token,
    }


async def probe_chatgpt_session(cookie_path: str) -> dict[str, Any]:
    """检测 ChatGPT Cookie 是否可获取有效 accessToken（外部安全包装，不泄露 token）"""
    from app.sync_engine import load_cookie_data_and_jar

    try:
        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {"valid": False, "status": "missing", "message": str(exc)}

    session = None
    try:
        session, headers, _ = await _create_http_session(cookie_data)
        info = await _fetch_session_info(session, headers)
        return {"valid": info["valid"], "status": info["status"], "message": info["message"]}
    except Exception as exc:
        return {"valid": False, "status": "error", "message": f"ChatGPT 探活异常: {exc}"}
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass


async def sync_chatgpt_account(
    account_id: int,
    trigger_type: str = "manual",
    max_items: int | None = None,
) -> dict[str, Any]:
    """同步单个 ChatGPT 账号（增量早停 + 限速抖动 + 挑战安全中止）"""
    from app.sync_engine import classify_sync_error, load_cookie_data_and_jar, sync_state, wait_if_paused

    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        return {"ok": False, "error": "账号不存在", "account_id": account_id}

    account_name = acc["name"]
    started_at = now_str()
    sync_state["current_account"] = f"{account_name} (ChatGPT)"
    sync_state["current_progress"] = 0
    sync_state["current_total"] = 0
    sync_state["last_message"] = f"正在探活 ChatGPT 账号 {account_name} 的登录态..."

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
            VALUES ('chatgpt', ?, ?, ?, 'running', ?)
            """,
            (account_id, account_name, trigger_type, started_at),
        )
        run_id = cur.lastrowid

    log_event("INFO", "chatgpt", f"开始同步 ChatGPT 账号 {account_name} (trigger={trigger_type}, run_id={run_id})", event_code="sync_account_started", event_params={"platform": "chatgpt", "account": account_name, "trigger": trigger_type, "run_id": run_id})

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)
    delay = max(1.0, float(settings.get("chatgpt_delay_seconds") or 2.0))

    added = 0
    updated = 0
    unchanged = 0
    failed = 0
    total_found = 0
    error_category = ""
    error_message = ""
    status = "success"
    session = None

    try:
        cookie_path = acc["cookie_path"]
        if not cookie_path or not Path(cookie_path).exists():
            raise RuntimeError("尚未上传 chatgpt.com Cookie 文件（也可在同步页直接导入官方 Data Export）")

        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
        session, base_headers, http_impl = await _create_http_session(cookie_data)
        probe = await _fetch_session_info(session, base_headers)
        checked_at = now_str()
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE accounts
                SET cookie_status = ?, cookie_checked_at = ?, cookie_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (probe["status"], checked_at, probe["message"], checked_at, account_id),
            )
        if not probe["valid"]:
            error_category = probe.get("category") or classify_sync_error(probe["message"])
            raise RuntimeError(probe["message"])

        auth_headers = {
            **base_headers,
            "Authorization": f"Bearer {probe['access_token']}",
        }
        log_event("INFO", "chatgpt", f"账号 {account_name} 探活成功（client={http_impl}）", event_code="probe_ok", event_params={"platform": "chatgpt", "account": account_name, "client": http_impl})

        blocklisted = get_blocklisted_cids("chatgpt", account_id)
        with get_conn() as conn:
            existing_rows = conn.execute(
                "SELECT cid, remote_timestamp, file_path FROM conversations WHERE account_id = ? AND platform = 'chatgpt'",
                (account_id,),
            ).fetchall()
        existing_map = {r["cid"]: dict(r) for r in existing_rows}

        # 分页拉取列表（按 update_time 降序，支持增量早停）
        limit = 100
        offset = 0
        max_pages = 30
        seen_ids: set[str] = set()
        to_fetch: list[dict[str, Any]] = []
        stop_early = False

        for page_idx in range(max_pages):
            if await wait_if_paused(sync_state):
                status = "partial"
                error_message = "收到停止请求，已中止剩余会话"
                break

            sync_state["last_message"] = f"正在拉取 ChatGPT 列表（第 {page_idx + 1} 页，已扫描 {total_found} 条）..."
            resp = await session.get(
                CHATGPT_LIST_URL,
                params={"offset": offset, "limit": limit, "order": "updated"},
                headers=auth_headers,
            )
            if _is_cloudflare_challenge(resp.status_code, resp.headers, resp.text or ""):
                error_category = "rate_limit"
                error_message = f"列表接口触发 Cloudflare 拦截（HTTP {resp.status_code}），已安全停止。可改用官方 Data Export ZIP 导入。"
                status = "failed"
                break
            if resp.status_code == 429:
                error_category = "rate_limit"
                error_message = f"列表接口触发 HTTP 429 限流（第 {page_idx + 1} 页），已安全停止。"
                status = "partial" if (added + updated) > 0 else "failed"
                break
            if resp.status_code == 401:
                error_category = "cookie_invalid"
                raise RuntimeError("ChatGPT accessToken 已失效（HTTP 401），请重新导出 Cookie")
            if resp.status_code != 200:
                raise RuntimeError(f"ChatGPT 会话列表返回异常 HTTP {resp.status_code}")

            payload = json.loads(resp.text or "{}")
            items = payload.get("items") if isinstance(payload, dict) else []
            if not items:
                break

            new_in_page = 0
            unchanged_streak = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                conv_id = str(item.get("id") or "").strip()
                if not conv_id or conv_id in seen_ids:
                    continue
                seen_ids.add(conv_id)
                total_found += 1

                cid_full = f"chatgpt_{conv_id}"
                if cid_full.lower() in blocklisted or conv_id.lower() in blocklisted:
                    unchanged += 1
                    unchanged_streak += 1
                    continue

                updated_ts = _ts_to_float(item.get("update_time") or item.get("create_time"))
                created_ts = _ts_to_float(item.get("create_time") or item.get("update_time"))
                old = existing_map.get(cid_full)
                if old and old.get("file_path") and Path(old["file_path"]).exists():
                    if updated_ts <= float(old["remote_timestamp"] or 0.0) + 1e-6:
                        unchanged += 1
                        unchanged_streak += 1
                        continue

                to_fetch.append(
                    {
                        "id": conv_id,
                        "cid": cid_full,
                        "title": str(item.get("title") or "").strip() or conv_id[-8:],
                        "created_ts": created_ts,
                        "updated_ts": updated_ts,
                        "is_archived": bool(item.get("is_archived", False)),
                    }
                )
                new_in_page += 1

                if max_items and max_items > 0 and len(to_fetch) >= max_items:
                    stop_early = True
                    break

            if stop_early:
                break
            if existing_map and new_in_page == 0 and unchanged_streak >= len(items):
                log_event("INFO", "chatgpt", f"账号 {account_name} 增量同步命中未变更页，提前结束翻页", event_code="sync_early_stop", event_params={"platform": "chatgpt", "account": account_name})
                break
            total_reported = int(payload.get("total") or 0) if isinstance(payload, dict) else 0
            offset += len(items)
            if total_reported and offset >= total_reported:
                break
            if len(items) < limit:
                break
            await asyncio.sleep(delay + random.uniform(0.2, 0.7))

        # 逐条拉取详情
        sync_state["current_total"] = len(to_fetch)
        stopped_by_guard = False
        for idx, meta in enumerate(to_fetch, start=1):
            if await wait_if_paused(sync_state):
                status = "partial"
                error_message = "收到停止请求，已中止剩余会话"
                break
            if stopped_by_guard:
                break

            sync_state["current_progress"] = idx
            sync_state["last_message"] = f"同步 ChatGPT {account_name}: {idx}/{len(to_fetch)} - {meta['title'][:24]}"

            try:
                resp = await session.get(f"{CHATGPT_CONV_URL}/{meta['id']}", headers=auth_headers)
                if _is_cloudflare_challenge(resp.status_code, resp.headers, resp.text or ""):
                    error_category = "rate_limit"
                    error_message = f"详情接口触发 Cloudflare 拦截（HTTP {resp.status_code}），已安全停止（可稍后继续或用 Data Export 导入）。"
                    status = "partial"
                    stopped_by_guard = True
                    break
                if resp.status_code == 429:
                    error_category = "rate_limit"
                    error_message = "详情接口触发 HTTP 429 限流，已安全停止，已拉取会话均已保存。"
                    status = "partial"
                    stopped_by_guard = True
                    break
                if resp.status_code != 200:
                    failed += 1
                    log_event("WARNING", "chatgpt", f"拉取会话 {meta['id']} 返回 HTTP {resp.status_code}", event_code="fetch_http_warn", event_params={"cid": meta["id"], "status": resp.status_code})
                    continue

                conv_data = json.loads(resp.text or "{}")
                turns = parse_chatgpt_conversation_tree(conv_data)
                if not turns:
                    unchanged += 1
                    continue

                title = str(conv_data.get("title") or meta["title"]).strip() or meta["id"][-8:]
                created_ts = _ts_to_float(conv_data.get("create_time")) or meta["created_ts"]
                updated_ts = _ts_to_float(conv_data.get("update_time")) or meta["updated_ts"]
                model_slug = str(conv_data.get("default_model_slug") or "").strip()
                is_archived = bool(conv_data.get("is_archived", meta["is_archived"]))

                old = existing_map.get(meta["cid"])
                change_status = "updated" if old else "new"
                file_path, turn_count, conv_date, sources_count = write_chatgpt_markdown(
                    storage_root,
                    account_name,
                    meta["id"],
                    title,
                    created_ts,
                    updated_ts,
                    turns,
                    model_slug=model_slug,
                    is_archived=is_archived,
                    source="web_api",
                )
                if old and old.get("file_path") and old["file_path"] != file_path:
                    try:
                        Path(old["file_path"]).unlink(missing_ok=True)
                    except OSError:
                        pass

                extra_meta = json.dumps(
                    {
                        "conversation_id": meta["id"],
                        "model": model_slug,
                        "is_archived": is_archived,
                        "sources_count": sources_count,
                        "source": "web_api",
                    },
                    ensure_ascii=False,
                )
                ts_now = now_str()
                with get_conn() as conn:
                    conn.execute(
                        """
                        INSERT INTO conversations (
                            platform, account_id, cid, title, is_pinned, remote_timestamp,
                            conv_date, file_path, turn_count, change_status, extra_meta,
                            first_synced_at, last_synced_at
                        ) VALUES ('chatgpt', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(account_id, cid) DO UPDATE SET
                            title = excluded.title,
                            remote_timestamp = excluded.remote_timestamp,
                            conv_date = excluded.conv_date,
                            file_path = excluded.file_path,
                            turn_count = excluded.turn_count,
                            change_status = excluded.change_status,
                            extra_meta = excluded.extra_meta,
                            last_synced_at = excluded.last_synced_at
                        """,
                        (
                            account_id,
                            meta["cid"],
                            title,
                            updated_ts,
                            conv_date,
                            file_path,
                            turn_count,
                            change_status,
                            extra_meta,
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
                log_event("ERROR", "chatgpt", f"账号 {account_name} 抓取会话失败 ({meta['id']}): {exc}", event_code="sync_item_failed", event_params={"account": account_name, "cid": meta["id"], "error": str(exc)})

            if idx < len(to_fetch):
                await asyncio.sleep(delay + random.uniform(0.2, 0.7))

        save_chatgpt_ledger(storage_root, account_name, account_id)

        if failed > 0 and status == "success":
            status = "partial"
            error_message = f"{failed} 个会话抓取失败，详情见日志"

    except Exception as exc:
        status = "failed"
        error_message = str(exc)
        error_category = error_category or classify_sync_error(error_message)
        log_event("ERROR", "chatgpt", f"账号 {account_name} 同步失败 [{error_category}]: {error_message}", event_code="sync_account_failed", event_params={"account": account_name, "category": error_category, "error": error_message})
        await send_telegram_message(
            f"[多平台同步看板] ChatGPT 同步失败\n账号: {account_name}\n原因: {error_message[:200]}",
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
        "chatgpt",
        f"账号 {account_name} ChatGPT 同步结束 ({status}): 新增 {added}, 变更 {updated}, 未变 {unchanged}, 失败 {failed}, 列表总数 {total_found}",
        event_code="sync_account_finished",
        event_params={"platform": "chatgpt", "account": account_name, "status": status, "added": added, "updated": updated, "unchanged": unchanged, "failed": failed, "total": total_found},
    )

    return {
        "ok": status in ("success", "partial"),
        "platform": "chatgpt",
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


def _resolve_chatgpt_conv_id(conv: dict[str, Any]) -> str:
    """兼容多种 ChatGPT Data Export 主键字段，缺失时生成稳定确定性 ID 以确保幂等去重。"""
    for key in ("conversation_id", "id", "uuid", "thread_id", "conv_id", "session_id"):
        val = conv.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()

    # 兜底：部分导出快照不包含顶层 id，基于稳定元信息 + 节点键生成确定性 ID
    title = str(conv.get("title") or "").strip()
    create_time = str(conv.get("create_time") or "")
    current_node = str(conv.get("current_node") or "")
    mapping = conv.get("mapping")
    node_keys = sorted(str(k) for k in mapping.keys())[:20] if isinstance(mapping, dict) else []
    seed = f"{title}|{create_time}|{current_node}|{','.join(node_keys)}"
    if seed.strip("|,"):
        digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
        return f"exp_{digest}"
    return ""


def _unwrap_conversations_payload(parsed: Any) -> list[dict[str, Any]]:
    """兼容数组、单会话对象及 dict 包装格式（conversations/items/data）。"""
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("mapping"), dict) or isinstance(parsed.get("messages"), list):
            return [parsed]
        for key in ("conversations", "items", "data"):
            if isinstance(parsed.get(key), list):
                return [x for x in parsed[key] if isinstance(x, dict)]
    return []


def _load_chatgpt_conversations_from_file(export_path: Path, filename: str = "") -> tuple[list[dict[str, Any]], str]:
    """从 ChatGPT Data Export ZIP 或 conversations.json 中提取会话列表"""
    name_low = (filename or export_path.name).lower()
    if name_low.endswith(".json"):
        data = json.loads(export_path.read_text(encoding="utf-8-sig"))
        convs = _unwrap_conversations_payload(data)
        if not convs:
            raise ValueError("JSON 文件格式不符合 ChatGPT conversations.json 规范（应为会话数组或包含 mapping 的对象）")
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
            raise ValueError("ZIP 中未找到 conversations.json（请确认是 ChatGPT 官方 Data Export 导出包）")
        entries.sort()
        all_convs: list[dict[str, Any]] = []
        for entry in entries:
            raw = zf.read(entry).decode("utf-8-sig")
            parsed = json.loads(raw)
            all_convs.extend(_unwrap_conversations_payload(parsed))
        return all_convs, ", ".join(entries)


def import_chatgpt_export_file(export_path: Path, account_id: int, filename: str = "") -> dict[str, Any]:
    """从 ChatGPT 官方 Data Export (.zip) 或 conversations.json 增量导入会话"""
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        raise ValueError("目标账号不存在")

    account_name = acc["name"]
    started_at = now_str()
    conversations, entry_name = _load_chatgpt_conversations_from_file(export_path, filename=filename)
    if not conversations:
        raise ValueError("导出文件中未包含任何 ChatGPT 会话")

    blocklisted = get_blocklisted_cids("chatgpt", account_id)
    with get_conn() as conn:
        existing_rows = conn.execute(
            "SELECT cid, remote_timestamp, file_path FROM conversations WHERE account_id = ? AND platform = 'chatgpt'",
            (account_id,),
        ).fetchall()
    existing_map = {r["cid"]: dict(r) for r in existing_rows}

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)

    added_count = 0
    updated_count = 0
    skipped_count = 0
    failed_count = 0
    empty_count = 0
    fail_samples: list[str] = []
    all_ts: list[float] = []
    added_ts: list[float] = []
    ts_now = now_str()

    for idx, conv in enumerate(conversations):
        conv_id = _resolve_chatgpt_conv_id(conv)
        if not conv_id:
            failed_count += 1
            keys_desc = sorted(str(k) for k in conv.keys())[:10]
            msg = f"第 {idx + 1} 条缺少可识别 ID 与有效节点（keys={keys_desc}）"
            log_event("WARNING", "chatgpt", f"导出解析跳过异常条目: {msg}", event_code="export_item_skipped", event_params={"platform": "chatgpt", "error": msg})
            if len(fail_samples) < 2:
                fail_samples.append(msg)
            continue
        cid_full = f"chatgpt_{conv_id}"
        if cid_full.lower() in blocklisted or conv_id.lower() in blocklisted:
            skipped_count += 1
            continue

        created_ts = _ts_to_float(conv.get("create_time"))
        updated_ts = _ts_to_float(conv.get("update_time")) or created_ts
        if updated_ts > 0:
            all_ts.append(updated_ts)

        old = existing_map.get(cid_full)
        if old and old.get("file_path") and Path(old["file_path"]).exists():
            if updated_ts <= float(old["remote_timestamp"] or 0.0) + 1e-6:
                skipped_count += 1
                continue

        turns = parse_chatgpt_conversation_tree(conv)
        if not turns:
            empty_count += 1
            continue

        title = str(conv.get("title") or "").strip() or conv_id[-8:]
        model_slug = str(conv.get("default_model_slug") or "").strip()
        is_archived = bool(conv.get("is_archived", False))
        change_status = "updated" if old else "new"

        try:
            file_path, turn_count, conv_date, sources_count = write_chatgpt_markdown(
                storage_root,
                account_name,
                conv_id,
                title,
                created_ts,
                updated_ts,
                turns,
                model_slug=model_slug,
                is_archived=is_archived,
                source="export",
            )
            if old and old.get("file_path") and old["file_path"] != file_path:
                try:
                    Path(old["file_path"]).unlink(missing_ok=True)
                except OSError:
                    pass

            extra_meta = json.dumps(
                {
                    "conversation_id": conv_id,
                    "model": model_slug,
                    "is_archived": is_archived,
                    "sources_count": sources_count,
                    "source": "export",
                },
                ensure_ascii=False,
            )
            with get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO conversations (
                        platform, account_id, cid, title, is_pinned, remote_timestamp,
                        conv_date, file_path, turn_count, change_status, extra_meta,
                        first_synced_at, last_synced_at
                    ) VALUES ('chatgpt', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, cid) DO UPDATE SET
                        title = excluded.title,
                        remote_timestamp = excluded.remote_timestamp,
                        conv_date = excluded.conv_date,
                        file_path = excluded.file_path,
                        turn_count = excluded.turn_count,
                        change_status = excluded.change_status,
                        extra_meta = excluded.extra_meta,
                        last_synced_at = excluded.last_synced_at
                    """,
                    (
                        account_id,
                        cid_full,
                        title,
                        updated_ts,
                        conv_date,
                        file_path,
                        turn_count,
                        change_status,
                        extra_meta,
                        ts_now,
                        ts_now,
                    ),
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
            log_event("ERROR", "chatgpt", f"导入导出会话 {conv_id} 失败: {exc}", event_code="export_item_failed", event_params={"platform": "chatgpt", "cid": conv_id, "error": str(exc)})

    save_chatgpt_ledger(storage_root, account_name, account_id)

    finished_at = now_str()
    run_status = "success" if failed_count == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sync_runs (
                platform, account_id, account_name, trigger_type, status, started_at, finished_at,
                total_found, added_count, updated_count, unchanged_count, failed_count,
                error_category, error_message
            ) VALUES ('chatgpt', ?, ?, 'takeout', ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                account_id,
                account_name,
                run_status,
                started_at,
                finished_at,
                len(conversations),
                added_count,
                updated_count,
                skipped_count,
                failed_count,
                f"{failed_count} 个失败" + (f"（{'; '.join(fail_samples)}）" if fail_samples else "")
                if failed_count
                else "",
            ),
        )

    all_ts.sort()
    added_ts.sort()
    result = {
        "ok": True,
        "platform": "chatgpt",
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
        "INFO",
        "chatgpt",
        f"ChatGPT Data Export 导入完成: 总数 {len(conversations)}, 新增 {added_count}, 变更 {updated_count}, 跳过 {skipped_count}, 空会话 {empty_count}, 失败 {failed_count}",
        event_code="export_import_done",
        event_params={"platform": "chatgpt", "total": len(conversations), "added": added_count, "updated": updated_count, "skipped": skipped_count, "empty": empty_count, "failed": failed_count},
    )
    return result
