"""Google Takeout ZIP 导入 API（解析 My Activity/Gemini Apps/MyActivity.json）"""
from __future__ import annotations

import collections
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
    """预留：查找 Takeout ZIP 中的 AI Mode / Search AI Mode 活动 JSON"""
    for n in zf.namelist():
        norm = n.replace("\\", "/").lower()
        if norm.endswith("myactivity.json") and ("ai mode" in norm or "aimode" in norm):
            return n
    return None


def import_takeout_zip_file(zip_path: Path, account_id: int, platform: str = "gemini") -> dict[str, Any]:
    """从本地 Takeout ZIP 文件解析并导入缺失会话到指定账号"""
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc:
        raise ValueError("目标账号不存在")

    target_platform = (platform or acc["platform"] or "gemini").strip().lower()
    account_name = acc["name"]
    started_at = now_str()

    try:
        zf = zipfile.ZipFile(str(zip_path), mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError("上传文件不是有效的 ZIP 压缩包") from exc

    with zf:
        if target_platform == "ai_mode":
            entry_name = _find_aimode_json_entry(zf)
            if not entry_name:
                raise ValueError(
                    "已预留 Google AI Mode Takeout 导入入口，但当前 ZIP 中未检测到 AI Mode 类别的 MyActivity.json（请使用 AI Mode 在线增量同步）"
                )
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
            log_event("ERROR", "takeout", f"导入会话 {cid_full} 失败: {exc}")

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
    )
    return result


@router.post("/import")
def import_takeout_upload(
    account_id: int = Form(...),
    platform: str = Form("gemini"),
    file: UploadFile = File(...),
):
    filename = (file.filename or "").lower()
    if not filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="请上传 Google Takeout 导出的 .zip 文件")

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
        tmp_path = Path(tf.name)
        try:
            shutil.copyfileobj(file.file, tf)
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"接收上传文件失败: {exc}") from exc

    try:
        return import_takeout_zip_file(tmp_path, account_id, platform=platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)
