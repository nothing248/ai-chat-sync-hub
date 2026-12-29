"""Local File Ingestion platform powered by Microsoft MarkItDown.

Key features:
- Multi-instance file libraries backed by `accounts` rows (platform='files').
- Content-addressed storage for original files: <storage_root>/files/originals/<sha[:2]>/<sha>.<ext>.
- Reference counting across active/trashed conversations and historical `file_versions`;
  physical original files are deleted only when ref_count reaches 0.
- Per-account deduplication:
  * Same SHA-256 -> skip and report existing entry.
  * Same filename, different SHA-256 -> update entry and keep version record.
  * Previously deleted file (blocklist or trash) -> refuse auto-resurrection, report conflict.
- Safe ZIP extraction: rejects path traversal, symlinks, and decompression bombs with explicit errors.
- Images & audio marked as `pending` in v1 (heavy OCR / transcription extras intentionally omitted).
- Persistent ingest jobs (`file_ingest_jobs`) for progress recovery across page reloads and stop semantics.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from app.config import DEFAULT_STORAGE_ROOT
from app.db import get_all_settings, get_conn, get_setting, now_str, set_settings
from app.logging_util import log_event

PLATFORM_ID = "files"

# Format classification
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".svg", ".ico"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".wma", ".opus"}
DIRECT_TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".rst", ".log"}
SUPPORTED_DOC_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".xls",
    ".epub",
    ".html",
    ".htm",
    ".ipynb",
    ".msg",
    ".zip",
}

DEFAULT_SETTINGS: dict[str, int] = {
    "max_upload_mb": 50,
    "zip_max_files": 200,
    "zip_max_single_mb": 20,
    "zip_max_total_mb": 100,
}

_SETTING_KEYS = {
    "max_upload_mb": "files_max_upload_mb",
    "zip_max_files": "files_zip_max_files",
    "zip_max_single_mb": "files_zip_max_single_mb",
    "zip_max_total_mb": "files_zip_max_total_mb",
}

_SLUG_RE = re.compile(r"[^\w\-]+", re.UNICODE)
_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:")
_READ_CHUNK = 64 * 1024

# Runtime stop flags (DB `stop_requested` is the source of truth across restarts)
_active_tasks: dict[str, asyncio.Task[Any]] = {}


def _storage_root() -> Path:
    root = Path(get_setting("storage_root", str(DEFAULT_STORAGE_ROOT))).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def files_base_dir() -> Path:
    p = _storage_root() / PLATFORM_ID
    p.mkdir(parents=True, exist_ok=True)
    return p


def originals_base_dir() -> Path:
    p = files_base_dir() / "originals"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(n, hi))


def load_files_settings() -> dict[str, int]:
    all_cfg = get_all_settings()
    return {
        "max_upload_mb": _clamp_int(all_cfg.get(_SETTING_KEYS["max_upload_mb"]), DEFAULT_SETTINGS["max_upload_mb"], 1, 500),
        "zip_max_files": _clamp_int(all_cfg.get(_SETTING_KEYS["zip_max_files"]), DEFAULT_SETTINGS["zip_max_files"], 1, 2000),
        "zip_max_single_mb": _clamp_int(all_cfg.get(_SETTING_KEYS["zip_max_single_mb"]), DEFAULT_SETTINGS["zip_max_single_mb"], 1, 200),
        "zip_max_total_mb": _clamp_int(all_cfg.get(_SETTING_KEYS["zip_max_total_mb"]), DEFAULT_SETTINGS["zip_max_total_mb"], 1, 1000),
    }


def save_files_settings(payload: dict[str, Any]) -> dict[str, int]:
    cur = load_files_settings()
    updates: dict[str, str] = {}
    for key, db_key in _SETTING_KEYS.items():
        if key in payload and payload[key] is not None:
            if key == "max_upload_mb":
                val = _clamp_int(payload[key], cur[key], 1, 500)
            elif key == "zip_max_files":
                val = _clamp_int(payload[key], cur[key], 1, 2000)
            elif key == "zip_max_single_mb":
                val = _clamp_int(payload[key], cur[key], 1, 200)
            else:
                val = _clamp_int(payload[key], cur[key], 1, 1000)
            updates[db_key] = str(val)
    if updates:
        set_settings(updates)
        log_event(
            "INFO",
            "files",
            f"Updated files ingest settings: {updates}",
            event_code="files_settings_saved",
            event_params=updates,
        )
    return load_files_settings()


def sanitize_filename(raw_name: str, keep_dirs: bool = False) -> str:
    """Normalize uploaded filename and strictly reject traversal patterns."""
    name = (raw_name or "").replace("\\", "/").strip()
    if "\x00" in name:
        raise ValueError("file_invalid_name")
    if not name:
        return "unnamed"
    if keep_dirs:
        if name.startswith("/") or _DRIVE_PREFIX_RE.match(name):
            raise ValueError("file_zip_path_traversal")
        parts: list[str] = []
        for part in PurePosixPath(name).parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise ValueError("file_zip_path_traversal")
            parts.append(part)
        if not parts:
            raise ValueError("file_zip_path_traversal")
        return "/".join(parts)
    base = name.split("/")[-1].strip()
    if base in ("", ".", ".."):
        return "unnamed"
    return base


def _safe_slug(text: str, fallback: str = "file") -> str:
    s = _SLUG_RE.sub("-", (text or "").strip())
    s = re.sub(r"-+", "-", s).strip("-_ ")
    return s[:60] if s else fallback


def normalize_ext(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if not ext:
        return ""
    clean = re.sub(r"[^a-z0-9.]", "", ext)
    return clean if clean.startswith(".") and len(clean) <= 12 else ""


def file_cid(account_id: int, logical_filename: str) -> str:
    norm = (logical_filename or "").replace("\\", "/").strip().lower()
    return "file_" + hashlib.sha256(f"{account_id}:{norm}".encode("utf-8")).hexdigest()[:16]


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _original_rel_path(sha256: str, ext: str) -> str:
    clean_ext = ext.lstrip(".")
    suffix = f".{clean_ext}" if clean_ext else ""
    return f"originals/{sha256[:2]}/{sha256}{suffix}"


def get_original_disk_path(storage_rel_path: str) -> Path:
    base = files_base_dir().resolve()
    target = (base / storage_rel_path).resolve()
    if not target.is_relative_to(base):
        raise ValueError("file_path_escape")
    return target


def store_original_file(data: bytes, sha256: str, ext: str) -> str:
    """Save original bytes once in content-addressed storage. Returns storage_rel_path."""
    rel_path = _original_rel_path(sha256, ext)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT storage_rel_path FROM file_originals WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        if row:
            existing_rel = row["storage_rel_path"]
            existing_disk = get_original_disk_path(existing_rel)
            if existing_disk.exists():
                return existing_rel
            rel_path = existing_rel

    disk_path = get_original_disk_path(rel_path)
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    if not disk_path.exists():
        tmp_path = disk_path.with_suffix(disk_path.suffix + f".tmp.{uuid.uuid4().hex[:8]}")
        tmp_path.write_bytes(data)
        os.replace(tmp_path, disk_path)

    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO file_originals (sha256, ext, storage_rel_path, size_bytes, ref_count, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                storage_rel_path = excluded.storage_rel_path,
                size_bytes = excluded.size_bytes
            """,
            (sha256, ext, rel_path, len(data), ts),
        )
    return rel_path


