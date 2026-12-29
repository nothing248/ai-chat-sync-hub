"""Netscape bookmark HTML parser, conservative URL canonicalization, liveness prober & import queue."""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn
from app.logging_util import log_event
from app.platforms.web_fetch import (
    _read_accounts_raw,
    _safe_slug,
    _short_hash,
    _url_cid,
    ensure_default_webfetch_account,
    fetch_url_with_fallback,
    load_sync_settings,
)

# Conservative list of marketing/tracking query parameters safe to drop.
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAM_EXACT = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "yclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "mkt_tok",
    "spm",
    "ref_src",
    "ref_url",
    "vero_id",
    "vero_conv",
    "rb_clickid",
    "wickedid",
    "s_kwcid",
}

_PROBE_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_HEAD_FALLBACK_STATUSES = {400, 403, 405, 406, 409, 415, 429, 500, 501, 503, 505}
_BLOCKED_STATUSES = {401, 403, 407, 429, 451}

_BLOCK_TITLE_PATTERNS = [
    re.compile(r"just a moment", re.I),
    re.compile(r"verify you are human", re.I),
    re.compile(r"attention required.*cloudflare", re.I),
    re.compile(r"access denied", re.I),
    re.compile(r"enable javascript and cookies", re.I),
    re.compile(r"checking your browser", re.I),
    re.compile(r"security check", re.I),
    re.compile(r"bot verification", re.I),
    re.compile(r"\bcaptcha\b", re.I),
    re.compile(r"^(sign in|log in|login)\b", re.I),
    re.compile(r"^(登录|请登录|账号登录|身份验证)", re.I),
]

_LOGIN_PATH_RE = re.compile(
    r"/(login|signin|sign-in|log-in|auth/login|sso/login|accounts/login|passport|oauth/authorize)(\b|/|\?|$)",
    re.I,
)

_TITLE_SEP_RE = re.compile(r"\s+[\-|—–·|•/]+\s+")
_WORD_RE = re.compile(r"[a-z0-9]{2,}|[\u4e00-\u9fff]", re.I)

_ACTIVE_PROBE_TASKS: dict[str, asyncio.Task[None]] = {}
_STOP_EVENTS: dict[str, asyncio.Event] = {}
_ACTIVE_FETCH_TASKS: dict[str, asyncio.Task[None]] = {}
_FETCH_STOP_EVENTS: dict[str, asyncio.Event] = {}

_PROBE_BATCH_SIZE = 30
_MAX_RANGE_BYTES = 65536


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_add_date(raw: str | None) -> tuple[str, str]:
    s = (raw or "").strip()
    if not s or not s.isdigit():
        return "", ""
    try:
        ts = int(s)
        # Some exporters use microseconds/milliseconds
        if ts > 10**14:
            ts //= 10**6
        elif ts > 10**11:
            ts //= 10**3
        if ts <= 0 or ts > 4102444800:  # 2100-01-01
            return "", ""
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return dt.strftime("%Y-%m-%d"), str(dt.year)
    except Exception:
        return "", ""


