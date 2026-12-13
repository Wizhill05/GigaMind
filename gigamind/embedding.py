"""Gemini embedding client (ported from v1 gigamind/services/embedding.py).

REST via httpx. Model from settings/env (default ``models/gemini-embedding-2``),
768 dimensions, ``taskType`` support, round-robin key pool with cooldown on
429/403 and bounded retries on 5xx/network errors.
"""

import base64
import math
import os
import threading
import time

import httpx

DEFAULT_DIM = 768
DEFAULT_MODEL = "models/gemini-embedding-2"
MAX_TEXT_BYTES = 32_000
MAX_INLINE_BYTES = 10_000_000
MAX_RESPONSE_BYTES = 250_000
_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


class EmbeddingInputError(ValueError):
    """The caller supplied unsupported or invalid embedding input."""


class EmbeddingUnavailable(RuntimeError):
    """The embedding provider could not return a usable vector."""


def _setting(*names, env=None, default=None):
    """Read a configured value: env var first, then gigamind.config.settings."""
    if env:
        value = os.getenv(env)
        if value:
            return value
    try:
        from gigamind import config

        settings = getattr(config, "settings", None)
        if settings is not None:
            for name in names:
                value = getattr(settings, name, None)
                if value not in (None, ""):
                    return value
    except Exception:
        pass
    return default


def embedding_model() -> str:
    model = _setting(
        "embedding_model", "gemini_embedding_model", "gemini_model",
        env="GEMINI_EMBEDDING_MODEL", default=DEFAULT_MODEL,
    )
    model = str(model).strip()
    return model if model.startswith("models/") else f"models/{model}"


def _get_api_keys() -> list:
    raw = (
        os.getenv("GEMINI_API_KEYS")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEYS")
        or os.getenv("GOOGLE_API_KEY")
        or ""
    )
    keys = []
    if not raw:
        # Fall back to Builder A's config.settings if present.
        try:
            from gigamind import config

            settings = getattr(config, "settings", None)
            configured = None
            if settings is not None:
                for name in ("gemini_api_keys", "gemini_keys", "api_keys"):
                    configured = getattr(settings, name, None)
                    if configured:
                        break
            if isinstance(configured, (list, tuple)):
                keys = [str(k).strip() for k in configured if str(k).strip()]
                return keys
            if isinstance(configured, str):
                raw = configured
        except Exception:
            pass
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        cleaned = part.strip().strip('"').strip("'")
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    return keys