def _extract_sha_from_meta(raw_meta: str | None) -> str:
    if not raw_meta:
        return ""
    try:
        obj = json.loads(raw_meta)
        if isinstance(obj, dict):
            return str(obj.get("sha256") or "").strip().lower()
    except Exception:
        return ""
    return ""


def recalculate_and_gc_originals(hashes: set[str] | list[str]) -> dict[str, int]:
    """Recompute exact ref_count for each SHA-256 hash and delete unreferenced originals from disk."""
    unique = {str(h).strip().lower() for h in hashes if h}
    if not unique:
        return {}
    deleted = 0
    updated = 0
    to_unlink: list[Path] = []
    with get_conn() as conn:
        for h in unique:
            conv_rows = conn.execute(
                "SELECT extra_meta FROM conversations WHERE platform = ? AND extra_meta LIKE ?",
                (PLATFORM_ID, f"%{h}%"),
            ).fetchall()
            conv_refs = sum(1 for r in conv_rows if _extract_sha_from_meta(r["extra_meta"]) == h)
            ver_refs = conn.execute(
                "SELECT COUNT(*) FROM file_versions WHERE sha256 = ?",
                (h,),
            ).fetchone()[0]
            total_refs = int(conv_refs) + int(ver_refs)
            row = conn.execute(
                "SELECT storage_rel_path FROM file_originals WHERE sha256 = ?",
                (h,),
            ).fetchone()
            if total_refs <= 0:
                if row:
                    try:
                        to_unlink.append(get_original_disk_path(row["storage_rel_path"]))
                    except ValueError:
                        pass
                    conn.execute("DELETE FROM file_originals WHERE sha256 = ?", (h,))
                    deleted += 1
            else:
                if row:
                    conn.execute(
                        "UPDATE file_originals SET ref_count = ? WHERE sha256 = ?",
                        (total_refs, h),
                    )
                    updated += 1
    for p in to_unlink:
        try:
            p.unlink(missing_ok=True)
            # Clean empty 2-char prefix bucket directory if empty
            if p.parent.exists() and p.parent != originals_base_dir():
                try:
                    p.parent.rmdir()
                except OSError:
                    pass
        except OSError:
            pass
    if deleted:
        log_event(
            "INFO",
            "files",
            f"Garbage-collected {deleted} unreferenced original file(s)",
            event_code="files_original_gc",
            event_params={"deleted": deleted, "updated": updated},
        )
    return {"deleted": deleted, "updated": updated}