def _extract_domain(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def canonicalize_url(url: str) -> str:
    """Conservatively canonicalize an HTTP(S) URL for deduplication.

    Rules:
    - Lowercase scheme and hostname; strip default ports (:80 / :443).
    - Keep SPA hash-route fragments starting with '#/' intact; drop plain anchor fragments (e.g. '#section').
    - Drop only common tracking query params (utm_*, fbclid, gclid, spm, etc.).
    - Sort remaining query params stably.
    - Strip trailing slash on non-root paths; keep '/' for root path.
    """
    raw = (url or "").strip()
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return raw

    hostname = (parts.hostname or "").lower()
    if not hostname:
        return raw

    # Strip default port
    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    if ":" in hostname and not hostname.startswith("["):
        netloc = f"[{hostname}]"
    else:
        netloc = hostname
    if port is not None:
        netloc = f"{netloc}:{port}"

    # Preserve SPA hash routes (#/...) to avoid collapsing distinct pages
    fragment = parts.fragment if parts.fragment.startswith("/") else ""

    path = parts.path or "/"
    if not fragment and len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    # Filter tracking query parameters conservatively
    kept_params: list[tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        kl = k.lower()
        if any(kl.startswith(p) for p in _TRACKING_PARAM_PREFIXES):
            continue
        if kl in _TRACKING_PARAM_EXACT:
            continue
        kept_params.append((k, v))
    kept_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urlencode(kept_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, fragment))


def _is_meaningful_redirect(orig_url: str, final_url: str) -> bool:
    """Return True if final_url meaningfully differs from orig_url beyond scheme/trailing slash."""
    c_orig = canonicalize_url(orig_url)
    c_final = canonicalize_url(final_url)
    if c_orig == c_final:
        return False
    # Ignore pure http -> https upgrade on same host+path+query
    p1 = urlsplit(c_orig)
    p2 = urlsplit(c_final)
    if p1.scheme == "http" and p2.scheme == "https":
        if (p1.netloc, p1.path, p1.query) == (p2.netloc, p2.path, p2.query):
            return False
    return True


def _normalize_title_tokens(title: str) -> set[str]:
    cleaned = html.unescape(title or "").strip().lower()
    if not cleaned:
        return set()
    # Drop trailing site brand after common separators when there is a longer main segment
    segs = _TITLE_SEP_RE.split(cleaned)
    if len(segs) >= 2 and len(segs[0]) >= 4:
        cleaned = " ".join(segs[:-1])
    return set(_WORD_RE.findall(cleaned))


def detect_title_drift(bookmark_title: str, page_title: str) -> bool:
    """Flag obvious mismatch between saved bookmark title and live page <title>."""
    bt = re.sub(r"\s+", " ", html.unescape(bookmark_title or "")).strip()
    pt = re.sub(r"\s+", " ", html.unescape(page_title or "")).strip()
    if len(bt) < 4 or len(pt) < 4:
        return False
    bl = bt.lower()
    pl = pt.lower()
    if bl in pl or pl in bl:
        return False
    # Compare main segment too
    b_main = _TITLE_SEP_RE.split(bl)[0].strip()
    p_main = _TITLE_SEP_RE.split(pl)[0].strip()
    if len(b_main) >= 4 and (b_main in pl or p_main in bl):
        return False
    t_b = _normalize_title_tokens(bt)
    t_p = _normalize_title_tokens(pt)
    if not t_b or not t_p:
        return False
    overlap = len(t_b & t_p)
    union = len(t_b | t_p)
    jaccard = overlap / union if union else 0.0
    containment = overlap / min(len(t_b), len(t_p))
    return jaccard < 0.2 and containment < 0.35


class _NetscapeBookmarkParser(HTMLParser):
    """Robust Netscape Bookmark HTML parser handling nested folders and '>' inside attrs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.folder_stack: list[str] = []
        self._pending_folder: str | None = None
        self._in_h3 = False
        self._h3_parts: list[str] = []
        self._in_a = False
        self._a_attrs: dict[str, str] = {}
        self._a_parts: list[str] = []
        self.raw_items: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "dl":
            if self._pending_folder is not None:
                self.folder_stack.append(self._pending_folder)
                self._pending_folder = None
            else:
                self.folder_stack.append("")
        elif t == "h3":
            self._in_h3 = True
            self._h3_parts = []
        elif t == "a":
            self._in_a = True
            self._a_attrs = {k.lower(): (v or "") for k, v in attrs}
            self._a_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "h3" and self._in_h3:
            self._in_h3 = False
            name = re.sub(r"\s+", " ", "".join(self._h3_parts)).strip()
            self._pending_folder = name
        elif t == "a" and self._in_a:
            self._in_a = False
            title = re.sub(r"\s+", " ", "".join(self._a_parts)).strip()
            href = (self._a_attrs.get("href") or "").strip()
            add_date_raw = self._a_attrs.get("add_date") or ""
            folder_parts = [p for p in self.folder_stack if p]
            self.raw_items.append(
                {
                    "href": href,
                    "title": title,
                    "folder": " / ".join(folder_parts),
                    "add_date_raw": add_date_raw,
                }
            )
            self._a_attrs = {}
            self._a_parts = []
        elif t == "dl":
            if self.folder_stack:
                self.folder_stack.pop()

    def handle_data(self, data: str) -> None:
        if self._in_h3:
            self._h3_parts.append(data)
        elif self._in_a:
            self._a_parts.append(data)


def parse_netscape_bookmarks(raw_html: str) -> dict[str, Any]:
    """Parse Netscape bookmark HTML into structured items with skipped non-HTTP counts."""
    parser = _NetscapeBookmarkParser()
    parser.feed(raw_html or "")
    parser.close()

    total_raw = len(parser.raw_items)
    skipped_non_http = 0
    skipped_reasons: dict[str, int] = {}
    valid_items: list[dict[str, Any]] = []

    for row in parser.raw_items:
        href = (row["href"] or "").strip()
        if not href:
            skipped_non_http += 1
            skipped_reasons["empty"] = skipped_reasons.get("empty", 0) + 1
            continue
        try:
            scheme = (urlsplit(href).scheme or "").lower()
        except Exception:
            scheme = "invalid"
        if scheme not in ("http", "https"):
            skipped_non_http += 1
            key = scheme or "unknown"
            skipped_reasons[key] = skipped_reasons.get(key, 0) + 1
            continue
        try:
            netloc = urlsplit(href).netloc
        except Exception:
            netloc = ""
        if not netloc:
            skipped_non_http += 1
            skipped_reasons["invalid"] = skipped_reasons.get("invalid", 0) + 1
            continue

        add_date, add_year = _parse_add_date(row.get("add_date_raw"))
        canonical = canonicalize_url(href)
        title = row["title"] or _extract_domain(href) or href[:120]
        valid_items.append(
            {
                "url": href,
                "canonical_url": canonical,
                "cid": _url_cid(canonical),
                "title": title[:300],
                "domain": _extract_domain(canonical),
                "folder": (row.get("folder") or "").strip()[:300],
                "add_date": add_date,
                "add_year": add_year,
            }
        )

    return {
        "total_raw": total_raw,
        "skipped_non_http": skipped_non_http,
        "skipped_reasons": skipped_reasons,
        "items": valid_items,
    }


def _load_existing_webfetch_cids() -> set[str]:
    """Return canonical CIDs and raw URL hashes already stored under platform='web_fetch'."""
    existing: set[str] = set()
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT cid, extra_meta FROM conversations
               WHERE platform = 'web_fetch' AND (deleted_at IS NULL OR deleted_at = '')"""
        ).fetchall()
    for r in rows:
        cid = str(r["cid"] or "")
        if cid:
            existing.add(cid)
        raw_meta = r["extra_meta"] or ""
        if raw_meta:
            try:
                m = json.loads(raw_meta)
                if isinstance(m, dict):
                    u = str(m.get("url") or "").strip()
                    if u:
                        existing.add(_url_cid(canonicalize_url(u)))
                        existing.add(_url_cid(u))
                    cu = str(m.get("canonical_url") or "").strip()
                    if cu:
                        existing.add(_url_cid(cu))
            except Exception:
                pass
    return existing


