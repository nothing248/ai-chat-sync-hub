"""Aggregated Web Fetch source with peer-priority fallback providers and quality gate.

Supported peer providers (user-configurable order):
- jina         : Jina Reader (https://r.jina.ai/<url>)
- firecrawl    : Firecrawl REST API (/v1/scrape)
- ai_openai    : OpenAI-compatible protocol cleaning/extraction (/v1/chat/completions)
- ai_anthropic : Anthropic Messages protocol cleaning/extraction (/v1/messages)
- ai_gemini    : Gemini generateContent protocol cleaning/extraction
- crawl4ai     : Crawl4AI HTTP endpoint (/crawl)
- scrapling    : Direct HTTP fetch + HTML-to-Markdown cleaning (uses scrapling if installed, else built-in cleaner)
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn, set_settings
from app.logging_util import log_event

ALL_PROVIDERS: list[str] = [
    "jina",
    "firecrawl",
    "crawl4ai",
    "scrapling",
    "ai_openai",
    "ai_anthropic",
    "ai_gemini",
]

DEFAULT_CONFIG: dict[str, Any] = {
    "priority": ["jina", "scrapling", "firecrawl", "crawl4ai", "ai_openai", "ai_anthropic", "ai_gemini"],
    "min_chars": 120,
    "timeout_seconds": 25,
    "jina_api_key": "",
    "firecrawl_endpoint": "https://api.firecrawl.dev/v1/scrape",
    "firecrawl_api_key": "",
    "crawl4ai_endpoint": "http://127.0.0.1:11235/crawl",
    "ai_openai_base_url": "https://api.openai.com/v1",
    "ai_openai_api_key": "",
    "ai_openai_model": "gpt-4o-mini",
    "ai_anthropic_base_url": "https://api.anthropic.com",
    "ai_anthropic_api_key": "",
    "ai_anthropic_model": "claude-3-5-haiku-latest",
    "ai_gemini_base_url": "https://generativelanguage.googleapis.com",
    "ai_gemini_api_key": "",
    "ai_gemini_model": "gemini-2.0-flash",
}

_SETTINGS_KEY = "web_fetch_config"

_BLOCK_PATTERNS = [
    re.compile(r"just a moment\.\.\.", re.I),
    re.compile(r"verify you are human", re.I),
    re.compile(r"enable javascript and cookies to continue", re.I),
    re.compile(r"attention required!\s*\|\s*cloudflare", re.I),
    re.compile(r"access denied\s*-\s*cloudflare", re.I),
    re.compile(r"cf-chl-bypass", re.I),
    re.compile(r"403 forbidden", re.I),
    re.compile(r"404 not found", re.I),
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}****{s[-4:]}"


def _safe_slug(text: str, fallback: str = "page") -> str:
    s = re.sub(r"[^\w\-]+", "-", (text or "").strip(), flags=re.UNICODE)
    s = re.sub(r"-+", "-", s).strip("-_ ")
    return s[:60] if s else fallback


def _url_cid(url: str) -> str:
    return "wf_" + hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]


def _short_hash(url: str) -> str:
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:8]


def _is_valid_http_url(url: str) -> bool:
    try:
        p = urlparse((url or "").strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def load_config(masked: bool = False) -> dict[str, Any]:
    raw = get_all_settings().get(_SETTINGS_KEY, "")
    cfg = dict(DEFAULT_CONFIG)
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    prio = [p for p in (cfg.get("priority") or []) if p in ALL_PROVIDERS]
    for p in ALL_PROVIDERS:
        if p not in prio:
            prio.append(p)
    cfg["priority"] = prio
    cfg["min_chars"] = max(20, min(int(cfg.get("min_chars") or 120), 5000))
    cfg["timeout_seconds"] = max(5, min(int(cfg.get("timeout_seconds") or 25), 120))
    if masked:
        out = dict(cfg)
        for k in ("jina_api_key", "firecrawl_api_key", "ai_openai_api_key", "ai_anthropic_api_key", "ai_gemini_api_key"):
            out[f"{k}_configured"] = bool(out.get(k))
            out[k] = _mask_secret(str(out.get(k) or ""))
        return out
    return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    cur = load_config(masked=False)
    for k in DEFAULT_CONFIG:
        if k not in updates:
            continue
        val = updates[k]
        # 密钥留空或为掩码时保持原值不变
        if k.endswith("_api_key"):
            s = str(val or "").strip()
            if not s or "****" in s:
                continue
            cur[k] = s
        elif k == "priority" and isinstance(val, list):
            clean = [str(p).strip() for p in val if str(p).strip() in ALL_PROVIDERS]
            for p in ALL_PROVIDERS:
                if p not in clean:
                    clean.append(p)
            cur["priority"] = clean
        elif k == "min_chars":
            cur["min_chars"] = max(20, min(int(val or 120), 5000))
        elif k == "timeout_seconds":
            cur["timeout_seconds"] = max(5, min(int(val or 25), 120))
        else:
            cur[k] = str(val or "").strip()
    set_settings({_SETTINGS_KEY: json.dumps(cur, ensure_ascii=False)})
    return load_config(masked=True)


def ensure_default_webfetch_account() -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE platform = 'web_fetch' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row:
            return dict(row)
        now_ts = _utc_now()
        name = "web-fetch"
        if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone():
            name = "web-fetch-default"
        cur = conn.execute(
            """INSERT INTO accounts
               (platform, name, email, enabled, source_mode, cookie_count, cookie_status,
                cookie_message, created_at, updated_at)
               VALUES ('web_fetch', ?, 'web-fetch', 1, 'local', 0, 'valid',
                       'Aggregated Web Fetch ready', ?, ?)""",
            (name, now_ts, now_ts),
        )
        created = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        return dict(created)


class _SimpleHTMLToMarkdown(HTMLParser):
    """Lightweight HTML-to-Markdown cleaner stripping scripts, styles, nav, and footers."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "iframe"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.out: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3", "h4"):
            self.out.append("\n\n" + "#" * int(t[1]) + " ")
        elif t in ("p", "div", "section", "article", "br", "tr"):
            self.out.append("\n")
        elif t == "li":
            self.out.append("\n- ")
        elif t == "pre":
            self.out.append("\n```\n")
        elif t == "code":
            self.out.append("`")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = False
        elif t in ("h1", "h2", "h3", "h4", "p"):
            self.out.append("\n")
        elif t == "pre":
            self.out.append("\n```\n")
        elif t == "code":
            self.out.append("`")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        txt = html.unescape(data or "")
        if self._in_title:
            self.title_parts.append(txt)
        else:
            self.out.append(txt)

    def get_result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        raw = "".join(self.out)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        cleaned: list[str] = []
        blank_run = 0
        for ln in lines:
            if not ln:
                blank_run += 1
                if blank_run <= 1:
                    cleaned.append("")
            else:
                blank_run = 0
                cleaned.append(ln)
        return title, "\n".join(cleaned).strip()


