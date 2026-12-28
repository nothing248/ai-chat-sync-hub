"""Google Search AI Mode 同步引擎（基于 AimThreadsService ListThreads/GetThread）

参考 REPORT.md 实测约束：
1. ListThreads 在 Cookie 失效时静默返回 HTTP 200 + []，因此同步前必须做独立登录态探活。
2. 分页游标位于响应顶层 res[5]，回填至 reqpld[4]（[null, page_size, 0, null, page_token]）。
3. 列表严格按更新时间 item[6] 降序排列，支持 cid + updated 增量同步与提前终止翻页。
4. GetThread 需携带 mtid/mstk/csuir=1/udm=50 query 参数，且对高频请求敏感（HTTP 429）。
5. 严格限速与随机抖动，遇 HTTP 429 立即指数退避或安全中止本轮。
6. 日志严禁输出 Cookie 值或带 mstk 的完整敏感 URL。
"""
from __future__ import annotations

import asyncio
import html as htmllib
import json
import random
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn, now_str
from app.logging_util import log_event
from app.notify import send_telegram_message

AIM_BASE = "https://www.google.com/httpservice/web/AimThreadsService"
XSSI_PREFIX_RE = re.compile(r"^\)\]\}'\s*")
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.google.com/search?udm=50",
    "Accept": "application/json, text/plain, */*",
}


def _strip_xssi_json(text: str) -> Any:
    cleaned = XSSI_PREFIX_RE.sub("", text or "", count=1)
    return json.loads(cleaned)


def _pair_to_ts(val: Any) -> float:
    if isinstance(val, list) and len(val) >= 1 and isinstance(val[0], (int, float)):
        sec = float(val[0])
        nanos = float(val[1]) if len(val) >= 2 and isinstance(val[1], (int, float)) else 0.0
        return sec + nanos / 1e9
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


async def probe_google_login(jar: httpx.Cookies) -> dict[str, Any]:
    """独立登录态探活：禁止仅凭 ListThreads 返回 [] 判定登录态。

    优先检查 myaccount.google.com（有效则 HTTP 200 且不跳转 /intro）；
    若网络抖动则降级检查 gemini.google.com/app 是否存在 SNlM0e。
    """
    try:
        async with httpx.AsyncClient(
            cookies=jar, headers=DEFAULT_HEADERS, timeout=25, follow_redirects=False
        ) as client:
            r = await client.get("https://myaccount.google.com/")
        loc = (r.headers.get("location") or "").lower()
        if r.status_code == 200:
            return {"valid": True, "status": "valid", "message": "Google 登录态有效（myaccount 200）"}
        if r.status_code in (301, 302, 303, 307, 308) and "/intro" in loc:
            return {
                "valid": False,
                "status": "invalid",
                "message": "Google 登录态已失效（myaccount 重定向至 /intro）",
            }
    except Exception:
        pass

    try:
        async with httpx.AsyncClient(
            cookies=jar, headers=DEFAULT_HEADERS, timeout=25, follow_redirects=True
        ) as client:
            r = await client.get("https://gemini.google.com/app")
        if re.search(r'"SNlM0e":\s*"(.*?)"', r.text):
            return {"valid": True, "status": "valid", "message": "Google 登录态有效（SNlM0e 存在）"}
        return {
            "valid": False,
            "status": "invalid",
            "message": f"Google 登录态已失效（HTTP {r.status_code}，未检测到 SNlM0e）",
        }
    except Exception as exc:
        return {"valid": False, "status": "error", "message": f"登录态探活异常: {exc}"}


def parse_thread_item(item: Any) -> dict[str, Any] | None:
    """解析 ListThreads 返回的 32 元素线程摘要数组（带 schema 断言保护）"""
    if not isinstance(item, list) or len(item) < 22:
        return None
    ref = item[0]
    if not isinstance(ref, list) or len(ref) < 2:
        return None
    mstk = str(ref[0] or "")
    mtid = str(ref[1] or "")
    if not mtid:
        return None
    title = str(item[1] or item[21] or "") if len(item) > 21 else str(item[1] or "")
    created_ts = _pair_to_ts(item[5] if len(item) > 5 else None)
    updated_ts = _pair_to_ts(item[6] if len(item) > 6 else None) or created_ts
    latest_followup = str(item[10] or "") if len(item) > 10 and item[10] else ""
    first_query = str(item[20] or "") if len(item) > 20 and item[20] else ""
    has_followup = bool(item[31]) if len(item) > 31 else bool(latest_followup)
    thumb_url = str(item[2] or "") if len(item) > 2 and item[2] else ""
    return {
        "mtid": mtid,
        "mstk": mstk,
        "cid": f"aim_{mtid}",
        "title": title.strip() or (first_query.strip()[:50] or mtid),
        "created_ts": created_ts,
        "updated_ts": updated_ts,
        "first_query": first_query.strip(),
        "latest_followup": latest_followup.strip(),
        "has_followup": has_followup,
        "thumb_url": thumb_url,
    }


