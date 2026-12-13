"""chats: upsert/revision/chunk replacement, get/list/archive/delete."""

import hashlib

import pytest
from pgvector import HalfVector

from gigamind import chats, db

pytestmark = pytest.mark.usefixtures("fake_embedding", "_migrated_db")


@pytest.fixture
def fake(fake_embedding):
    return fake_embedding


def _insert_media(caption, filename="shot.png", mime="image/png"):
    conn = db.connect()
    try:
        sha = hashlib.sha256((caption + filename).encode()).hexdigest()
        media_id = db.new_id("med")
        conn.execute(
            "INSERT INTO media (id, sha256, r2_key, mime_type, filename, size_bytes, caption, embedding) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                media_id, sha, f"media/{sha[:2]}/{sha}/{filename}", mime,
                filename, 1234, caption, HalfVector([0.01] * 768),
            ),
        )
        conn.commit()
        return media_id
    finally:
        conn.close()


def _summary(body="The deployment succeeded via the tunnel."):
    return f"## Overview\n{body}\nSources: msg m1, msg m2\n\n## Details\nTunnel details here.\n"


def _chunks(chat_id):
    conn = db.connect()
    try:
        return conn.execute(
            "SELECT heading, content, source_message_ids FROM chat_chunks "
            "WHERE chat_id = %s ORDER BY ordinal",
            (chat_id,),
        ).fetchall()
    finally:
        conn.close()


def test_upsert_create_chunks_and_media(fake):
    media_id = _insert_media("Screenshot of the dashboard")
    chat = chats.upsert_chat(
        source="t3", external_id="thread-1", project="Resumer", title="Deploy day",
        importance="high", summary_md=_summary(), tags=["Deploy", "neon"],
        date_start="2026-12-01", message_count=42, last_msg_id="m2",
        summarizer="gemini-test",
        media=[{"media_id": media_id, "source_message_id": "m1", "context": "dashboard shot"}],
    )
    assert chat["id"].startswith("chat_")
    assert chat["revision"] == 1
    assert chat["previous_summary"] is None
    assert chat["project"] == "resumer"
    assert chat["tags"] == ["deploy", "neon"]

    rows = _chunks(chat["id"])
    assert [r["heading"] for r in rows] == ["Overview", "Details"]
    assert rows[0]["content"].startswith("Project: resumer | Chat: Deploy day (2026-12-01)")
    assert rows[0]["source_message_ids"] == ["m1", "m2"]
    assert "Sources:" not in rows[0]["content"]

    got = chats.get_chat(chat["id"])
    assert got["summary_md"] == _summary()
    assert got["media"] == [{
        "id": media_id, "mime_type": "image/png", "filename": "shot.png",
        "caption": "Screenshot of the dashboard", "context": "dashboard shot",
    }]


def test_resave_revision_previous_and_replacement(fake):
    media_a = _insert_media("first image")
    media_b = _insert_media("second image")
    first = chats.upsert_chat(
        source="t3", external_id="thread-9", title="Chat nine", importance="medium",
        summary_md=_summary("version one body"),
        media=[{"media_id": media_a, "source_message_id": "m1", "context": "a"}],
    )
    second = chats.upsert_chat(
        source="t3", external_id="thread-9", title="Chat nine", importance="high",
        summary_md="## Overview\nversion two body only\n",
        media=[{"media_id": media_b, "source_message_id": "m9", "context": "b"}],
    )
    assert second["id"] == first["id"]
    assert second["revision"] == 2
    assert second["previous_summary"] == _summary("version one body")
    assert second["importance"] == "high"

    rows = _chunks(second["id"])
    assert len(rows) == 1
    assert "version two body only" in rows[0]["content"]
    assert "version one body" not in rows[0]["content"]

    got = chats.get_chat(second["id"])
    assert [m["id"] for m in got["media"]] == [media_b]


def test_external_none_always_new_and_validation(fake):
    a = chats.upsert_chat(source="manual", title="T", importance="low", summary_md=_summary())
    b = chats.upsert_chat(source="manual", title="T", importance="low", summary_md=_summary())
    assert a["id"] != b["id"] and b["revision"] == 1
    with pytest.raises(ValueError):
        chats.upsert_chat(source="manual", title="", importance="low", summary_md=_summary())
    with pytest.raises(ValueError):
        chats.upsert_chat(source="manual", title="T", importance="urgent", summary_md=_summary())


def test_get_chat_heading_section(fake):
    chat = chats.upsert_chat(
        source="t3", external_id="thread-h", title="Headed", importance="medium",
        summary_md=_summary(),
    )
    section = chats.get_chat(chat["id"], heading="Details")
    assert section["section_heading"] == "Details"
    assert "Tunnel details here." in section["summary_md"]
    assert "deployment succeeded" not in section["summary_md"]
    assert section["chunks"][0]["heading"] == "Details"

    missing = chats.get_chat(chat["id"], heading="No Such Section")
    assert missing["summary_md"] == "" and missing["chunks"] == []
    assert chats.get_chat("chat_missing") is None


def test_list_archive_delete(fake):
    keep = chats.upsert_chat(
        source="t3", external_id="t-keep", project="resumer", title="Keep this",
        importance="high", summary_md=_summary("resumer deployment notes"),
    )
    skip = chats.upsert_chat(
        source="t3", external_id="t-skip", title="Trivial", importance="skip",
        summary_md="## Overview\nquick hello\n",
    )
    assert skip["importance"] == "skip"
    assert chats.list_chats()["total"] == 2
    assert chats.list_chats(project="resumer")["total"] == 1
    assert chats.list_chats(importance="skip")["total"] == 1
    assert chats.list_chats(q="deployment")["total"] >= 1

    chats.archive_chat(keep["id"])
    assert chats.list_chats()["total"] == 1
    assert chats.list_chats(include_archived=True)["total"] == 2

    assert chats.delete_chat(keep["id"]) is True
    assert chats.get_chat(keep["id"]) is None
    assert _chunks(keep["id"]) == []
    assert chats.delete_chat(keep["id"]) is False
    with pytest.raises(ValueError):
        chats.archive_chat("chat_missing")