def clean_html_to_markdown(raw_html: str) -> tuple[str, str]:
    parser = _SimpleHTMLToMarkdown()
    parser.feed(raw_html or "")
    parser.close()
    return parser.get_result()


def evaluate_quality_gate(markdown: str, *, min_chars: int = 120) -> tuple[bool, str]:
    """Quality gate: enforce minimum length, block anti-bot/error pages, check non-empty ratio."""
    text = (markdown or "").strip()
    if len(text) < min_chars:
        return False, f"too_short({len(text)}<{min_chars})"
    sample = text[:1500]
    for pat in _BLOCK_PATTERNS:
        if pat.search(sample) and len(text) < 2000:
            return False, f"blocked_or_error_page({pat.pattern[:24]})"
    non_ws = len(re.sub(r"\s+", "", text))
    if non_ws < int(min_chars * 0.7):
        return False, f"low_density({non_ws})"
    return True, "ok"


def _extract_title_from_md(md: str, url: str) -> str:
    m = re.search(r"^#\s+(.+?)\s*$", md or "", re.M)
    if m:
        return m.group(1).strip()[:120]
    m2 = re.search(r"^Title:\s*(.+?)\s*$", md or "", re.M)
    if m2:
        return m2.group(1).strip()[:120]
    p = urlparse(url)
    path_tail = (p.path or "").strip("/").split("/")[-1]
    return f"{p.netloc} {path_tail}".strip()[:120] or url[:120]