def create_import_job(
    raw_html: str,
    *,
    filename: str = "bookmarks.html",
    concurrency: int = 10,
    timeout_seconds: int = 8,
) -> dict[str, Any]:
    """Parse uploaded bookmark HTML, deduplicate within file and against DB, and persist job."""
    parsed = parse_netscape_bookmarks(raw_html)
    existing_cids = _load_existing_webfetch_cids()

    seen_in_file: set[str] = set()
    unique_items: list[dict[str, Any]] = []
    file_duplicates = 0
    existing_duplicates = 0
    new_count = 0

    for item in parsed["items"]:
        cu = item["canonical_url"]
        if cu in seen_in_file:
            file_duplicates += 1
            continue
        seen_in_file.add(cu)
        is_existing = (item["cid"] in existing_cids) or (_url_cid(item["url"]) in existing_cids)
        if is_existing:
            existing_duplicates += 1
        else:
            new_count += 1
        item["is_existing"] = 1 if is_existing else 0
        unique_items.append(item)

    job_id = f"bm_{uuid.uuid4().hex[:12]}"
    now_ts = _utc_now()
    safe_conc = max(1, min(int(concurrency or 10), 30))
    safe_timeout = max(2, min(int(timeout_seconds or 8), 30))
    stats = {
        "total": len(unique_items),
        "pending": len(unique_items),
        "alive": 0,
        "redirect": 0,
        "blocked": 0,
        "dead": 0,
        "title_drift": 0,
    }

    with get_conn() as conn:
        conn.execute(
            """INSERT INTO bookmark_import_jobs
               (id, filename, status, total_raw, skipped_non_http, skipped_reasons_json,
                unique_count, file_duplicates, existing_duplicates, new_count, probed_count,
                concurrency, timeout_seconds, stats_json, created_at, updated_at)
               VALUES (?, ?, 'parsed', ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)""",
            (
                job_id,
                (filename or "bookmarks.html")[:200],
                parsed["total_raw"],
                parsed["skipped_non_http"],
                json.dumps(parsed["skipped_reasons"], ensure_ascii=False),
                len(unique_items),
                file_duplicates,
                existing_duplicates,
                new_count,
                safe_conc,
                safe_timeout,
                json.dumps(stats, ensure_ascii=False),
                now_ts,
                now_ts,
            ),
        )
        conn.executemany(
            """INSERT INTO bookmark_import_items
               (job_id, url, canonical_url, cid, title, domain, folder, add_date, add_year,
                is_existing, probe_status, selected)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0)""",
            [
                (
                    job_id,
                    it["url"],
                    it["canonical_url"],
                    it["cid"],
                    it["title"],
                    it["domain"],
                    it["folder"],
                    it["add_date"],
                    it["add_year"],
                    it["is_existing"],
                )
                for it in unique_items
            ],
        )

    log_event(
        "INFO",
        "bookmarks",
        f"Bookmark file parsed: job={job_id}, raw={parsed['total_raw']}, skipped={parsed['skipped_non_http']}, "
        f"unique={len(unique_items)}, file_dup={file_duplicates}, existing={existing_duplicates}, new={new_count}",
        event_code="bm_parsed",
        event_params={
            "job_id": job_id,
            "raw": parsed["total_raw"],
            "skipped": parsed["skipped_non_http"],
            "unique": len(unique_items),
            "file_dup": file_duplicates,
            "existing": existing_duplicates,
            "new": new_count,
        },
    )
    return get_job_detail(job_id)


def _compute_job_stats(conn, job_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT probe_status, COUNT(*) AS cnt FROM bookmark_import_items WHERE job_id = ? GROUP BY probe_status",
        (job_id,),
    ).fetchall()
    counts = {"pending": 0, "alive": 0, "redirect": 0, "blocked": 0, "dead": 0}
    total = 0
    for r in rows:
        st = str(r["probe_status"] or "pending")
        c = int(r["cnt"] or 0)
        total += c
        if st in counts:
            counts[st] = c
    drift = conn.execute(
        "SELECT COUNT(*) FROM bookmark_import_items WHERE job_id = ? AND title_drift = 1",
        (job_id,),
    ).fetchone()[0]
    counts["total"] = total
    counts["title_drift"] = int(drift or 0)
    return counts


def _extract_html_title(raw_bytes: bytes, content_type: str = "") -> str:
    if not raw_bytes:
        return ""
    ct = (content_type or "").lower()
    if ct and ("html" not in ct and "xml" not in ct and "text/" not in ct):
        return ""
    charset = "utf-8"
    m_cs = re.search(r"charset=([a-zA-Z0-9_\-]+)", ct)
    if m_cs:
        charset = m_cs.group(1)
    try:
        text = raw_bytes.decode(charset, errors="replace")
    except LookupError:
        text = raw_bytes.decode("utf-8", errors="replace")
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    if not m:
        return ""
    title = html.unescape(m.group(1))
    return re.sub(r"\s+", " ", title).strip()[:300]


def _is_blocked_page(http_status: int | None, final_url: str, orig_url: str, page_title: str) -> bool:
    if http_status in _BLOCKED_STATUSES:
        return True
    if http_status == 503 and page_title:
        for pat in _BLOCK_TITLE_PATTERNS:
            if pat.search(page_title):
                return True
    if page_title:
        for pat in _BLOCK_TITLE_PATTERNS:
            if pat.search(page_title):
                return True
    if final_url:
        orig_is_login = bool(_LOGIN_PATH_RE.search(orig_url))
        final_is_login = bool(_LOGIN_PATH_RE.search(final_url))
        if final_is_login and not orig_is_login:
            return True
    return False


def classify_probe_result(
    orig_url: str,
    bookmark_title: str,
    *,
    http_status: int | None,
    final_url: str = "",
    page_title: str = "",
    error: str = "",
) -> dict[str, Any]:
    """Classify a single URL probe result into mutually exclusive status + title_drift flag."""
    resolved_final = (final_url or orig_url or "").strip()

    if error and http_status is None:
        return {
            "probe_status": "dead",
            "probe_http_status": None,
            "final_url": resolved_final,
            "page_title": "",
            "title_drift": False,
            "probe_error": error[:180],
        }

    if _is_blocked_page(http_status, resolved_final, orig_url, page_title):
        return {
            "probe_status": "blocked",
            "probe_http_status": http_status,
            "final_url": resolved_final,
            "page_title": page_title[:300],
            "title_drift": False,
            "probe_error": error[:180] if error else "",
        }

    if http_status is None or http_status >= 400:
        return {
            "probe_status": "dead",
            "probe_http_status": http_status,
            "final_url": resolved_final,
            "page_title": page_title[:300],
            "title_drift": False,
            "probe_error": error[:180] if error else f"HTTP {http_status}",
        }

    # 2xx (or unexpected 3xx not followed)
    drift = detect_title_drift(bookmark_title, page_title) if page_title else False
    if _is_meaningful_redirect(orig_url, resolved_final):
        status = "redirect"
    else:
        status = "alive"

    return {
        "probe_status": status,
        "probe_http_status": http_status,
        "final_url": resolved_final,
        "page_title": page_title[:300],
        "title_drift": drift,
        "probe_error": "",
    }


