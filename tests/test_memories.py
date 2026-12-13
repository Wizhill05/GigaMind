"""memories: add/duplicate/about_me/list/update/archive."""

import pytest

from gigamind import memories

pytestmark = pytest.mark.usefixtures("fake_embedding", "_migrated_db")


@pytest.fixture
def fake(fake_embedding):
    return fake_embedding


def test_add_and_get(fake):
    row = memories.add_memory("Aryan lives in Pune", "identity", source="test", pinned=True)
    assert row["id"].startswith("mem_")
    assert row["duplicate"] is False
    assert row["project"] is None
    assert row["embedding"] is not None and len(row["embedding"]) == 768
    fetched = memories.get_memory(row["id"])
    assert fetched["content"] == "Aryan lives in Pune"
    assert memories.get_memory("mem_missing") is None
    assert fake.calls and fake.calls[-1][1] == "RETRIEVAL_DOCUMENT"


def test_duplicate_is_noop(fake):
    first = memories.add_memory("  Prefers   dark mode  ", "preference", source="test")
    assert first["content"] == "Prefers dark mode"
    again = memories.add_memory("Prefers dark mode", "preference", source="other-client")
    assert again["duplicate"] is True
    assert again["id"] == first["id"]
    assert memories.list_memories()["total"] == 1


def test_duplicate_only_when_active(fake):
    row = memories.add_memory("Temporary fact", "fact", source="test")
    memories.archive_memory(row["id"])
    fresh = memories.add_memory("Temporary fact", "fact", source="test")
    assert fresh["duplicate"] is False
    assert fresh["id"] != row["id"]


def test_project_slugified_and_kind_validated(fake):
    row = memories.add_memory("Resumer uses Neon", "project", project="Resumer App!", source="test")
    assert row["project"] == "resumer-app"
    with pytest.raises(ValueError):
        memories.add_memory("x", "bogus-kind", source="test")
    with pytest.raises(ValueError):
        memories.add_memory("   ", "fact", source="test")


def test_about_me_rules(fake):
    memories.add_memory("Pinned project secret sauce", "project", project="resumer", source="t", pinned=True)
    memories.add_memory("Aryan Singh", "identity", source="t")
    memories.add_memory("Likes concise answers", "preference", source="t")
    memories.add_memory("Unpinned general fact", "fact", source="t")
    memories.add_memory("Project identity fact", "identity", project="resumer", source="t")
    memories.add_memory("Project preference fact", "preference", project="resumer", source="t")
    archived = memories.add_memory("Archived pinned", "fact", source="t", pinned=True)
    memories.archive_memory(archived["id"])

    contents = [m["content"] for m in memories.about_me()]
    assert contents == [
        "Pinned project secret sauce",  # pinned first (any project/kind)
        "Aryan Singh",
        "Likes concise answers",
    ]


def test_list_filters(fake):
    memories.add_memory("Alpha fact one", "fact", project="resumer", source="t")
    memories.add_memory("Beta fact two", "fact", project="other", source="t")
    memories.add_memory("Alpha preference", "preference", source="t")
    gone = memories.add_memory("Alpha archived", "fact", source="t")
    memories.archive_memory(gone["id"])

    assert memories.list_memories()["total"] == 3
    assert memories.list_memories(include_archived=True)["total"] == 4
    assert memories.list_memories(kind="preference")["total"] == 1
    assert memories.list_memories(project="Resumer")["total"] == 1
    assert memories.list_memories(q="alpha")["total"] == 2
    page = memories.list_memories(limit=2, offset=2)
    assert page["total"] == 3 and len(page["items"]) == 1


def test_update_reembeds_and_clears_project(fake):
    row = memories.add_memory("Old content here", "fact", project="resumer", source="t")
    before = list(row["embedding"])
    calls_before = len(fake.calls)
    updated = memories.update_memory(row["id"], content="Completely new content")
    assert updated["content"] == "Completely new content"
    assert updated["embedding"] != before
    assert len(fake.calls) > calls_before
    # No content change -> no re-embed.
    calls_before = len(fake.calls)
    same = memories.update_memory(row["id"], pinned=True)
    assert same["pinned"] is True
    assert len(fake.calls) == calls_before
    # Explicit project=None clears; omitting leaves unchanged.
    cleared = memories.update_memory(row["id"], project=None)
    assert cleared["project"] is None
    kept = memories.update_memory(row["id"], kind="decision")
    assert kept["kind"] == "decision" and kept["project"] is None

    dup_target = memories.add_memory("Another memory entirely", "fact", source="t")
    with pytest.raises(ValueError):
        memories.update_memory(dup_target["id"], content="Completely new content")
    with pytest.raises(ValueError):
        memories.update_memory("mem_missing", content="x")


def test_embedding_failure_stores_null_but_row_searchable_via_fts(fake):
    fake.fail = True
    row = memories.add_memory("FTS only zebra fact", "fact", source="t")
    assert row["embedding"] is None
    assert memories.list_memories(q="zebra")["total"] == 1
    got = memories.get_memory(row["id"])
    assert got["content"] == "FTS only zebra fact"
    with pytest.raises(ValueError):
        memories.archive_memory("mem_missing")
