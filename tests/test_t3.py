"""T3 export tests against a small fabricated SQLite DB (never the real one)."""

import json
import sqlite3

import pytest

from gigamind import t3


def _payload(obj):
    return json.dumps(obj)


@pytest.fixture
def t3_db(tmp_path):
    db_file = tmp_path / "statev2.sqlite"
    attach_dir = tmp_path / "attachments"
    attach_dir.mkdir()
    (attach_dir / "att1.png").write_bytes(b"\x89PNG fake")

    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE projection_projects (
            project_id text, title text, workspace_root text, deleted_at text);
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id text, project_id text, payload_json text, deleted_at text);
        CREATE TABLE orchestration_v2_projection_messages (
            thread_id text, message_id text, created_at text,
            payload_json text, streaming integer);
        """
    )
    conn.execute(
        "INSERT INTO projection_projects VALUES (?, ?, ?, NULL)",
        ("proj1", "Resumer", str(tmp_path)),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL)",
        ("thread-main", "proj1", _payload({
            "title": "Main thread",
            "providerInstanceId": "opencode",
            "createdAt": "2026-10-01T00:00:00Z",
            "updatedAt": "2026-10-02T00:00:00Z",
            "lineage": {},
        })),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, NULL)",
        ("thread:delegated-1", "proj1", _payload({
            "title": "Child work",
            "providerInstanceId": "pi",
            "createdAt": "2026-10-01T01:00:00Z",
            "updatedAt": "2026-10-01T02:00:00Z",
            "lineage": {"parentThreadId": "thread-main"},
        })),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?)",
        ("thread-deleted", "proj1", _payload({"title": "Gone"}),
         "2026-10-03T00:00:00Z"),
    )

    def msg(tid, mid, created, obj, streaming=0):
        conn.execute(
            "INSERT INTO orchestration_v2_projection_messages "
            "VALUES (?, ?, ?, ?, ?)",
            (tid, mid, created, _payload(obj), streaming),
        )

    msg("thread-main", "m1", "2026-10-01T00:01:00Z", {
        "id": "m1", "role": "user", "createdBy": "user",
        "createdAt": "2026-10-01T00:01:00Z", "text": "hello there",
        "attachments": [{"id": "att1", "name": "logo.png",
                         "mimeType": "image/png", "sizeBytes": 9}],
    })
    msg("thread-main", "m2", "2026-10-01T00:02:00Z", {
        "id": "m2", "role": "assistant", "createdBy": "assistant",
        "createdAt": "2026-10-01T00:02:00Z", "text": "hi back",
    })
    msg("thread-main", "m-stream", "2026-10-01T00:03:00Z", {
        "id": "m-stream", "role": "assistant", "createdBy": "assistant",
        "createdAt": "2026-10-01T00:03:00Z", "text": "partial draft",
    }, streaming=1)
    msg("thread:delegated-1", "c1", "2026-10-01T01:05:00Z", {
        "id": "c1", "role": "assistant", "createdBy": "assistant",
        "createdAt": "2026-10-01T01:05:00Z", "text": "child result",
    })
    conn.commit()
    conn.close()
    return {"db": str(db_file), "attach": str(attach_dir)}


def test_export_thread_includes_children(t3_db):
    out = t3.export_thread("thread-main", db_path=t3_db["db"],
                           attachments_dir=t3_db["attach"])
    meta = out["meta"]
    assert meta["thread_id"] == "thread-main"
    assert meta["title"] == "Main thread"
    assert meta["project"] == "Resumer"
    assert meta["remote"] is None  # tmp dir is not a GitHub-backed repo
    assert meta["message_count"] == 3  # 2 main (streaming excluded) + 1 child
    assert meta["last_msg_id"] == "m2"
    assert meta["date_start"] == "2026-10-01T00:01:00Z"
    assert meta["date_end"] == "2026-10-01T01:05:00Z"
    assert meta["children"] == ["thread:delegated-1"]

    assert out["attachments"] == [{
        "id": "att1",
        "name": "logo.png",
        "mime_type": "image/png",
        "path": t3_db["attach"] + "/att1.png",
        "message_id": "m1",
    }]

    md = out["transcript_md"]
    assert md.startswith("# Main thread")
    assert "- Project: Resumer (None)" in md
    assert "- Thread: thread-main" in md
    assert "### [Aryan] 2026-10-01T00:01:00Z  (msg m1)" in md
    assert "hello there" in md
    assert "[Attachment: logo.png (image/png) id=att1 file=" in md
    assert "partial draft" not in md
    assert "## Delegated child thread: Child work (pi)" in md
    assert "### child [Assistant (pi)]" in md
    assert "child result" in md


def test_export_thread_missing_and_deleted(t3_db):
    with pytest.raises(LookupError, match="not found"):
        t3.export_thread("thread-nope", db_path=t3_db["db"],
                         attachments_dir=t3_db["attach"])
    with pytest.raises(LookupError):
        t3.export_thread("thread-deleted", db_path=t3_db["db"],
                         attachments_dir=t3_db["attach"])


def test_export_thread_via_env_paths(monkeypatch, t3_db):
    monkeypatch.setenv("T3_DB_PATH", t3_db["db"])
    monkeypatch.setenv("T3_ATTACHMENTS_DIR", t3_db["attach"])
    out = t3.export_thread("thread-main")
    assert out["meta"]["message_count"] == 3
    assert out["attachments"][0]["path"].endswith("att1.png")