async def _fetch_jina(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    headers = {"Accept": "text/markdown", "User-Agent": "ai-sync-hub/0.3.0"}
    if cfg.get("jina_api_key"):
        headers["Authorization"] = f"Bearer {cfg['jina_api_key']}"
    async with httpx.AsyncClient(timeout=cfg["timeout_seconds"], follow_redirects=True) as hc:
        r = await hc.get(f"https://r.jina.ai/{url}", headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"Jina HTTP {r.status_code}")
    md = r.text.strip()
    return _extract_title_from_md(md, url), md


async def _fetch_firecrawl(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    key = (cfg.get("firecrawl_api_key") or "").strip()
    if not key:
        raise RuntimeError("firecrawl_api_key_missing")
    ep = (cfg.get("firecrawl_endpoint") or DEFAULT_CONFIG["firecrawl_endpoint"]).strip()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=cfg["timeout_seconds"]) as hc:
        r = await hc.post(ep, headers=headers, json={"url": url, "formats": ["markdown"]})
    if r.status_code != 200:
        raise RuntimeError(f"Firecrawl HTTP {r.status_code}")
    data = r.json()
    inner = data.get("data") if isinstance(data, dict) else {}
    md = str((inner or {}).get("markdown") or "").strip()
    title = str((inner or {}).get("metadata", {}).get("title") or _extract_title_from_md(md, url))
    return title, md


async def _fetch_crawl4ai(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    ep = (cfg.get("crawl4ai_endpoint") or DEFAULT_CONFIG["crawl4ai_endpoint"]).strip()
    if not ep:
        raise RuntimeError("crawl4ai_endpoint_missing")
    async with httpx.AsyncClient(timeout=cfg["timeout_seconds"]) as hc:
        r = await hc.post(ep, json={"urls": [url], "priority": 1})
    if r.status_code != 200:
        raise RuntimeError(f"Crawl4AI HTTP {r.status_code}")
    data = r.json()
    results = data.get("results") or []
    if not results:
        raise RuntimeError("crawl4ai_empty_results")
    first = results[0]
    md = str(first.get("markdown") or first.get("cleaned_html") or "").strip()
    if isinstance(first.get("markdown"), dict):
        md = str(first["markdown"].get("raw_markdown") or "").strip()
    return _extract_title_from_md(md, url), md


async def _fetch_scrapling_raw_html(url: str, timeout: int) -> str:
    try:
        from scrapling.fetchers import Fetcher  # type: ignore

        page = await asyncio.to_thread(Fetcher.get, url)
        return str(getattr(page, "html_content", "") or getattr(page, "body", "") or "")
    except Exception:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        }
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
            r = await hc.get(url, headers=headers)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.text


async def _fetch_scrapling(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    raw_html = await _fetch_scrapling_raw_html(url, cfg["timeout_seconds"])
    title, md = clean_html_to_markdown(raw_html)
    return title or _extract_title_from_md(md, url), md


def _clean_prompt(url: str, raw_text: str) -> str:
    return (
        "Convert the following web page content into clean, structured Markdown. "
        "Remove navigation menus, ads, cookie banners, and duplicate footer text. "
        "Preserve headings, lists, tables, and code blocks verbatim. Output Markdown only.\n\n"
        f"URL: {url}\n\nCONTENT:\n{raw_text[:18000]}"
    )


async def _fetch_ai_openai(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    key = (cfg.get("ai_openai_api_key") or "").strip()
    if not key:
        raise RuntimeError("ai_openai_api_key_missing")
    base = (cfg.get("ai_openai_base_url") or DEFAULT_CONFIG["ai_openai_base_url"]).rstrip("/")
    model = (cfg.get("ai_openai_model") or "gpt-4o-mini").strip()
    _, cleaned = await _fetch_scrapling(url, cfg)
    async with httpx.AsyncClient(timeout=cfg["timeout_seconds"] + 15) as hc:
        r = await hc.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": _clean_prompt(url, cleaned)}], "temperature": 0.1},
        )
    if r.status_code != 200:
        raise RuntimeError(f"OpenAI HTTP {r.status_code}")
    md = str(r.json()["choices"][0]["message"]["content"] or "").strip()
    return _extract_title_from_md(md, url), md


async def _fetch_ai_anthropic(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    key = (cfg.get("ai_anthropic_api_key") or "").strip()
    if not key:
        raise RuntimeError("ai_anthropic_api_key_missing")
    base = (cfg.get("ai_anthropic_base_url") or DEFAULT_CONFIG["ai_anthropic_base_url"]).rstrip("/")
    model = (cfg.get("ai_anthropic_model") or "claude-3-5-haiku-latest").strip()
    _, cleaned = await _fetch_scrapling(url, cfg)
    async with httpx.AsyncClient(timeout=cfg["timeout_seconds"] + 15) as hc:
        r = await hc.post(
            f"{base}/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={"model": model, "max_tokens": 4096, "messages": [{"role": "user", "content": _clean_prompt(url, cleaned)}]},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Anthropic HTTP {r.status_code}")
    blocks = r.json().get("content") or []
    md = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
    return _extract_title_from_md(md, url), md


async def _fetch_ai_gemini(url: str, cfg: dict[str, Any]) -> tuple[str, str]:
    key = (cfg.get("ai_gemini_api_key") or "").strip()
    if not key:
        raise RuntimeError("ai_gemini_api_key_missing")
    base = (cfg.get("ai_gemini_base_url") or DEFAULT_CONFIG["ai_gemini_base_url"]).rstrip("/")
    model = (cfg.get("ai_gemini_model") or "gemini-2.0-flash").strip()
    _, cleaned = await _fetch_scrapling(url, cfg)
    async with httpx.AsyncClient(timeout=cfg["timeout_seconds"] + 15) as hc:
        r = await hc.post(
            f"{base}/v1beta/models/{model}:generateContent",
            params={"key": key},
            headers={"Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": _clean_prompt(url, cleaned)}]}]},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Gemini HTTP {r.status_code}")
    parts = r.json()["candidates"][0]["content"]["parts"]
    md = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    return _extract_title_from_md(md, url), md


