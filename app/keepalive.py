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

# Google Chrome DBSC（Device Bound Session Credentials）设备绑定标识 Cookie（仅按键名检测）
GOOGLE_DBSC_COOKIE_NAMES: tuple[str, ...] = ("__Secure-1PSIDRTS", "__Secure-3PSIDRTS")


def detect_google_dbsc_cookie_names(cookie_data: list[dict[str, Any]]) -> list[str]:
    """仅按键名检测 Google DBSC 设备绑定 Cookie（绝不读取或返回 Cookie 值）。"""
    found = {
        str(c.get("name"))
        for c in cookie_data
        if isinstance(c, dict) and c.get("name") in GOOGLE_DBSC_COOKIE_NAMES
    }
    return sorted(found)


def build_dbsc_warning_message(dbsc_names: list[str]) -> str:
    """生成 Google DBSC 设备绑定会话中文警告文案（供 API 与账号状态展示）。"""
    joined = ", ".join(dbsc_names) if dbsc_names else ", ".join(GOOGLE_DBSC_COOKIE_NAMES)
    return (
        f"检测到设备绑定会话（DBSC: {joined}），服务器无法长期保活，预计约 1-2 小时失效；"
        "建议改用未启用 DBSC 的浏览器（如 Firefox）重新登录并导出 Cookie。"
    )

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


def _alert_key(cookie_path: str) -> str:
    return f"keepalive_alerted_{_path_hash(cookie_path)}"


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


def _is_alerted(cookie_path: str) -> bool:
    settings = get_all_settings()
    return settings.get(_alert_key(cookie_path), "0") == "1"


def _set_alerted(cookie_path: str, alerted: bool) -> None:
    set_settings({_alert_key(cookie_path): "1" if alerted else "0"})


def reset_keepalive_state(cookie_path: str) -> None:
    """上传新 Cookie 后立即清零该路径的失败计数、冷却时间戳与告警去重状态。"""
    if not cookie_path:
        return
    _consecutive_failures.pop(cookie_path, None)
    set_settings({
        _fail_key(cookie_path): "0",
        _last_ts_key(cookie_path): "0",
        _alert_key(cookie_path): "0",
    })


def _normalize_cookie_domain(domain: str | None, provider: str = "google") -> str:
    """规范化 Cookie 域（小写；Google 根域 google.com 统一归并至 .google.com）。"""
    dom = str(domain or "").strip().lower()
    if provider == "google" and dom == "google.com":
        return ".google.com"
    return dom