def _extract_readable_strings(obj: Any, out: list[str], seen: set[str], max_items: int = 120) -> None:
    """安全提取 GetThread 返回中的可读对话文本（过滤令牌/URL/短哈希）"""
    if len(out) >= max_items:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if (
            len(s) >= 24
            and not s.startswith(("http://", "https://", "AUtExf", "c0,"))
            and " " in s
            or (len(s) >= 16 and re.search(r"[\u4e00-\u9fff]", s))
        ):
            if s not in seen and "mstk" not in s.lower() and "mtid" not in s.lower():
                seen.add(s)
                out.append(s)
    elif isinstance(obj, list):
        for el in obj:
            _extract_readable_strings(el, out, seen, max_items)
    elif isinstance(obj, dict):
        for v in obj.values():
            _extract_readable_strings(v, out, seen, max_items)


_IGNORED_SOURCE_SUBSTRS = (
    "google.com/search",
    "policies.google.com",
    "support.google.com/websearch",
    "accounts.google.com",
    "myactivity.google.com",
    "www.gstatic.com",
)
_TBN_GSTATIC_RE = re.compile(r"encrypted-tbn\d+\.gstatic\.com", re.IGNORECASE)
_FAVICON_V2_URL_PAT = r"https://encrypted-tbn\d+\.gstatic\.com/faviconV2"


def _is_valid_source_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    low = u.lower()
    if _TBN_GSTATIC_RE.search(low):
        return False
    return not any(bad in low for bad in _IGNORED_SOURCE_SUBSTRS)


def _extract_sources_from_html(frag: str) -> list[tuple[str, str]]:
    """从 /async/folwr HTML 片段中提取引用来源列表 [(title, url), ...]（支持 tbn0-3 分片与 aria-label 兜底）"""
    sources: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    unescaped = htmllib.unescape(frag or "")

    def _add(title: str, url: str) -> None:
        clean_url = url.replace("\\u003d", "=").replace("\\u0026", "&").strip()
        if not _is_valid_source_url(clean_url) or clean_url in seen_urls:
            return
        clean_title = re.sub(r"\s+", " ", htmllib.unescape(title or "")).strip()[:180]
        if not clean_title:
            parsed = urllib.parse.urlparse(clean_url)
            clean_title = parsed.netloc + (parsed.path[:40] if parsed.path and parsed.path != "/" else "")
        seen_urls.add(clean_url)
        sources.append((clean_title, clean_url))

    # 1. 结构化引用来源数组（覆盖 encrypted-tbn0~9 分片）
    pat = re.compile(
        r'\["([^"]{2,240})","(?:[^"\\]|\\.)*","' + _FAVICON_V2_URL_PAT + r'(?:[^"\\]|\\.)*","(?:[^"\\]|\\.)*",\[(?:"(?:[^"\\]|\\.)*"(?:,)?)*\],"(https?://[^"]+)"'
    )
    for m in pat.finditer(unescaped):
        _add(m.group(1), m.group(2))

    # 2. 兼容无转义双引号或站点字段非数组的变体
    pat2 = re.compile(
        r'\["([^"]{2,240})","[^"]{0,1200}","' + _FAVICON_V2_URL_PAT + r'[^"]*","[^"]*","?\[?"?[^"\]]*"?\]?"?,"?(https?://[^",\]\\]+)'
    )
    for m in pat2.finditer(unescaped):
        _add(m.group(1), m.group(2))

    # 3. 扫描正文中所有显式外链 <a> 标签（含 aria-label 与无文字卡片链接兜底）
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", frag or "", flags=re.S | re.I):
        attrs, inner = m.group(1), m.group(2)
        href_m = re.search(r'href="(https?://[^"]+)"', attrs, flags=re.I)
        if not href_m:
            continue
        url = htmllib.unescape(href_m.group(1)).strip()
        if not _is_valid_source_url(url) or url in seen_urls:
            continue
        aria_m = re.search(r'aria-label="([^"]+)"', attrs, flags=re.I)
        txt = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", inner))).strip()
        title = txt if len(txt) >= 2 else (aria_m.group(1).strip() if aria_m else "")
        _add(title, url)

    return sources


def _is_source_title_match(line: str, source_titles: list[str]) -> bool:
    t = (line or "").strip()
    if len(t) < 4:
        return False
    tl = t.lower()
    for st in source_titles:
        sl = st.lower().strip()
        if not sl:
            continue
        if tl == sl or (len(sl) >= 8 and (sl in tl or tl in sl)):
            return True
        if len(sl) >= 12 and len(tl) >= 12 and tl[:12] == sl[:12]:
            return True
    return False


