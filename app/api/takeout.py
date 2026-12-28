"""Google Takeout ZIP 导入 API（解析 My Activity/Gemini Apps/MyActivity.json）"""
from __future__ import annotations

import collections
import hashlib
import html
import json
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn, now_str
from app.logging_util import log_event
from app.sync_engine import (
    _format_conv_date,
    _save_account_ledger,
    sanitize_account_dir,
    sanitize_filename,
)

router = APIRouter(prefix="/api/takeout", tags=["takeout"])

_CID_RE = re.compile(r"/app/([0-9a-f]+)", re.IGNORECASE)
_PROMPT_PREFIX_RE = re.compile(r"^Prompted\s+", re.IGNORECASE)


def _clean_html(raw: str) -> str:
    """将 Takeout safeHtmlItem 的 HTML 转为纯文本/Markdown"""
    s = re.sub(r"<br\s*/?>", "\n", raw or "", flags=re.IGNORECASE)
    s = re.sub(r"</p>", "\n\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip()


def _parse_iso_timestamp(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _find_activity_json_entry(zf: zipfile.ZipFile) -> str | None:
    """兼容查找 Takeout ZIP 中的 MyActivity.json"""
    candidates = [n for n in zf.namelist() if not n.endswith("/") and n.endswith("MyActivity.json")]
    for n in candidates:
        norm = n.replace("\\", "/").lower()
        if "gemini apps/myactivity.json" in norm:
            return n
    for n in candidates:
        norm = n.replace("\\", "/").lower()
        if "my activity/" in norm and "gemini" in norm:
            return n
    return candidates[0] if candidates else None


def parse_takeout_activity(data: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """按 details 链接中的 /app/<hex> 提取 cid 分组"""
    sessions: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    unlinked = 0
    for entry in data:
        if not isinstance(entry, dict):
            continue
        matched_cids: set[str] = set()
        for det in entry.get("details", []) or []:
            if not isinstance(det, dict):
                continue
            m = _CID_RE.search(str(det.get("url", "")))
            if m:
                matched_cids.add(m.group(1).lower())
        if not matched_cids:
            unlinked += 1
            continue
        for cid_hex in matched_cids:
            sessions[cid_hex].append(entry)
    return sessions, unlinked


def _write_takeout_markdown(
    storage_root: Path,
    account_name: str,
    cid_full: str,
    items: list[dict[str, Any]],
) -> tuple[str, str, float, int, str]:
    """生成与同步引擎格式一致的 Markdown 文件并返回 (path, title, ts_float, turn_count, conv_date)"""
    sorted_items = sorted(items, key=lambda x: str(x.get("time", "")))
    first = sorted_items[0]
    last = sorted_items[-1]

    raw_title = _PROMPT_PREFIX_RE.sub("", str(first.get("title", "")))
    title = re.sub(r"\s+", " ", raw_title).strip()[:60] or cid_full[-8:]

    # 使用最后一条活动时间作为会话时间戳，便于与 API 会话按活跃日期统一排序
    ts_float = _parse_iso_timestamp(str(last.get("time", ""))) or _parse_iso_timestamp(
        str(first.get("time", ""))
    )
    conv_date = _format_conv_date(ts_float)
    ts_iso = (
        datetime.fromtimestamp(ts_float, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if ts_float > 0
        else ""
    )

    account_dir = storage_root / "gemini" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(title, fallback=cid_full[-8:])
    cid_tail = cid_full[-8:]
    filepath = account_dir / f"{conv_date}_{safe_title}_{cid_tail}.md"

    lines = [
        f"# {title}",
        "",
        f"- cid: {cid_full}",
        f"- timestamp: {ts_float}",
        f"- updated_at: {ts_iso}",
        f"- account: {account_name}",
        "- is_pinned: False",
        "",
        "---",
        "",
    ]

    turn_count = 0
    for d in sorted_items:
        user_text = _PROMPT_PREFIX_RE.sub("", str(d.get("title", ""))).strip()
        if user_text:
            lines += ["## user", "", user_text, ""]
            turn_count += 1
        for item in d.get("safeHtmlItem", []) or []:
            if not isinstance(item, dict):
                continue
            model_text = _clean_html(str(item.get("html", "")))
            if model_text:
                lines += ["## model", "", model_text, ""]
                turn_count += 1

    filepath.write_text("\n".join(lines), encoding="utf-8")
    return str(filepath), title, ts_float, turn_count, conv_date


def _find_aimode_json_entry(zf: zipfile.ZipFile) -> str | None:
    """查找 Takeout ZIP 中的 AI Mode 活动 JSON"""
    for n in zf.namelist():
        norm = n.replace("\\", "/").lower()
        if not n.endswith("/") and norm.endswith("myactivity.json") and ("ai mode" in norm or "aimode" in norm):
            return n
    return None


def _html_to_clean_md(raw_html: str) -> str:
    s = re.sub(r"<style[^>]*>.*?</style>", "", raw_html or "", flags=re.S | re.I)
    s = re.sub(r"<script[^>]*>.*?</script>", "", s, flags=re.S | re.I)
    s = re.sub(r"<svg[^>]*>.*?</svg>", "", s, flags=re.S | re.I)
    s = re.sub(
        r"<h[1-6][^>]*>(.*?)</h[1-6]>",
        lambda m: f"\n\n### {re.sub(r'<[^>]+>', '', m.group(1)).strip()}\n\n",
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
    s = html.unescape(s)
    # 清理反转义后残留的 Takeout 自定义标签（<Heading>、<Section>、<InlineEntity> 等）
    s = re.sub(r"<Heading>\s*(.*?)\s*</Heading>", r"\n\n### \1\n\n", s, flags=re.S | re.I)
    s = re.sub(r"</?(?:Section|InlineEntity|Entity|Citation|Cite|List|ListItem|Paragraph|Bold|Italic|Code|Link|Image|Card|Source|Metadata|Sources)\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"(?m)^\s*\*\*Your\s+prompt:\*\*\s*$", "", s, flags=re.I)
    s = re.sub(r"(?m)^\s*Your\s+prompt:\s*$", "", s, flags=re.I)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _parse_aimode_takeout_item(entry: dict[str, Any]) -> tuple[str, str, list[tuple[str, str]]]:
    """解析单条 Takeout AI Mode 记录的 safeHtmlItem -> (user_prompt, model_md, sources)"""
    from app.platforms.ai_mode import _extract_sources_from_html

    raw_title = re.sub(r"^(?:Searched for|Prompted)\s+", "", str(entry.get("title", "")), flags=re.I).strip()
    sh = entry.get("safeHtmlItem") or []
    if not sh or not isinstance(sh[0], dict):
        return raw_title, "", []
    frag = str(sh[0].get("html", ""))
    # 拆出 Your prompt 与 Search's response
    resp_split = re.split(
        r"<p[^>]*>\s*<strong>\s*Search(?:&#39;|'|’)?s\s+response:\s*</strong>\s*(?:<br\s*/?>)?",
        frag,
        maxsplit=1,
        flags=re.I,
    )
    if len(resp_split) == 2:
        prompt_html, resp_html = resp_split
        prompt_clean = re.sub(
            r"^\s*(?:\*\*)?Your\s+prompt:(?:\*\*)?\s*",
            "",
            _html_to_clean_md(prompt_html),
            flags=re.I,
        ).strip() or raw_title
        sources = _extract_sources_from_html(resp_html)
        model_md = _html_to_clean_md(resp_html)
        return prompt_clean, model_md, sources
    sources = _extract_sources_from_html(frag)
    return raw_title, _html_to_clean_md(frag), sources


def _read_existing_aimode_created_ts(file_path: str) -> float:
    if not file_path:
        return 0.0
    p = Path(file_path)
    if not p.exists():
        return 0.0
    try:
        head = p.read_text(encoding="utf-8", errors="ignore")[:600]
        m = re.search(r"- created_at:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC)", head)
        if m:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except Exception:
        pass
    return 0.0


def _write_aimode_takeout_markdown(
    storage_root: Path,
    account_name: str,
    cid_full: str,
    mtid: str,
    title: str,
    created_ts: float,
    updated_ts: float,
    turns: list[tuple[str, str, list[tuple[str, str]]]],
) -> tuple[str, int, str, int]:
    conv_date = _format_conv_date(updated_ts or created_ts)
    account_dir = storage_root / "ai_mode" / sanitize_account_dir(account_name)
    account_dir.mkdir(parents=True, exist_ok=True)
    tail = (mtid or cid_full)[-8:]
    safe_title = sanitize_filename(title, fallback=tail)
    filepath = account_dir / f"{conv_date}_{safe_title}_{tail}.md"

    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if ts > 0 else ""

    lines = [
        f"# {title}",
        "",
        "- platform: ai_mode",
        f"- cid: {cid_full}",
        f"- mtid: {mtid}" if mtid else f"- mtid: {cid_full}",
        f"- timestamp: {updated_ts}",
        f"- created_at: {_iso(created_ts)}",
        f"- updated_at: {_iso(updated_ts)}",
        f"- account: {account_name}",
        f"- has_followup: {len([t for t in turns if t[0] == 'user']) > 1}",
        "- source: takeout",
    ]
    if mtid:
        lines.append(f"- url: https://www.google.com/search?udm=50&mtid={mtid}&csuir=1")
    lines += ["", "---", ""]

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


def _import_aimode_takeout(
    data: list[dict[str, Any]],
    entry_name: str,
    account_id: int,
    account_name: str,
    started_at: str,
) -> dict[str, Any]:
    """按 mstk 分组解析 AI Mode Takeout，与现有会话对齐补全回复，新增会话入库；不覆盖已完整会话。"""
    from app.db import get_blocklisted_cids
    from app.platforms.ai_mode import _save_aimode_ledger

    # 1. 按 mstk 分组
    groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    unlinked = 0
    all_times: list[str] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        if entry.get("time"):
            all_times.append(str(entry["time"]))
        tu = str(entry.get("titleUrl", ""))
        m = re.search(r"[?&]mstk=([^&\s]+)", tu)
        if not m:
            unlinked += 1
            continue
        groups[m.group(1)].append(entry)

    if not groups:
        raise ValueError("AI Mode MyActivity.json 中未找到带 mstk 的会话记录")

    # 2. 构建现有 AI Mode 会话索引（created_ts 秒级 + title/remote_timestamp 兜底）
    blocklisted = get_blocklisted_cids("ai_mode", account_id)
    with get_conn() as conn:
        db_rows = conn.execute(
            "SELECT id, cid, title, remote_timestamp, file_path, extra_meta FROM conversations WHERE account_id = ? AND platform = 'ai_mode'",
            (account_id,),
        ).fetchall()

    by_created_sec: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
    by_cid: dict[str, dict[str, Any]] = {}
    for r in db_rows:
        d = dict(r)
        try:
            meta = json.loads(d.get("extra_meta") or "{}")
        except Exception:
            meta = {}
        d["_meta"] = meta
        d["_created_ts"] = _read_existing_aimode_created_ts(d.get("file_path") or "") or float(d["remote_timestamp"] or 0.0)
        by_cid[d["cid"]] = d
        sec = int(d["_created_ts"])
        if sec > 0:
            by_created_sec[sec].append(d)

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)

    updated_count = 0
    skipped_complete_count = 0
    added_count = 0
    failed_count = 0
    matched_db_ids: set[int] = set()
    ts_now = now_str()

    for mstk, items in groups.items():
        items.sort(key=lambda x: str(x.get("time", "")))
        created_ts = _parse_iso_timestamp(str(items[0].get("time", "")))
        updated_ts = _parse_iso_timestamp(str(items[-1].get("time", ""))) or created_ts

        # 构建多轮 (role, text, turn_sources)
        turns: list[tuple[str, str, list[tuple[str, str]]]] = []
        first_prompt = ""
        for it in items:
            u_txt, m_txt, srcs = _parse_aimode_takeout_item(it)
            if u_txt:
                if not first_prompt:
                    first_prompt = u_txt
                turns.append(("user", u_txt, []))
            if m_txt:
                turns.append(("model", m_txt, srcs))

        has_model = any(r == "model" for r, _, _ in turns)
        if not turns or not has_model:
            continue

        # 对齐已有会话：优先 created_ts (±2s) 精确匹配；再兜底 deterministic cid
        det_cid = f"aim_to_{hashlib.sha1(mstk.encode('utf-8')).hexdigest()[:16]}"
        matched = by_cid.get(det_cid)
        if not matched and created_ts > 0:
            sec0 = int(created_ts)
            cands = []
            for offset in (0, -1, 1, -2, 2):
                cands.extend(by_created_sec.get(sec0 + offset, []))
            # 过滤已匹配过的
            cands = [c for c in cands if c["id"] not in matched_db_ids]
            if len(cands) == 1:
                matched = cands[0]
            elif len(cands) > 1:
                fp_low = first_prompt.lower()[:20]
                best = next((c for c in cands if fp_low and fp_low[:8] in (c["title"] or "").lower()), cands[0])
                matched = best

        if matched:
            matched_db_ids.add(matched["id"])
            meta = matched["_meta"]
            if meta.get("has_model_reply"):
                # 严格遵守：重复导入不覆盖已完整会话
                skipped_complete_count += 1
                continue
            try:
                title = matched["title"] or (first_prompt[:50] or matched["cid"])
                mtid = meta.get("mtid") or ""
                file_path, turn_count, conv_date, sources_count = _write_aimode_takeout_markdown(
                    storage_root, account_name, matched["cid"], mtid, title, created_ts, updated_ts, turns
                )
                if matched.get("file_path") and matched["file_path"] != file_path:
                    try:
                        Path(matched["file_path"]).unlink(missing_ok=True)
                    except OSError:
                        pass
                new_meta = json.dumps(
                    {
                        **meta,
                        "has_followup": len([t for t in turns if t[0] == "user"]) > 1,
                        "has_model_reply": True,
                        "citations_clean": True,
                        "citations_granularity": "turn",
                        "sources_count": sources_count,
                        "reply_source": "takeout",
                    },
                    ensure_ascii=False,
                )
                with get_conn() as conn:
                    conn.execute(
                        """
                        UPDATE conversations
                        SET file_path=?, turn_count=?, change_status='updated', extra_meta=?, last_synced_at=?
                        WHERE id=?
                        """,
                        (file_path, turn_count, new_meta, ts_now, matched["id"]),
                    )
                meta["has_model_reply"] = True
                updated_count += 1
            except Exception as exc:
                failed_count += 1
                log_event("ERROR", "takeout", f"AI Mode 补全会话失败 {matched['cid']}: {exc}", event_code="takeout_item_failed", event_params={"cid": matched["cid"], "error": str(exc)})
        else:
            if det_cid.lower() in blocklisted:
                skipped_complete_count += 1
                continue
            try:
                title = re.sub(r"\s+", " ", first_prompt).strip()[:60] or det_cid[-8:]
                file_path, turn_count, conv_date, sources_count = _write_aimode_takeout_markdown(
                    storage_root, account_name, det_cid, "", title, created_ts, updated_ts, turns
                )
                new_meta = json.dumps(
                    {
                        "has_followup": len([t for t in turns if t[0] == "user"]) > 1,
                        "has_model_reply": True,
                        "citations_clean": True,
                        "citations_granularity": "turn",
                        "sources_count": sources_count,
                        "reply_source": "takeout",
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
                        ) VALUES ('ai_mode', ?, ?, ?, 0, ?, ?, ?, ?, 'new', ?, ?, ?)
                        ON CONFLICT(account_id, cid) DO NOTHING
                        """,
                        (account_id, det_cid, title, updated_ts, conv_date, file_path, turn_count, new_meta, ts_now, ts_now),
                    )
                added_count += 1
            except Exception as exc:
                failed_count += 1
                log_event("ERROR", "takeout", f"AI Mode 新增会话失败 {det_cid}: {exc}", event_code="takeout_item_failed", event_params={"cid": det_cid, "error": str(exc)})

    _save_aimode_ledger(storage_root, account_name, account_id)

    with get_conn() as conn:
        total_after = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND platform = 'ai_mode' AND (deleted_at IS NULL OR deleted_at = '')",
            (account_id,),
        ).fetchone()[0]
        complete_after = conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND platform = 'ai_mode' AND (deleted_at IS NULL OR deleted_at = '') AND extra_meta LIKE '%\"has_model_reply\": true%'",
            (account_id,),
        ).fetchone()[0]
    rate_after = round((complete_after / total_after) * 100, 1) if total_after > 0 else 100.0

    finished_at = now_str()
    run_status = "success" if failed_count == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sync_runs (
                platform, account_id, account_name, trigger_type, status, started_at, finished_at,
                total_found, added_count, updated_count, unchanged_count, failed_count,
                error_category, error_message
            ) VALUES ('ai_mode', ?, ?, 'takeout', ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                account_id,
                account_name,
                run_status,
                started_at,
                finished_at,
                len(groups),
                added_count,
                updated_count,
                skipped_complete_count,
                failed_count,
                f"{failed_count} 个失败" if failed_count else "",
            ),
        )

    all_times.sort()
    result = {
        "ok": True,
        "platform": "ai_mode",
        "account_id": account_id,
        "account_name": account_name,
        "json_entry": entry_name,
        "total_records": len(data),
        "takeout_sessions": len(groups),
        "added_count": added_count,
        "updated_count": updated_count,
        "skipped_count": skipped_complete_count,
        "failed_count": failed_count,
        "unlinked_records": unlinked,
        "time_range_min": all_times[0] if all_times else "",
        "time_range_max": all_times[-1] if all_times else "",
        "total_after": total_after,
        "complete_after": complete_after,
        "completeness_rate_after": rate_after,
    }
    log_event(
        "INFO",
        "takeout",
        (
            f"AI Mode Takeout 导入完成: 会话 {len(groups)}, 补全 {updated_count}, 新增 {added_count}, "
            f"跳过(已完整) {skipped_complete_count}, 失败 {failed_count}, 完整率 {complete_after}/{total_after} ({rate_after}%)"
        ),
        event_code="takeout_import_done",
        event_params={"platform": "ai_mode", "total": len(groups), "updated": updated_count, "added": added_count, "skipped": skipped_complete_count, "failed": failed_count},
    )
    return result


def import_takeout_zip_file(zip_path: Path, account_id: int, platform: str = "gemini") -> dict[str, Any]:
    """从本地 Takeout ZIP 文件解析并导入缺失会话到指定账号"""
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        raise ValueError("目标账号不存在")

    target_platform = (platform or acc["platform"] or "gemini").strip().lower()
    account_name = acc["name"]
    started_at = now_str()

    if target_platform == "chatgpt":
        from app.platforms.chatgpt import import_chatgpt_export_file

        return import_chatgpt_export_file(zip_path, account_id, filename=zip_path.name)
    if target_platform == "claude_web":
        from app.platforms.claude_web import import_claude_export_file

        return import_claude_export_file(zip_path, account_id, filename=zip_path.name)

    try:
        zf = zipfile.ZipFile(str(zip_path), mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError("上传文件不是有效的 ZIP 压缩包") from exc

    with zf:
        if target_platform == "ai_mode":
            entry_name = _find_aimode_json_entry(zf)
            if not entry_name:
                raise ValueError(
                    "ZIP 中未找到 My Activity/AI Mode/MyActivity.json"
                )
            try:
                data = json.loads(zf.read(entry_name).decode("utf-8"))
            except Exception as exc:
                raise ValueError(f"解析 {entry_name} 失败: {exc}") from exc
            if not isinstance(data, list):
                raise ValueError("AI Mode MyActivity.json 内容不是列表格式")
            return _import_aimode_takeout(data, entry_name, account_id, account_name, started_at)
        else:
            entry_name = _find_activity_json_entry(zf)
        if not entry_name:
            raise ValueError("ZIP 中未找到 My Activity/Gemini Apps/MyActivity.json")
        try:
            raw_json = zf.read(entry_name)
            data = json.loads(raw_json.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"解析 {entry_name} 失败: {exc}") from exc

    if not isinstance(data, list):
        raise ValueError("MyActivity.json 内容不是列表格式")

    sessions, unlinked_records = parse_takeout_activity(data)
    if not sessions:
        raise ValueError("未在 MyActivity.json 中解析到带 /app/<cid> 链接的会话")

    # 读取已有会话 cid 集合与删除名单（去重键统一为 c_<hex> 小写）
    from app.db import get_blocklisted_cids

    blocklisted = get_blocklisted_cids(target_platform, account_id)
    with get_conn() as conn:
        existing_rows = conn.execute(
            "SELECT cid FROM conversations WHERE account_id = ?", (account_id,)
        ).fetchall()
    existing_cids = {str(r["cid"]).lower() for r in existing_rows} | blocklisted

    settings = get_all_settings()
    storage_root = Path(settings.get("storage_root") or str(DEFAULT_STORAGE_ROOT))
    storage_root.mkdir(parents=True, exist_ok=True)

    all_times: list[str] = []
    added_times: list[str] = []
    added_count = 0
    skipped_count = 0
    failed_count = 0

    ts_now = now_str()
    for cid_hex, items in sessions.items():
        cid_full = f"c_{cid_hex}"
        item_times = [str(i.get("time", "")) for i in items if i.get("time")]
        all_times.extend(item_times)

        if cid_full.lower() in existing_cids or cid_hex.lower() in existing_cids:
            skipped_count += 1
            continue

        try:
            file_path, title, ts_float, turn_count, conv_date = _write_takeout_markdown(
                storage_root, account_name, cid_full, items
            )
            with get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO conversations (
                        platform, account_id, cid, title, is_pinned, remote_timestamp,
                        conv_date, file_path, turn_count, change_status,
                        first_synced_at, last_synced_at
                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, 'new', ?, ?)
                    ON CONFLICT(account_id, cid) DO NOTHING
                    """,
                    (
                        target_platform,
                        account_id,
                        cid_full,
                        title,
                        ts_float,
                        conv_date,
                        file_path,
                        turn_count,
                        ts_now,
                        ts_now,
                    ),
                )
            existing_cids.add(cid_full.lower())
            added_times.extend(item_times)
            added_count += 1
        except Exception as exc:
            failed_count += 1
            log_event("ERROR", "takeout", f"导入会话 {cid_full} 失败: {exc}", event_code="takeout_item_failed", event_params={"cid": cid_full, "error": str(exc)})

    _save_account_ledger(storage_root, account_name, account_id)

    finished_at = now_str()
    run_status = "success" if failed_count == 0 else "partial"
    err_msg = f"{failed_count} 个会话导入失败" if failed_count else ""
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sync_runs (
                platform, account_id, account_name, trigger_type, status, started_at, finished_at,
                total_found, added_count, updated_count, unchanged_count, failed_count,
                error_category, error_message
            ) VALUES (?, ?, ?, 'takeout', ?, ?, ?, ?, ?, 0, ?, ?, '', ?)
            """,
            (
                target_platform,
                account_id,
                account_name,
                run_status,
                started_at,
                finished_at,
                len(sessions),
                added_count,
                skipped_count,
                failed_count,
                err_msg,
            ),
        )

    all_times_sorted = sorted(all_times)
    added_times_sorted = sorted(added_times)
    result = {
        "ok": True,
        "account_id": account_id,
        "account_name": account_name,
        "json_entry": entry_name,
        "total_records": len(data),
        "takeout_sessions": len(sessions),
        "added_count": added_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "unlinked_records": unlinked_records,
        "time_range_min": all_times_sorted[0] if all_times_sorted else "",
        "time_range_max": all_times_sorted[-1] if all_times_sorted else "",
        "added_time_range_min": added_times_sorted[0] if added_times_sorted else "",
        "added_time_range_max": added_times_sorted[-1] if added_times_sorted else "",
    }
    log_event(
        "INFO",
        "takeout",
        (
            f"账号 {account_name} Takeout 导入完成: 会话 {len(sessions)}, "
            f"新增 {added_count}, 跳过(已存在) {skipped_count}, 失败 {failed_count}, "
            f"时间范围 {result['time_range_min']} ~ {result['time_range_max']}"
        ),
        event_code="takeout_import_done",
        event_params={"platform": "gemini", "total": len(sessions), "added": added_count, "skipped": skipped_count, "failed": failed_count},
    )
    return result


@router.post("/import")
def import_takeout_upload(
    account_id: int = Form(...),
    platform: str = Form("gemini"),
    file: UploadFile = File(...),
):
    filename = (file.filename or "").lower()
    plat = (platform or "gemini").strip().lower()
    if plat in ("chatgpt", "claude_web"):
        if not (filename.endswith(".zip") or filename.endswith(".json")):
            raise HTTPException(status_code=400, detail="请上传官方导出的 .zip 或 conversations.json 文件")
        suffix = ".json" if filename.endswith(".json") else ".zip"
    else:
        if not filename.endswith(".zip"):
            raise HTTPException(status_code=400, detail="请上传 Google Takeout 导出的 .zip 文件")
        suffix = ".zip"

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
        tmp_path = Path(tf.name)
        try:
            shutil.copyfileobj(file.file, tf)
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"接收上传文件失败: {exc}") from exc

    try:
        if plat == "chatgpt":
            from app.platforms.chatgpt import import_chatgpt_export_file

            return import_chatgpt_export_file(tmp_path, account_id, filename=file.filename or tmp_path.name)
        if plat == "claude_web":
            from app.platforms.claude_web import import_claude_export_file

            return import_claude_export_file(tmp_path, account_id, filename=file.filename or tmp_path.name)
        return import_takeout_zip_file(tmp_path, account_id, platform=plat)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)
