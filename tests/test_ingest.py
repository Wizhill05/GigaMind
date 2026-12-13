"""Ingest + CLI tests: Builder A modules and media storage are faked."""

import json
import sys
import types

import pytest

from gigamind import cli, ingest

SUMMARY = """---
thread_id: "thread-123"
source: t3
project: Resumer
title: "Built the thing"
importance: high
date_start: 2026-10-01
date_end: 2026-10-02
tags: [resumer, api]
memories:
  - kind: project
    project: Resumer
    content: "Backend runs on port 8000."
  - kind: identity
    project: null
    content: "Aryan prefers short summaries."
  - kind: boguskind
    content: "should be skipped"
media:
  - id: att1
    context: "the new logo"
---

## Overview & Outcome
Done.

Sources: msg m1
"""


@pytest.fixture
def fake_a_modules(monkeypatch):
    calls = {"upsert": [], "memories": [], "media": []}

    chats = types.ModuleType("gigamind.chats")

    def upsert_chat(**kwargs):
        calls["upsert"].append(kwargs)
        return {"id": "chat_123", "title": kwargs.get("title")}

    chats.upsert_chat = upsert_chat

    memories = types.ModuleType("gigamind.memories")

    def add_memory(content, kind, project=None, source="unknown",
                   source_ref=None, pinned=False, **kw):
        calls["memories"].append({
            "content": content, "kind": kind, "project": project,
            "source": source, "source_ref": source_ref,
        })
        return {"id": f"mem_{len(calls['memories'])}", "duplicate": False}

    memories.add_memory = add_memory

    monkeypatch.setitem(sys.modules, "gigamind.chats", chats)
    monkeypatch.setitem(sys.modules, "gigamind.memories", memories)

    def fake_store_media(data, *, mime_type, filename=None, caption=None,
                         context_hint=""):
        calls["media"].append({
            "data": data, "mime_type": mime_type, "filename": filename,
            "context_hint": context_hint,
        })
        return {"id": "med_1", "filename": filename}

    monkeypatch.setattr("gigamind.media.store_media", fake_store_media)
    return calls


def _attachment(tmp_path):
    f = tmp_path / "logo.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n fake")
    return {"id": "att1", "name": "logo.png", "mime_type": "image/png",
            "path": str(f), "message_id": "m1"}


def test_ingest_summary_full_pipeline(fake_a_modules, tmp_path):
    calls = fake_a_modules
    meta = {"thread_id": "thread-123", "message_count": 7, "last_msg_id": "m9"}
    result = ingest.ingest_summary(
        SUMMARY, meta=meta, attachments=[_attachment(tmp_path)],
        source="t3", summarizer="gemini-flash-latest",
    )

    assert result["chat"]["id"] == "chat_123"
    assert result["media"] == 1
    assert result["memories"] == 2  # bogus kind skipped

    assert calls["media"][0]["context_hint"] == "the new logo"
    assert calls["media"][0]["filename"] == "logo.png"

    upsert = calls["upsert"][0]
    assert upsert["source"] == "t3"
    assert upsert["external_id"] == "thread-123"
    assert upsert["project"] == "resumer"
    assert upsert["title"] == "Built the thing"
    assert upsert["importance"] == "high"
    assert upsert["summary_md"].startswith("## Overview")
    assert "thread_id" not in upsert["summary_md"].splitlines()[1]
    assert upsert["message_count"] == 7
    assert upsert["last_msg_id"] == "m9"
    assert upsert["summarizer"] == "gemini-flash-latest"
    assert upsert["media"] == [{
        "media_id": "med_1", "source_message_id": "m1",
        "context": "the new logo",
    }]

    mems = calls["memories"]
    assert mems[0]["content"] == "Backend runs on port 8000."
    assert mems[0]["project"] == "resumer"
    assert mems[0]["source_ref"] == "chat_123"
    assert mems[1]["project"] is None  # explicit null stays null
    assert mems[1]["kind"] == "identity"


def test_ingest_skip_importance_adds_no_memories(fake_a_modules):
    calls = fake_a_modules
    md = SUMMARY.replace("importance: high", "importance: skip")
    result = ingest.ingest_summary(md, meta={}, attachments=[],
                                   source="t3", summarizer="m")
    assert result["memories"] == 0
    assert calls["memories"] == []
    assert calls["upsert"][0]["importance"] == "skip"


def test_ingest_missing_attachment_file_is_skipped(fake_a_modules, tmp_path):
    calls = fake_a_modules
    att = {"id": "att1", "name": "logo.png", "mime_type": "image/png",
           "path": str(tmp_path / "nope.png"), "message_id": "m1"}
    result = ingest.ingest_summary(SUMMARY, meta={}, attachments=[att],
                                   source="t3", summarizer="m")
    assert result["media"] == 0
    assert calls["media"] == []
    assert calls["upsert"][0]["media"] == []