def _strip_inline_citation_cards(
    lines: list[str], source_titles: list[str] | None = None
) -> list[str]:
    """剥离单轮回复中任意位置（正文中间或末尾）渲染的来源卡片（站点名/标题/摘要）及角标噪音。"""
    titles = [t for t in (source_titles or []) if t]
    n = len(lines)
    skip = [False] * n

    i = 0
    while i < n:
        t = lines[i].strip()
        # 1. 单独的 +N 引用角标行
        if re.match(r"^\+\d{1,2}$", t):
            skip[i] = True
            i += 1
            continue

        # 2. 检测以单独 "-" 开头的来源卡片区块：- / 站点名 / 标题 / 摘要
        if t == "-":
            # 找到后面非空行索引
            non_empty = []
            j = i + 1
            while j < n and len(non_empty) < 3:
                if lines[j].strip():
                    non_empty.append((j, lines[j].strip()))
                j += 1

            is_card = False
            card_end = i + 1
            if len(non_empty) >= 2:
                idx1, l1 = non_empty[0]
                idx2, l2 = non_empty[1]
                # 卡片特征：l1 是短站点名（无句号），l2 命中已知引用标题（或 l1 本身命中引用标题）
                l1_is_site = len(l1) <= 45 and not l1.startswith(("- ", "* ", "# ")) and "。" not in l1
                l2_matches = _is_source_title_match(l2, titles)
                l1_matches = _is_source_title_match(l1, titles)
                if l1_is_site and l2_matches:
                    is_card = True
                    card_end = idx2 + 1
                    # 可选第 3 行：摘要行（常以 # 开头、含 ... / … / 日期破折号）
                    if len(non_empty) >= 3:
                        idx3, l3 = non_empty[2]
                        if (
                            l3.startswith("# ")
                            or "..." in l3
                            or "…" in l3
                            or re.match(r"^\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\s+—", l3)
                            or len(l3) >= 40
                        ):
                            card_end = idx3 + 1
                elif l1_matches and len(non_empty) >= 2:
                    if l2.startswith("# ") or "..." in l2 or "…" in l2:
                        is_card = True
                        card_end = idx2 + 1

            if is_card:
                for k in range(i, card_end):
                    skip[k] = True
                i = card_end
                continue
            else:
                # 单独的空列表符号 "-" 噪音
                skip[i] = True
                i += 1
                continue

        i += 1

    cleaned = [lines[k] for k in range(n) if not skip[k]]
    return cleaned


