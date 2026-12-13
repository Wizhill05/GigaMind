"""Media tests: DB helpers, boto3 and llm/embedding layer are faked."""

import hashlib

import pytest

from gigamind import embedding, media

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"\x00" * 64
VECTOR = [0.1] * 768


class FakeS3:
    def __init__(self):
        self.puts = []
        self.heads = []

    def put_object(self, Bucket, Key, Body, ContentType):
        self.puts.append({"Bucket": Bucket, "Key": Key, "Body": Body,
                          "ContentType": ContentType})
        return {}

    def head_object(self, Bucket, Key):
        self.heads.append(Key)
        return {"ContentLength": 1}

    def generate_presigned_url(self, ClientMethod, Params, ExpiresIn):
        return f"https://r2.test/{Params['Key']}?expires={ExpiresIn}"


@pytest.fixture
def fake_store(monkeypatch):
    store = {"by_sha": {}, "by_id": {}}
    s3 = FakeS3()

    def fetch_by_sha(sha256):
        row = store["by_sha"].get(sha256)
        return dict(row) if row else None

    def fetch_by_id(media_id):
        row = store["by_id"].get(media_id)
        return dict(row) if row else None

    def insert(row):
        store["by_sha"][row["sha256"]] = dict(row)
        store["by_id"][row["id"]] = dict(row)
        return dict(row)

    monkeypatch.setattr(media, "_fetch_by_sha256", fetch_by_sha)
    monkeypatch.setattr(media, "_fetch_by_id", fetch_by_id)
    monkeypatch.setattr(media, "_insert_media", insert)
    monkeypatch.setattr(media, "_r2_client", lambda: s3)
    monkeypatch.setattr(media, "_bucket", lambda: "test-bucket")
    return store, s3


def test_store_image_captions_and_embeds(monkeypatch, fake_store):
    store, s3 = fake_store
    llm_calls = []
    embed_calls = []

    def fake_generate(prompt, *, system=None, images=(), **kw):
        llm_calls.append({"prompt": prompt, "images": images})
        return "A red logo on white"

    def fake_embed_media(data, mime_type, caption=""):
        embed_calls.append((data, mime_type, caption))
        return VECTOR

    monkeypatch.setattr("gigamind.llm.generate", fake_generate)
    monkeypatch.setattr("gigamind.embedding.embed_media", fake_embed_media)

    row = media.store_media(PNG, mime_type="image/png", filename="my logo!.png",
                            context_hint="the new logo")

    sha = hashlib.sha256(PNG).hexdigest()
    assert row["sha256"] == sha
    assert row["r2_key"] == f"media/{sha[:2]}/{sha}/my_logo_.png"
    assert row["caption"] == "A red logo on white"
    assert row["embedding"] == VECTOR
    assert row["size_bytes"] == len(PNG)
    assert len(s3.puts) == 1
    assert s3.puts[0]["Key"] == row["r2_key"]
    assert llm_calls and llm_calls[0]["images"] == [(PNG, "image/png")]
    assert "the new logo" in llm_calls[0]["prompt"]
    assert embed_calls == [(PNG, "image/png", "A red logo on white")]


def test_store_dedupes_by_sha256(monkeypatch, fake_store):
    store, s3 = fake_store
    sha = hashlib.sha256(PNG).hexdigest()
    existing = {"id": "med_existing", "sha256": sha,
                "r2_key": f"media/{sha[:2]}/{sha}/logo.png",
                "mime_type": "image/png", "filename": "logo.png",
                "size_bytes": len(PNG), "caption": "old", "embedding": VECTOR}
    store["by_sha"][sha] = existing
    store["by_id"][existing["id"]] = existing

    def fail_generate(*a, **kw):
        raise AssertionError("llm must not be called for a duplicate")

    monkeypatch.setattr("gigamind.llm.generate", fail_generate)
    row = media.store_media(PNG, mime_type="image/png", filename="logo.png")
    assert row["id"] == "med_existing"
    assert s3.puts == []


def test_store_image_with_caption_skips_llm(monkeypatch, fake_store):
    store, s3 = fake_store

    def fail_generate(*a, **kw):
        raise AssertionError("llm must not be called when caption given")

    monkeypatch.setattr("gigamind.llm.generate", fail_generate)
    monkeypatch.setattr("gigamind.embedding.embed_media",
                        lambda data, mime, caption="": VECTOR)
    row = media.store_media(PNG, mime_type="image/png", filename="a.png",
                            caption="given caption")
    assert row["caption"] == "given caption"


def test_store_pdf_uses_context_caption_and_text_embedding(monkeypatch, fake_store):
    store, s3 = fake_store
    text_calls = []

    def fake_generate(*a, **kw):
        raise AssertionError("llm must not caption PDFs")

    monkeypatch.setattr("gigamind.llm.generate", fake_generate)
    monkeypatch.setattr(
        "gigamind.embedding.embed_text",
        lambda text, task_type="RETRIEVAL_DOCUMENT": (
            text_calls.append(text) or VECTOR
        ),
    )
    row = media.store_media(PDF, mime_type="application/pdf",
                            filename="report.pdf",
                            context_hint="the quarterly report")
    assert "quarterly report" in row["caption"]
    assert "report.pdf" in row["caption"]
    assert row["embedding"] == VECTOR
    assert text_calls == [row["caption"]]


def test_embedding_failure_stores_null(monkeypatch, fake_store):
    store, s3 = fake_store

    def boom(*a, **kw):
        raise embedding.EmbeddingUnavailable("down")

    monkeypatch.setattr("gigamind.embedding.embed_media", boom)
    monkeypatch.setattr("gigamind.llm.generate",
                        lambda *a, **kw: "caption text")
    row = media.store_media(PNG, mime_type="image/png", filename="a.png")
    assert row["caption"] == "caption text"
    assert row["embedding"] is None


def test_caption_failure_falls_back_to_context(monkeypatch, fake_store):
    store, s3 = fake_store

    def boom(*a, **kw):
        raise RuntimeError("llm down")

    monkeypatch.setattr("gigamind.llm.generate", boom)
    monkeypatch.setattr("gigamind.embedding.embed_media",
                        lambda data, mime, caption="": VECTOR)
    row = media.store_media(PNG, mime_type="image/png", filename="a.png",
                            context_hint="screenshot of dashboard")
    assert row["caption"] == "screenshot of dashboard a.png"


def test_presign_and_get_media(fake_store):
    store, s3 = fake_store
    sha = hashlib.sha256(PNG).hexdigest()
    row = {"id": "med_1", "sha256": sha, "r2_key": f"media/{sha[:2]}/{sha}/a.png",
           "mime_type": "image/png", "filename": "a.png",
           "size_bytes": len(PNG), "caption": "c", "embedding": VECTOR}
    store["by_id"]["med_1"] = row
    store["by_sha"][sha] = row

    url = media.presign("med_1", ttl=600)
    assert url.startswith("https://r2.test/media/")
    assert "expires=600" in url

    got = media.get_media("med_1")
    assert got["id"] == "med_1"
    assert got["url"].startswith("https://r2.test/")
    assert media.get_media("med_missing") is None
    with pytest.raises(LookupError):
        media.presign("med_missing")
