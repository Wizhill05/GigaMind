"""search: hybrid RRF ranking, project boost, exclusions, FTS fallback."""

import hashlib

import pytest
from pgvector import HalfVector

from gigamind import chats, db, memories, search

pytestmark = pytest.mark.usefixtures("fake_embedding", "_migrated_db")


@pytest.fixture
def fake(fake_embedding):
    return fake_embedding


def _insert_media(fake, caption, filename="chart.png"):
    conn = db.connect()
    try:
        sha = hashlib.sha256((caption + filename).encode()).hexdigest()
        media_id = db.new_id("med")
        conn.execute(
            "INSERT INTO media (id, sha256, r2_key, mime_type, filename, size_bytes, caption, embedding) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                media_id, sha, f"media/{sha[:2]}/{sha}/{filename}", "image/png",
                filename, 99, caption, HalfVector(fake.vector_for(caption)),
            ),
        )
        conn.commit()
        return media_id
    finally:
        conn.close()


def _chat(**overrides):
    payload = dict(
        source="t3", external_id="search-chat-1", project="resumer",
        title="Tunnel work", importance="high",
        summary_md="## Overview\nDeployed through the tunnel gateway.\nSources: msg m1\n",
        date_start="2026-12-01",
    )
    payload.update(overrides)
    return chats.upsert_chat(**payload)


def test_fusion_ranking_best_match_first(fake):
    strong = memories.add_memory("alpha beta gamma delta epsilon zeta", "fact", source="t")
    memories.add_memory("alpha cooking recipes pasta kitchen dinner", "fact", source="t")
    memories.add_memory("completely unrelated content about gardening", "fact", source="t")
    hits = search.search("alpha beta gamma", sections=("memories",))
    assert hits[0]["id"] == strong["id"]
    assert hits[0]["section"] == "memory"
    assert hits[0]["kind"] == "fact"
    assert hits[0]["score"] > hits[1]["score"]
    assert all(len(h["snippet"]) <= 600 for h in hits)


def test_cross_section_and_sections_filter(fake):
    mem = memories.add_memory("nebula telescope astronomy notes", "fact", source="t")
    chat = _chat(external_id="nebula-chat", title="Nebula session",
                 summary_md="## Overview\nNebula telescope observations logged.\n")
    hits = search.search("nebula telescope", limit=8)
    sections = {h["section"] for h in hits}
    assert {"memory", "chat"} <= sections
    assert mem["id"] in {h["id"] for h in hits}
    chat_hits = [h for h in hits if h["section"] == "chat"]
    assert chat_hits[0]["chat_id"] == chat["id"] and chat_hits[0]["id"] == chat["id"]
    assert chat_hits[0]["heading"] == "Overview"
    assert "Nebula telescope" in chat_hits[0]["snippet"]
    assert chat_hits[0]["date"] == "2026-12-01"

    only_mem = search.search("nebula telescope", sections=("memories",))
    assert only_mem and all(h["section"] == "memory" for h in only_mem)
    only_chat = search.search("nebula telescope", sections=("chats",))
    assert only_chat and all(h["section"] == "chat" for h in only_chat)


def test_project_boost_flips_fts_ranking(fake):
    fake.fail = True  # isolate FTS ranks: top doc rank1, boosted doc rank2
    top = memories.add_memory(
        "zebra zebra zebra zebra zebra stripes savanna grazing habits observed daily",
        "fact", project="otherproj", source="t",
    )
    boosted = memories.add_memory(
        "the quick brown fox jumps over the lazy dog beside the river bank zebra",
        "fact", project="wombat", source="t",
    )
    plain = search.search("zebra", sections=("memories",), limit=2)
    assert [h["id"] for h in plain] == [top["id"], boosted["id"]]

    boosted_hits = search.search("zebra", sections=("memories",), project="Wombat", limit=2)
    assert [h["id"] for h in boosted_hits] == [boosted["id"], top["id"]]
    by_id_plain = {h["id"]: h["score"] for h in plain}
    by_id_boost = {h["id"]: h["score"] for h in boosted_hits}
    assert by_id_boost[boosted["id"]] == pytest.approx(by_id_plain[boosted["id"]] * 1.15)
    assert by_id_boost[top["id"]] == pytest.approx(by_id_plain[top["id"]])


