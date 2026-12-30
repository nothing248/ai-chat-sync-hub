"""Lightweight R2/S3-compatible remote backup engine (zero extra deps).

Uses standard library AWS SigV4 signing + existing ``httpx`` client, and
optional AES-256-GCM + scrypt envelope encryption via existing ``cryptography``.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlsplit

import httpx

from app.db import get_all_settings, set_settings
from app.logging_util import log_event

# Settings keys
KEY_ENABLED = "remote_backup_enabled"
KEY_ENDPOINT = "remote_backup_endpoint"
KEY_REGION = "remote_backup_region"
KEY_BUCKET = "remote_backup_bucket"
KEY_ACCESS_KEY_ID = "remote_backup_access_key_id"
KEY_SECRET_ACCESS_KEY = "remote_backup_secret_access_key"
KEY_PREFIX = "remote_backup_prefix"
KEY_RETAIN_COUNT = "remote_backup_retain_count"
KEY_INTERVAL_HOURS = "remote_backup_interval_hours"
KEY_PASSPHRASE = "remote_backup_passphrase"

# Status keys
KEY_LAST_AT = "remote_backup_last_at"
KEY_LAST_TS = "remote_backup_last_ts"
KEY_LAST_SIZE = "remote_backup_last_size"
KEY_LAST_KEY = "remote_backup_last_key"
KEY_LAST_STATUS = "remote_backup_last_status"
KEY_LAST_ERROR_CODE = "remote_backup_last_error_code"
KEY_LAST_ERROR_PARAMS = "remote_backup_last_error_params"
KEY_LAST_ENCRYPTED = "remote_backup_last_encrypted"
KEY_LAST_PRUNED = "remote_backup_last_pruned"

DEFAULT_REGION = "auto"
DEFAULT_PREFIX = "gemini-sync-dashboard/"
DEFAULT_RETAIN_COUNT = 7
DEFAULT_INTERVAL_HOURS = 24
MAX_RETAIN_COUNT = 365
MAX_INTERVAL_HOURS = 720
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024

ENCRYPTED_MAGIC = b"GSDBACK1"
_SALT_LEN = 16
_NONCE_LEN = 12
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1

_BACKUP_FILENAME_RE = re.compile(
    r"^gemini-dashboard-backup-\d{8}_\d{6}\.zip(?:\.enc)?$"
)

_remote_backup_lock = asyncio.Lock()


class RemoteBackupError(RuntimeError):
    """Structured error with machine-readable code and non-sensitive params."""

    def __init__(
        self,
        code: str,
        message: str = "",
        params: dict[str, Any] | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.params = params or {}
        self.status_code = status_code


@dataclass(frozen=True)
class RemoteBackupConfig:
    enabled: bool = False
    endpoint: str = ""
    region: str = DEFAULT_REGION
    bucket: str = ""
    access_key_id: str = ""
    secret_access_key: str = ""
    prefix: str = DEFAULT_PREFIX
    retain_count: int = DEFAULT_RETAIN_COUNT
    interval_hours: int = DEFAULT_INTERVAL_HOURS
    passphrase: str = ""

    @property
    def is_complete(self) -> bool:
        return bool(
            self.endpoint
            and self.bucket
            and self.access_key_id
            and self.secret_access_key
        )


def normalize_prefix(raw: str) -> str:
    cleaned = (raw or "").strip().replace("\\", "/").lstrip("/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    if cleaned and not cleaned.endswith("/"):
        cleaned += "/"
    return cleaned


def mask_access_key(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 6:
        return "*" * len(v)
    return f"{v[:2]}{'*' * min(6, len(v) - 6)}{v[-4:]}"


def mask_secret(value: str) -> str:
    if not (value or ""):
        return ""
    return "********"


def encrypt_backup_bytes(data: bytes, passphrase: str) -> bytes:
    """Encrypt backup bytes with scrypt + AES-256-GCM."""
    if not passphrase:
        raise RemoteBackupError("remote_backup_passphrase_required", "Passphrase is required")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError as exc:
        raise RemoteBackupError(
            "remote_backup_crypto_unavailable",
            "cryptography package is not available",
        ) from exc

    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    kdf = Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    key = kdf.derive(passphrase.encode("utf-8"))
    ct = AESGCM(key).encrypt(nonce, data, ENCRYPTED_MAGIC)
    return ENCRYPTED_MAGIC + salt + nonce + ct


def is_encrypted_backup(data: bytes) -> bool:
    return len(data) > len(ENCRYPTED_MAGIC) + _SALT_LEN + _NONCE_LEN and data.startswith(ENCRYPTED_MAGIC)


def decrypt_backup_bytes(data: bytes, passphrase: str) -> bytes:
    """Decrypt a backup envelope produced by ``encrypt_backup_bytes``."""
    if not is_encrypted_backup(data):
        raise RemoteBackupError("remote_backup_invalid_format", "Not an encrypted backup archive")
    if not passphrase:
        raise RemoteBackupError("remote_backup_passphrase_required", "Passphrase required to decrypt backup")
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError as exc:
        raise RemoteBackupError(
            "remote_backup_crypto_unavailable",
            "cryptography package is not available",
        ) from exc

    offset = len(ENCRYPTED_MAGIC)
    salt = data[offset : offset + _SALT_LEN]
    offset += _SALT_LEN
    nonce = data[offset : offset + _NONCE_LEN]
    offset += _NONCE_LEN
    ct = data[offset:]
    kdf = Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    key = kdf.derive(passphrase.encode("utf-8"))
    try:
        return AESGCM(key).decrypt(nonce, ct, ENCRYPTED_MAGIC)
    except InvalidTag as exc:
        raise RemoteBackupError(
            "remote_backup_decrypt_failed",
            "Decryption failed: incorrect passphrase or corrupted backup",
        ) from exc


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sign_sigv4(
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    payload_hash: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    service: str = "s3",
    now: datetime | None = None,
) -> dict[str, str]:
    """Compute AWS Signature Version 4 headers for an HTTP request."""
    dt = now or datetime.now(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parts = urlsplit(url)
    host = parts.netloc
    canonical_uri = quote(parts.path or "/", safe="/-_.~")

    # Sort query parameters per SigV4 spec
    if parts.query:
        pairs = []
        for raw_pair in parts.query.split("&"):
            if "=" in raw_pair:
                k, v = raw_pair.split("=", 1)
                pairs.append((k, v))
            else:
                pairs.append((raw_pair, ""))
        pairs.sort(key=lambda kv: (kv[0], kv[1]))
        canonical_query = "&".join(f"{k}={v}" for k, v in pairs)
    else:
        canonical_query = ""

    signed: dict[str, str] = {k.lower(): " ".join(v.strip().split()) for k, v in headers.items()}
    signed["host"] = host
    signed["x-amz-date"] = amz_date
    signed["x-amz-content-sha256"] = payload_hash

    sorted_keys = sorted(signed.keys())
    canonical_headers = "".join(f"{k}:{signed[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(("AWS4" + secret_access_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = dict(headers)
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_hash
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out


class S3Client:
    """Minimal path-style S3/R2 client over httpx with AWS SigV4."""

    def __init__(
        self,
        config: RemoteBackupConfig,
        *,
        timeout: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self.endpoint = config.endpoint.rstrip("/")
        self.bucket = config.bucket.strip()
        self.region = (config.region or DEFAULT_REGION).strip() or DEFAULT_REGION
        self.timeout = timeout
        self.transport = transport

    def _bucket_url(self, key: str = "", query: dict[str, str] | None = None) -> str:
        clean_key = key.lstrip("/")
        if clean_key:
            encoded_key = quote(clean_key, safe="/-_.~")
            base = f"{self.endpoint}/{quote(self.bucket, safe='-_.~')}/{encoded_key}"
        else:
            base = f"{self.endpoint}/{quote(self.bucket, safe='-_.~')}"
        if query:
            qs = urlencode(sorted(query.items()), quote_via=quote, safe="-_.~")
            return f"{base}?{qs}"
        return base

    def _request(
        self,
        method: str,
        key: str = "",
        *,
        query: dict[str, str] | None = None,
        content: bytes = b"",
        content_type: str = "",
        timeout: float | None = None,
    ) -> httpx.Response:
        url = self._bucket_url(key=key, query=query)
        payload_hash = hashlib.sha256(content).hexdigest()
        req_headers: dict[str, str] = {}
        if content_type:
            req_headers["Content-Type"] = content_type
        signed_headers = _sign_sigv4(
            method=method,
            url=url,
            headers=req_headers,
            payload_hash=payload_hash,
            access_key_id=self.config.access_key_id,
            secret_access_key=self.config.secret_access_key,
            region=self.region,
        )
        try:
            with httpx.Client(
                timeout=timeout or self.timeout,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                return client.request(
                    method,
                    url,
                    headers=signed_headers,
                    content=content if method.upper() in ("PUT", "POST") else None,
                )
        except httpx.TimeoutException as exc:
            raise RemoteBackupError(
                "remote_backup_timeout",
                f"Request timed out: {exc}",
                params={"error": "timeout"},
            ) from exc
        except httpx.HTTPError as exc:
            raise RemoteBackupError(
                "remote_backup_connect_failed",
                f"Connection failed: {type(exc).__name__}",
                params={"error": type(exc).__name__},
            ) from exc

    @staticmethod
    def _raise_for_status(resp: httpx.Response, *, action: str) -> None:
        if 200 <= resp.status_code < 300:
            return
        sc = resp.status_code
        if sc in (401, 403):
            raise RemoteBackupError(
                "remote_backup_auth_failed",
                f"S3 {action} denied (HTTP {sc})",
                params={"status": sc, "action": action},
                status_code=sc,
            )
        if sc == 404:
            code = "remote_backup_bucket_not_found" if action == "head_bucket" else "remote_backup_object_not_found"
            raise RemoteBackupError(
                code,
                f"S3 {action} not found (HTTP 404)",
                params={"status": sc, "action": action},
                status_code=sc,
            )
        raise RemoteBackupError(
            "remote_backup_http_error",
            f"S3 {action} failed (HTTP {sc})",
            params={"status": sc, "action": action},
            status_code=sc,
        )

    def head_bucket(self) -> None:
        resp = self._request("HEAD", timeout=15.0)
        self._raise_for_status(resp, action="head_bucket")

    def put_object(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        resp = self._request("PUT", key=key, content=data, content_type=content_type)
        self._raise_for_status(resp, action="put_object")

    def get_object(self, key: str) -> bytes:
        resp = self._request("GET", key=key)
        self._raise_for_status(resp, action="get_object")
        if len(resp.content) > MAX_DOWNLOAD_BYTES:
            raise RemoteBackupError(
                "remote_backup_too_large",
                "Remote backup exceeds maximum allowed size",
                params={"size": len(resp.content)},
            )
        return resp.content

    def delete_object(self, key: str) -> None:
        resp = self._request("DELETE", key=key)
        if resp.status_code in (200, 204, 404):
            return
        self._raise_for_status(resp, action="delete_object")

    def list_objects(self, prefix: str = "") -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        continuation_token: str | None = None
        for _ in range(50):
            query: dict[str, str] = {"list-type": "2", "max-keys": "1000"}
            if prefix:
                query["prefix"] = prefix
            if continuation_token:
                query["continuation-token"] = continuation_token
            resp = self._request("GET", query=query, timeout=30.0)
            self._raise_for_status(resp, action="list_objects")
            try:
                root = ET.fromstring(resp.content)
            except ET.ParseError as exc:
                raise RemoteBackupError(
                    "remote_backup_invalid_response",
                    "Invalid XML response from S3 endpoint",
                    params={"error": "invalid_xml"},
                ) from exc

            def _strip(tag: str) -> str:
                return tag.split("}", 1)[-1] if "}" in tag else tag

            is_truncated = False
            next_token = ""
            for child in root:
                name = _strip(child.tag)
                if name == "IsTruncated":
                    is_truncated = (child.text or "").strip().lower() == "true"
                elif name == "NextContinuationToken":
                    next_token = (child.text or "").strip()
                elif name == "Contents":
                    item: dict[str, Any] = {}
                    for field in child:
                        fn = _strip(field.tag)
                        if fn == "Key":
                            item["key"] = (field.text or "").strip()
                        elif fn == "Size":
                            try:
                                item["size"] = int((field.text or "0").strip())
                            except ValueError:
                                item["size"] = 0
                        elif fn == "LastModified":
                            item["last_modified"] = (field.text or "").strip()
                    if item.get("key"):
                        results.append(item)

            if not is_truncated or not next_token:
                break
            continuation_token = next_token
        return results


def _safe_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def load_remote_backup_config() -> RemoteBackupConfig:
    s = get_all_settings()
    return RemoteBackupConfig(
        enabled=s.get(KEY_ENABLED, "false") == "true",
        endpoint=(s.get(KEY_ENDPOINT) or "").strip().rstrip("/"),
        region=(s.get(KEY_REGION) or DEFAULT_REGION).strip() or DEFAULT_REGION,
        bucket=(s.get(KEY_BUCKET) or "").strip(),
        access_key_id=(s.get(KEY_ACCESS_KEY_ID) or "").strip(),
        secret_access_key=(s.get(KEY_SECRET_ACCESS_KEY) or "").strip(),
        prefix=normalize_prefix(s.get(KEY_PREFIX, DEFAULT_PREFIX)),
        retain_count=_safe_int(s.get(KEY_RETAIN_COUNT), DEFAULT_RETAIN_COUNT, 1, MAX_RETAIN_COUNT),
        interval_hours=_safe_int(s.get(KEY_INTERVAL_HOURS), DEFAULT_INTERVAL_HOURS, 1, MAX_INTERVAL_HOURS),
        passphrase=(s.get(KEY_PASSPHRASE) or ""),
    )


def get_remote_backup_status() -> dict[str, Any]:
    s = get_all_settings()
    raw_params = s.get(KEY_LAST_ERROR_PARAMS) or ""
    try:
        error_params = json.loads(raw_params) if raw_params else {}
        if not isinstance(error_params, dict):
            error_params = {}
    except json.JSONDecodeError:
        error_params = {}
    try:
        last_size = int(s.get(KEY_LAST_SIZE) or 0)
    except ValueError:
        last_size = 0
    try:
        last_pruned = int(s.get(KEY_LAST_PRUNED) or 0)
    except ValueError:
        last_pruned = 0
    return {
        "status": s.get(KEY_LAST_STATUS) or "",
        "last_at": s.get(KEY_LAST_AT) or "",
        "last_size": last_size,
        "last_key": s.get(KEY_LAST_KEY) or "",
        "last_encrypted": s.get(KEY_LAST_ENCRYPTED) == "true",
        "last_pruned": last_pruned,
        "error_code": s.get(KEY_LAST_ERROR_CODE) or "",
        "error_params": error_params,
    }


def get_public_remote_backup_config() -> dict[str, Any]:
    cfg = load_remote_backup_config()
    return {
        "enabled": cfg.enabled,
        "endpoint": cfg.endpoint,
        "region": cfg.region,
        "bucket": cfg.bucket,
        "prefix": cfg.prefix,
        "retain_count": cfg.retain_count,
        "interval_hours": cfg.interval_hours,
        "has_access_key_id": bool(cfg.access_key_id),
        "access_key_id_masked": mask_access_key(cfg.access_key_id),
        "has_secret_access_key": bool(cfg.secret_access_key),
        "secret_access_key_masked": mask_secret(cfg.secret_access_key),
        "has_passphrase": bool(cfg.passphrase),
        "passphrase_masked": mask_secret(cfg.passphrase),
        "is_configured": cfg.is_complete,
        "last_backup": get_remote_backup_status(),
    }


def build_candidate_config(payload: dict[str, Any]) -> RemoteBackupConfig:
    """Merge incoming partial update with existing DB config without mutating DB."""
    current = load_remote_backup_config()
    enabled = bool(payload["enabled"]) if "enabled" in payload and payload["enabled"] is not None else current.enabled
    endpoint = str(payload["endpoint"]).strip().rstrip("/") if "endpoint" in payload and payload["endpoint"] is not None else current.endpoint
    if endpoint and not (endpoint.startswith("https://") or endpoint.startswith("http://")):
        raise RemoteBackupError(
            "remote_backup_invalid_endpoint",
            "Endpoint must start with https:// or http://",
        )
    region = (str(payload["region"]).strip() if "region" in payload and payload["region"] is not None else current.region) or DEFAULT_REGION
    bucket = str(payload["bucket"]).strip() if "bucket" in payload and payload["bucket"] is not None else current.bucket
    prefix = normalize_prefix(str(payload["prefix"])) if "prefix" in payload and payload["prefix"] is not None else current.prefix
    retain_count = (
        _safe_int(payload["retain_count"], current.retain_count, 1, MAX_RETAIN_COUNT)
        if "retain_count" in payload and payload["retain_count"] is not None
        else current.retain_count
    )
    interval_hours = (
        _safe_int(payload["interval_hours"], current.interval_hours, 1, MAX_INTERVAL_HOURS)
        if "interval_hours" in payload and payload["interval_hours"] is not None
        else current.interval_hours
    )

    access_key_id = current.access_key_id
    if payload.get("clear_credentials"):
        access_key_id = ""
    elif payload.get("access_key_id"):
        access_key_id = str(payload["access_key_id"]).strip()

    secret_access_key = current.secret_access_key
    if payload.get("clear_credentials"):
        secret_access_key = ""
    elif payload.get("secret_access_key"):
        secret_access_key = str(payload["secret_access_key"]).strip()

    passphrase = current.passphrase
    if payload.get("clear_passphrase"):
        passphrase = ""
    elif payload.get("passphrase"):
        passphrase = str(payload["passphrase"])

    return RemoteBackupConfig(
        enabled=enabled,
        endpoint=endpoint,
        region=region,
        bucket=bucket,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        prefix=prefix,
        retain_count=retain_count,
        interval_hours=interval_hours,
        passphrase=passphrase,
    )


def save_remote_backup_config(cfg: RemoteBackupConfig) -> None:
    set_settings(
        {
            KEY_ENABLED: "true" if cfg.enabled else "false",
            KEY_ENDPOINT: cfg.endpoint,
            KEY_REGION: cfg.region,
            KEY_BUCKET: cfg.bucket,
            KEY_ACCESS_KEY_ID: cfg.access_key_id,
            KEY_SECRET_ACCESS_KEY: cfg.secret_access_key,
            KEY_PREFIX: cfg.prefix,
            KEY_RETAIN_COUNT: str(cfg.retain_count),
            KEY_INTERVAL_HOURS: str(cfg.interval_hours),
            KEY_PASSPHRASE: cfg.passphrase,
        }
    )


def _default_client_factory(cfg: RemoteBackupConfig) -> S3Client:
    return S3Client(cfg)


_client_factory: Callable[[RemoteBackupConfig], Any] = _default_client_factory


def get_s3_client(cfg: RemoteBackupConfig) -> Any:
    return _client_factory(cfg)


def _is_managed_backup_key(key: str, prefix: str) -> bool:
    if prefix and not key.startswith(prefix):
        return False
    name = key[len(prefix) :] if prefix else key
    if "/" in name:
        return False
    return bool(_BACKUP_FILENAME_RE.match(name))


def list_remote_backups(cfg: RemoteBackupConfig | None = None) -> list[dict[str, Any]]:
    active = cfg or load_remote_backup_config()
    if not active.is_complete:
        raise RemoteBackupError("remote_backup_not_configured", "Remote backup is not configured")
    client = get_s3_client(active)
    raw_items = client.list_objects(prefix=active.prefix)
    backups: list[dict[str, Any]] = []
    for item in raw_items:
        key = item["key"]
        if not _is_managed_backup_key(key, active.prefix):
            continue
        filename = key[len(active.prefix) :] if active.prefix else key
        backups.append(
            {
                "key": key,
                "filename": filename,
                "size": int(item.get("size") or 0),
                "last_modified": item.get("last_modified") or "",
                "encrypted": filename.endswith(".enc"),
            }
        )
    # Filenames include UTC YYYYMMDD_HHMMSS, so descending filename/last_modified gives newest first.
    backups.sort(key=lambda x: (x["last_modified"], x["filename"]), reverse=True)
    return backups


def prune_old_backups(client: Any, prefix: str, retain_count: int) -> int:
    raw_items = client.list_objects(prefix=prefix)
    managed = [
        item for item in raw_items if _is_managed_backup_key(item["key"], prefix)
    ]
    managed.sort(
        key=lambda x: (
            x.get("last_modified") or "",
            x["key"][len(prefix) :] if prefix else x["key"],
        ),
        reverse=True,
    )
    to_delete = managed[max(1, retain_count) :]
    deleted = 0
    for item in to_delete:
        client.delete_object(item["key"])
        deleted += 1
    return deleted


def _record_status(
    *,
    status: str,
    last_at: str | None = None,
    last_ts: float | None = None,
    size: int = 0,
    key: str = "",
    encrypted: bool = False,
    pruned: int = 0,
    error_code: str = "",
    error_params: dict[str, Any] | None = None,
) -> None:
    updates: dict[str, str] = {
        KEY_LAST_STATUS: status,
        KEY_LAST_SIZE: str(size),
        KEY_LAST_KEY: key,
        KEY_LAST_ENCRYPTED: "true" if encrypted else "false",
        KEY_LAST_PRUNED: str(pruned),
        KEY_LAST_ERROR_CODE: error_code,
        KEY_LAST_ERROR_PARAMS: json.dumps(error_params or {}, ensure_ascii=False),
    }
    if last_at is not None:
        updates[KEY_LAST_AT] = last_at
    if last_ts is not None:
        updates[KEY_LAST_TS] = str(last_ts)
    set_settings(updates)


def run_remote_backup_sync(
    *,
    build_zip_fn: Callable[[], tuple[bytes, str, int, int]],
    trigger_type: str = "manual",
) -> dict[str, Any]:
    """Build full backup zip, optionally encrypt, upload to S3/R2, and prune old backups."""
    cfg = load_remote_backup_config()
    now = datetime.now(timezone.utc)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    now_epoch = now.timestamp()

    if not cfg.is_complete:
        _record_status(
            status="failed",
            last_at=now_str,
            last_ts=now_epoch,
            error_code="remote_backup_not_configured",
        )
        raise RemoteBackupError("remote_backup_not_configured", "Remote backup is not configured")

    log_event(
        "INFO",
        "remote_backup",
        f"Starting remote backup ({trigger_type})",
        event_code="remote_backup_started",
        event_params={"trigger": trigger_type},
    )

    try:
        raw_zip, filename, cookie_count, export_count = build_zip_fn()
        payload = raw_zip
        encrypted = False
        if cfg.passphrase:
            payload = encrypt_backup_bytes(raw_zip, cfg.passphrase)
            filename = f"{filename}.enc"
            encrypted = True

        key = f"{cfg.prefix}{filename}"
        content_type = "application/octet-stream" if encrypted else "application/zip"
        client = get_s3_client(cfg)
        client.put_object(key, payload, content_type=content_type)

        pruned = 0
        try:
            pruned = prune_old_backups(client, cfg.prefix, cfg.retain_count)
            if pruned > 0:
                log_event(
                    "INFO",
                    "remote_backup",
                    f"Pruned {pruned} old remote backup(s) (retain={cfg.retain_count})",
                    event_code="remote_backup_pruned",
                    event_params={"pruned": pruned, "retain": cfg.retain_count},
                )
        except RemoteBackupError as prune_exc:
            log_event(
                "WARNING",
                "remote_backup",
                f"Failed pruning old remote backups: {prune_exc.code}",
                event_code="remote_backup_failed",
                event_params={"error": prune_exc.code},
            )

        _record_status(
            status="ok",
            last_at=now_str,
            last_ts=now_epoch,
            size=len(payload),
            key=key,
            encrypted=encrypted,
            pruned=pruned,
        )
        log_event(
            "INFO",
            "remote_backup",
            f"Remote backup uploaded: {key} ({len(payload)} bytes, encrypted={encrypted}, pruned={pruned})",
            event_code="remote_backup_ok",
            event_params={
                "key": key,
                "size": len(payload),
                "encrypted": encrypted,
                "pruned": pruned,
                "cookies": cookie_count,
                "exports": export_count,
            },
        )
        return {
            "ok": True,
            "key": key,
            "filename": filename,
            "size": len(payload),
            "encrypted": encrypted,
            "pruned": pruned,
            "last_at": now_str,
            "cookie_files": cookie_count,
            "export_files": export_count,
        }
    except RemoteBackupError as exc:
        _record_status(
            status="failed",
            last_at=now_str,
            last_ts=now_epoch,
            error_code=exc.code,
            error_params=exc.params,
        )
        log_event(
            "ERROR",
            "remote_backup",
            f"Remote backup failed ({exc.code})",
            event_code="remote_backup_failed",
            event_params={"error": exc.code},
        )
        raise
    except Exception as exc:
        _record_status(
            status="failed",
            last_at=now_str,
            last_ts=now_epoch,
            error_code="remote_backup_unexpected_error",
            error_params={"error": type(exc).__name__},
        )
        log_event(
            "ERROR",
            "remote_backup",
            f"Remote backup failed unexpectedly: {type(exc).__name__}",
            event_code="remote_backup_failed",
            event_params={"error": type(exc).__name__},
        )
        raise RemoteBackupError(
            "remote_backup_unexpected_error",
            type(exc).__name__,
            params={"error": type(exc).__name__},
        ) from exc


async def run_remote_backup_async(
    *,
    build_zip_fn: Callable[[], tuple[bytes, str, int, int]],
    trigger_type: str = "manual",
) -> dict[str, Any]:
    if _remote_backup_lock.locked():
        raise RemoteBackupError("remote_backup_busy", "A remote backup is already running")
    async with _remote_backup_lock:
        return await asyncio.to_thread(
            run_remote_backup_sync,
            build_zip_fn=build_zip_fn,
            trigger_type=trigger_type,
        )
