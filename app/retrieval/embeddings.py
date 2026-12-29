"""Configurable embedding provider (default: Google Gemini gemini-embedding-001) and float32 BLOB helpers."""
from __future__ import annotations

import array
import email.utils
import math
import struct
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

import httpx

from app.db import get_all_settings, set_settings

DEFAULT_PROVIDER = "gemini"
DEFAULT_MODEL = "gemini-embedding-001"
DEFAULT_OUTPUT_DIM = 768
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
# gemini-embedding-001 免费层常见限额约 100 RPM / 30,000 TPM / 1,000 RPD。
# 按 DEFAULT_MAX_CHARS=1200（约 400~600 tokens/块）保守估算：
#   batch_size=20 -> 单批约 8k~12k tokens（低于 30k TPM，留足余量）
#   min_batch_interval_seconds=20.0 -> 3 批/分 = 60 块/分 ≈ 24k TPM（<30k TPM 且 <100 RPM）
DEFAULT_BATCH_SIZE = 20
DEFAULT_MIN_BATCH_INTERVAL_SECONDS = 20.0
MAX_MIN_BATCH_INTERVAL_SECONDS = 300.0

SETTINGS_KEY_PROVIDER = "retrieval_provider"
SETTINGS_KEY_MODEL = "retrieval_model"
SETTINGS_KEY_OUTPUT_DIM = "retrieval_output_dim"
SETTINGS_KEY_BASE_URL = "retrieval_base_url"
SETTINGS_KEY_API_KEY = "retrieval_api_key"
SETTINGS_KEY_BATCH_SIZE = "retrieval_batch_size"
SETTINGS_KEY_MIN_BATCH_INTERVAL = "retrieval_min_batch_interval_seconds"


class EmbeddingError(RuntimeError):
    """Structured embedding error with machine-readable event/error code."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse HTTP Retry-After header (delay-seconds or HTTP-date) into non-negative seconds."""
    if not header_value:
        return None
    raw = str(header_value).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
        return None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


class EmbeddingProvider(Protocol):
    provider_name: str
    model_name: str
    output_dim: int | None

    def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        ...


@dataclass(frozen=True)
class RetrievalConfig:
    provider: str = DEFAULT_PROVIDER
    model: str = DEFAULT_MODEL
    output_dim: int = DEFAULT_OUTPUT_DIM
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    batch_size: int = DEFAULT_BATCH_SIZE
    min_batch_interval_seconds: float = DEFAULT_MIN_BATCH_INTERVAL_SECONDS