_PROVIDER_FN = {
    "jina": _fetch_jina,
    "firecrawl": _fetch_firecrawl,
    "crawl4ai": _fetch_crawl4ai,
    "scrapling": _fetch_scrapling,
    "ai_openai": _fetch_ai_openai,
    "ai_anthropic": _fetch_ai_anthropic,
    "ai_gemini": _fetch_ai_gemini,
}


async def fetch_url_with_fallback(url: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch a single URL using configured peer-priority fallback and quality gate."""
    config = cfg or load_config(masked=False)
    if not _is_valid_http_url(url):
        return {"ok": False, "url": url, "error": "invalid_url", "attempts": []}

    attempts: list[dict[str, Any]] = []
    for provider in config["priority"]:
        fn = _PROVIDER_FN.get(provider)
        if not fn:
            continue
        try:
            title, md = await fn(url, config)
            ok, reason = evaluate_quality_gate(md, min_chars=config["min_chars"])
            if ok:
                attempts.append({"provider": provider, "status": "ok", "chars": len(md), "reason": "ok"})
                return {
                    "ok": True,
                    "url": url,
                    "provider": provider,
                    "title": title,
                    "markdown": md,
                    "chars": len(md),
                    "attempts": attempts,
                }
            attempts.append({"provider": provider, "status": "gate_rejected", "chars": len(md), "reason": reason})
        except Exception as exc:
            attempts.append({"provider": provider, "status": "error", "reason": str(exc)[:120]})

    return {"ok": False, "url": url, "error": "all_providers_failed", "attempts": attempts}


def _persist_fetched_page(account_id: int, account_name: str, result: dict[str, Any]) -> str:
    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    out_dir = storage_root / "web_fetch" / _safe_slug(account_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    url = result["url"]
    title = result.get("title") or url
    provider = result.get("provider") or "unknown"
    body_md = result.get("markdown") or ""
    now_ts = _utc_now()
    conv_date = now_ts[:10]
    cid = _url_cid(url)

    doc = "\n".join(
        [
            "---",
            "platform: web_fetch",
            f"url: {url}",
            f"provider: {provider}",
            f"title: {title}",
            f"chars: {len(body_md)}",
            f"fetched_at: {now_ts}",
            "---",
            "",
            f"# {title}",
            "",
            f"- **Source URL**: [{url}]({url})",
            f"- **Fetched Via**: `{provider}`",
            f"- **Fetched At**: {now_ts}",
            "",
            body_md,
            "",
        ]
    )
    fname = f"{conv_date}_{_safe_slug(title)}_{_short_hash(url)}.md"
    fpath = out_dir / fname
    fpath.write_text(doc, encoding="utf-8")

    meta = {
        "url": url,
        "provider": provider,
        "chars": len(body_md),
        "attempts": result.get("attempts") or [],
        "has_model_reply": True,
    }
    remote_ts = datetime.now(timezone.utc).timestamp()

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM conversations WHERE account_id = ? AND platform = 'web_fetch' AND cid = ?",
            (account_id, cid),
        ).fetchone()
        if existing:
            conn.execute(
                """UPDATE conversations
                   SET title=?, conv_date=?, remote_timestamp=?, file_path=?, turn_count=1,
                       change_status='updated', extra_meta=?, last_synced_at=?, deleted_at=''
                   WHERE id=?""",
                (title, conv_date, remote_ts, str(fpath), json.dumps(meta, ensure_ascii=False), now_ts, existing["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO conversations
                   (platform, account_id, cid, title, is_pinned, remote_timestamp, conv_date,
                    file_path, turn_count, change_status, extra_meta, first_synced_at, last_synced_at, deleted_at)
                   VALUES ('web_fetch', ?, ?, ?, 0, ?, ?, ?, 1, 'new', ?, ?, ?, '')""",
                (account_id, cid, title, remote_ts, conv_date, str(fpath), json.dumps(meta, ensure_ascii=False), now_ts, now_ts),
            )
    return str(fpath)


