"""Summarizer tests: template handling, front-matter parsing, long splits."""

import pytest

from gigamind import summarizer

VALID = """---
thread_id: "thread-123"
source: t3
project: resumer
title: "Built the thing"
importance: high
date_start: 2026-10-01
date_end: 2026-10-02
tags: [resumer, api]
memories:
  - kind: project
    project: resumer
    content: "Backend runs on port 8000."
  - kind: identity
    project: null
    content: "Aryan prefers short summaries."
media:
  - id: att1
    context: "the new logo"
---

## Overview & Outcome
Done.

Sources: msg m1
"""


def test_template_path_exists():
    assert summarizer.TEMPLATE_PATH.exists()


def test_parse_valid_summary():
    meta, body = summarizer.parse_summary(VALID)
    assert meta["thread_id"] == "thread-123"
    assert meta["project"] == "resumer"
    assert meta["title"] == "Built the thing"
    assert meta["importance"] == "high"
    assert len(meta["memories"]) == 2
    assert meta["memories"][1]["project"] is None
    assert meta["media"] == [{"id": "att1", "context": "the new logo"}]
    assert body.startswith("## Overview")
    assert "---" not in body.splitlines()[0]


def test_parse_tolerates_missing_optional_keys():
    md = """---
thread_id: t1
project: gigamind
title: Tiny chat
importance: low
---

## Overview & Outcome
Small.

Sources: msg m1
"""
    meta, body = summarizer.parse_summary(md)
    assert meta["memories"] == []
    assert meta["media"] == []
    assert "Small." in body


@pytest.mark.parametrize("missing", ["thread_id", "project", "title", "importance"])
def test_parse_requires_keys(missing):
    lines = [l for l in VALID.splitlines() if not l.startswith(f"{missing}:")]
    with pytest.raises(ValueError, match=missing):
        summarizer.parse_summary("\n".join(lines))


def test_parse_rejects_bad_importance():
    md = VALID.replace("importance: high", "importance: urgent")
    with pytest.raises(ValueError, match="importance"):
        summarizer.parse_summary(md)


def test_parse_rejects_missing_front_matter():
    with pytest.raises(ValueError, match="front matter"):
        summarizer.parse_summary("## Overview\n\nNo front matter here.\n")


def test_parse_rejects_non_list_memories():
    md = VALID.replace("memories:\n  - kind: project\n    project: resumer\n    content: \"Backend runs on port 8000.\"\n  - kind: identity\n    project: null\n    content: \"Aryan prefers short summaries.\"", "memories: nope")
    with pytest.raises(ValueError, match="memories"):
        summarizer.parse_summary(md)


def test_summarize_single_call(monkeypatch):
    calls = []

    def fake_generate(prompt, *, system=None, images=(), **kw):
        calls.append({"prompt": prompt, "system": system})
        return VALID

    monkeypatch.setattr(summarizer.llm, "generate", fake_generate)
    meta = {"thread_id": "thread-123", "project": "resumer",
            "title": "Built the thing", "message_count": 42}
    out = summarizer.summarize_transcript("# T\n\n### [Aryan] x  (msg m1)\n\nhi\n", meta=meta)
    assert out == VALID
    assert len(calls) == 1
    # The template file is the system prompt.
    assert "GigaMind chat summary template" in calls[0]["system"]
    assert "thread-123" in calls[0]["prompt"]
    assert "hi" in calls[0]["prompt"]


def test_summarize_long_transcript_splits_and_merges(monkeypatch):
    calls = []

    def fake_generate(prompt, *, system=None, images=(), **kw):
        calls.append(prompt)
        return VALID

    monkeypatch.setattr(summarizer.llm, "generate", fake_generate)

    filler = "x" * 2000
    chunks = ["MARKER_START"] + [f"filler-{i} " + filler for i in range(330)] + ["MARKER_END"]
    transcript = "\n\n".join(
        f"### [Aryan] 2026-01-01  (msg m{i})\n\n{c}" for i, c in enumerate(chunks)
    )
    assert len(transcript) > 600_000

    out = summarizer.summarize_transcript(
        transcript, meta={"thread_id": "thread-123", "project": "resumer",
                          "title": "Long one"}
    )
    assert out == VALID
    # At least two part calls plus one merge call.
    assert len(calls) >= 3
    first_text_at = next(i for i, p in enumerate(calls) if "MARKER_START" in p)
    last_text_at = next(i for i, p in enumerate(calls) if "MARKER_END" in p)
    assert first_text_at < last_text_at
    # The merge (final) call receives the partial summaries in order.
    assert "Partial summary 1" in calls[-1]


def test_summarize_repairs_missing_optional_meta(monkeypatch):
    broken = """---
thread_id: thread-123
importance: medium
---

## Overview & Outcome
Body without title or project.

Sources: msg m1
"""

    def fake_generate(prompt, *, system=None, images=(), **kw):
        return broken

    monkeypatch.setattr(summarizer.llm, "generate", fake_generate)
    out = summarizer.summarize_transcript(
        "transcript", meta={"thread_id": "thread-123", "project": "resumer",
                            "title": "Fixed Title"}
    )
    meta, body = summarizer.parse_summary(out)
    assert meta["project"] == "resumer"
    assert meta["title"] == "Fixed Title"
    assert "Body without title" in body
