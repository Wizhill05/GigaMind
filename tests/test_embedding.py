"""Embedding client tests: httpx is faked, no network."""

import pytest

from gigamind import embedding


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = b"{}"

    def json(self):
        return self._payload


def ok_response():
    return FakeResponse(200, {"embedding": {"values": [0.25] * 768}})


@pytest.fixture(autouse=True)
def fresh_pool(monkeypatch):
    monkeypatch.setattr(embedding, "key_pool", embedding.GeminiKeyPool())
    monkeypatch.setattr(embedding.time, "sleep", lambda _s: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")


def test_embed_text_payload_and_result(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers})
        return ok_response()

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    result = embedding.embed_text("hello world", task_type="RETRIEVAL_QUERY")

    assert len(result) == 768
    assert result[0] == pytest.approx(0.25)
    assert len(calls) == 1
    payload = calls[0]["json"]
    assert payload["model"] == "models/gemini-embedding-2"
    assert payload["outputDimensionality"] == 768
    assert payload["taskType"] == "RETRIEVAL_QUERY"
    assert payload["content"] == {"parts": [{"text": "hello world"}]}
    assert calls[0]["headers"]["x-goog-api-key"] == "test-key-1"
    assert calls[0]["url"].endswith(":embedContent")


def test_embed_text_default_task_type(monkeypatch):
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(json)
        return ok_response()

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    embedding.embed_text("some text")
    assert seen["taskType"] == "RETRIEVAL_DOCUMENT"


def test_embed_media_multimodal_parts(monkeypatch):
    import base64

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(json)
        return ok_response()

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    result = embedding.embed_media(png, "image/png", "a red square")

    assert len(result) == 768
    parts = seen["content"]["parts"]
    assert parts[0] == {"text": "a red square"}
    assert parts[1]["inline_data"]["mime_type"] == "image/png"
    assert base64.b64decode(parts[1]["inline_data"]["data"]) == png


def test_empty_text_rejected():
    with pytest.raises(embedding.EmbeddingInputError):
        embedding.embed_text("   ")


def test_mismatched_media_mime_rejected():
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    with pytest.raises(embedding.EmbeddingInputError):
        embedding.embed_media(png, "image/jpeg", "x")


def test_no_key_raises_unavailable(monkeypatch):
    from dataclasses import replace

    from gigamind import config

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)
    # config.settings is frozen at first import (which may have seen a
    # fixture-set key); clear it so no key is visible through any path.
    monkeypatch.setattr(config, "settings",
                        replace(config.settings, gemini_api_keys=()))
    embedding.key_pool = embedding.GeminiKeyPool()
    with pytest.raises(embedding.EmbeddingUnavailable):
        embedding.embed_text("hello")


def test_invalid_vector_rejected(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        return FakeResponse(200, {"embedding": {"values": [0.1] * 10}})

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    with pytest.raises(embedding.EmbeddingUnavailable):
        embedding.embed_text("hello")


def test_nonfinite_vector_rejected(monkeypatch):
    values = [0.1] * 767 + [float("nan")]

    def fake_post(url, json=None, headers=None, timeout=None):
        return FakeResponse(200, {"embedding": {"values": values}})

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    with pytest.raises(embedding.EmbeddingUnavailable):
        embedding.embed_text("hello")


def test_429_rotates_to_next_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "key-one,key-two")
    used_keys = []

    def fake_post(url, json=None, headers=None, timeout=None):
        used_keys.append(headers["x-goog-api-key"])
        if len(used_keys) == 1:
            return FakeResponse(429, {})
        return ok_response()

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    result = embedding.embed_text("hello")
    assert len(result) == 768
    assert len(used_keys) == 2
    assert used_keys[0] != used_keys[1]


def test_non_retryable_status_fails_fast(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(1)
        return FakeResponse(400, {})

    monkeypatch.setattr(embedding.httpx, "post", fake_post)
    with pytest.raises(embedding.EmbeddingUnavailable):
        embedding.embed_text("hello")
    assert len(calls) == 1