async def batch_fetch_urls(urls: list[str], *, override_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = override_cfg or load_config(masked=False)
    clean_urls: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        u = (raw or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        clean_urls.append(u)

    acc = ensure_default_webfetch_account()
    account_id = int(acc["id"])
    account_name = str(acc["name"])
    started_at = _utc_now()

    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO sync_runs (platform, account_id, account_name, trigger_type, status, started_at) VALUES ('web_fetch', ?, ?, 'manual', 'running', ?)",
            (account_id, account_name, started_at),
        )
        run_id = int(cur.lastrowid)

    items: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    for url in clean_urls:
        res = await fetch_url_with_fallback(url, cfg=cfg)
        if res.get("ok"):
            fpath = _persist_fetched_page(account_id, account_name, res)
            succeeded += 1
            items.append(
                {
                    "url": url,
                    "ok": True,
                    "provider": res["provider"],
                    "title": res["title"],
                    "chars": res["chars"],
                    "file_path": fpath,
                    "attempts": res["attempts"],
                }
            )
        else:
            failed += 1
            items.append(
                {
                    "url": url,
                    "ok": False,
                    "error": res.get("error", "failed"),
                    "attempts": res.get("attempts", []),
                }
            )

    status = "success" if failed == 0 else ("partial" if succeeded > 0 else "failed")
    finished_at = _utc_now()
    with get_conn() as conn:
        conn.execute(
            """UPDATE sync_runs
               SET status=?, finished_at=?, total_found=?, added_count=?, updated_count=0,
                   unchanged_count=0, failed_count=?
               WHERE id=?""",
            (status, finished_at, len(clean_urls), succeeded, failed, run_id),
        )
        conn.execute(
            "UPDATE accounts SET last_sync_at=?, last_sync_status=?, updated_at=? WHERE id=?",
            (finished_at, status, finished_at, account_id),
        )

    log_event(
        "INFO" if failed == 0 else "WARNING",
        "web_fetch",
        f"Web Fetch batch finished: total={len(clean_urls)}, ok={succeeded}, failed={failed}",
        event_code="wf_batch_done",
        event_params={"total": len(clean_urls), "ok": succeeded, "failed": failed},
    )
    return {
        "ok": succeeded > 0 or len(clean_urls) == 0,
        "status": status,
        "total": len(clean_urls),
        "succeeded": succeeded,
        "failed": failed,
        "items": items,
        "message_code": "wf_batch_done",
        "message_params": {"total": len(clean_urls), "ok": succeeded, "failed": failed},
    }