def test_archived_and_skip_excluded(fake):
    mem = memories.add_memory("xylophone unique archived ocurrence", "fact", source="t")
    memories.archive_memory(mem["id"])
    chat = _chat(external_id="arch-chat", summary_md="## Overview\nxylophone archived chat body\n")
    chats.archive_chat(chat["id"])
    skip = _chat(external_id="skip-chat", importance="skip",
                 summary_md="## Overview\nxylophone skip chat body\n")
    hits = search.search("xylophone", limit=8)
    assert hits == []
    assert skip["id"] not in {h["id"] for h in hits}


def test_fts_fallback_when_embedding_fails(fake):
    mem = memories.add_memory("quasar pulsar radio astronomy", "fact", source="t")
    fake.fail = True
    hits = search.search("quasar pulsar", sections=("memories",))
    assert [h["id"] for h in hits] == [mem["id"]]
    assert fake.calls[-1] == ("quasar pulsar", "RETRIEVAL_QUERY")


def test_media_hit_shape(fake):
    media_id = _insert_media(fake, "chartreuse dashboard screenshot of weekly metrics")
    _chat(external_id="media-chat", media=[{"media_id": media_id, "source_message_id": "m1", "context": ""}])
    hits = search.search("chartreuse dashboard", sections=("media",))
    assert hits[0]["id"] == media_id
    assert hits[0]["section"] == "media"
    assert hits[0]["mime_type"] == "image/png"
    assert hits[0]["title"] == "chart.png"
    assert "chartreuse" in hits[0]["snippet"]
    assert "url" not in hits[0]  # caller adds via presign; search must not do boto3


def test_limit_empty_and_no_boto3(fake):
    for i in range(5):
        memories.add_memory(f"commonword entry{i} uniquetoken{i}", "fact", source="t")
    assert len(search.search("commonword", sections=("memories",), limit=2)) == 2
    assert search.search("   ") == []
    assert search.search("commonword", sections=()) == []
    import gigamind.search as search_module

    assert not hasattr(search_module, "boto3")


def test_snippet_capped_at_600(fake):
    long_content = "verbose " + ("fillerword " * 120) + "endmark"
    memories.add_memory(long_content, "fact", source="t")
    hits = search.search("fillerword endmark", sections=("memories",))
    assert hits and len(hits[0]["snippet"]) <= 600


def test_fts_matches_natural_questions_with_all_terms_first(fake, monkeypatch):
    monkeypatch.setattr(search, "_embed_query", lambda q: None)
    full = memories.add_memory("Resumer backend deploy runs through Render", "fact", source="t")
    partial = memories.add_memory("Render free tier sleeps after idle minutes", "fact", source="t")
    memories.add_memory("Unrelated gardening note", "fact", source="t")
    hits = search.search("how did I deploy the resumer backend on render", sections=("memories",))
    ids = [h["id"] for h in hits]
    assert ids[0] == full["id"]
    assert partial["id"] in ids
    assert len(ids) == 2


def test_fts_negation_keeps_strict_semantics(fake, monkeypatch):
    monkeypatch.setattr(search, "_embed_query", lambda q: None)
    keep = memories.add_memory("tunnel gateway notes", "fact", source="t")
    memories.add_memory("tunnel cloudflare notes", "fact", source="t")
    hits = search.search("tunnel -cloudflare", sections=("memories",))
    assert [h["id"] for h in hits] == [keep["id"]]


def test_media_hidden_unless_linked_to_live_chat(fake):
    orphan = _insert_media(fake, "magenta orphan diagram", filename="orphan.png")
    skipped = _insert_media(fake, "magenta skipped diagram", filename="skipped.png")
    archived = _insert_media(fake, "magenta archived diagram", filename="archived.png")
    live = _insert_media(fake, "magenta live diagram", filename="live.png")
    link = lambda m: [{"media_id": m, "source_message_id": "m1", "context": ""}]
    _chat(external_id="skip-chat", importance="skip", media=link(skipped))
    gone = _chat(external_id="archived-chat", media=link(archived))
    chats.archive_chat(gone["id"])
    _chat(external_id="live-chat", media=link(live))
    ids = {h["id"] for h in search.search("magenta diagram", sections=("media",))}
    assert ids == {live}
    assert orphan not in ids