async def _range_get_title(client: httpx.AsyncClient, url: str) -> tuple[int | None, str, str, str]:
    """Perform a small Range GET (<= 64KB) to obtain status, final URL, and <title>."""
    headers = {
        "User-Agent": _PROBE_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
        "Range": f"bytes=0-{_MAX_RANGE_BYTES - 1}",
    }
    async with client.stream("GET", url, headers=headers) as resp:
        status = int(resp.status_code)
        final_url = str(resp.url)
        ct = resp.headers.get("content-type", "")
        buf = bytearray()
        if "html" in ct.lower() or "xml" in ct.lower() or not ct:
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) >= _MAX_RANGE_BYTES:
                    break
                if b"</title>" in buf.lower() and len(buf) >= 2048:
                    break
        title = _extract_html_title(bytes(buf), ct)
        return status, final_url, title, ""


async def probe_single_url(
    url: str,
    bookmark_title: str = "",
    *,
    client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 8.0,
) -> dict[str, Any]:
    """Probe a single URL using HEAD first, falling back to small Range GET when needed."""
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=True,
            max_redirects=6,
            verify=False,
        )
    assert client is not None
    now_ts = _utc_now()
    try:
        http_status: int | None = None
        final_url = url
        page_title = ""
        error = ""
        need_get = False

        try:
            r = await client.head(
                url,
                headers={"User-Agent": _PROBE_USER_AGENT, "Accept": "*/*"},
            )
            http_status = int(r.status_code)
            final_url = str(r.url)
            ct = (r.headers.get("content-type") or "").lower()
            if http_status in _HEAD_FALLBACK_STATUSES:
                need_get = True
            elif 200 <= http_status < 300 and (not ct or "html" in ct or "xml" in ct):
                # Lightweight Range GET solely to inspect <title> for drift / soft-block detection
                need_get = True
        except httpx.TimeoutException:
            error = "head_timeout"
            need_get = False
        except Exception as exc:
            error = type(exc).__name__
            need_get = True

        if need_get:
            target = final_url if (http_status and 200 <= http_status < 300) else url
            try:
                g_status, g_final, g_title, _ = await _range_get_title(client, target)
                # Normalize 206 Partial Content to 200 semantics (2xx)
                http_status = 200 if g_status == 206 else g_status
                final_url = g_final or final_url
                page_title = g_title
                error = ""
            except httpx.TimeoutException:
                if http_status is None:
                    error = "timeout"
            except Exception as exc:
                if http_status is None:
                    error = f"{type(exc).__name__}: {str(exc)[:80]}"

        res = classify_probe_result(
            url,
            bookmark_title,
            http_status=http_status,
            final_url=final_url,
            page_title=page_title,
            error=error,
        )
        res["probe_checked_at"] = now_ts
        return res
    finally:
        if owns_client:
            await client.aclose()


async def _run_probe_job(job_id: str, concurrency: int, timeout_seconds: int) -> None:
    stop_event = _STOP_EVENTS.setdefault(job_id, asyncio.Event())
    sem = asyncio.Semaphore(max(1, min(concurrency, 30)))
    limits = httpx.Limits(max_connections=max(20, concurrency * 2), max_keepalive_connections=concurrency)

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout_seconds)),
            follow_redirects=True,
            max_redirects=6,
            verify=False,
            limits=limits,
        ) as client:
            while not stop_event.is_set():
                with get_conn() as conn:
                    rows = conn.execute(
                        """SELECT id, url, title, is_existing FROM bookmark_import_items
                           WHERE job_id = ? AND probe_status = 'pending'
                           ORDER BY id ASC LIMIT ?""",
                        (job_id, _PROBE_BATCH_SIZE),
                    ).fetchall()
                if not rows:
                    break

                async def _worker(row) -> tuple[int, int, dict[str, Any]]:
                    async with sem:
                        if stop_event.is_set():
                            return int(row["id"]), int(row["is_existing"]), {}
                        res = await probe_single_url(
                            str(row["url"]),
                            str(row["title"] or ""),
                            client=client,
                            timeout_seconds=float(timeout_seconds),
                        )
                        return int(row["id"]), int(row["is_existing"]), res

                results = await asyncio.gather(*[_worker(r) for r in rows])
                now_ts = _utc_now()
                updates = []
                for item_id, is_existing, res in results:
                    if not res:
                        continue
                    # Default selection: alive & redirect (and not already existing)
                    default_sel = 1 if (not is_existing and res["probe_status"] in ("alive", "redirect")) else 0
                    updates.append(
                        (
                            res["probe_status"],
                            res["probe_http_status"],
                            res["final_url"],
                            res["page_title"],
                            1 if res["title_drift"] else 0,
                            res["probe_error"],
                            res["probe_checked_at"],
                            default_sel,
                            item_id,
                        )
                    )
                if updates:
                    with get_conn() as conn:
                        conn.executemany(
                            """UPDATE bookmark_import_items
                               SET probe_status=?, probe_http_status=?, final_url=?, page_title=?,
                                   title_drift=?, probe_error=?, probe_checked_at=?, selected=?
                               WHERE id=?""",
                            updates,
                        )
                        stats = _compute_job_stats(conn, job_id)
                        probed = stats["total"] - stats["pending"]
                        conn.execute(
                            """UPDATE bookmark_import_jobs
                               SET probed_count=?, stats_json=?, updated_at=?
                               WHERE id=?""",
                            (probed, json.dumps(stats, ensure_ascii=False), now_ts, job_id),
                        )

        final_status = "stopped" if stop_event.is_set() else "probed"
        now_ts = _utc_now()
        with get_conn() as conn:
            stats = _compute_job_stats(conn, job_id)
            probed = stats["total"] - stats["pending"]
            conn.execute(
                """UPDATE bookmark_import_jobs
                   SET status=?, probed_count=?, stats_json=?, updated_at=?, finished_at=?
                   WHERE id=?""",
                (final_status, probed, json.dumps(stats, ensure_ascii=False), now_ts, now_ts, job_id),
            )
        log_event(
            "INFO",
            "bookmarks",
            f"Bookmark probe {final_status}: job={job_id}, probed={probed}/{stats['total']}, "
            f"alive={stats['alive']}, redirect={stats['redirect']}, blocked={stats['blocked']}, "
            f"dead={stats['dead']}, drift={stats['title_drift']}",
            event_code="bm_probe_done" if final_status == "probed" else "bm_probe_stopped",
            event_params={
                "job_id": job_id,
                "probed": probed,
                "total": stats["total"],
                "alive": stats["alive"],
                "redirect": stats["redirect"],
                "blocked": stats["blocked"],
                "dead": stats["dead"],
                "drift": stats["title_drift"],
            },
        )
    except Exception as exc:
        now_ts = _utc_now()
        with get_conn() as conn:
            conn.execute(
                "UPDATE bookmark_import_jobs SET status='error', error_message=?, updated_at=?, finished_at=? WHERE id=?",
                (str(exc)[:300], now_ts, now_ts, job_id),
            )
        log_event(
            "ERROR",
            "bookmarks",
            f"Bookmark probe failed: job={job_id}, error={str(exc)[:200]}",
            event_code="bm_probe_error",
            event_params={"job_id": job_id, "error": str(exc)[:120]},
        )
    finally:
        _ACTIVE_PROBE_TASKS.pop(job_id, None)
        _STOP_EVENTS.pop(job_id, None)