class GeminiKeyPool:
    """Thread-safe round-robin key pool with cooldown tracking (v1 port)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._index = 0
        self._cooldowns = {}

    def get_next_key(self) -> str:
        keys = _get_api_keys()
        if not keys:
            raise EmbeddingUnavailable(
                "A Gemini API key is required (GEMINI_API_KEYS / GEMINI_API_KEY)."
            )
        now = time.time()
        with self._lock:
            for _ in range(len(keys)):
                key = keys[self._index % len(keys)]
                self._index += 1
                if now >= self._cooldowns.get(key, 0):
                    return key
            return min(keys, key=lambda k: self._cooldowns.get(k, 0))

    def mark_rate_limited(self, key: str, retry_delay: float = 3.5):
        with self._lock:
            self._cooldowns[key] = time.time() + max(retry_delay, 3.0)

    def get_pool_status(self) -> dict:
        keys = _get_api_keys()
        now = time.time()
        with self._lock:
            return {
                "total_keys": len(keys),
                "active_keys": sum(1 for k in keys if now >= self._cooldowns.get(k, 0)),
                "cooling_down_keys": sum(
                    1 for k in keys if now < self._cooldowns.get(k, 0)
                ),
            }


key_pool = GeminiKeyPool()
# Shared with gigamind.llm (same key pool, per spec).
get_api_keys = _get_api_keys


def validate_embedding_vector(values):
    """Accept only finite, nonzero vectors of exactly DEFAULT_DIM floats."""
    try:
        valid = (
            isinstance(values, list)
            and len(values) == DEFAULT_DIM
            and all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                and math.isfinite(v)
                for v in values
            )
            and any(v != 0 for v in values)
        )
    except (OverflowError, TypeError):
        valid = False
    if not valid:
        raise EmbeddingUnavailable("Gemini embedding returned an invalid response")
    return [float(v) for v in values]


def _response_vector(data):
    try:
        values = data["embedding"]["values"]
    except (KeyError, TypeError):
        raise EmbeddingUnavailable(
            "Gemini embedding returned an invalid response"
        ) from None
    return validate_embedding_vector(values)


def _sniff_mime(data: bytes):
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _binary_part(data: bytes, mime_type):
    """Build an inline_data part, loosely validating against magic bytes."""
    if not isinstance(data, bytes) or not data:
        raise EmbeddingInputError("Embedding binary input is empty")
    if len(data) > MAX_INLINE_BYTES:
        raise EmbeddingInputError("Embedding binary input exceeds the size limit")
    detected = _sniff_mime(data)
    declared = (mime_type or "").partition(";")[0].strip().lower() or None
    if detected is not None and declared is not None and declared != detected:
        raise EmbeddingInputError("Unsupported or mismatched embedding MIME type")
    effective = detected or declared
    if effective is None or not (
        effective.startswith("image/") or effective == "application/pdf"
    ):
        raise EmbeddingInputError("Unsupported embedding MIME type")
    return {
        "inline_data": {
            "mime_type": effective,
            "data": base64.b64encode(data).decode("ascii"),
        }
    }


def _embed(parts, task_type: str) -> list:
    keys = _get_api_keys()
    if not keys:
        raise EmbeddingUnavailable("A Gemini API key is required.")
    model = embedding_model()
    payload = {
        "model": model,
        "content": {"parts": parts},
        "taskType": task_type,
        "outputDimensionality": DEFAULT_DIM,
    }
    url = f"{_API_BASE}/{model}:embedContent"
    max_attempts = max(len(keys) * 2, 4)
    last_error = None
    for attempt in range(max_attempts):
        active_key = key_pool.get_next_key()
        try:
            response = httpx.post(
                url,
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": active_key,
                },
                timeout=30,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProxyError, OSError) as exc:
            last_error = exc
            if attempt < max_attempts - 1:
                time.sleep(min(2 ** attempt, 5))
            continue
        status = response.status_code
        if status == 200:
            try:
                raw_length = len(response.content) if response.content else 0
                if raw_length > MAX_RESPONSE_BYTES:
                    raise EmbeddingUnavailable(
                        "Gemini embedding returned an invalid response"
                    )
                data = response.json()
            except EmbeddingUnavailable:
                raise
            except Exception:
                raise EmbeddingUnavailable(
                    "Gemini embedding returned an invalid response"
                ) from None
            return _response_vector(data)
        if status == 429 or (status == 403 and len(keys) > 1) or 500 <= status <= 599:
            last_error = EmbeddingUnavailable(
                f"Gemini embedding request failed (HTTP {status})"
            )
            if status == 429 or status == 403:
                key_pool.mark_rate_limited(active_key)
            if attempt < max_attempts - 1 and len(keys) == 1:
                time.sleep(min(2 ** attempt, 5))
            continue
        raise EmbeddingUnavailable(
            f"Gemini embedding request failed (HTTP {status})"
        ) from None
    raise last_error or EmbeddingUnavailable(
        "Gemini embedding request failed after retries"
    )


def embed_text(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list:
    """Embed a piece of text; returns 768 floats."""
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8")) > MAX_TEXT_BYTES
    ):
        raise EmbeddingInputError(
            "Embedding text is empty or exceeds the application byte limit"
        )
    return _embed([{"text": text}], task_type)


def embed_media(data: bytes, mime_type: str, caption: str = "") -> list:
    """Embed media multimodally: caption text plus binary bytes in one call."""
    parts = []
    if caption:
        parts.append({"text": caption})
    parts.append(_binary_part(data, mime_type))
    return _embed(parts, "RETRIEVAL_DOCUMENT")


# v1-compatible name.
generate_embedding = embed_text
