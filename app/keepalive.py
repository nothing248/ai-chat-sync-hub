"""Google 登录态保活与 Set-Cookie 自动回写模块。

核心原则：
1. 严禁在日志或返回值中打印任何 Cookie 值。
2. 回写时使用临时文件 + os.replace 原子替换，并严格维持 0o600 权限。
3. 按 cookie_path 去重执行心跳，避免同一份 Google Cookie（Gemini + AI Mode 共用）重复请求。
4. 失效判定双重核验（myaccount 302->/intro 与 gemini SNlM0e），避免单点网络抖动误报。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import httpx

from app.db import get_all_settings, get_conn, now_str, set_settings
from app.logging_util import log_event
from app.notify import send_telegram_message

# 允许自动回写的关键 Google 认证 Cookie 白名单
ROTATABLE_COOKIE_NAMES = {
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
}

KEEPALIVE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 记录每个 cookie_path 的连续失败次数，用于防抖防误报
_consecutive_failures: dict[str, int] = {}


def persist_set_cookies(cookie_path: str, headers: httpx.Headers, default_domain: str = ".google.com") -> list[str]:
    """从响应头 Set-Cookie 中提取更新的认证 Cookie 并原子回写至 cookie_path（保持 0o600）。

    返回被更新的 Cookie 名称列表（绝不包含 value）。
    """
    p = Path(cookie_path)
    if not p.exists():
        return []

    raw_list = headers.get_list("set-cookie")
    if not raw_list:
        return []

    updates: list[dict[str, Any]] = []
    for sc in raw_list:
        parts = [seg.strip() for seg in sc.split(";")]
        if not parts or "=" not in parts[0]:
            continue
        name, value = parts[0].split("=", 1)
        name = name.strip()
        if name not in ROTATABLE_COOKIE_NAMES or not value or value.lower() == "deleted":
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
    index = {(c.get("name"), c.get("domain"), c.get("path", "/")): i for i, c in enumerate(existing) if isinstance(c, dict)}
    for u in updates:
        key = (u["name"], u["domain"], u["path"])
        if key in index:
            if existing[index[key]].get("value") != u["value"]:
                existing[index[key]]["value"] = u["value"]
                existing[index[key]]["secure"] = u["secure"]
                changed_names.append(u["name"])
        else:
            existing.append(u)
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


def _fail_key(cookie_path: str) -> str:
    return f"keepalive_fail_{hashlib.sha1(cookie_path.encode('utf-8')).hexdigest()[:12]}"


def _get_fail_count(cookie_path: str) -> int:
    settings = get_all_settings()
    try:
        return int(settings.get(_fail_key(cookie_path)) or 0)
    except (TypeError, ValueError):
        return _consecutive_failures.get(cookie_path, 0)


def _set_fail_count(cookie_path: str, count: int) -> None:
    _consecutive_failures[cookie_path] = count
    set_settings({_fail_key(cookie_path): str(count)})


async def rotate_google_cookies(cookie_path: str) -> dict[str, Any]:
    """调用 accounts.google.com/RotateCookies 并回写刷新的 Set-Cookie。

    注意：RotateCookies 仅在登录态仍有效时才会下发新 PSIDTS/SIDCC；
    若已彻底失效，返回 200 但仅下发 NID/空 Set-Cookie，需配合双重探活判定。
    日志仅记录状态码与 Cookie 名称，严禁打印任何 value。
    """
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
                "Origin": "https://gemini.google.com",
                "Referer": "https://gemini.google.com/",
            }
            rc = await client.post(
                "https://accounts.google.com/RotateCookies",
                headers=rc_headers,
                content='[000,"-0000000000000000000"]',
            )
            rc_status = rc.status_code
            rc_set_names = [sc.split("=", 1)[0].strip() for sc in rc.headers.get_list("set-cookie")]
            rotated_all.extend(persist_set_cookies(cookie_path, rc.headers))
        except Exception as exc:
            log_event("WARNING", "keepalive", f"RotateCookies 请求异常: {exc}")

        # 双重探活避免误报：同时检查 myaccount 与 gemini SNlM0e
        myacc_valid: bool | None = None
        gemini_valid: bool | None = None
        try:
            r1 = await client.get("https://myaccount.google.com/")
            rotated_all.extend(persist_set_cookies(cookie_path, r1.headers))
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
            rotated_all.extend(persist_set_cookies(cookie_path, r2.headers))
            gemini_valid = bool(re.search(r'"SNlM0e":\s*"(.*?)"', r2.text))
        except Exception:
            gemini_valid = None

    unique_rotated = sorted(set(rotated_all))
    diag = f"RotateCookies HTTP {rc_status}, 下发={rc_set_names or '[]'}"
    if myacc_valid is True or gemini_valid is True:
        _set_fail_count(cookie_path, 0)
        return {
            "ok": True,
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
        "status": "error",
        "rotated": unique_rotated,
        "rc_status": rc_status,
        "rc_set_names": rc_set_names,
        "myaccount_valid": myacc_valid,
        "gemini_valid": gemini_valid,
        "message": f"探活请求网络异常或结果不确定，暂不判为失效（{diag}）",
    }


async def run_keepalive_once() -> list[dict[str, Any]]:
    """按 cookie_path 去重对所有启用账号执行一次保活心跳与 Set-Cookie 回写。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name, platform, cookie_path, cookie_status FROM accounts WHERE enabled = 1 AND cookie_path != '' AND platform IN ('gemini', 'ai_mode')"
        ).fetchall()

    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        cp = r["cookie_path"]
        if cp and Path(cp).exists():
            by_path.setdefault(cp, []).append(dict(r))

    results: list[dict[str, Any]] = []
    for cp, accs in by_path.items():
        res = await rotate_google_cookies(cp)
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
            log_event("INFO", "keepalive", f"账号 [{names}] {res['message']}")
        elif res["status"] == "invalid" and res.get("consecutive_failures", 0) >= 2:
            log_event("WARNING", "keepalive", f"账号 [{names}] {res['message']}")
            await send_telegram_message(
                f"[多平台同步看板] Cookie 失效告警\n账号: {names}\n原因: {res['message']}",
                event_type="cookie_invalid",
            )
        else:
            log_event("WARNING", "keepalive", f"账号 [{names}] {res['message']}")
        results.append({"accounts": names, **res})
    return results