def start_probe_job(job_id: str, *, concurrency: int | None = None, timeout_seconds: int | None = None) -> dict[str, Any]:
    """Start (or resume remaining pending items of) a full probe job asynchronously."""
    with get_conn() as conn:
        job = conn.execute("SELECT * FROM bookmark_import_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise LookupError("bm_job_not_found")
        conc = max(1, min(int(concurrency if concurrency is not None else job["concurrency"] or 10), 30))
        tout = max(2, min(int(timeout_seconds if timeout_seconds is not None else job["timeout_seconds"] or 8), 30))
        if job_id in _ACTIVE_PROBE_TASKS and not _ACTIVE_PROBE_TASKS[job_id].done():
            return get_job_detail(job_id)
        now_ts = _utc_now()
        conn.execute(
            """UPDATE bookmark_import_jobs
               SET status='probing', concurrency=?, timeout_seconds=?, error_message='', updated_at=?, finished_at=''
               WHERE id=?""",
            (conc, tout, now_ts, job_id),
        )

    stop_ev = asyncio.Event()
    _STOP_EVENTS[job_id] = stop_ev
    task = asyncio.create_task(_run_probe_job(job_id, conc, tout))
    _ACTIVE_PROBE_TASKS[job_id] = task
    log_event(
        "INFO",
        "bookmarks",
        f"Bookmark probe started: job={job_id}, concurrency={conc}, timeout={tout}",
        event_code="bm_probe_started",
        event_params={"job_id": job_id, "concurrency": conc, "timeout": tout},
    )
    return get_job_detail(job_id)


def stop_job(job_id: str) -> dict[str, Any]:
    """Request stop (not pause) for an active probe or fetch job."""
    stopped = False
    if job_id in _STOP_EVENTS:
        _STOP_EVENTS[job_id].set()
        stopped = True
    if job_id in _FETCH_STOP_EVENTS:
        _FETCH_STOP_EVENTS[job_id].set()
        stopped = True
    now_ts = _utc_now()
    with get_conn() as conn:
        job = conn.execute("SELECT status, fetch_status FROM bookmark_import_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise LookupError("bm_job_not_found")
        if job["status"] == "probing" and job_id not in _ACTIVE_PROBE_TASKS:
            conn.execute(
                "UPDATE bookmark_import_jobs SET status='stopped', updated_at=?, finished_at=? WHERE id=?",
                (now_ts, now_ts, job_id),
            )
            stopped = True
        if job["fetch_status"] == "running" and job_id not in _ACTIVE_FETCH_TASKS:
            conn.execute(
                "UPDATE bookmark_import_jobs SET fetch_status='stopped', updated_at=?, finished_at=? WHERE id=?",
                (now_ts, now_ts, job_id),
            )
            stopped = True
    if stopped:
        log_event(
            "INFO",
            "bookmarks",
            f"Bookmark job stop requested: job={job_id}",
            event_code="bm_stop_requested",
            event_params={"job_id": job_id},
        )
    return get_job_detail(job_id)


def get_job_detail(job_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM bookmark_import_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise LookupError("bm_job_not_found")
        stats = _compute_job_stats(conn, job_id)
        folder_rows = conn.execute(
            """SELECT folder, COUNT(*) AS cnt,
                      SUM(CASE WHEN probe_status IN ('alive','redirect') AND is_existing = 0 THEN 1 ELSE 0 END) AS recommended
               FROM bookmark_import_items
               WHERE job_id = ?
               GROUP BY folder
               ORDER BY cnt DESC, folder ASC""",
            (job_id,),
        ).fetchall()

    d = dict(row)
    # Reconcile stale "probing"/"running" status after process restart
    if d["status"] == "probing" and job_id not in _ACTIVE_PROBE_TASKS:
        d["status"] = "stopped"
    if d["fetch_status"] == "running" and job_id not in _ACTIVE_FETCH_TASKS:
        d["fetch_status"] = "stopped"
    d["stats"] = stats
    d["skipped_reasons"] = json.loads(d.pop("skipped_reasons_json", "{}") or "{}")
    d.pop("stats_json", None)
    d["folders"] = [
        {"folder": str(r["folder"] or ""), "count": int(r["cnt"] or 0), "recommended": int(r["recommended"] or 0)}
        for r in folder_rows
    ]
    d["is_active"] = (job_id in _ACTIVE_PROBE_TASKS) or (job_id in _ACTIVE_FETCH_TASKS)
    return d


def get_latest_job() -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM bookmark_import_jobs ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return get_job_detail(str(row["id"]))


def list_job_items(
    job_id: str,
    *,
    status: str | None = None,
    drift: bool | None = None,
    folder: str | None = None,
    keyword: str | None = None,
    existing: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    where = ["job_id = ?"]
    params: list[Any] = [job_id]

    if status in ("pending", "alive", "redirect", "blocked", "dead"):
        where.append("probe_status = ?")
        params.append(status)
    if drift is True:
        where.append("title_drift = 1")
    if folder is not None and folder != "__ALL__":
        where.append("folder = ?")
        params.append(folder)
    if existing == "new":
        where.append("is_existing = 0")
    elif existing == "existing":
        where.append("is_existing = 1")
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        where.append("(title LIKE ? OR url LIKE ? OR domain LIKE ? OR folder LIKE ? OR page_title LIKE ?)")
        params.extend([kw, kw, kw, kw, kw])

    where_sql = " AND ".join(where)
    safe_limit = max(1, min(int(limit or 100), 500))
    safe_offset = max(0, int(offset or 0))

    with get_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM bookmark_import_items WHERE {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"""SELECT * FROM bookmark_import_items
                WHERE {where_sql}
                ORDER BY id ASC
                LIMIT ? OFFSET ?""",
            [*params, safe_limit, safe_offset],
        ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        d["is_existing"] = bool(d["is_existing"])
        d["title_drift"] = bool(d["title_drift"])
        d["selected"] = bool(d["selected"])
        items.append(d)
    return {
        "total": int(total),
        "limit": safe_limit,
        "offset": safe_offset,
        "has_more": (safe_offset + len(items)) < int(total),
        "items": items,
    }


def list_job_item_ids_for_selection(job_id: str, *, mode: str = "recommended") -> list[int]:
    """Helper for UI bulk select-all across pages."""
    with get_conn() as conn:
        if mode == "recommended":
            rows = conn.execute(
                """SELECT id FROM bookmark_import_items
                   WHERE job_id = ? AND is_existing = 0 AND probe_status IN ('alive', 'redirect')""",
                (job_id,),
            ).fetchall()
        elif mode == "all_new":
            rows = conn.execute(
                "SELECT id FROM bookmark_import_items WHERE job_id = ? AND is_existing = 0",
                (job_id,),
            ).fetchall()
        else:
            rows = []
    return [int(r["id"]) for r in rows]


def _persist_bookmark_metadata(host_account_id: int, host_account_name: str, item: dict[str, Any]) -> str:
    """Save bookmark metadata (without full page content) as a searchable Markdown stub."""
    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    out_dir = storage_root / "web_fetch" / _safe_slug(host_account_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    url = str(item["url"])
    canonical_url = str(item["canonical_url"])
    title = str(item.get("title") or url)
    folder = str(item.get("folder") or "")
    add_date = str(item.get("add_date") or "")
    add_year = str(item.get("add_year") or "")
    probe_status = str(item.get("probe_status") or "pending")
    probe_http_status = item.get("probe_http_status")
    final_url = str(item.get("final_url") or url)
    page_title = str(item.get("page_title") or "")
    title_drift = bool(item.get("title_drift"))
    probe_checked_at = str(item.get("probe_checked_at") or "")
    probe_error = str(item.get("probe_error") or "")

    now_ts = _utc_now()
    conv_date = add_date or now_ts[:10]
    cid = str(item.get("cid") or _url_cid(canonical_url))

    lines = [
        "---",
        "platform: web_fetch",
        "source: bookmark",
        "bookmark_only: true",
        f"url: {url}",
        f"canonical_url: {canonical_url}",
        f"title: {title}",
        f"folder: {folder}",
        f"bookmark_year: {add_year}",
        f"probe_status: {probe_status}",
        f"probe_http_status: {probe_http_status if probe_http_status is not None else ''}",
        f"final_url: {final_url}",
        f"title_drift: {'true' if title_drift else 'false'}",
        f"probe_checked_at: {probe_checked_at}",
        "---",
        "",
        f"# {title}",
        "",
        f"- **Source URL**: [{url}]({url})",
    ]
    if final_url and final_url != url:
        lines.append(f"- **Final URL**: [{final_url}]({final_url})")
    if folder:
        lines.append(f"- **Folder**: `{folder}`")
    if add_date or add_year:
        lines.append(f"- **Bookmarked**: {add_date or add_year}")
    lines.append(f"- **Probe Status**: `{probe_status}` ({probe_http_status if probe_http_status is not None else probe_error or 'n/a'})")
    if page_title:
        lines.append(f"- **Live Page Title**: {page_title}")
    if probe_checked_at:
        lines.append(f"- **Last Checked**: {probe_checked_at}")
    lines.extend(["", "_Bookmark metadata only (not fetched)._", ""])

    fname = f"{conv_date}_{_safe_slug(title)}_{_short_hash(canonical_url)}.md"
    fpath = out_dir / fname
    fpath.write_text("\n".join(lines), encoding="utf-8")

    meta = {
        "source": "bookmark",
        "bookmark_only": True,
        "url": url,
        "canonical_url": canonical_url,
        "folder": folder,
        "bookmark_add_date": add_date,
        "bookmark_year": add_year,
        "probe_status": probe_status,
        "probe_http_status": probe_http_status,
        "final_url": final_url,
        "page_title": page_title,
        "title_drift": title_drift,
        "probe_error": probe_error,
        "probe_checked_at": probe_checked_at,
        "has_model_reply": False,
    }
    remote_ts = datetime.now(timezone.utc).timestamp()

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM conversations WHERE account_id = ? AND platform = 'web_fetch' AND cid = ?",
            (host_account_id, cid),
        ).fetchone()
        if existing:
            # Do not overwrite already-fetched full content with metadata stub
            return str(fpath)
        conn.execute(
            """INSERT INTO conversations
               (platform, account_id, cid, title, is_pinned, remote_timestamp, conv_date,
                file_path, turn_count, change_status, extra_meta, first_synced_at, last_synced_at, deleted_at)
               VALUES ('web_fetch', ?, ?, ?, 0, ?, ?, ?, 0, 'new', ?, ?, ?, '')""",
            (host_account_id, cid, title, remote_ts, conv_date, str(fpath), json.dumps(meta, ensure_ascii=False), now_ts, now_ts),
        )
    return str(fpath)


def _persist_fetched_bookmark_page(host_account_id: int, host_account_name: str, item: dict[str, Any], result: dict[str, Any]) -> str:
    """Persist a successfully fetched bookmark page with folder & probe metadata preserved."""
    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    out_dir = storage_root / "web_fetch" / _safe_slug(host_account_name)
    out_dir.mkdir(parents=True, exist_ok=True)

    url = str(item["url"])
    canonical_url = str(item["canonical_url"])
    title = str(result.get("title") or item.get("title") or url)
    provider = str(result.get("provider") or "unknown")
    acc_name = str(result.get("account_name") or provider)
    body_md = str(result.get("markdown") or "")
    folder = str(item.get("folder") or "")
    add_date = str(item.get("add_date") or "")
    add_year = str(item.get("add_year") or "")
    probe_status = str(item.get("probe_status") or "alive")
    probe_http_status = item.get("probe_http_status")
    final_url = str(item.get("final_url") or url)
    page_title = str(item.get("page_title") or "")
    title_drift = bool(item.get("title_drift"))
    probe_checked_at = str(item.get("probe_checked_at") or "")
    now_ts = _utc_now()
    conv_date = now_ts[:10]
    cid = str(item.get("cid") or _url_cid(canonical_url))

    fm = [
        "---",
        "platform: web_fetch",
        "source: bookmark",
        "bookmark_only: false",
        f"url: {url}",
        f"canonical_url: {canonical_url}",
        f"account_name: {acc_name}",
        f"provider: {provider}",
        f"title: {title}",
        f"folder: {folder}",
        f"bookmark_year: {add_year}",
        f"probe_status: {probe_status}",
        f"final_url: {final_url}",
        f"chars: {len(body_md)}",
        f"fetched_at: {now_ts}",
        "---",
        "",
        f"# {title}",
        "",
        f"- **Source URL**: [{url}]({url})",
        f"- **Fetched Via**: `{acc_name}` ({provider})",
    ]
    if folder:
        fm.append(f"- **Folder**: `{folder}`")
    if add_date or add_year:
        fm.append(f"- **Bookmarked**: {add_date or add_year}")
    fm.extend([f"- **Fetched At**: {now_ts}", "", body_md, ""])

    fname = f"{conv_date}_{_safe_slug(title)}_{_short_hash(canonical_url)}.md"
    fpath = out_dir / fname
    fpath.write_text("\n".join(fm), encoding="utf-8")

    meta = {
        "source": "bookmark",
        "bookmark_only": False,
        "url": url,
        "canonical_url": canonical_url,
        "account_id": result.get("account_id") or "",
        "account_name": acc_name,
        "provider": provider,
        "chars": len(body_md),
        "attempts": result.get("attempts") or [],
        "folder": folder,
        "bookmark_add_date": add_date,
        "bookmark_year": add_year,
        "probe_status": probe_status,
        "probe_http_status": probe_http_status,
        "final_url": final_url,
        "page_title": page_title,
        "title_drift": title_drift,
        "probe_checked_at": probe_checked_at,
        "has_model_reply": True,
    }
    remote_ts = datetime.now(timezone.utc).timestamp()

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM conversations WHERE account_id = ? AND platform = 'web_fetch' AND cid = ?",
            (host_account_id, cid),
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
                (host_account_id, cid, title, remote_ts, conv_date, str(fpath), json.dumps(meta, ensure_ascii=False), now_ts, now_ts),
            )
    return str(fpath)


async def _run_commit_fetch_job(job_id: str, selected_ids: list[int], host_acc_id: int, host_acc_name: str) -> None:
    stop_ev = _FETCH_STOP_EVENTS.setdefault(job_id, asyncio.Event())
    enabled_accounts = [a for a in _read_accounts_raw() if bool(a.get("enabled", True))]
    sync_cfg = load_sync_settings()
    done = 0
    ok_count = 0
    fail_count = 0

    try:
        for item_id in selected_ids:
            if stop_ev.is_set():
                break
            with get_conn() as conn:
                row = conn.execute("SELECT * FROM bookmark_import_items WHERE id = ? AND job_id = ?", (item_id, job_id)).fetchone()
            if not row:
                continue
            item = dict(row)
            target_url = str(item.get("final_url") or item["url"])
            res = await fetch_url_with_fallback(target_url, accounts=enabled_accounts, sync_settings=sync_cfg)
            done += 1
            if res.get("ok"):
                _persist_fetched_bookmark_page(host_acc_id, host_acc_name, item, res)
                ok_count += 1
                f_status = "fetched"
            else:
                # Fallback: keep metadata stub so the bookmark remains searchable with status
                _persist_bookmark_metadata(host_acc_id, host_acc_name, item)
                fail_count += 1
                f_status = "failed"
            with get_conn() as conn:
                conn.execute("UPDATE bookmark_import_items SET fetch_status=? WHERE id=?", (f_status, item_id))
                conn.execute(
                    """UPDATE bookmark_import_jobs
                       SET fetch_done=?, fetch_ok=?, fetch_failed=?, updated_at=?
                       WHERE id=?""",
                    (done, ok_count, fail_count, _utc_now(), job_id),
                )

        final_fetch_status = "stopped" if stop_ev.is_set() else ("success" if fail_count == 0 else ("partial" if ok_count > 0 else "failed"))
        now_ts = _utc_now()
        with get_conn() as conn:
            conn.execute(
                """UPDATE bookmark_import_jobs
                   SET fetch_status=?, fetch_done=?, fetch_ok=?, fetch_failed=?, status='committed', updated_at=?, finished_at=?
                   WHERE id=?""",
                (final_fetch_status, done, ok_count, fail_count, now_ts, now_ts, job_id),
            )
        log_event(
            "INFO" if fail_count == 0 else "WARNING",
            "bookmarks",
            f"Bookmark fetch completed: job={job_id}, status={final_fetch_status}, done={done}/{len(selected_ids)}, ok={ok_count}, failed={fail_count}",
            event_code="bm_fetch_done",
            event_params={"job_id": job_id, "status": final_fetch_status, "done": done, "ok": ok_count, "failed": fail_count},
        )
    except Exception as exc:
        now_ts = _utc_now()
        with get_conn() as conn:
            conn.execute(
                "UPDATE bookmark_import_jobs SET fetch_status='error', error_message=?, updated_at=?, finished_at=? WHERE id=?",
                (str(exc)[:300], now_ts, now_ts, job_id),
            )
    finally:
        _ACTIVE_FETCH_TASKS.pop(job_id, None)
        _FETCH_STOP_EVENTS.pop(job_id, None)


def commit_import_job(job_id: str, selected_ids: list[int], *, save_unselected_metadata: bool = True) -> dict[str, Any]:
    """Commit import preview: persist metadata for unselected/non-existing items and queue selected for Fetch."""
    host_acc = ensure_default_webfetch_account()
    host_acc_id = int(host_acc["id"])
    host_acc_name = str(host_acc["name"])

    sel_set = {int(i) for i in (selected_ids or [])}
    with get_conn() as conn:
        job = conn.execute("SELECT * FROM bookmark_import_jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise LookupError("bm_job_not_found")
        rows = conn.execute("SELECT * FROM bookmark_import_items WHERE job_id = ? ORDER BY id ASC", (job_id,)).fetchall()

    selected_new_ids: list[int] = []
    meta_saved = 0
    for r in rows:
        it = dict(r)
        iid = int(it["id"])
        is_existing = bool(it["is_existing"])
        if iid in sel_set and not is_existing:
            selected_new_ids.append(iid)
        elif save_unselected_metadata and not is_existing:
            _persist_bookmark_metadata(host_acc_id, host_acc_name, it)
            meta_saved += 1
            with get_conn() as conn:
                conn.execute("UPDATE bookmark_import_items SET fetch_status='metadata' WHERE id=?", (iid,))

    now_ts = _utc_now()
    if selected_new_ids:
        with get_conn() as conn:
            conn.execute(
                """UPDATE bookmark_import_jobs
                   SET fetch_status='running', fetch_total=?, fetch_done=0, fetch_ok=0, fetch_failed=0,
                       meta_saved=?, updated_at=?, finished_at=''
                   WHERE id=?""",
                (len(selected_new_ids), meta_saved, now_ts, job_id),
            )
            conn.executemany(
                "UPDATE bookmark_import_items SET selected=1, fetch_status='queued' WHERE id=? AND job_id=?",
                [(iid, job_id) for iid in selected_new_ids],
            )
        stop_ev = asyncio.Event()
        _FETCH_STOP_EVENTS[job_id] = stop_ev
        _ACTIVE_FETCH_TASKS[job_id] = asyncio.create_task(
            _run_commit_fetch_job(job_id, selected_new_ids, host_acc_id, host_acc_name)
        )
    else:
        with get_conn() as conn:
            conn.execute(
                """UPDATE bookmark_import_jobs
                   SET status='committed', fetch_status='idle', fetch_total=0, fetch_done=0,
                       meta_saved=?, updated_at=?, finished_at=?
                   WHERE id=?""",
                (meta_saved, now_ts, now_ts, job_id),
            )

    log_event(
        "INFO",
        "bookmarks",
        f"Bookmark import committed: job={job_id}, fetch_queued={len(selected_new_ids)}, meta_saved={meta_saved}",
        event_code="bm_committed",
        event_params={"job_id": job_id, "fetch_queued": len(selected_new_ids), "meta_saved": meta_saved},
    )
    return {
        "ok": True,
        "job": get_job_detail(job_id),
        "fetch_queued": len(selected_new_ids),
        "meta_saved": meta_saved,
        "message_code": "bm_committed",
        "message_params": {"fetch": len(selected_new_ids), "meta": meta_saved},
    }


async def reprobe_conversations(conv_ids: list[int], *, concurrency: int = 10, timeout_seconds: int = 8) -> dict[str, Any]:
    """Re-probe one or more saved web_fetch conversations and record status changes."""
    clean_ids = [int(i) for i in (conv_ids or []) if int(i) > 0][:200]
    if not clean_ids:
        raise ValueError("bm_conv_ids_required")

    placeholders = ",".join("?" for _ in clean_ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT id, title, extra_meta FROM conversations
                WHERE id IN ({placeholders}) AND platform = 'web_fetch' AND (deleted_at IS NULL OR deleted_at = '')""",
            clean_ids,
        ).fetchall()

    targets = []
    for r in rows:
        meta = {}
        try:
            meta = json.loads(r["extra_meta"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        url = str(meta.get("url") or "").strip()
        if not url:
            continue
        targets.append((int(r["id"]), str(r["title"] or ""), url, meta))

    sem = asyncio.Semaphore(max(1, min(int(concurrency or 10), 20)))
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(float(max(2, min(int(timeout_seconds or 8), 30)))),
        follow_redirects=True,
        max_redirects=6,
        verify=False,
    ) as client:
        async def _one(t):
            cid, title, url, meta = t
            async with sem:
                res = await probe_single_url(url, title, client=client, timeout_seconds=float(timeout_seconds))
                return cid, title, url, meta, res

        results = await asyncio.gather(*[_one(t) for t in targets])

    updated = []
    changed_count = 0
    with get_conn() as conn:
        for cid, title, url, meta, res in results:
            prev_status = str(meta.get("probe_status") or "")
            new_status = str(res["probe_status"])
            changed = bool(prev_status and prev_status != new_status)
            if changed:
                changed_count += 1
            meta["prev_probe_status"] = prev_status
            meta["probe_status"] = new_status
            meta["probe_http_status"] = res["probe_http_status"]
            meta["final_url"] = res["final_url"]
            meta["page_title"] = res["page_title"]
            meta["title_drift"] = bool(res["title_drift"])
            meta["probe_error"] = res["probe_error"]
            meta["probe_checked_at"] = res["probe_checked_at"]
            meta["probe_changed"] = changed
            conn.execute(
                "UPDATE conversations SET extra_meta=? WHERE id=?",
                (json.dumps(meta, ensure_ascii=False), cid),
            )
            updated.append(
                {
                    "id": cid,
                    "url": url,
                    "prev_probe_status": prev_status,
                    "probe_status": new_status,
                    "probe_http_status": res["probe_http_status"],
                    "final_url": res["final_url"],
                    "probe_checked_at": res["probe_checked_at"],
                    "title_drift": bool(res["title_drift"]),
                    "probe_changed": changed,
                }
            )

    log_event(
        "INFO",
        "bookmarks",
        f"Web Fetch re-probe completed: total={len(updated)}, changed={changed_count}",
        event_code="bm_reprobe_done",
        event_params={"total": len(updated), "changed": changed_count},
    )
    return {
        "ok": True,
        "total": len(updated),
        "changed": changed_count,
        "items": updated,
        "message_code": "bm_reprobe_done",
        "message_params": {"total": len(updated), "changed": changed_count},
    }
