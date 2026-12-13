"""db/config: migrations, ids, slugs, env file, pool."""

import dataclasses
import os
import re

import pytest

from gigamind import config, db

pytestmark = pytest.mark.usefixtures("_migrated_db")


def test_migrate_is_idempotent(db_conn):
    first = db.migrate(db_conn)
    assert first == []
    versions = [
        r["version"]
        for r in db_conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    ]
    assert versions == ["001_init"]
    # Core tables exist.
    names = {
        r["table_name"]
        for r in db_conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        ).fetchall()
    }
    assert {
        "memories", "chats", "chat_chunks", "media", "chat_media",
        "vault_items", "clients", "oauth_state", "jobs", "activity",
    } <= names
    # Second run (fresh connection too) applies nothing and duplicates nothing.
    assert db.migrate() == []
    count = db_conn.execute("SELECT COUNT(*) AS n FROM schema_migrations").fetchone()["n"]
    assert count == 1


def test_indexes_exist(db_conn):
    rows = db_conn.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
    ).fetchall()
    defs = {r["indexname"]: r["indexdef"] for r in rows}
    hnsw = [d for d in defs.values() if "USING hnsw" in d and "halfvec_cosine_ops" in d]
    assert len(hnsw) >= 3  # memories, chat_chunks, media
    gin = [d for d in defs.values() if "USING gin" in d]
    assert len(gin) >= 3  # every tsv column
    assert "memories_project_idx" in defs
    assert "chats_project_idx" in defs
    assert "chat_chunks_chat_id_idx" in defs


def test_connect_uses_dict_rows(db_conn):
    row = db_conn.execute("SELECT 1 AS one, 'x' AS label").fetchone()
    assert row == {"one": 1, "label": "x"}
    assert db_conn.autocommit is False


def test_new_id_format_and_uniqueness():
    ids = [db.new_id("mem") for _ in range(200)]
    assert len(set(ids)) == 200
    for value in ids:
        assert re.fullmatch(r"mem_[a-z2-7]{26}", value), value
    assert db.new_id("chat").startswith("chat_")
    with pytest.raises(ValueError):
        db.new_id("  ")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Resumer", "resumer"),
        ("My Project!", "my-project"),
        ("  spaced   out  ", "spaced-out"),
        ("a/b_c.d", "a-b-c-d"),
        ("--already--slug--", "already-slug"),
        ("", None),
        ("   ", None),
        (None, None),
        ("!!!", None),
    ],
)
def test_slugify_project(raw, expected):
    assert db.slugify_project(raw) == expected


def test_settings_frozen_and_env(monkeypatch):
    fresh = config.Settings(database_url="postgresql://x")
    with pytest.raises(dataclasses.FrozenInstanceError):
        fresh.database_url = "postgresql://y"
    assert fresh.llm_model == "gemini-flash-latest"
    assert fresh.embedding_model == "gemini-embedding-2"
    assert fresh.public_url == "https://memory.aryansingh.space"
    assert fresh.vm_notifications_url == "http://127.0.0.1:10001"
    assert fresh.vault_key_file.endswith("vault.key")

    monkeypatch.setenv("GEMINI_API_KEYS", " k1, k2 ,,k3 ")
    monkeypatch.setenv("GEMINI_API_KEY", "fallback-key")
    assert config._gemini_keys() == ("k1", "k2", "k3")
    monkeypatch.delenv("GEMINI_API_KEYS")
    assert config._gemini_keys() == ("fallback-key",)
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    assert config._gemini_keys() == ("google-key",)


def test_load_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("GM_TEST_A", raising=False)
    path = tmp_path / "env"
    path.write_text(
        "# comment\n\nGM_TEST_A=hello\nexport GM_TEST_B=\"quoted world\"\nGM_TEST_C='single'\nNOEQUALS\n",
        encoding="utf-8",
    )
    parsed = config.load_env_file(path)
    assert parsed == {"GM_TEST_A": "hello", "GM_TEST_B": "quoted world", "GM_TEST_C": "single"}
    assert os.environ["GM_TEST_A"] == "hello"


def test_pool_is_lazy_singleton(db_conn):
    db.close_pool()
    first = db.pool()
    try:
        assert db.pool() is first
        with first.connection() as conn:
            row = conn.execute("SELECT 1 AS one").fetchone()
            assert row["one"] == 1
    finally:
        db.close_pool()
    # After close, pool() recreates.
    second = db.pool()
    assert second is not first
    db.close_pool()