def collect_hashes_for_conversations(conv_ids: list[int]) -> set[str]:
    """Collect current & historical SHA-256 hashes referenced by given conversation IDs."""
    if not conv_ids:
        return set()
    placeholders = ",".join("?" for _ in conv_ids)
    hashes: set[str] = set()
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT extra_meta FROM conversations WHERE platform = ? AND id IN ({placeholders})",
            [PLATFORM_ID, *conv_ids],
        ).fetchall()
        for r in rows:
            h = _extract_sha_from_meta(r["extra_meta"])
            if h:
                hashes.add(h)
        vrows = conn.execute(
            f"SELECT DISTINCT sha256 FROM file_versions WHERE conversation_id IN ({placeholders})",
            conv_ids,
        ).fetchall()
        for vr in vrows:
            if vr["sha256"]:
                hashes.add(str(vr["sha256"]).lower())
    return hashes


@dataclass
class ExtractedZipEntry:
    filename: str
    data: bytes
    from_zip: str


class ZipSafetyError(ValueError):
    """Raised when a ZIP archive violates safety rules."""

    def __init__(self, code: str, message: str = "", params: dict[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.message = message or code
        self.params = params or {}


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _validate_zip_entry_name(raw_name: str) -> str:
    if "\x00" in raw_name:
        raise ZipSafetyError("file_zip_path_traversal", f"Null byte in ZIP entry: {raw_name!r}")
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_PREFIX_RE.match(normalized):
        raise ZipSafetyError(
            "file_zip_path_traversal",
            f"Absolute path rejected in ZIP entry: {raw_name}",
            {"entry": raw_name},
        )
    parts = PurePosixPath(normalized).parts
    if any(p == ".." for p in parts):
        raise ZipSafetyError(
            "file_zip_path_traversal",
            f"Path traversal rejected in ZIP entry: {raw_name}",
            {"entry": raw_name},
        )
    clean_parts = [p for p in parts if p not in ("", ".")]
    return "/".join(clean_parts)


def safe_extract_zip(
    data: bytes,
    zip_filename: str,
    cfg: dict[str, int] | None = None,
) -> list[ExtractedZipEntry]:
    """Validate and safely extract files from a ZIP archive into memory."""
    limits = cfg or load_files_settings()
    max_files = limits["zip_max_files"]
    max_single = limits["zip_max_single_mb"] * 1024 * 1024
    max_total = limits["zip_max_total_mb"] * 1024 * 1024

    try:
        zf = zipfile.ZipFile(io.BytesIO(data), "r")
    except zipfile.BadZipFile as exc:
        raise ZipSafetyError("file_zip_corrupt", f"Corrupt ZIP archive: {exc}", {"filename": zip_filename}) from exc

    entries: list[ExtractedZipEntry] = []
    total_bytes = 0

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            clean_name = _validate_zip_entry_name(info.filename)
            if not clean_name:
                continue
            if clean_name.startswith("__MACOSX/") or Path(clean_name).name == ".DS_Store":
                continue
            if _is_zip_symlink(info):
                raise ZipSafetyError(
                    "file_zip_symlink_rejected",
                    f"Symlink entry rejected in ZIP: {info.filename}",
                    {"entry": info.filename},
                )
            if len(entries) >= max_files:
                raise ZipSafetyError(
                    "file_zip_too_many_files",
                    f"ZIP exceeds maximum file count ({max_files})",
                    {"max_files": max_files, "filename": zip_filename},
                )
            if info.file_size > max_single:
                raise ZipSafetyError(
                    "file_zip_single_too_large",
                    f"ZIP entry exceeds max single size ({limits['zip_max_single_mb']} MB): {clean_name}",
                    {"entry": clean_name, "max_mb": limits["zip_max_single_mb"]},
                )
            # Stream-read and enforce real uncompressed size limits (do not trust header alone)
            buf = io.BytesIO()
            entry_bytes = 0
            with zf.open(info, "r") as src:
                while True:
                    chunk = src.read(_READ_CHUNK)
                    if not chunk:
                        break
                    entry_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if entry_bytes > max_single:
                        raise ZipSafetyError(
                            "file_zip_single_too_large",
                            f"ZIP entry exceeds max single size ({limits['zip_max_single_mb']} MB): {clean_name}",
                            {"entry": clean_name, "max_mb": limits["zip_max_single_mb"]},
                        )
                    if total_bytes > max_total:
                        raise ZipSafetyError(
                            "file_zip_total_too_large",
                            f"ZIP total extracted size exceeds limit ({limits['zip_max_total_mb']} MB)",
                            {"max_total_mb": limits["zip_max_total_mb"], "filename": zip_filename},
                        )
                    buf.write(chunk)
            entries.append(ExtractedZipEntry(filename=clean_name, data=buf.getvalue(), from_zip=zip_filename))

    return entries


def _convert_with_markitdown(file_path: Path, ext: str) -> str:
    """Convert a local file to Markdown using MarkItDown (plugins disabled, no macro/code execution)."""
    from markitdown import MarkItDown

    md = MarkItDown(enable_plugins=False)
    result = md.convert(str(file_path))
    return (result.text_content or "").strip()


def convert_file_bytes(data: bytes, filename: str) -> tuple[str, str, str, str]:
    """Convert file bytes to Markdown.

    Returns tuple: (markdown_body, conversion_status, error_code, error_message)
    where conversion_status is one of: 'success', 'empty', 'pending', 'failed'.
    """
    ext = normalize_ext(filename)

    # First version: image OCR and audio transcription are intentionally marked pending
    if ext in IMAGE_EXTENSIONS:
        return (
            "",
            "pending",
            "file_pending_ocr",
            "Image OCR is deferred in v1; original file stored for future processing.",
        )
    if ext in AUDIO_EXTENSIONS:
        return (
            "",
            "pending",
            "file_pending_audio",
            "Audio transcription is deferred in v1; original file stored for future processing.",
        )

    if len(data) == 0:
        return "", "empty", "file_empty_content", "File is empty (0 bytes)."

    # Validate magic header for binary document formats so corrupt files fail explicitly
    # instead of falling back to PlainTextConverter via magika.
    if ext == ".pdf" and not data.lstrip()[:8].startswith(b"%PDF-"):
        return "", "failed", "file_convert_failed", "Invalid or corrupted PDF header."
    if ext in (".docx", ".pptx", ".xlsx", ".epub") and not zipfile.is_zipfile(io.BytesIO(data)):
        return "", "failed", "file_convert_failed", f"Invalid or corrupted {ext.lstrip('.').upper()} container."

    # Direct plain-text / structured formats fallback-safe path
    if ext in (".json", ".xml", ".yaml", ".yml"):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="replace")
        stripped = text.strip()
        if not stripped:
            return "", "empty", "file_empty_text", "Converted text is empty."
        lang = ext.lstrip(".")
        if lang == "yml":
            lang = "yaml"
        if ext == ".json":
            try:
                parsed = json.loads(stripped)
                stripped = json.dumps(parsed, ensure_ascii=False, indent=2)
            except Exception:
                pass
        return f"```{lang}\n{stripped}\n```", "success", "", ""

    suffix = ext or ".bin"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
            tf.write(data)
            tmp_path = Path(tf.name)
        text = _convert_with_markitdown(tmp_path, ext)
    except Exception as exc:
        err_msg = str(exc).strip()[:300] or exc.__class__.__name__
        return "", "failed", "file_convert_failed", err_msg
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    if not text or not text.strip():
        return "", "empty", "file_empty_text", "Conversion succeeded but produced empty text."

    return text.strip(), "success", "", ""


def _render_markdown_document(
    *,
    title: str,
    original_filename: str,
    fmt: str,
    size_bytes: int,
    sha256: str,
    converted_at: str,
    status: str,
    version_no: int,
    body: str,
    error_code: str = "",
    error_message: str = "",
    from_zip: str = "",
) -> str:
    lines = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"source: files",
        f"original_filename: {json.dumps(original_filename, ensure_ascii=False)}",
        f"format: {fmt}",
        f"size_bytes: {size_bytes}",
        f"sha256: {sha256}",
        f"converted_at: {converted_at}",
        f"conversion_status: {status}",
        f"version_no: {version_no}",
    ]
    if from_zip:
        lines.append(f"from_zip: {json.dumps(from_zip, ensure_ascii=False)}")
    if error_code:
        lines.append(f"error_code: {error_code}")
    lines.extend(["---", "", f"# {title}", ""])

    if body:
        lines.append(body)
    elif status == "pending":
        lines.append(f"> **Pending**: {error_message or 'OCR / audio transcription not enabled in v1.'}")
    elif status == "empty":
        lines.append(f"> **Empty text**: {error_message or 'No extractable text found in this file.'}")
    elif status == "failed":
        lines.append(f"> **Conversion failed**: {error_message or 'Unable to parse file content.'}")

    lines.append("")
    return "\n".join(lines)