def mask_api_key(key: str) -> str:
    """Return a non-reversible masked representation of an API key."""
    val = (key or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "****"
    return f"{val[:4]}****{val[-4:]}"


def load_retrieval_config() -> RetrievalConfig:
    raw = get_all_settings()
    provider = (raw.get(SETTINGS_KEY_PROVIDER) or DEFAULT_PROVIDER).strip().lower() or DEFAULT_PROVIDER
    model = (raw.get(SETTINGS_KEY_MODEL) or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    base_url = (raw.get(SETTINGS_KEY_BASE_URL) or DEFAULT_BASE_URL).strip().rstrip("/") or DEFAULT_BASE_URL
    api_key = (raw.get(SETTINGS_KEY_API_KEY) or "").strip()
    try:
        output_dim = int(raw.get(SETTINGS_KEY_OUTPUT_DIM) or DEFAULT_OUTPUT_DIM)
    except ValueError:
        output_dim = DEFAULT_OUTPUT_DIM
    if output_dim < 0:
        output_dim = 0
    try:
        batch_size = int(raw.get(SETTINGS_KEY_BATCH_SIZE) or DEFAULT_BATCH_SIZE)
    except ValueError:
        batch_size = DEFAULT_BATCH_SIZE
    batch_size = max(1, min(batch_size, 100))
    raw_interval = raw.get(SETTINGS_KEY_MIN_BATCH_INTERVAL)
    if raw_interval is None or str(raw_interval).strip() == "":
        min_interval = DEFAULT_MIN_BATCH_INTERVAL_SECONDS
    else:
        try:
            min_interval = float(raw_interval)
        except ValueError:
            min_interval = DEFAULT_MIN_BATCH_INTERVAL_SECONDS
        if not math.isfinite(min_interval):
            min_interval = DEFAULT_MIN_BATCH_INTERVAL_SECONDS
    min_interval = max(0.0, min(min_interval, MAX_MIN_BATCH_INTERVAL_SECONDS))
    return RetrievalConfig(
        provider=provider,
        model=model,
        output_dim=output_dim,
        base_url=base_url,
        api_key=api_key,
        batch_size=batch_size,
        min_batch_interval_seconds=min_interval,
    )


def get_public_retrieval_config() -> dict[str, Any]:
    cfg = load_retrieval_config()
    has_key = bool(cfg.api_key)
    return {
        "provider": cfg.provider,
        "model": cfg.model,
        "output_dim": cfg.output_dim,
        "base_url": cfg.base_url,
        "batch_size": cfg.batch_size,
        "min_batch_interval_seconds": cfg.min_batch_interval_seconds,
        "has_api_key": has_key,
        "api_key_masked": mask_api_key(cfg.api_key),
        "status": "configured" if has_key else "missing_api_key",
    }


def save_retrieval_config(updates: dict[str, Any]) -> dict[str, Any]:
    current = load_retrieval_config()
    to_save: dict[str, str] = {}

    if "provider" in updates and updates["provider"] is not None:
        prov = str(updates["provider"]).strip().lower()
        if prov != "gemini":
            raise ValueError("retrieval_unsupported_provider")
        to_save[SETTINGS_KEY_PROVIDER] = prov

    if "model" in updates and updates["model"] is not None:
        model = str(updates["model"]).strip()
        if not model:
            raise ValueError("retrieval_invalid_model")
        to_save[SETTINGS_KEY_MODEL] = model

    if "output_dim" in updates and updates["output_dim"] is not None:
        try:
            dim = int(updates["output_dim"])
        except (TypeError, ValueError) as exc:
            raise ValueError("retrieval_invalid_dim") from exc
        if dim != 0 and (dim < 64 or dim > 3072):
            raise ValueError("retrieval_invalid_dim")
        to_save[SETTINGS_KEY_OUTPUT_DIM] = str(dim)

    if "base_url" in updates and updates["base_url"] is not None:
        base_url = str(updates["base_url"]).strip().rstrip("/")
        if base_url and not base_url.startswith(("http://", "https://")):
            raise ValueError("retrieval_invalid_base_url")
        to_save[SETTINGS_KEY_BASE_URL] = base_url or DEFAULT_BASE_URL

    if "batch_size" in updates and updates["batch_size"] is not None:
        try:
            bs = int(updates["batch_size"])
        except (TypeError, ValueError) as exc:
            raise ValueError("retrieval_invalid_batch_size") from exc
        to_save[SETTINGS_KEY_BATCH_SIZE] = str(max(1, min(bs, 100)))

    if "min_batch_interval_seconds" in updates and updates["min_batch_interval_seconds"] is not None:
        try:
            interval = float(updates["min_batch_interval_seconds"])
        except (TypeError, ValueError) as exc:
            raise ValueError("retrieval_invalid_min_interval") from exc
        if not math.isfinite(interval) or interval < 0.0:
            raise ValueError("retrieval_invalid_min_interval")
        clamped = min(interval, MAX_MIN_BATCH_INTERVAL_SECONDS)
        to_save[SETTINGS_KEY_MIN_BATCH_INTERVAL] = str(clamped)

    if "api_key" in updates and updates["api_key"] is not None:
        new_key = str(updates["api_key"]).strip()
        if new_key:
            to_save[SETTINGS_KEY_API_KEY] = new_key
        # Empty string preserves existing key unless explicitly cleared via DELETE endpoint.
        elif not current.api_key:
            to_save[SETTINGS_KEY_API_KEY] = ""

    if to_save:
        set_settings(to_save)
    return get_public_retrieval_config()


def clear_retrieval_api_key() -> dict[str, Any]:
    set_settings({SETTINGS_KEY_API_KEY: ""})
    return get_public_retrieval_config()


def normalize_vector(vec: list[float]) -> list[float]:
    norm_sq = sum(v * v for v in vec)
    if norm_sq <= 0.0:
        return [0.0 for _ in vec]
    inv = 1.0 / math.sqrt(norm_sq)
    return [v * inv for v in vec]


def pack_vector(vec: list[float], *, normalize: bool = True) -> bytes:
    """Pack float list into little-endian float32 BLOB (L2-normalized by default for dot-product cosine)."""
    data = normalize_vector(vec) if normalize else vec
    return struct.pack(f"<{len(data)}f", *data)


def unpack_vector(blob: bytes) -> array.array:
    """Unpack little-endian float32 BLOB into array('f')."""
    arr = array.array("f")
    arr.frombytes(blob)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def dot_product(a: array.array | list[float], b: array.array | list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


class GeminiEmbeddingProvider:
    """Google Gemini embeddings REST client (never logs or leaks API keys)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODEL,
        output_dim: int = DEFAULT_OUTPUT_DIM,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.provider_name = "gemini"
        self.api_key = (api_key or "").strip()
        self.model_name = (model or DEFAULT_MODEL).strip()
        self.output_dim = int(output_dim) if output_dim else None
        self.base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _ensure_key(self) -> None:
        if not self.api_key:
            raise EmbeddingError(
                "retrieval_no_api_key",
                "Gemini embedding API key is not configured",
                status_code=400,
            )

    def _map_http_error(
        self,
        status_code: int,
        body_text: str,
        headers: Any = None,
    ) -> EmbeddingError:
        short = (body_text or "")[:240].replace(self.api_key, "***") if self.api_key else (body_text or "")[:240]
        if status_code in (401, 403):
            return EmbeddingError(
                "retrieval_invalid_api_key",
                f"Embedding API authentication failed (HTTP {status_code})",
                status_code=status_code,
            )
        if status_code == 429:
            retry_after = None
            if headers is not None:
                retry_after = parse_retry_after(headers.get("retry-after") or headers.get("Retry-After"))
            return EmbeddingError(
                "retrieval_rate_limited",
                "Embedding API rate limit hit (HTTP 429)",
                status_code=status_code,
                retry_after_seconds=retry_after,
            )
        if status_code == 400 and ("API_KEY_INVALID" in short or "api key" in short.lower()):
            return EmbeddingError(
                "retrieval_invalid_api_key",
                "Embedding API key rejected by provider (HTTP 400)",
                status_code=status_code,
            )
        return EmbeddingError(
            "retrieval_api_error",
            f"Embedding API returned HTTP {status_code}: {short}",
            status_code=status_code,
        )

    def embed_texts(self, texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
        self._ensure_key()
        if not texts:
            return []

        model_path = self.model_name if self.model_name.startswith("models/") else f"models/{self.model_name}"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

        if len(texts) == 1:
            url = f"{self.base_url}/{model_path}:embedContent"
            payload: dict[str, Any] = {
                "model": model_path,
                "content": {"parts": [{"text": texts[0]}]},
                "taskType": task_type,
            }
            if self.output_dim:
                payload["outputDimensionality"] = self.output_dim
            try:
                with httpx.Client(timeout=self.timeout_seconds) as client:
                    resp = client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise EmbeddingError(
                    "retrieval_network_error",
                    f"Embedding network error: {type(exc).__name__}",
                ) from exc
            if resp.status_code != 200:
                raise self._map_http_error(resp.status_code, resp.text, resp.headers)
            data = resp.json()
            values = ((data.get("embedding") or {}).get("values")) or []
            if not values:
                raise EmbeddingError("retrieval_empty_embedding", "Provider returned empty embedding vector")
            return [[float(v) for v in values]]

        url = f"{self.base_url}/{model_path}:batchEmbedContents"
        requests_body: list[dict[str, Any]] = []
        for t in texts:
            item: dict[str, Any] = {
                "model": model_path,
                "content": {"parts": [{"text": t}]},
                "taskType": task_type,
            }
            if self.output_dim:
                item["outputDimensionality"] = self.output_dim
            requests_body.append(item)
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(url, headers=headers, json={"requests": requests_body})
        except httpx.HTTPError as exc:
            raise EmbeddingError(
                "retrieval_network_error",
                f"Embedding network error: {type(exc).__name__}",
            ) from exc
        if resp.status_code != 200:
            raise self._map_http_error(resp.status_code, resp.text, resp.headers)
        data = resp.json()
        embeddings = data.get("embeddings") or []
        if len(embeddings) != len(texts):
            raise EmbeddingError(
                "retrieval_batch_mismatch",
                f"Expected {len(texts)} embeddings, received {len(embeddings)}",
            )
        out: list[list[float]] = []
        for emb in embeddings:
            values = (emb or {}).get("values") or []
            if not values:
                raise EmbeddingError("retrieval_empty_embedding", "Provider returned empty embedding vector")
            out.append([float(v) for v in values])
        return out


def build_embedding_provider(config: RetrievalConfig | None = None) -> EmbeddingProvider:
    cfg = config or load_retrieval_config()
    if cfg.provider != "gemini":
        raise EmbeddingError(
            "retrieval_unsupported_provider",
            f"Unsupported embedding provider: {cfg.provider}",
            status_code=400,
        )
    return GeminiEmbeddingProvider(
        api_key=cfg.api_key,
        model=cfg.model,
        output_dim=cfg.output_dim,
        base_url=cfg.base_url,
    )