def _html_fragment_to_md(frag: str, source_titles: list[str] | None = None) -> str:
    """将 /async/folwr 返回的单轮回复 HTML 转为干净 Markdown（剥离来源卡片与角标）"""
    s = re.sub(r"<style[^>]*>.*?</style>", "", frag or "", flags=re.S | re.I)
    s = re.sub(r"<script[^>]*>.*?</script>", "", s, flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"<svg[^>]*>.*?</svg>", "", s, flags=re.S | re.I)
    s = re.sub(r"<button[^>]*>.*?</button>", "", s, flags=re.S | re.I)
    s = re.sub(
        r"<h[1-3][^>]*>(.*?)</h[1-3]>",
        lambda m: f"\n\n### {re.sub(r'<[^>]+>', '', m.group(1)).strip()}\n\n",
        s,
        flags=re.S | re.I,
    )
    s = re.sub(
        r"<h[4-6][^>]*>(.*?)</h[4-6]>",
        lambda m: f"\n\n#### {re.sub(r'<[^>]+>', '', m.group(1)).strip()}\n\n",
        s,
        flags=re.S | re.I,
    )
    s = re.sub(r"<strong[^>]*>(.*?)</strong>", r"**\1**", s, flags=re.S | re.I)
    s = re.sub(r"<b[^>]*>(.*?)</b>", r"**\1**", s, flags=re.S | re.I)
    s = re.sub(r"<code[^>]*>(.*?)</code>", r"`\1`", s, flags=re.S | re.I)
    s = re.sub(r"<li[^>]*>", "\n- ", s, flags=re.I)
    s = re.sub(r"</li>", "", s, flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p>|</div>|</tr>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = htmllib.unescape(s)
    # 清理页面高亮标记与行内引用角标（如 \u2060Reddit·r/googlephotos\xa0+2 或 \u2060Google Help\xa0+1）
    s = s.replace("[Highlight start]", "").replace("[Highlight end]", "")
    s = re.sub(r"\u2060[^\n]{1,64}?\s+\+\d{1,2}(?=[\s，。！？；：]|$)", "", s)
    s = re.sub(r"\u2060[^\n·]{1,32}·[^\n\s]{1,32}(?:[\s\xa0]*\+\d{1,2})?", "", s)
    s = re.sub(r"\u2060(?:Google Help|Reddit|Wikipedia|YouTube|GitHub|Medium|Stack Overflow)(?:[\s\xa0]*\+\d{1,2})?", "", s)
    s = s.replace("\u2060", "")
    noise_exact = {
        "Shared", "### Shared", "0 files", "Show all", "Show less", "Show allShow less",
        "Manage your favorites", "Copy", "Good response", "Bad response", "More",
        "Share", "Sources", "Ask a follow-up", "View all", "Related",
        "CopiedFailed to copyCopy", "Copied to clipboardFailed to copy to clipboard.  Try again later.",
        "Copied to clipboardFailed to copy to clipboard. Try again later.",
        "Thank you", "Your feedback helps Google improve.",
        "Positive feedback", "Negative feedback", "Submit", "Cancel",
        "What went wrong?", "Outdated", "Incorrect", "Not helpful", "Other",
        "Report legal issue", "Feedback submitted", "Dismiss", "Close",
    }
    out_lines: list[str] = []
    for ln in s.splitlines():
        t = ln.strip()
        if not t:
            out_lines.append("")
            continue
        if (
            t in noise_exact
            or t.startswith("AI Mode reply for ")
            or t.startswith("You said:")
            or t.startswith("### AI Mode reply for")
            or t.startswith("Copied to clipboard")
        ):
            continue
        if re.match(r"^\d{1,2}:\d{2}\s*(am|pm)$", t, re.I):
            continue
        out_lines.append(t)

    # 剥离任意位置的来源卡片区块
    out_lines = _strip_inline_citation_cards(out_lines, source_titles=source_titles)
    md = "\n".join(out_lines)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    return md


def parse_folwr_turns(html_text: str) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """从 /async/folwr HTML 响应中提取完整多轮 (role, text, turn_sources)。

    每轮 model 答复单独携带该轮的去重引用来源，保证引用粒度与 AI Mode 页面一致（答复粒度）。
    """
    if not html_text:
        return []
    you_matches = list(
        re.finditer(r'<h2[^>]*data-rfsp="1"[^>]*>\s*You said:\s*(.*?)</h2>', html_text, re.S)
    )
    if not you_matches:
        return []
    turns: list[tuple[str, str, list[tuple[str, str]]]] = []
    for i, m in enumerate(you_matches):
        user_q = htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        if user_q:
            turns.append(("user", user_q, []))
        seg = html_text[m.end() : you_matches[i + 1].start() if i + 1 < len(you_matches) else len(html_text)]
        rp = seg.find("AI Mode reply for")
        if rp != -1:
            seg = seg[rp:]
            seg = re.sub(r"^AI Mode reply for[^<\n]*", "", seg)
        turn_sources = _extract_sources_from_html(seg)
        model_md = _html_fragment_to_md(seg, source_titles=[t for t, _ in turn_sources])
        if model_md:
            turns.append(("model", model_md, turn_sources))
    return turns


def is_js_challenge_page(html_text: str) -> bool:
    """识别 Google SearchGuard/BotGuard JS 挑战页（遇此立即安全停止，不绕过）。"""
    if not html_text:
        return False
    return ("SG_SS" in html_text or "js/bg/" in html_text) and 'data-xsrf-folwr-token="' not in html_text


async def fetch_thread_full_turns(
    client: httpx.AsyncClient,
    thread: dict[str, Any],
    delay: float = 2.0,
) -> tuple[list[tuple[str, str, list[tuple[str, str]]]] | None, bool, str]:
    """通过 search?udm=50 + /async/folwr 拉取单个 AI Mode 会话的完整多轮问答与每轮引用来源。

    返回 (turns_or_none, should_stop, stop_reason)。
    stop_reason 可为 "" / "rate_limit" / "js_challenge"。
    日志严禁打印 Cookie 值或含 mstk 的完整 URL。
    """
    mtid = thread.get("mtid") or ""
    mstk = thread.get("mstk") or ""
    if not mtid or not mstk:
        return None, False, ""

    page_resp = await client.get(
        "https://www.google.com/search",
        params={"udm": "50", "mtid": mtid, "mstk": mstk, "csuir": "1"},
    )
    if page_resp.status_code == 429:
        return None, True, "rate_limit"
    if page_resp.status_code != 200:
        return None, False, ""

    html_text = page_resp.text
    if is_js_challenge_page(html_text):
        return None, True, "js_challenge"

    def _attr(name: str) -> str:
        m = re.search(rf'data-{name}="([^"]+)"', html_text)
        return m.group(1) if m else ""

    garc = _attr("garc")
    mlro = _attr("lro-token")
    mlros = _attr("lro-signature")
    ei = _attr("ei")
    srtst = _attr("srtst")
    xsrf = _attr("xsrf-folwr-token")
    if not all([garc, mlro, mlros, ei, xsrf]):
        return None, False, ""

    await asyncio.sleep(max(0.8, delay * 0.6) + random.uniform(0.1, 0.4))

    qs = urllib.parse.urlencode(
        {
            "srtst": srtst,
            "garc": garc,
            "mlro": mlro,
            "mlros": mlros,
            "ei": ei,
            "yv": "3",
            "udm": "50",
            "mtid": mtid,
            "mstk": mstk,
            "csuir": "1",
            "cs": "0",
            "category": "search-201",
        }
    )
    async_param = f"_fmt:adl,_xsrf:{urllib.parse.quote(xsrf, safe='')}"
    folwr_resp = await client.get(f"https://www.google.com/async/folwr?{qs}&async={async_param}")
    if folwr_resp.status_code == 429:
        return None, True, "rate_limit"
    if folwr_resp.status_code != 200:
        return None, False, ""
    if is_js_challenge_page(folwr_resp.text):
        return None, True, "js_challenge"

    turns = parse_folwr_turns(folwr_resp.text)
    if not turns or not any(role == "model" for role, _, _ in turns):
        return None, False, ""
    return turns, False, ""


def _write_aimode_markdown(
    storage_root: Path,
    account_name: str,
    thread: dict[str, Any],
    turns: list[tuple[str, str, list[tuple[str, str]]]] | None = None,
) -> tuple[str, int, str, bool, int]:
    from app.sync_engine import sanitize_account_dir, sanitize_filename

    updated_ts = float(thread["updated_ts"] or 0.0)
    created_ts = float(thread["created_ts"] or 0.0)
    conv_date = _ts_to_date(updated_ts or created_ts)
    account_dir = storage_root / "ai_mode" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(thread["title"], fallback=thread["mtid"][-8:])
    filename = f"{conv_date}_{safe_title}_{thread['mtid'][-8:]}.md"
    filepath = account_dir / filename

    lines = [
        f"# {thread['title']}",
        "",
        "- platform: ai_mode",
        f"- cid: {thread['cid']}",
        f"- mtid: {thread['mtid']}",
        f"- timestamp: {updated_ts}",
        f"- created_at: {_ts_to_iso(created_ts)}",
        f"- updated_at: {_ts_to_iso(updated_ts)}",
        f"- account: {account_name}",
        f"- has_followup: {bool(thread['has_followup'])}",
        f"- url: https://www.google.com/search?udm=50&mtid={thread['mtid']}&csuir=1",
        "",
        "---",
        "",
    ]

    has_model_reply = bool(turns and any(r == "model" for r, _, _ in turns))
    turn_count = 0
    total_sources = 0
    if turns:
        for role, text, turn_sources in turns:
            lines += [f"## {role}", "", text, ""]
            turn_count += 1
            if role == "model" and turn_sources:
                lines += ["### 引用来源", ""]
                for title, url in turn_sources:
                    lines.append(f"- [{title}]({url})")
                lines.append("")
                total_sources += len(turn_sources)
    else:
        if thread["first_query"]:
            lines += ["## user", "", thread["first_query"], ""]
            turn_count += 1
        if thread["latest_followup"] and thread["latest_followup"] != thread["first_query"]:
            lines += ["## user", "", thread["latest_followup"], ""]
            turn_count += 1
        lines += [
            "> 说明：本条暂未拉取到 `/async/folwr` 模型完整回复，仅保存列表摘要。可在已登录浏览器打开上方 `url` 查看，或执行回填任务补充回复。",
            "",
        ]

    filepath.write_text("\n".join(lines), encoding="utf-8")
    return str(filepath), turn_count, conv_date, has_model_reply, total_sources


def _save_aimode_ledger(storage_root: Path, account_name: str, account_id: int) -> None:
    from app.sync_engine import sanitize_account_dir

    account_dir = storage_root / "ai_mode" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT cid, remote_timestamp, title, file_path, last_synced_at FROM conversations WHERE account_id = ? AND platform = 'ai_mode'",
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


async def sync_aimode_account(
    account_id: int,
    trigger_type: str = "manual",
    max_items: int | None = None,
) -> dict[str, Any]:
    """同步单个 Google AI Mode 账号（限速、防 429 退避、cid+updated 增量）"""
    from app.sync_engine import classify_sync_error, load_cookie_data_and_jar, sync_state, wait_if_paused

    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        return {"ok": False, "error": "账号不存在", "account_id": account_id}

    account_name = acc["name"]
    started_at = now_str()
    sync_state["current_account"] = f"{account_name} (AI Mode)"
    sync_state["current_progress"] = 0
    sync_state["current_total"] = 0
    sync_state["last_message"] = f"正在探活 AI Mode 账号 {account_name} 的 Google 登录态..."

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at)
            VALUES ('ai_mode', ?, ?, ?, 'running', ?)
            """,
            (account_id, account_name, trigger_type, started_at),
        )
        run_id = cur.lastrowid

    log_event("INFO", "ai_mode", f"开始同步 AI Mode 账号 {account_name} (trigger={trigger_type}, run_id={run_id})", event_code="sync_account_started", event_params={"platform": "ai_mode", "account": account_name, "trigger": trigger_type, "run_id": run_id})

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)
    delay = max(1.0, float(settings.get("aimode_delay_seconds") or 2.5))
    fetch_details = settings.get("aimode_fetch_details", "true") == "true"

    added = 0
    updated = 0
    unchanged = 0
    failed = 0
    total_found = 0
    rate_limited = False
    error_category = ""
    error_message = ""
    status = "success"

    try:
        cookie_path = acc["cookie_path"]
        if not cookie_path or not Path(cookie_path).exists():
            raise RuntimeError("尚未上传或关联 Google Cookie 文件")

        _, jar = load_cookie_data_and_jar(cookie_path)

        # 1. 独立探活（严禁跳过）
        probe = await probe_google_login(jar)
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
            raise RuntimeError(probe["message"])

        from app.db import get_blocklisted_cids

        blocklisted = get_blocklisted_cids("ai_mode", account_id)

        with get_conn() as conn:
            existing_rows = conn.execute(
                "SELECT cid, remote_timestamp, file_path FROM conversations WHERE account_id = ? AND platform = 'ai_mode'",
                (account_id,),
            ).fetchall()
        existing_map = {r["cid"]: dict(r) for r in existing_rows}

        # 2. 分页拉取 ListThreads（按 updated 降序，支持增量早停）
        page_token: str | None = None
        collected: list[dict[str, Any]] = []
        seen_mtids: set[str] = set()
        page_size = min(50, max_items) if max_items and max_items > 0 else 50
        max_pages = 20
        stop_early = False

        async with httpx.AsyncClient(
            cookies=jar, headers=DEFAULT_HEADERS, timeout=30, follow_redirects=True
        ) as client:
            for page_idx in range(max_pages):
                if await wait_if_paused(sync_state):
                    status = "partial"
                    error_message = "收到停止请求，已中止剩余会话"
                    break

                reqpld = [None, page_size, 0] if not page_token else [None, page_size, 0, None, page_token]
                url = f"{AIM_BASE}/ListThreads"
                sync_state["last_message"] = f"正在拉取 AI Mode 列表（第 {page_idx + 1} 页，已获 {len(collected)} 条）..."

                resp = await client.get(url, params={"reqpld": json.dumps(reqpld, separators=(",", ":"))})
                if resp.status_code == 429:
                    rate_limited = True
                    error_category = "rate_limit"
                    error_message = f"ListThreads 触发 HTTP 429 限流（第 {page_idx + 1} 页），已安全停止以避免风控"
                    log_event("WARNING", "ai_mode", error_message, event_code="sync_warning", event_params={"platform": "ai_mode", "detail": error_message})
                    break
                if resp.status_code != 200:
                    raise RuntimeError(f"ListThreads 返回异常 HTTP {resp.status_code}")

                payload = _strip_xssi_json(resp.text)
                if not isinstance(payload, list) or not payload:
                    break
                raw_items = payload[0] if isinstance(payload[0], list) else []
                if not raw_items:
                    break

                new_in_page = 0
                unchanged_streak = 0
                for raw_item in raw_items:
                    parsed = parse_thread_item(raw_item)
                    if not parsed:
                        log_event("WARNING", "ai_mode", "发现疑似 schema 漂移的 ListThreads 条目，已跳过", event_code="aimode_schema_drift")
                        continue
                    if parsed["mtid"] in seen_mtids:
                        continue
                    seen_mtids.add(parsed["mtid"])
                    total_found += 1

                    if parsed["cid"].lower() in blocklisted:
                        unchanged += 1
                        unchanged_streak += 1
                        continue

                    old = existing_map.get(parsed["cid"])
                    if old and old.get("file_path") and Path(old["file_path"]).exists():
                        if parsed["updated_ts"] <= float(old["remote_timestamp"]) + 1e-6:
                            unchanged += 1
                            unchanged_streak += 1
                            continue
                    collected.append(parsed)
                    new_in_page += 1

                    if max_items and max_items > 0 and len(collected) >= max_items:
                        stop_early = True
                        break

                if stop_early:
                    break
                # 增量早停：若整页全部已存在且未变更，列表严格按 updated 降序，无需继续翻页
                if existing_map and new_in_page == 0 and unchanged_streak >= len(raw_items):
                    log_event("INFO", "ai_mode", f"账号 {account_name} 增量同步命中未变更页，提前结束翻页", event_code="sync_early_stop", event_params={"platform": "ai_mode", "account": account_name})
                    break

                next_tok = payload[5] if len(payload) > 5 and isinstance(payload[5], str) and payload[5] else None
                if not next_tok:
                    break
                page_token = next_tok
                await asyncio.sleep(delay + random.uniform(0.2, 0.8))

            # 3. 逐条入库（可选低频调用 GetThread 获取详情摘要）
            sync_state["current_total"] = len(collected)
            for idx, thread in enumerate(collected, start=1):
                if await wait_if_paused(sync_state):
                    status = "partial"
                    error_message = "收到停止请求，已中止剩余会话"
                    break

                sync_state["current_progress"] = idx
                sync_state["last_message"] = f"同步 AI Mode {account_name}: {idx}/{len(collected)} - {thread['title'][:24]}"

                turns: list[tuple[str, str, list[tuple[str, str]]]] | None = None
                if fetch_details and not rate_limited and thread.get("mstk"):
                    try:
                        await asyncio.sleep(delay + random.uniform(0.2, 0.8))
                        turns, should_stop, stop_reason = await fetch_thread_full_turns(client, thread, delay=delay)
                        if should_stop:
                            rate_limited = True
                            error_category = "rate_limit"
                            log_event("WARNING", "ai_mode", f"search/folwr 触发 {stop_reason}，后续会话暂存列表摘要（不绕过挑战，可稍后断点续传）", event_code="aimode_folwr_paused", event_params={"reason": stop_reason})
                    except Exception as exc:
                        log_event("WARNING", "ai_mode", f"folwr 拉取异常（已降级保存摘要）mtid={thread['mtid']}: {exc}", event_code="aimode_folwr_fallback", event_params={"mtid": thread["mtid"], "error": str(exc)})

                old = existing_map.get(thread["cid"])
                change_status = "updated" if old else "new"
                try:
                    file_path, turn_count, conv_date, has_model_reply, sources_count = _write_aimode_markdown(
                        storage_root, account_name, thread, turns=turns
                    )
                    if old and old.get("file_path") and old["file_path"] != file_path:
                        try:
                            Path(old["file_path"]).unlink(missing_ok=True)
                        except OSError:
                            pass

                    extra_meta = json.dumps(
                        {
                            "mtid": thread["mtid"],
                            "has_followup": thread["has_followup"],
                            "has_model_reply": has_model_reply,
                            "citations_clean": has_model_reply,
                            "citations_granularity": "turn" if has_model_reply else "",
                            "sources_count": sources_count,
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
                            ) VALUES ('ai_mode', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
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
                                thread["cid"],
                                thread["title"],
                                thread["updated_ts"],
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
                    log_event("ERROR", "ai_mode", f"保存 AI Mode 会话失败 mtid={thread['mtid']}: {exc}", event_code="sync_item_failed", event_params={"account": account_name, "cid": thread["mtid"], "error": str(exc)})

        _save_aimode_ledger(storage_root, account_name, account_id)

        if rate_limited and status == "success":
            status = "partial"
            if not error_message:
                error_message = "部分请求触发 HTTP 429 限流，已降级保存列表摘要"
        elif failed > 0 and status == "success":
            status = "partial"
            error_category = error_category or "unknown"
            error_message = f"{failed} 个会话保存失败"

    except Exception as exc:
        status = "failed"
        error_message = str(exc)
        error_category = classify_sync_error(error_message)
        log_event("ERROR", "ai_mode", f"AI Mode 账号 {account_name} 同步失败 [{error_category}]: {error_message}", event_code="sync_account_failed", event_params={"account": account_name, "category": error_category, "error": error_message})
        event_type = "cookie_invalid" if error_category == "cookie_invalid" else "failure"
        await send_telegram_message(
            f"[同步看板][AI Mode] 告警\n账号: {account_name}\n分类: {error_category}\n原因: {error_message}",
            event_type=event_type,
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
        "ai_mode",
        f"AI Mode 账号 {account_name} 同步结束 ({status}): 新增 {added}, 变更 {updated}, 未变 {unchanged}, 失败 {failed}, 发现 {total_found}",
        event_code="sync_account_finished",
        event_params={"platform": "ai_mode", "account": account_name, "status": status, "added": added, "updated": updated, "unchanged": unchanged, "failed": failed, "total": total_found},
    )

    return {
        "ok": status in ("success", "partial"),
        "platform": "ai_mode",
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


async def backfill_aimode_replies(
    account_id: int,
    max_items: int | None = None,
    delay_seconds: float | None = None,
) -> dict[str, Any]:
    """断点续传回填 AI Mode 会话的完整多轮回复（search?udm=50 + /async/folwr）。

    仅处理尚未标记 has_model_reply=true 的会话；每次遇 429 立即退避/中止，已回填数据立即落盘保留。
    """
    from app.sync_engine import load_cookie_data_and_jar, sync_state

    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ? AND platform = 'ai_mode'", (account_id,)).fetchone()
    if not acc:
        return {"ok": False, "error": "AI Mode 账号不存在"}

    account_name = acc["name"]
    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    delay = max(1.0, float(delay_seconds if delay_seconds is not None else settings.get("aimode_delay_seconds") or 2.5))

    _, jar = load_cookie_data_and_jar(acc["cookie_path"])
    probe = await probe_google_login(jar)
    if not probe["valid"]:
        log_event("ERROR", "ai_mode", f"回填中止：登录态失效 - {probe['message']}", event_code="backfill_login_invalid", event_params={"detail": probe.get("message", "")})
        return {"ok": False, "error": probe["message"], "error_category": "cookie_invalid"}

    # 查找所有尚未包含完整模型回复的 AI Mode 会话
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

    if not need_cids:
        return {"ok": True, "account_id": account_id, "pending": 0, "filled": 0, "failed": 0, "message": "全部会话已包含模型回复"}

    log_event("INFO", "ai_mode", f"开始回填 {account_name} 模型回复（待回填 {len(need_cids)} 条，限速 {delay}s）", event_code="backfill_started_log", event_params={"account": account_name, "pending": len(need_cids), "delay": delay})

    # 拉取 ListThreads 获取最新 mtid -> mstk 映射
    thread_map: dict[str, dict[str, Any]] = {}
    page_token: str | None = None
    async with httpx.AsyncClient(
        cookies=jar, headers=DEFAULT_HEADERS, timeout=30, follow_redirects=True
    ) as client:
        for _ in range(25):
            reqpld = [None, 50, 0] if not page_token else [None, 50, 0, None, page_token]
            resp = await client.get(f"{AIM_BASE}/ListThreads", params={"reqpld": json.dumps(reqpld, separators=(",", ":"))})
            if resp.status_code == 429:
                log_event("WARNING", "ai_mode", "回填拉取列表触发 HTTP 429，停止翻页", event_code="backfill_rate_limited")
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
            if not page_token or len(thread_map) >= len(need_cids):
                break
            await asyncio.sleep(max(1.2, delay * 0.6))

        targets = [t for t in thread_map.values()]
        targets.sort(key=lambda x: x["updated_ts"], reverse=True)
        if max_items and max_items > 0:
            targets = targets[:max_items]

        filled = 0
        failed = 0
        rate_limited = False
        sync_state.update(
            {
                "running": True,
                "trigger_type": "backfill",
                "current_account": f"{account_name} (AI Mode 回填)",
                "current_progress": 0,
                "current_total": len(targets),
                "last_message": f"正在回填模型回复 0/{len(targets)}...",
            }
        )
        try:
            for idx, thread in enumerate(targets, start=1):
                if sync_state.get("stop_requested"):
                    break
                sync_state["current_progress"] = idx
                sync_state["last_message"] = f"回填 AI Mode {idx}/{len(targets)}: {thread['title'][:24]}"
                try:
                    turns, should_stop, stop_reason = await fetch_thread_full_turns(client, thread, delay=delay)
                    if should_stop:
                        rate_limited = True
                        print(f"[{idx}/{len(targets)}] STOP ({stop_reason}) filled={filled} failed={failed}", flush=True)
                        log_event("WARNING", "ai_mode", f"回填在第 {idx}/{len(targets)} 条遇到 {stop_reason}，已安全暂停（不绕过挑战，已成功 {filled} 条）", event_code="backfill_paused_challenge", event_params={"idx": idx, "total": len(targets), "reason": stop_reason, "filled": filled})
                        break
                    if not turns:
                        failed += 1
                        print(f"[{idx}/{len(targets)}] SKIP (no turns) {thread['title'][:36]}", flush=True)
                        await asyncio.sleep(delay)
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
                    filled += 1
                    print(
                        f"[{idx}/{len(targets)}] OK turns={turn_count} sources={sources_count} filled={filled} failed={failed} | {thread['title'][:36]}",
                        flush=True,
                    )
                except Exception as exc:
                    failed += 1
                    log_event("WARNING", "ai_mode", f"回填会话失败 mtid={thread['mtid']}: {exc}", event_code="backfill_item_failed", event_params={"mtid": thread["mtid"], "error": str(exc)})

                await asyncio.sleep(delay + random.uniform(0.2, 0.7))
        finally:
            _save_aimode_ledger(storage_root, account_name, account_id)
            sync_state.update(
                {"running": False, "current_account": "", "last_message": "空闲", "stop_requested": False}
            )

    log_event(
        "INFO" if not rate_limited else "WARNING",
        "ai_mode",
        f"AI Mode 回填结束: 成功 {filled}, 失败 {failed}, 本轮目标 {len(targets)}, 限流={rate_limited}",
        event_code="backfill_finished_log",
        event_params={"filled": filled, "failed": failed, "target": len(targets), "rate_limited": rate_limited},
    )
    return {
        "ok": True,
        "account_id": account_id,
        "pending_before": len(need_cids),
        "attempted": len(targets),
        "filled": filled,
        "failed": failed,
        "rate_limited": rate_limited,
    }