def _write_markdown_file(account_name: str, cid: str, conv_date: str, title: str, content: str) -> str:
    acc_dir = files_base_dir() / _safe_slug(account_name, fallback="library")
    acc_dir.mkdir(parents=True, exist_ok=True)
    short_cid = cid[-8:]
    fname = f"{conv_date}_{_safe_slug(title)}_{short_cid}.md"
    out_path = acc_dir / fname
    out_path.write_text(content, encoding="utf-8")
    return str(out_path.resolve())


def _find_active_by_sha(conn: Any, account_id: int, sha256: str) -> Any:
    rows = conn.execute(
        """
        SELECT id, cid, title, extra_meta, file_path, deleted_at
        FROM conversations
        WHERE platform = ? AND account_id = ? AND (deleted_at IS NULL OR deleted_at = '')
          AND extra_meta LIKE ?
        """,
        (PLATFORM_ID, account_id, f"%{sha256}%"),
    ).fetchall()
    for r in rows:
        if _extract_sha_from_meta(r["extra_meta"]) == sha256:
            return r
    return None


def _find_trashed_by_sha(conn: Any, account_id: int, sha256: str) -> Any:
    rows = conn.execute(
        """
        SELECT id, cid, title, extra_meta, deleted_at
        FROM conversations
        WHERE platform = ? AND account_id = ? AND (deleted_at IS NOT NULL AND deleted_at != '')
          AND extra_meta LIKE ?
        """,
        (PLATFORM_ID, account_id, f"%{sha256}%"),
    ).fetchall()
    for r in rows:
        if _extract_sha_from_meta(r["extra_meta"]) == sha256:
            return r
    return None


