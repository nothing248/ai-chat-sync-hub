"""应用配置与默认路径"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("GSD_DATA_DIR", BASE_DIR / "data"))
COOKIES_DIR = DATA_DIR / "cookies"
DB_PATH = DATA_DIR / "dashboard.db"
LOG_FILE = DATA_DIR / "dashboard.log"
DEFAULT_STORAGE_ROOT = Path(os.environ.get("GSD_STORAGE_ROOT", DATA_DIR / "exports"))
STATIC_DIR = BASE_DIR / "static"

NOTIFY_DIR = Path.home() / ".config" / "notify"
TELEGRAM_TOKEN_FILE = NOTIFY_DIR / "telegram-token"
TELEGRAM_CHAT_ID_FILE = NOTIFY_DIR / "telegram-chat-id"

BIND_HOST = os.environ.get("GSD_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("GSD_PORT", "8787"))

DEFAULT_SETTINGS = {
    "storage_root": str(DEFAULT_STORAGE_ROOT),
    "schedule_enabled": "false",
    "schedule_time": "03:00",
    "last_scheduled_date": "",
    "notify_on_summary": "true",
    "notify_on_cookie_invalid": "true",
    "notify_on_failure": "true",
    "sync_delay_seconds": "0.5",
    "sync_max_retries": "2",
    "aimode_delay_seconds": "2.5",
    "aimode_fetch_details": "true",
    "keepalive_enabled": "true",
    "keepalive_interval_minutes": "10",
    "retrieval_provider": "gemini",
    "retrieval_model": "gemini-embedding-001",
    "retrieval_output_dim": "768",
    "retrieval_base_url": "https://generativelanguage.googleapis.com/v1beta",
    "retrieval_batch_size": "20",
    "retrieval_min_batch_interval_seconds": "20.0",
    "remote_backup_enabled": "false",
    "remote_backup_endpoint": "",
    "remote_backup_region": "auto",
    "remote_backup_bucket": "",
    "remote_backup_prefix": "gemini-sync-dashboard/",
    "remote_backup_retain_count": "7",
    "remote_backup_interval_hours": "24",
}


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    COOKIES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(COOKIES_DIR, 0o700)
    except OSError:
        pass
    DEFAULT_STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
