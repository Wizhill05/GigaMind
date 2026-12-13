"""Gemini generateContent client for summaries and image captions.

Uses the same API key pool as gigamind.embedding (spec requirement).
"""

import base64
import time

import httpx

from gigamind.embedding import _get_api_keys, key_pool

_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-flash-latest"


class LLMUnavailable(RuntimeError):
    """The LLM provider could not return usable text."""


def default_model() -> str:
    """Configured LLM model (env GIGAMIND_LLM_MODEL, else config, else default)."""
    import os

    env_value = os.getenv("GIGAMIND_LLM_MODEL")
    if env_value:
        return env_value.strip()
    try:
        from gigamind import config

        settings = getattr(config, "settings", None)
        if settings is not None:
            for name in ("llm_model", "gemini_llm_model", "llm"):
                value = getattr(settings, name, None)
                if value:
                    return str(value).strip()
    except Exception:
        pass
    return DEFAULT_MODEL


def model_name() -> str:
    return default_model()


def _response_text(data) -> str:
    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(
            part.get("text", "") for part in parts if isinstance(part, dict)
        )
    except (KeyError, IndexError, TypeError):
        raise LLMUnavailable("Gemini returned an invalid response") from None
    if not text.strip():
        raise LLMUnavailable("Gemini returned an empty response")
    return text


def generate(
    prompt: str,
    *,
    system: str | None = None,
    images: list = (),
    max_output_tokens: int = 65536,
    temperature: float = 0.2,
) -> str:
    """Generate text, optionally with a system instruction and inline images.

    ``images`` is a sequence of ``(bytes, mime_type)`` tuples.
    """
    keys = _get_api_keys()
    if not keys:
        raise LLMUnavailable("A Gemini API key is required.")
    parts = [{"text": prompt}]
    for data, mime_type in images or ():
        if not isinstance(data, bytes) or not data:
            continue
        parts.append(
            {
                "inline_data": {
                    "mime_type": mime_type,
                    "data": base64.b64encode(data).decode("ascii"),
                }
            }
        )
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "maxOutputTokens": max_output_tokens,
            "temperature": temperature,
        },
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    model = default_model()
    model_path = model if model.startswith("models/") else f"models/{model}"
    url = f"{_API_BASE}/{model_path}:generateContent"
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
                timeout=180,
            )
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ProxyError, OSError) as exc:
            last_error = exc
            if attempt < max_attempts - 1:
                time.sleep(min(2 ** attempt, 5))
            continue
        status = response.status_code
        if status == 200:
            try:
                data = response.json()
            except Exception:
                raise LLMUnavailable("Gemini returned an invalid response") from None
            return _response_text(data)
        if status == 429 or (status == 403 and len(keys) > 1) or 500 <= status <= 599:
            last_error = LLMUnavailable(
                f"Gemini generateContent request failed (HTTP {status})"
            )
            if status in (429, 403):
                key_pool.mark_rate_limited(active_key)
            if attempt < max_attempts - 1 and len(keys) == 1:
                time.sleep(min(2 ** attempt, 5))
            continue
        raise LLMUnavailable(
            f"Gemini generateContent request failed (HTTP {status})"
        ) from None
    raise last_error or LLMUnavailable(
        "Gemini generateContent request failed after retries"
    )