def ingest_single_file(
    account_id: int,
    account_name: str,
    raw_filename: str,
    data: bytes,
    *,
    from_zip: str = "",
    confirm_restore: bool = False,
) -> dict[str, Any]:
    """Ingest a single file (non-ZIP) into a file library account.

    Returns a structured item result dict with `outcome`:
    'added' | 'updated' | 'skipped' | 'deleted_conflict' | 'failed'.
    """
    try:
        logical_name = sanitize_filename(raw_filename, keep_dirs=bool(from_zip))
    except ValueError as exc:
        return {
            "filename": raw_filename,
            "from_zip": from_zip,
            "outcome": "failed",
            "conversion_status": "failed",
            "error_code": str(exc),
            "message": "Invalid filename or path traversal detected",
        }

    ext = normalize_ext(logical_name)
    fmt = ext.lstrip(".") if ext else "bin"
    size_bytes = len(data)
    sha256 = compute_sha256_bytes(data)
    cid = file_cid(account_id, logical_name)
    title = Path(logical_name).name or logical_name
    ts = now_str()
    conv_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    remote_ts = datetime.now(timezone.utc).timestamp()

    with get_conn() as conn:
        # 1) Active duplicate by content SHA-256 (within account)
        dup_active = _find_active_by_sha(conn, account_id, sha256)
        if dup_active:
            dup_meta = {}
            try:
                dup_meta = json.loads(dup_active["extra_meta"] or "{}")
            except Exception:
                pass
            return {
                "filename": logical_name,
                "from_zip": from_zip,
                "outcome": "skipped",
                "reason_code": "file_already_exists",
                "conversion_status": dup_meta.get("conversion_status", "success"),
                "sha256": sha256,
                "size_bytes": size_bytes,
                "format": fmt,
                "existing": {
                    "id": dup_active["id"],
                    "cid": dup_active["cid"],
                    "title": dup_active["title"],
                    "filename": dup_meta.get("original_filename", dup_active["title"]),
                    "sha256": sha256,
                },
            }

        # 2) Same filename row (active or trashed)
        same_cid_row = conn.execute(
            "SELECT * FROM conversations WHERE platform = ? AND account_id = ? AND cid = ?",
            (PLATFORM_ID, account_id, cid),
        ).fetchone()

        # 3) Deleted blocklist check
        blk_row = conn.execute(
            "SELECT id, title, deleted_at FROM deleted_blocklist WHERE platform = ? AND account_id = ? AND cid = ?",
            (PLATFORM_ID, account_id, cid),
        ).fetchone()

        # 4) Trashed duplicate by SHA-256 (even if renamed)
        trashed_sha_row = _find_trashed_by_sha(conn, account_id, sha256)

        if not confirm_restore:
            if blk_row or (same_cid_row and same_cid_row["deleted_at"]) or trashed_sha_row:
                conflict_row = (
                    same_cid_row
                    if (same_cid_row and same_cid_row["deleted_at"])
                    else trashed_sha_row
                )
                return {
                    "filename": logical_name,
                    "from_zip": from_zip,
                    "outcome": "deleted_conflict",
                    "reason_code": "file_previously_deleted",
                    "conversion_status": "skipped",
                    "sha256": sha256,
                    "size_bytes": size_bytes,
                    "format": fmt,
                    "existing_conv_id": conflict_row["id"] if conflict_row else None,
                    "blocklist_id": blk_row["id"] if blk_row else None,
                    "existing": {
                        "id": conflict_row["id"] if conflict_row else None,
                        "cid": conflict_row["cid"] if conflict_row else cid,
                        "title": (
                            conflict_row["title"]
                            if conflict_row
                            else (blk_row["title"] if blk_row else title)
                        ),
                        "deleted_at": (
                            conflict_row["deleted_at"]
                            if conflict_row
                            else (blk_row["deleted_at"] if blk_row else "")
                        ),
                    },
                }

    # Store original content-addressed once (even for failed/pending/empty files so user can download)
    store_original_file(data, sha256, ext)

    # Convert via MarkItDown
    body, conv_status, err_code, err_msg = convert_file_bytes(data, logical_name)
    non_empty_lines = sum(1 for line in body.splitlines() if line.strip()) if body else 0

    affected_hashes: set[str] = {sha256}
    with get_conn() as conn:
        if confirm_restore:
            conn.execute(
                "DELETE FROM deleted_blocklist WHERE platform = ? AND account_id = ? AND cid = ?",
                (PLATFORM_ID, account_id, cid),
            )

        existing = conn.execute(
            "SELECT * FROM conversations WHERE platform = ? AND account_id = ? AND cid = ?",
            (PLATFORM_ID, account_id, cid),
        ).fetchone()

        if existing:
            old_meta: dict[str, Any] = {}
            try:
                old_meta = json.loads(existing["extra_meta"] or "{}")
            except Exception:
                old_meta = {}
            old_sha = str(old_meta.get("sha256") or "").lower()
            old_ver_no = int(old_meta.get("version_no") or 1)
            if old_sha:
                affected_hashes.add(old_sha)
                # Ensure old version is recorded in file_versions before replacing
                has_old = conn.execute(
                    "SELECT 1 FROM file_versions WHERE conversation_id = ? AND sha256 = ? AND version_no = ?",
                    (existing["id"], old_sha, old_ver_no),
                ).fetchone()
                if not has_old:
                    conn.execute(
                        """
                        INSERT INTO file_versions (
                            conversation_id, account_id, filename, sha256, ext,
                            size_bytes, converted_at, status, version_no
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            existing["id"],
                            account_id,
                            str(old_meta.get("original_filename") or existing["title"]),
                            old_sha,
                            str(old_meta.get("ext") or ext),
                            int(old_meta.get("size_bytes") or 0),
                            str(old_meta.get("converted_at") or existing["last_synced_at"]),
                            str(old_meta.get("conversion_status") or "success"),
                            old_ver_no,
                        ),
                    )
            new_ver_no = old_ver_no + 1 if old_sha != sha256 else old_ver_no

            md_text = _render_markdown_document(
                title=title,
                original_filename=logical_name,
                fmt=fmt,
                size_bytes=size_bytes,
                sha256=sha256,
                converted_at=ts,
                status=conv_status,
                version_no=new_ver_no,
                body=body,
                error_code=err_code,
                error_message=err_msg,
                from_zip=from_zip,
            )
            old_fp = existing["file_path"]
            new_fp = _write_markdown_file(account_name, cid, conv_date, title, md_text)
            if old_fp and old_fp != new_fp:
                try:
                    Path(old_fp).unlink(missing_ok=True)
                except OSError:
                    pass

            ver_count = conn.execute(
                "SELECT COUNT(*) FROM file_versions WHERE conversation_id = ?",
                (existing["id"],),
            ).fetchone()[0]
            # Record new version entry as well so full timeline is queryable
            if old_sha != sha256:
                conn.execute(
                    """
                    INSERT INTO file_versions (
                        conversation_id, account_id, filename, sha256, ext,
                        size_bytes, converted_at, status, version_no
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        existing["id"],
                        account_id,
                        logical_name,
                        sha256,
                        ext,
                        size_bytes,
                        ts,
                        conv_status,
                        new_ver_no,
                    ),
                )
                ver_count += 1

            meta_obj = {
                "source": PLATFORM_ID,
                "original_filename": logical_name,
                "format": fmt,
                "ext": ext,
                "size_bytes": size_bytes,
                "sha256": sha256,
                "converted_at": ts,
                "conversion_status": conv_status,
                "error_code": err_code,
                "error_message": err_msg,
                "version_no": new_ver_no,
                "version_count": max(1, ver_count),
                "from_zip": from_zip,
            }
            conn.execute(
                """
                UPDATE conversations
                SET title = ?, remote_timestamp = ?, conv_date = ?, file_path = ?,
                    turn_count = ?, change_status = 'updated', extra_meta = ?,
                    last_synced_at = ?, deleted_at = ''
                WHERE id = ?
                """,
                (
                    title,
                    remote_ts,
                    conv_date,
                    new_fp,
                    non_empty_lines,
                    json.dumps(meta_obj, ensure_ascii=False),
                    ts,
                    existing["id"],
                ),
            )
            conv_id = int(existing["id"])
            outcome = "failed" if conv_status == "failed" else "updated"
        else:
            md_text = _render_markdown_document(
                title=title,
                original_filename=logical_name,
                fmt=fmt,
                size_bytes=size_bytes,
                sha256=sha256,
                converted_at=ts,
                status=conv_status,
                version_no=1,
                body=body,
                error_code=err_code,
                error_message=err_msg,
                from_zip=from_zip,
            )
            new_fp = _write_markdown_file(account_name, cid, conv_date, title, md_text)
            meta_obj = {
                "source": PLATFORM_ID,
                "original_filename": logical_name,
                "format": fmt,
                "ext": ext,
                "size_bytes": size_bytes,
                "sha256": sha256,
                "converted_at": ts,
                "conversion_status": conv_status,
                "error_code": err_code,
                "error_message": err_msg,
                "version_no": 1,
                "version_count": 1,
                "from_zip": from_zip,
            }
            cur = conn.execute(
                """
                INSERT INTO conversations (
                    platform, account_id, cid, title, is_pinned, remote_timestamp,
                    conv_date, file_path, turn_count, change_status, extra_meta,
                    first_synced_at, last_synced_at, deleted_at
                ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, 'new', ?, ?, ?, '')
                """,
                (
                    PLATFORM_ID,
                    account_id,
                    cid,
                    title,
                    remote_ts,
                    conv_date,
                    new_fp,
                    non_empty_lines,
                    json.dumps(meta_obj, ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            conv_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO file_versions (
                    conversation_id, account_id, filename, sha256, ext,
                    size_bytes, converted_at, status, version_no
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (conv_id, account_id, logical_name, sha256, ext, size_bytes, ts, conv_status),
            )
            outcome = "failed" if conv_status == "failed" else "added"

    recalculate_and_gc_originals(affected_hashes)

    return {
        "filename": logical_name,
        "from_zip": from_zip,
        "outcome": outcome,
        "conversion_status": conv_status,
        "error_code": err_code,
        "error_message": err_msg,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "format": fmt,
        "version_no": meta_obj["version_no"],
        "conversation_id": conv_id,
        "cid": cid,
    }


def _create_job_row(account_id: int, account_name: str, total_files: int) -> str:
    job_id = f"fjob_{uuid.uuid4().hex[:12]}"
    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO file_ingest_jobs (
                id, account_id, account_name, status, total_files, processed_files,
                added_count, updated_count, skipped_count, failed_count,
                deleted_conflict_count, current_file, stop_requested, results_json,
                started_at, finished_at, updated_at
            ) VALUES (?, ?, ?, 'running', ?, 0, 0, 0, 0, 0, 0, '', 0, '[]', ?, '', ?)
            """,
            (job_id, account_id, account_name, total_files, ts, ts),
        )
    return job_id


def _is_job_stop_requested(job_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT stop_requested FROM file_ingest_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    return bool(row and row["stop_requested"])


def _update_job_progress(
    job_id: str,
    *,
    status: str | None = None,
    total_files: int | None = None,
    processed_files: int | None = None,
    added_count: int | None = None,
    updated_count: int | None = None,
    skipped_count: int | None = None,
    failed_count: int | None = None,
    deleted_conflict_count: int | None = None,
    current_file: str | None = None,
    results: list[dict[str, Any]] | None = None,
    finished: bool = False,
) -> None:
    ts = now_str()
    fields: list[str] = ["updated_at = ?"]
    params: list[Any] = [ts]
    if status is not None:
        fields.append("status = ?")
        params.append(status)
    if total_files is not None:
        fields.append("total_files = ?")
        params.append(total_files)
    if processed_files is not None:
        fields.append("processed_files = ?")
        params.append(processed_files)
    if added_count is not None:
        fields.append("added_count = ?")
        params.append(added_count)
    if updated_count is not None:
        fields.append("updated_count = ?")
        params.append(updated_count)
    if skipped_count is not None:
        fields.append("skipped_count = ?")
        params.append(skipped_count)
    if failed_count is not None:
        fields.append("failed_count = ?")
        params.append(failed_count)
    if deleted_conflict_count is not None:
        fields.append("deleted_conflict_count = ?")
        params.append(deleted_conflict_count)
    if current_file is not None:
        fields.append("current_file = ?")
        params.append(current_file)
    if results is not None:
        fields.append("results_json = ?")
        params.append(json.dumps(results, ensure_ascii=False))
    if finished:
        fields.append("finished_at = ?")
        params.append(ts)
    params.append(job_id)
    with get_conn() as conn:
        conn.execute(
            f"UPDATE file_ingest_jobs SET {', '.join(fields)} WHERE id = ?",
            params,
        )


def _format_job_row(row: Any) -> dict[str, Any]:
    d = dict(row)
    raw = d.pop("results_json", "[]")
    try:
        d["results"] = json.loads(raw or "[]")
    except Exception:
        d["results"] = []
    d["stop_requested"] = bool(d.get("stop_requested"))
    return d


def get_job(job_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM file_ingest_jobs WHERE id = ?", (job_id,)).fetchone()
    return _format_job_row(row) if row else None


def get_latest_job(account_id: int | None = None) -> dict[str, Any] | None:
    with get_conn() as conn:
        if account_id is not None:
            row = conn.execute(
                "SELECT * FROM file_ingest_jobs WHERE account_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (account_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM file_ingest_jobs ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
    return _format_job_row(row) if row else None


def request_stop_job(job_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT id, status FROM file_ingest_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return None
        if row["status"] == "running":
            conn.execute(
                "UPDATE file_ingest_jobs SET stop_requested = 1, updated_at = ? WHERE id = ?",
                (now_str(), job_id),
            )
            log_event(
                "INFO",
                "files",
                f"Stop requested for file ingest job {job_id}",
                event_code="files_job_stop_requested",
                event_params={"job_id": job_id},
            )
    return get_job(job_id)


def _record_sync_run(
    account_id: int,
    account_name: str,
    started_at: str,
    status: str,
    total_found: int,
    added: int,
    updated: int,
    unchanged: int,
    failed: int,
    error_message: str = "",
) -> None:
    ts = now_str()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sync_runs (
                platform, account_id, account_name, trigger_type, status,
                started_at, finished_at, total_found, added_count, updated_count,
                unchanged_count, failed_count, error_category, error_message
            ) VALUES (?, ?, ?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (
                PLATFORM_ID,
                account_id,
                account_name,
                status,
                started_at,
                ts,
                total_found,
                added,
                updated,
                unchanged,
                failed,
                error_message,
            ),
        )
        conn.execute(
            "UPDATE accounts SET last_sync_at = ?, last_sync_status = ?, updated_at = ? WHERE id = ?",
            (ts, status, ts, account_id),
        )


def process_upload_batch_sync(
    job_id: str,
    account_id: int,
    account_name: str,
    items: list[tuple[str, bytes]],
    *,
    confirm_restore: bool = False,
) -> dict[str, Any]:
    """Process a batch of uploaded (filename, bytes) tuples sequentially, persisting progress."""
    cfg = load_files_settings()
    max_upload_bytes = cfg["max_upload_mb"] * 1024 * 1024
    started_at = now_str()

    # Expand ZIP entries safely while preserving non-ZIP items
    queue: list[tuple[str, bytes, str]] = []
    results: list[dict[str, Any]] = []
    added = updated = skipped = failed = deleted_conflict = 0

    for raw_name, raw_bytes in items:
        if len(raw_bytes) > max_upload_bytes:
            failed += 1
            results.append(
                {
                    "filename": raw_name,
                    "from_zip": "",
                    "outcome": "failed",
                    "conversion_status": "failed",
                    "error_code": "file_too_large",
                    "error_message": f"File exceeds max upload limit ({cfg['max_upload_mb']} MB)",
                    "size_bytes": len(raw_bytes),
                }
            )
            continue

        ext = normalize_ext(raw_name)
        if ext == ".zip":
            try:
                extracted = safe_extract_zip(raw_bytes, raw_name, cfg=cfg)
                if not extracted:
                    skipped += 1
                    results.append(
                        {
                            "filename": raw_name,
                            "from_zip": "",
                            "outcome": "skipped",
                            "reason_code": "file_zip_empty",
                            "conversion_status": "empty",
                            "size_bytes": len(raw_bytes),
                        }
                    )
                else:
                    for entry in extracted:
                        queue.append((entry.filename, entry.data, entry.from_zip))
            except ZipSafetyError as exc:
                failed += 1
                results.append(
                    {
                        "filename": raw_name,
                        "from_zip": "",
                        "outcome": "failed",
                        "conversion_status": "failed",
                        "error_code": exc.code,
                        "error_message": exc.message,
                        "size_bytes": len(raw_bytes),
                    }
                )
                log_event(
                    "WARNING",
                    "files",
                    f"Rejected ZIP {raw_name}: {exc.code} - {exc.message}",
                    event_code=exc.code,
                    event_params={"filename": raw_name, **exc.params},
                )
        else:
            queue.append((raw_name, raw_bytes, ""))

    total_files = len(results) + len(queue)
    processed = len(results)
    _update_job_progress(
        job_id,
        total_files=total_files,
        processed_files=processed,
        added_count=added,
        updated_count=updated,
        skipped_count=skipped,
        failed_count=failed,
        deleted_conflict_count=deleted_conflict,
        results=results,
    )

    stopped = False
    for fname, fbytes, from_zip in queue:
        if _is_job_stop_requested(job_id):
            stopped = True
            break
        _update_job_progress(job_id, current_file=fname)
        res = ingest_single_file(
            account_id,
            account_name,
            fname,
            fbytes,
            from_zip=from_zip,
            confirm_restore=confirm_restore,
        )
        results.append(res)
        processed += 1
        outcome = res["outcome"]
        if outcome == "added":
            added += 1
        elif outcome == "updated":
            updated += 1
        elif outcome == "skipped":
            skipped += 1
        elif outcome == "deleted_conflict":
            deleted_conflict += 1
        else:
            failed += 1
        _update_job_progress(
            job_id,
            processed_files=processed,
            added_count=added,
            updated_count=updated,
            skipped_count=skipped,
            failed_count=failed,
            deleted_conflict_count=deleted_conflict,
            current_file=fname,
            results=results,
        )

    final_status = "stopped" if stopped else ("partial" if failed > 0 and (added + updated + skipped) > 0 else ("failed" if failed > 0 and (added + updated + skipped) == 0 else "success"))
    _update_job_progress(
        job_id,
        status=final_status,
        current_file="",
        results=results,
        finished=True,
    )
    _record_sync_run(
        account_id,
        account_name,
        started_at,
        final_status,
        total_files,
        added,
        updated,
        skipped + deleted_conflict,
        failed,
    )
    log_event(
        "INFO",
        "files",
        f"File ingest job {job_id} finished ({final_status}): added={added}, updated={updated}, skipped={skipped}, conflict={deleted_conflict}, failed={failed}",
        event_code="files_job_finished",
        event_params={
            "job_id": job_id,
            "status": final_status,
            "added": added,
            "updated": updated,
            "skipped": skipped,
            "deleted_conflict": deleted_conflict,
            "failed": failed,
        },
    )
    return get_job(job_id) or {}


def start_ingest_job(
    account_id: int,
    account_name: str,
    items: list[tuple[str, bytes]],
    *,
    confirm_restore: bool = False,
) -> dict[str, Any]:
    """Create a persistent ingest job and run it asynchronously in a worker thread."""
    job_id = _create_job_row(account_id, account_name, len(items))

    async def _runner() -> None:
        try:
            await asyncio.to_thread(
                process_upload_batch_sync,
                job_id,
                account_id,
                account_name,
                items,
                confirm_restore=confirm_restore,
            )
        finally:
            _active_tasks.pop(job_id, None)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_runner())
        _active_tasks[job_id] = task
    except RuntimeError:
        process_upload_batch_sync(
            job_id,
            account_id,
            account_name,
            items,
            confirm_restore=confirm_restore,
        )
    return get_job(job_id) or {"id": job_id, "status": "running"}
