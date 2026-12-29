"""多平台通用 Cookie 保活框架（Gemini / AI Mode / ChatGPT / Claude 预留）。

核心设计：
1. Provider 注册中心：按平台分发保活策略（google / chatgpt / claude_web）。
2. 冷却持久化：每个 cookie_path 的上次保活时间戳写入 SQLite settings，防止服务重启高频打接口触发风控。
3. 连续失败持久化：连续失败次数写入 SQLite settings，达到阈值（>=2）才更新失效状态并发送告警。
4. Set-Cookie 原子回写：仅回写各平台认证白名单 Cookie，临时文件 + os.replace + 强制 0o600 权限。
5. 脱敏诊断日志：仅记录 HTTP 状态码与 Cookie 名称列表，严禁输出任何 Cookie 值或 accessToken。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from app.db import get_all_settings, get_conn, now_str, set_settings
from app.logging_util import log_event
from app.notify import send_telegram_message

# 各平台允许原子回写的认证 Cookie 白名单
PROVIDER_ROTATABLE_COOKIES: dict[str, set[str]] = {
    "google": {
        "__Secure-1PSIDTS",
        "__Secure-3PSIDTS",
        "__Secure-1PSIDCC",
        "__Secure-3PSIDCC",
        "SIDCC",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
    },
    "chatgpt": {
        "__Secure-next-auth.session-token",
        "__Secure-next-auth.session-token.0",
        "__Secure-next-auth.session-token.1",
        "__Secure-oai-is",
        "_puid",
        "oai-did",
        "cf_clearance",
    },
    "claude_web": {
        "sessionKey",
        "lastActiveOrg",
        "cf_clearance",
    },
}

# 兼容旧引用
ROTATABLE_COOKIE_NAMES = PROVIDER_ROTATABLE_COOKIES["google"]

# 平台 -> 保活 Provider 映射
PLATFORM_PROVIDER_MAP: dict[str, str] = {
    "gemini": "google",
    "ai_mode": "google",
    "chatgpt": "chatgpt",
    "claude_web": "claude_web",
}

KEEPALIVE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_consecutive_failures: dict[str, int] = {}


def _path_hash(cookie_path: str) -> str:
    return hashlib.sha1(cookie_path.encode("utf-8")).hexdigest()[:12]


def _fail_key(cookie_path: str) -> str:
    return f"keepalive_fail_{_path_hash(cookie_path)}"


def _last_ts_key(cookie_path: str) -> str:
    return f"keepalive_last_{_path_hash(cookie_path)}"


def _get_fail_count(cookie_path: str) -> int:
    settings = get_all_settings()
    try:
        return int(settings.get(_fail_key(cookie_path)) or 0)
    except (TypeError, ValueError):
        return _consecutive_failures.get(cookie_path, 0)


def _set_fail_count(cookie_path: str, count: int) -> None:
    _consecutive_failures[cookie_path] = count
    set_settings({_fail_key(cookie_path): str(count)})


def _get_last_ts(cookie_path: str) -> float:
    settings = get_all_settings()
    try:
        return float(settings.get(_last_ts_key(cookie_path)) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _set_last_ts(cookie_path: str, ts: float) -> None:
    set_settings({_last_ts_key(cookie_path): str(ts)})


def reset_keepalive_state(cookie_path: str) -> None:
    """上传新 Cookie 后立即清零该路径的失败计数与冷却时间戳。"""
    if not cookie_path:
        return
    _consecutive_failures.pop(cookie_path, None)
    set_settings({
        _fail_key(cookie_path): "0",
        _last_ts_key(cookie_path): "0",
    })


def _extract_set_cookie_headers(headers: Any) -> list[str]:
    """兼容 httpx.Headers 与 curl_cffi Headers 的 Set-Cookie 多值提取。"""
    if hasattr(headers, "get_list"):
        try:
            vals = headers.get_list("set-cookie")
            if vals:
                return list(vals)
        except Exception:
            pass
    raw = headers.get("set-cookie") if hasattr(headers, "get") else None
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        return [raw]
    return []


def persist_set_cookies(
    cookie_path: str,
    headers: Any,
    default_domain: str = ".google.com",
    provider: str = "google",
) -> list[str]:
    """从响应头 Set-Cookie 中提取更新的认证 Cookie 并原子回写至 cookie_path（保持 0o600）。

    返回被更新的 Cookie 名称列表（绝不包含 value）。
    """
    p = Path(cookie_path)
    if not p.exists():
        return []

    raw_list = _extract_set_cookie_headers(headers)
    if not raw_list:
        return []

    allow_names = PROVIDER_ROTATABLE_COOKIES.get(provider, ROTATABLE_COOKIE_NAMES)
    updates: list[dict[str, Any]] = []
    for sc in raw_list:
        parts = [seg.strip() for seg in sc.split(";")]
        if not parts or "=" not in parts[0]:
            continue
        name, value = parts[0].split("=", 1)
        name = name.strip()
        if name not in allow_names or not value or value.lower() == "deleted":
            continue
        domain = default_domain
        path = "/"
        secure = True
        for attr in parts[1:]:
            al = attr.lower()
            if al.startswith("domain="):
                domain = attr.split("=", 1)[1].strip() or default_domain
            elif al.startswith("path="):
                path = attr.split("=", 1)[1].strip() or "/"
        updates.append({"name": name, "value": value, "domain": domain, "path": path, "secure": secure})

    if not updates:
        return []

    try:
        existing: list[dict[str, Any]] = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            return []
    except Exception:
        return []

    changed_names: list[str] = []
    index = {
        (c.get("name"), str(c.get("domain") or "").lower(), c.get("path", "/") or "/"): i
        for i, c in enumerate(existing)
        if isinstance(c, dict)
    }
    for u in updates:
        dom_norm = str(u["domain"] or "").lower()
        path_norm = u["path"] or "/"
        key = (u["name"], dom_norm, path_norm)
        if key in index:
            if existing[index[key]].get("value") != u["value"]:
                existing[index[key]]["value"] = u["value"]
                existing[index[key]]["secure"] = u["secure"]
                existing[index[key]]["domain"] = dom_norm
                existing[index[key]]["path"] = path_norm
                changed_names.append(u["name"])
        else:
            existing.append({**u, "domain": dom_norm, "path": path_norm})
            changed_names.append(u["name"])

    if not changed_names:
        return []

    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return changed_names


async def rotate_google_cookies(cookie_path: str) -> dict[str, Any]:
    """Google（Gemini / AI Mode）保活：RotateCookies + 双重探活（myaccount + gemini SNlM0e）。"""
    from app.sync_engine import load_cookie_data_and_jar

    try:
        _, jar = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {"ok": False, "status": "missing", "rotated": [], "message": f"读取 Cookie 失败: {exc}"}

    rotated_all: list[str] = []
    rc_status: int | None = None
    rc_set_names: list[str] = []
    async with httpx.AsyncClient(
        cookies=jar, headers=KEEPALIVE_HEADERS, timeout=25, follow_redirects=False
    ) as client:
        try:
            rc_headers = {
                **KEEPALIVE_HEADERS,
                "Content-Type": "application/json",
                "Origin": "https://accounts.google.com",
                "Referer": "https://accounts.google.com/",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            }
            rc = await client.post(
                "https://accounts.google.com/RotateCookies",
                headers=rc_headers,
                content='[000,"-0000000000000000000"]',
            )
            rc_status = rc.status_code
            rc_set_names = [sc.split("=", 1)[0].strip() for sc in _extract_set_cookie_headers(rc.headers)]
            rotated_all.extend(persist_set_cookies(cookie_path, rc.headers, default_domain=".google.com", provider="google"))
        except Exception as exc:
            log_event("WARNING", "keepalive", f"RotateCookies 请求异常: {exc}", event_code="keepalive_rotate_error", event_params={"error": str(exc)})

        myacc_valid: bool | None = None
        gemini_valid: bool | None = None
        try:
            r1 = await client.get("https://myaccount.google.com/")
            rotated_all.extend(persist_set_cookies(cookie_path, r1.headers, default_domain=".google.com", provider="google"))
            loc = (r1.headers.get("location") or "").lower()
            if r1.status_code == 200:
                myacc_valid = True
            elif r1.status_code in (301, 302, 303, 307, 308) and "/intro" in loc:
                myacc_valid = False
        except Exception:
            myacc_valid = None

        await asyncio.sleep(1.0)
        try:
            r2 = await client.get("https://gemini.google.com/app", follow_redirects=True)
            rotated_all.extend(persist_set_cookies(cookie_path, r2.headers, default_domain=".google.com", provider="google"))
            gemini_valid = bool(re.search(r'"SNlM0e":\s*"(.*?)"', r2.text))
        except Exception:
            gemini_valid = None

    unique_rotated = sorted(set(rotated_all))
    diag = f"RotateCookies HTTP {rc_status}, 下发={rc_set_names or '[]'}"
    if myacc_valid is True or gemini_valid is True:
        _set_fail_count(cookie_path, 0)
        return {
            "ok": True,
            "provider": "google",
            "status": "valid",
            "rotated": unique_rotated,
            "rc_status": rc_status,
            "rc_set_names": rc_set_names,
            "myaccount_valid": myacc_valid,
            "gemini_valid": gemini_valid,
            "message": f"保活成功（刷新字段: {unique_rotated or '无变化'}；{diag}）",
        }
    if myacc_valid is False and gemini_valid is False:
        fails = _get_fail_count(cookie_path) + 1
        _set_fail_count(cookie_path, fails)
        return {
            "ok": False,
            "provider": "google",
            "status": "invalid",
            "rotated": unique_rotated,
            "rc_status": rc_status,
            "rc_set_names": rc_set_names,
            "consecutive_failures": fails,
            "myaccount_valid": False,
            "gemini_valid": False,
            "message": f"双重探活均失效（myaccount→/intro 且无 SNlM0e，连续失败 {fails} 次；{diag}）",
        }
    return {
        "ok": False,
        "provider": "google",
        "status": "error",
        "rotated": unique_rotated,
        "rc_status": rc_status,
        "rc_set_names": rc_set_names,
        "myaccount_valid": myacc_valid,
        "gemini_valid": gemini_valid,
        "message": f"探活请求网络异常或结果不确定，暂不判为失效（{diag}）",
    }


async def keepalive_chatgpt_cookies(cookie_path: str) -> dict[str, Any]:
    """ChatGPT 保活：请求 /api/auth/session（优先 curl_cffi）并原子回写 Set-Cookie。

    遇 Cloudflare 挑战立即安全跳过，不绕过任何验证。
    """
    from app.platforms.chatgpt import _create_http_session, _fetch_session_info, _is_cloudflare_challenge
    from app.sync_engine import load_cookie_data_and_jar

    try:
        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {"ok": False, "provider": "chatgpt", "status": "missing", "rotated": [], "message": f"读取 Cookie 失败: {exc}"}

    session = None
    try:
        session, headers, http_impl = await _create_http_session(cookie_data)
        resp = await session.get("https://chatgpt.com/api/auth/session", headers=headers)
        if _is_cloudflare_challenge(resp.status_code, resp.headers, resp.text or ""):
            return {
                "ok": False,
                "provider": "chatgpt",
                "status": "error",
                "rotated": [],
                "message": "ChatGPT 保活触发 Cloudflare 拦截（已安全跳过，不绕过）",
            }
        rotated = persist_set_cookies(cookie_path, resp.headers, default_domain=".chatgpt.com", provider="chatgpt")
        if resp.status_code == 401:
            fails = _get_fail_count(cookie_path) + 1
            _set_fail_count(cookie_path, fails)
            return {
                "ok": False,
                "provider": "chatgpt",
                "status": "invalid",
                "rotated": rotated,
                "consecutive_failures": fails,
                "message": f"ChatGPT 登录态失效（HTTP 401，连续失败 {fails} 次）",
            }
        if resp.status_code == 200:
            payload = json.loads(resp.text or "{}")
            has_tok = bool(isinstance(payload, dict) and str(payload.get("accessToken") or "").strip())
            if has_tok:
                _set_fail_count(cookie_path, 0)
                return {
                    "ok": True,
                    "provider": "chatgpt",
                    "status": "valid",
                    "rotated": rotated,
                    "message": f"ChatGPT 保活成功（client={http_impl}, 刷新字段: {rotated or '无变化'}）",
                }
            fails = _get_fail_count(cookie_path) + 1
            _set_fail_count(cookie_path, fails)
            return {
                "ok": False,
                "provider": "chatgpt",
                "status": "invalid",
                "rotated": rotated,
                "consecutive_failures": fails,
                "message": f"ChatGPT 响应未含 accessToken（连续失败 {fails} 次）",
            }
        return {
            "ok": False,
            "provider": "chatgpt",
            "status": "error",
            "rotated": rotated,
            "message": f"ChatGPT 保活返回 HTTP {resp.status_code}，暂不判为失效",
        }
    except Exception as exc:
        return {"ok": False, "provider": "chatgpt", "status": "error", "rotated": [], "message": f"ChatGPT 保活异常: {exc}"}
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass


async def keepalive_claude_web_stub(cookie_path: str) -> dict[str, Any]:
    """Claude 网页版（claude.ai）保活：请求 /api/organizations（优先 curl_cffi）并原子回写 Set-Cookie。"""
    from app.platforms.claude_web import CLAUDE_ORGS_URL, _create_claude_session, _is_cloudflare_challenge
    from app.sync_engine import load_cookie_data_and_jar

    try:
        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {"ok": False, "provider": "claude_web", "status": "missing", "rotated": [], "message": f"读取 Cookie 失败: {exc}"}

    session = None
    try:
        session, headers, http_impl = await _create_claude_session(cookie_data)
        resp = await session.get(CLAUDE_ORGS_URL, headers=headers)
        if _is_cloudflare_challenge(resp.status_code, resp.headers, resp.text or ""):
            return {
                "ok": False,
                "provider": "claude_web",
                "status": "error",
                "rotated": [],
                "message": "Claude Web 保活触发 Cloudflare 拦截（已安全跳过，不绕过）",
            }
        rotated = persist_set_cookies(cookie_path, resp.headers, default_domain=".claude.ai", provider="claude_web")
        if resp.status_code in (401, 403):
            fails = _get_fail_count(cookie_path) + 1
            _set_fail_count(cookie_path, fails)
            return {
                "ok": False,
                "provider": "claude_web",
                "status": "invalid",
                "rotated": rotated,
                "consecutive_failures": fails,
                "message": f"Claude Web 登录态失效（HTTP {resp.status_code}，连续失败 {fails} 次）",
            }
        if resp.status_code == 200:
            _set_fail_count(cookie_path, 0)
            return {
                "ok": True,
                "provider": "claude_web",
                "status": "valid",
                "rotated": rotated,
                "message": f"Claude Web 保活成功（client={http_impl}, 刷新字段: {rotated or '无变化'}）",
            }
        return {
            "ok": False,
            "provider": "claude_web",
            "status": "error",
            "rotated": rotated,
            "message": f"Claude Web 保活返回 HTTP {resp.status_code}，暂不判为失效",
        }
    except Exception as exc:
        return {"ok": False, "provider": "claude_web", "status": "error", "rotated": [], "message": f"Claude Web 保活异常: {exc}"}
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass


KEEPALIVE_PROVIDERS = {
    "google": rotate_google_cookies,
    "chatgpt": keepalive_chatgpt_cookies,
    "claude_web": keepalive_claude_web_stub,
}


async def run_keepalive_once(min_interval_seconds: int = 900) -> list[dict[str, Any]]:
    """按 cookie_path 去重，分发至对应 Provider 执行保活心跳与 Set-Cookie 原子回写。"""
    supported_platforms = tuple(PLATFORM_PROVIDER_MAP.keys())
    placeholders = ",".join("?" for _ in supported_platforms)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, name, platform, cookie_path, cookie_status FROM accounts WHERE enabled = 1 AND cookie_path != '' AND platform IN ({placeholders})",
            supported_platforms,
        ).fetchall()

    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        cp = r["cookie_path"]
        if cp and Path(cp).exists():
            by_path.setdefault(cp, []).append(dict(r))

    now_epoch = datetime.now().timestamp()
    results: list[dict[str, Any]] = []
    for cp, accs in by_path.items():
        if (now_epoch - _get_last_ts(cp)) < min_interval_seconds:
            continue
        plat = accs[0].get("platform") or "gemini"
        provider_key = PLATFORM_PROVIDER_MAP.get(plat, "google")
        handler = KEEPALIVE_PROVIDERS.get(provider_key)
        if not handler:
            continue

        _set_last_ts(cp, now_epoch)
        res = await handler(cp)
        ts = now_str()
        names = ", ".join(a["name"] for a in accs)
        with get_conn() as conn:
            for a in accs:
                if res["status"] == "valid":
                    conn.execute(
                        "UPDATE accounts SET cookie_status='valid', cookie_checked_at=?, cookie_message=?, updated_at=? WHERE id=?",
                        (ts, res["message"], ts, a["id"]),
                    )
                elif res["status"] == "invalid" and res.get("consecutive_failures", 0) >= 2:
                    conn.execute(
                        "UPDATE accounts SET cookie_status='invalid', cookie_checked_at=?, cookie_message=?, updated_at=? WHERE id=?",
                        (ts, res["message"], ts, a["id"]),
                    )
        if res["status"] == "valid":
            log_event("INFO", "keepalive", f"[{provider_key}] 账号 [{names}] {res['message']}", event_code="keepalive_ok", event_params={"provider": provider_key, "accounts": names, "detail": res.get("message", "")})
        elif res["status"] == "invalid" and res.get("consecutive_failures", 0) >= 2:
            log_event("WARNING", "keepalive", f"[{provider_key}] 账号 [{names}] {res['message']}", event_code="keepalive_warn", event_params={"provider": provider_key, "accounts": names, "detail": res.get("message", "")})
            await send_telegram_message(
                f"[多平台同步看板] Cookie 失效告警\n账号: {names}\n原因: {res['message']}",
                event_type="cookie_invalid",
            )
        elif res["status"] != "skipped":
            log_event("WARNING", "keepalive", f"[{provider_key}] 账号 [{names}] {res['message']}", event_code="keepalive_warn", event_params={"provider": provider_key, "accounts": names, "detail": res.get("message", "")})
        results.append({"accounts": names, **res})
    return results