def test_ingest_memory_source_override(fake_a_modules):
    calls = fake_a_modules
    ingest.ingest_summary(SUMMARY, meta={}, attachments=[], source="t3",
                          summarizer="m", memory_source="backfill")
    assert calls["memories"][0]["source"] == "backfill"


def test_save_t3_thread_pipeline(fake_a_modules, monkeypatch):
    calls = fake_a_modules

    def fake_export(thread_id):
        return {
            "meta": {"thread_id": thread_id, "project": "resumer",
                     "title": "T", "message_count": 3, "last_msg_id": "m3"},
            "transcript_md": "# T\n\n### [Aryan] x  (msg m1)\n\nhi\n",
            "attachments": [],
        }

    def fake_summarize(transcript_md, *, meta):
        assert meta["thread_id"] == "thread-9"
        return SUMMARY

    monkeypatch.setattr("gigamind.t3.export_thread", fake_export)
    monkeypatch.setattr("gigamind.summarizer.summarize_transcript", fake_summarize)

    result = ingest.save_t3_thread("thread-9", client="my-agent")
    assert result["chat"]["id"] == "chat_123"
    assert calls["memories"][0]["source"] == "my-agent"
    assert calls["memories"][0]["source_ref"] == "chat_123"


def _write_summary(path, thread_id="thread-123"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SUMMARY.replace("thread-123", thread_id), encoding="utf-8")


def test_cli_ingest_summaries_ok_skip_and_error(monkeypatch, tmp_path, capsys):
    summaries = tmp_path / "summaries" / "resumer"
    summaries.mkdir(parents=True)
    good = summaries / "2026-10-01_built.md"
    bad = summaries / "2026-10-02_broken.md"
    _write_summary(good, "thread-good")
    bad.write_text("no front matter\n", encoding="utf-8")

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"threads": [
        {"thread_id": "thread-good", "transcript": "/x/transcript.md",
         "message_count": 5,
         "attachments": [{"id": "att1", "name": "logo.png",
                          "mime_type": "image/png", "path": "/none/logo.png",
                          "message_id": "m1"}]},
    ]}), encoding="utf-8")

    ingested = []

    def fake_ingest(summary_md, *, meta, attachments, source, summarizer,
                    memory_source=None):
        ingested.append({"meta": meta, "attachments": attachments,
                         "memory_source": memory_source})
        return {"chat": {"id": "chat_9"}, "media": 1, "memories": 2}

    monkeypatch.setattr("gigamind.ingest.ingest_summary", fake_ingest)
    monkeypatch.setattr(cli, "_find_existing_chat", lambda s, e: None)

    rc = cli.main(["ingest-summaries", str(tmp_path / "summaries"),
                   "--manifest", str(manifest)])
    out = capsys.readouterr().out
    assert rc == 1  # one bad file
    assert "OK" in out and "2026-10-01_built.md" in out
    assert "ERROR" in out and "2026-10-02_broken.md" in out
    assert "1 ingested" in out and "1 errors" in out
    assert ingested[0]["meta"]["thread_id"] == "thread-good"
    assert ingested[0]["meta"]["message_count"] == 5
    assert ingested[0]["memory_source"] == "backfill"

    # Idempotent skip: existing chat body identical -> no new ingest call.
    calls_before = len(ingested)
    from gigamind import summarizer as s_mod

    _, body = s_mod.parse_summary(good.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        cli, "_find_existing_chat",
        lambda s, e: {"id": "chat_9", "summary_md": body},
    )
    rc2 = cli.main(["ingest-summaries", str(tmp_path / "summaries"),
                    "--manifest", str(manifest)])
    out2 = capsys.readouterr().out
    assert "SKIP" in out2 and "2026-10-01_built.md" in out2
    assert len(ingested) == calls_before
    assert rc2 == 1  # broken file still errors


def test_cli_save_thread_defaults_to_env(monkeypatch, capsys):
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-from-env")
    seen = {}

    def fake_save(thread_id, *, client):
        seen["thread_id"] = thread_id
        seen["client"] = client
        return {"chat": {"id": "chat_env"}, "media": 0, "memories": 0}

    monkeypatch.setattr("gigamind.ingest.save_t3_thread", fake_save)
    rc = cli.main(["save-thread"])
    out = capsys.readouterr().out
    assert rc == 0
    assert seen == {"thread_id": "thread-from-env", "client": "cli"}
    assert "chat_env" in out


def test_cli_save_thread_requires_thread_id(monkeypatch):
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    assert cli.main(["save-thread"]) == 2