def _build_deduped_google_cookies(cookie_data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (name, 规范域, path) 对 Google Cookie 去重，防止同时向 Google 发送新旧同名 Cookie。

    - google.com 与 .google.com 合并为 .google.com（保留最新条目）。
    - .google.com.sg / .google.com.hk / accounts.google.com 等独立域完整保留。
    """
    deduped: list[dict[str, Any]] = []
    index: dict[tuple[str, str, str], int] = {}
    for c in cookie_data:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        if not name or c.get("value") is None:
            continue
        dom = _normalize_cookie_domain(c.get("domain"), provider="google")
        path = str(c.get("path") or "/").strip() or "/"
        entry = {
            "name": name,
            "value": str(c.get("value")),
            "domain": dom,
            "path": path,
            "secure": bool(c.get("secure", False)),
        }
        key = (name, dom, path)
        if key in index:
            deduped[index[key]] = entry
        else:
            index[key] = len(deduped)
            deduped.append(entry)
    return deduped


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
    default_dom_norm = _normalize_cookie_domain(default_domain, provider=provider)
    updates: list[dict[str, Any]] = []
    for sc in raw_list:
        parts = [seg.strip() for seg in sc.split(";")]
        if not parts or "=" not in parts[0]:
            continue
        name, value = parts[0].split("=", 1)
        name = name.strip()
        if name not in allow_names or not value or value.lower() == "deleted":
            continue
        domain = default_dom_norm
        path = "/"
        secure = False
        for attr in parts[1:]:
            al = attr.lower()
            if al.startswith("domain="):
                raw_dom = attr.split("=", 1)[1].strip()
                domain = _normalize_cookie_domain(raw_dom, provider=provider) if raw_dom else default_dom_norm
            elif al.startswith("path="):
                path = attr.split("=", 1)[1].strip() or "/"
            elif al == "secure":
                secure = True
        if name.startswith("__Secure-") or name.startswith("__Host-"):
            secure = True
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
    merged: list[dict[str, Any]] = []
    index: dict[tuple[str, str, str], int] = {}
    dedup_changed = False

    # 先按规范化 (name, domain, path) 归并既有条目，消除 google.com / .google.com 等历史重复
    for item in existing:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name")
        dom_norm = _normalize_cookie_domain(item.get("domain"), provider=provider)
        path_norm = str(item.get("path") or "/").strip() or "/"
        key = (raw_name, dom_norm, path_norm)
        norm_item = {**item, "domain": dom_norm, "path": path_norm}
        if key in index:
            # 仅当待更新白名单存在历史重复时合并，避免无关 Cookie 被改动
            if raw_name in allow_names:
                merged[index[key]] = norm_item
                dedup_changed = True
                continue
        if provider == "google" and raw_name in allow_names and item.get("domain") != dom_norm:
            dedup_changed = True
        index[key] = len(merged)
        merged.append(norm_item)

    for u in updates:
        dom_norm = _normalize_cookie_domain(u["domain"], provider=provider)
        path_norm = str(u["path"] or "/").strip() or "/"
        key = (u["name"], dom_norm, path_norm)
        if key in index:
            cur = merged[index[key]]
            if cur.get("value") != u["value"] or cur.get("domain") != dom_norm or cur.get("path") != path_norm:
                cur["value"] = u["value"]
                cur["secure"] = bool(u["secure"] or cur.get("secure", False))
                cur["domain"] = dom_norm
                cur["path"] = path_norm
                changed_names.append(u["name"])
        else:
            index[key] = len(merged)
            merged.append({**u, "domain": dom_norm, "path": path_norm})
            changed_names.append(u["name"])

    if not changed_names and not dedup_changed:
        return []

    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return changed_names


async def _create_google_session(deduped_cookies: list[dict[str, Any]]) -> tuple[Any, dict[str, str], str]:
    """创建 Google 保活 HTTP 会话（优先 curl_cffi 浏览器指纹，回退 httpx）。"""
    rc_base_headers = {
        "Content-Type": "application/json",
        "Origin": "https://accounts.google.com",
        "Referer": "https://accounts.google.com/",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    try:
        from curl_cffi.requests import AsyncSession, Cookies

        cffi_jar = Cookies()
        for c in deduped_cookies:
            cffi_jar.set(
                c["name"],
                c["value"],
                domain=c["domain"],
                path=c["path"],
                secure=bool(c.get("secure", False)),
            )
        session = AsyncSession(
            cookies=cffi_jar,
            impersonate="chrome",
            timeout=25,
            allow_redirects=False,
        )
        return session, rc_base_headers, "curl_cffi"
    except Exception:
        httpx_jar = httpx.Cookies()
        for c in deduped_cookies:
            httpx_jar.set(
                c["name"],
                c["value"],
                domain=c["domain"],
                path=c["path"],
            )
        session = httpx.AsyncClient(
            cookies=httpx_jar,
            headers=KEEPALIVE_HEADERS,
            timeout=25,
            follow_redirects=False,
        )
        return session, {**KEEPALIVE_HEADERS, **rc_base_headers}, "httpx"


def _evaluate_google_probe(myacc_valid: bool | None, gemini_valid: bool | None) -> str:
    """双重探活结果判定（消除仅凭 myaccount=200 即判 valid 的假阳性）。

    - valid: gemini 页面检测到 SNlM0e，且 myaccount 未重定向失效。
    - invalid: myaccount 重定向 /intro（或 ServiceLogin）且 gemini 页面明确无 SNlM0e。
    - error: 其余不确定/部分异常场景（不误报 invalid，也不假阳性清零失败计数）。
    """
    if gemini_valid is True and myacc_valid is not False:
        return "valid"
    if myacc_valid is False and gemini_valid is False:
        return "invalid"
    return "error"


async def rotate_google_cookies(cookie_path: str) -> dict[str, Any]:
    """Google（Gemini / AI Mode）保活：RotateCookies + 双重探活（myaccount + gemini SNlM0e）。"""
    from app.sync_engine import load_cookie_data_and_jar

    try:
        cookie_data, _ = load_cookie_data_and_jar(cookie_path)
    except Exception as exc:
        return {"ok": False, "provider": "google", "status": "missing", "rotated": [], "message": f"读取 Cookie 失败: {exc}"}

    dbsc_names = detect_google_dbsc_cookie_names(cookie_data)
    has_psidrts = bool(dbsc_names)
    deduped_cookies = _build_deduped_google_cookies(cookie_data)
    rotated_all: list[str] = []
    rc_status: int | None = None
    rc_set_names: list[str] = []
    myacc_valid: bool | None = None
    gemini_valid: bool | None = None

    session, rc_headers, http_impl = await _create_google_session(deduped_cookies)
    try:
        try:
            if http_impl == "curl_cffi":
                rc = await session.post(
                    "https://accounts.google.com/RotateCookies",
                    headers=rc_headers,
                    data='[000,"-0000000000000000000"]',
                )
            else:
                rc = await session.post(
                    "https://accounts.google.com/RotateCookies",
                    headers=rc_headers,
                    content='[000,"-0000000000000000000"]',
                )
            rc_status = rc.status_code
            rc_set_names = [sc.split("=", 1)[0].strip() for sc in _extract_set_cookie_headers(rc.headers)]
            rotated_all.extend(
                persist_set_cookies(cookie_path, rc.headers, default_domain=".google.com", provider="google")
            )
        except Exception as exc:
            log_event(
                "WARNING",
                "keepalive",
                f"RotateCookies request error: {exc}",
                event_code="keepalive_rotate_error",
                event_params={"error": str(exc)},
            )

        try:
            r1 = await session.get("https://myaccount.google.com/")
            rotated_all.extend(
                persist_set_cookies(cookie_path, r1.headers, default_domain=".google.com", provider="google")
            )
            loc = (r1.headers.get("location") or "").lower()
            if r1.status_code == 200:
                myacc_valid = True
            elif r1.status_code in (301, 302, 303, 307, 308) and ("/intro" in loc or "servicelogin" in loc):
                myacc_valid = False
        except Exception:
            myacc_valid = None

        await asyncio.sleep(1.0)
        try:
            if http_impl == "curl_cffi":
                r2 = await session.get("https://gemini.google.com/app", allow_redirects=True)
            else:
                r2 = await session.get("https://gemini.google.com/app", follow_redirects=True)
            rotated_all.extend(
                persist_set_cookies(cookie_path, r2.headers, default_domain=".google.com", provider="google")
            )
            gemini_valid = bool(re.search(r'"SNlM0e":\s*"(.*?)"', r2.text or ""))
        except Exception:
            gemini_valid = None
    finally:
        try:
            if http_impl == "curl_cffi":
                await session.close()
            else:
                await session.aclose()
        except Exception:
            pass

    unique_rotated = sorted(set(rotated_all))
    psidts_rotated = any(n in ("__Secure-1PSIDTS", "__Secure-3PSIDTS") for n in unique_rotated)
    status = _evaluate_google_probe(myacc_valid, gemini_valid)
    diag = (
        f"client={http_impl}, RotateCookies HTTP {rc_status}, "
        f"set={rc_set_names or '[]'}, psidts_rotated={psidts_rotated}"
    )
    if has_psidrts:
        diag += ", has_psidrts=True"

    base_info = {
        "provider": "google",
        "client": http_impl,
        "rotated": unique_rotated,
        "rc_status": rc_status,
        "rc_set_names": rc_set_names,
        "psidts_rotated": psidts_rotated,
        "has_psidrts": has_psidrts,
        "dbsc_cookie_names": dbsc_names,
        "myaccount_valid": myacc_valid,
        "gemini_valid": gemini_valid,
    }
    if status == "valid":
        _set_fail_count(cookie_path, 0)
        msg = f"保活成功（刷新字段: {unique_rotated or '无变化'}；{diag}）"
        if has_psidrts:
            msg = f"{msg}；{build_dbsc_warning_message(dbsc_names)}"
        return {
            "ok": True,
            "status": "valid",
            **base_info,
            "reason": "dbsc_bound" if has_psidrts else "standard",
            "message": msg,
        }
    if status == "invalid":
        fails = _get_fail_count(cookie_path) + 1
        _set_fail_count(cookie_path, fails)
        if has_psidrts:
            joined = ", ".join(dbsc_names)
            msg = (
                f"疑似 DBSC 设备绑定会话失效（检测到 {joined}，myaccount→/intro 且无 SNlM0e，"
                f"连续失败 {fails} 次；{diag}）。服务器无法长期保活，预计约 1-2 小时失效；"
                "建议改用 Firefox 等未启用 DBSC 的浏览器重新登录并导出 Cookie。"
            )
            reason = "dbsc_bound"
        else:
            msg = f"双重探活均失效（myaccount→/intro 且无 SNlM0e，连续失败 {fails} 次；{diag}）"
            reason = "standard"
        return {
            "ok": False,
            "status": "invalid",
            **base_info,
            "reason": reason,
            "consecutive_failures": fails,
            "message": msg,
        }
    return {
        "ok": False,
        "status": "error",
        **base_info,
        "reason": "dbsc_bound" if has_psidrts else "standard",
        "message": (
            f"探活结果不确定或部分异常（myaccount={myacc_valid}, gemini={gemini_valid}），"
            f"暂不判为失效或有效（{diag}）"
        ),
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


async def run_keepalive_once(min_interval_seconds: int = 540) -> list[dict[str, Any]]:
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

        rotated_str = ",".join(res.get("rotated") or []) or "none"
        rc_status_str = str(res.get("rc_status") if res.get("rc_status") is not None else "n/a")
        psidts_str = str(bool(res.get("psidts_rotated", False))).lower()
        has_psidrts_flag = bool(res.get("has_psidrts", False))
        has_psidrts_str = str(has_psidrts_flag).lower()
        reason_str = str(res.get("reason") or ("dbsc_bound" if has_psidrts_flag else "standard"))
        client_str = str(res.get("client") or "default")
        alert_sent = False
        alert_suppressed = False

        if res["status"] == "valid":
            was_alerted = _is_alerted(cp)
            if was_alerted:
                _set_alerted(cp, False)
                log_event(
                    "INFO",
                    "keepalive",
                    f"[{provider_key}] Accounts [{names}] cookie keepalive recovered",
                    event_code="keepalive_recovered",
                    event_params={"provider": provider_key, "accounts": names},
                )
            log_event(
                "INFO",
                "keepalive",
                f"[{provider_key}] Accounts [{names}] keepalive succeeded",
                event_code="keepalive_ok",
                event_params={
                    "provider": provider_key,
                    "accounts": names,
                    "client": client_str,
                    "rc_status": rc_status_str,
                    "rotated": rotated_str,
                    "psidts_rotated": psidts_str,
                    "has_psidrts": has_psidrts_str,
                },
            )
        elif res["status"] == "invalid" and res.get("consecutive_failures", 0) >= 2:
            fails = int(res.get("consecutive_failures", 0))
            if has_psidrts_flag:
                log_event(
                    "WARNING",
                    "keepalive",
                    f"[{provider_key}] Accounts [{names}] DBSC device-bound cookie invalidated (failures={fails})",
                    event_code="keepalive_invalid_dbsc",
                    event_params={
                        "provider": provider_key,
                        "accounts": names,
                        "failures": fails,
                        "rc_status": rc_status_str,
                        "cookies": ",".join(res.get("dbsc_cookie_names") or GOOGLE_DBSC_COOKIE_NAMES),
                    },
                )
            if _is_alerted(cp):
                alert_suppressed = True
                log_event(
                    "WARNING",
                    "keepalive",
                    f"[{provider_key}] Accounts [{names}] alert suppressed (already notified, failures={fails}, reason={reason_str})",
                    event_code="keepalive_alert_suppressed",
                    event_params={
                        "provider": provider_key,
                        "accounts": names,
                        "failures": fails,
                        "reason": reason_str,
                        "has_psidrts": has_psidrts_str,
                    },
                )
            else:
                tg_res = await send_telegram_message(
                    f"[多平台同步看板] Cookie 失效告警\n账号: {names}\n原因: {res['message']}",
                    event_type="cookie_invalid",
                )
                if not isinstance(tg_res, dict) or tg_res.get("ok") is not False or tg_res.get("skipped"):
                    _set_alerted(cp, True)
                    alert_sent = not bool(isinstance(tg_res, dict) and tg_res.get("skipped"))
                log_event(
                    "WARNING",
                    "keepalive",
                    f"[{provider_key}] Accounts [{names}] cookie invalid alert sent (failures={fails}, reason={reason_str})",
                    event_code="keepalive_alert_sent",
                    event_params={
                        "provider": provider_key,
                        "accounts": names,
                        "failures": fails,
                        "rc_status": rc_status_str,
                        "reason": reason_str,
                        "has_psidrts": has_psidrts_str,
                    },
                )
        elif res["status"] != "skipped":
            log_event(
                "WARNING",
                "keepalive",
                f"[{provider_key}] Accounts [{names}] keepalive warning",
                event_code="keepalive_warn",
                event_params={
                    "provider": provider_key,
                    "accounts": names,
                    "status": str(res.get("status") or "error"),
                    "rc_status": rc_status_str,
                    "myaccount_valid": str(res.get("myaccount_valid")),
                    "gemini_valid": str(res.get("gemini_valid")),
                    "reason": reason_str,
                    "has_psidrts": has_psidrts_str,
                },
            )
        results.append({
            "accounts": names,
            "alert_sent": alert_sent,
            "alert_suppressed": alert_suppressed,
            **res,
        })
    return results
