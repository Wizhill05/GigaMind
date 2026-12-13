"""MCP tools over Streamable HTTP (stateless, JSON): auth, write gating, activity, behaviour."""

import dataclasses
import json

import httpx
import pytest
from starlette.testclient import TestClient
from test_vault import TOKEN as NOTIFY_TOKEN
from test_vault import FakeNotifier

from gigamind import app as app_module
from gigamind import auth, chats, config, db, memories, vault

BASE = "https://memory.test"
SECRET = "s3cr3t-vault-value-77"

EXPECTED_TOOLS = {
    "search", "get_chat", "get_media", "about_me", "remember", "forget", "save_chat",
    "get_save_status", "vault_list", "vault_set", "vault_request_read", "vault_claim",
}


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    new = dataclasses.replace(
        config.settings,
        admin_passphrase="pw",
        vault_key_file=str(tmp_path / "keys" / "vault.key"),
        public_url=BASE,
        vm_notifications_token=NOTIFY_TOKEN,
    )
    monkeypatch.setattr(config, "settings", new)
    monkeypatch.setattr(vault, "DEFAULT_WAIT_SECONDS", 0)
    monkeypatch.setattr(vault.time, "sleep", lambda s: None)
    return new


@pytest.fixture
def notifier(cfg, monkeypatch):
    fake = FakeNotifier()
    monkeypatch.setattr(
        vault,
        "_http_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(fake.handler), timeout=timeout),
    )
    return fake


@pytest.fixture
def media_urls(monkeypatch):
    from gigamind import media

    monkeypatch.setattr(media, "presign", lambda media_id, ttl=1800: f"https://r2.test/{media_id}?sig=1")


@pytest.fixture
def http(cfg, notifier, media_urls, fake_embedding):
    application = app_module.create_app(run_worker=False)
    with TestClient(application, base_url=BASE) as client:
        yield client


@pytest.fixture
def writer(http):
    _, token = auth.create_client("claude-code")
    return token


@pytest.fixture
def reader(http):
    _, token = auth.create_client("readonly-bot", can_write=False)
    return token


def mcp(http, token, method, params=None, headers=None):
    return http.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        },
    )


def call(http, token, name, **arguments):
    """Call a tool; returns (is_error, structured_or_text)."""
    response = mcp(http, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    text = result["content"][0]["text"] if result.get("content") else ""
    if result.get("isError"):
        return True, text
    structured = result.get("structuredContent")
    if structured is not None:
        return False, structured.get("result", structured) if set(structured) == {"result"} else structured
    return False, json.loads(text)


def ok(http, token, name, **arguments):
    is_error, payload = call(http, token, name, **arguments)
    assert not is_error, payload
    return payload


def activity(db_conn, action=None):
    db_conn.rollback()
    sql = "SELECT * FROM activity" + (" WHERE action = %s" if action else "") + " ORDER BY id"
    return db_conn.execute(sql, (action,) if action else ()).fetchall()


# --------------------------------------------------------------------------- protocol


def test_tool_list_matches_the_spec(http, writer):
    response = mcp(http, writer, "tools/list")
    assert response.headers["content-type"].startswith("application/json")  # JSON, not SSE
    tools = {t["name"]: t for t in response.json()["result"]["tools"]}
    assert set(tools) == EXPECTED_TOOLS
    assert tools["search"]["description"].startswith(
        "Aryan's personal memory. Call this whenever a question concerns Aryan, his projects, "
        "past work, preferences or decisions and the answer is not already in your context."
    )
    assert "Only when Aryan explicitly asks to save this chat." in tools["save_chat"]["description"]
    assert tools["vault_set"]["description"] == "Only when Aryan explicitly asks to store something in his vault."
    assert tools["vault_request_read"]["description"].startswith(
        "Only when the task truly needs the secret; Aryan approves each read on his phone."
    )
    assert tools["remember"]["inputSchema"]["required"] == ["content", "kind"]
    assert set(tools["search"]["inputSchema"]["properties"]) == {"query", "sections", "project", "limit"}
    assert tools["save_chat"]["inputSchema"].get("required", []) == []


def test_stateless_calls_need_no_session(http, writer):
    first = mcp(http, writer, "tools/list")
    second = mcp(http, writer, "tools/list")
    assert first.status_code == second.status_code == 200
    assert "mcp-session-id" not in {k.lower() for k in first.headers}


def test_unauthenticated_and_bad_host_rejected(http, writer):
    assert http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    bad_host = mcp(http, writer, "tools/list", headers={"Host": "evil.example"})
    assert bad_host.status_code in (400, 421)


def test_revoked_token_stops_working_mid_session(http):
    row, token = auth.create_client("temp")
    assert not call(http, token, "about_me")[0]
    auth.revoke_client(row["id"])
    assert mcp(http, token, "tools/list").status_code == 401


# --------------------------------------------------------------------------- memories


def test_remember_about_me_forget(http, writer, db_conn):
    mem = ok(http, writer, "remember", content="Aryan's name is Aryan Singh", kind="identity")
    assert mem["kind"] == "identity" and mem["source"] == "claude-code" and not mem.get("duplicate")
    assert "embedding" not in mem and "tsv" not in mem
    again = ok(http, writer, "remember", content="  Aryan's name is   Aryan Singh ", kind="identity")
    assert again["id"] == mem["id"] and again["duplicate"] is True
    ok(http, writer, "remember", content="Prefers dark mode", kind="preference")
    proj = ok(http, writer, "remember", content="GigaMind uses Neon", kind="project", project="Giga Mind!")
    assert proj["project"] == "giga-mind"
    _, md = call(http, writer, "about_me")
    assert md.startswith("# About Aryan") and "## Identity" in md and "## Preferences" in md
    assert "Aryan's name is Aryan Singh" in md and "Prefers dark mode" in md
    assert f"id: {mem['id']}" in md
    assert "GigaMind uses Neon" not in md  # project facts are not core unless pinned
    forgotten = ok(http, writer, "forget", memory_id=mem["id"])
    assert forgotten["archived_at"]
    assert "Aryan Singh" not in call(http, writer, "about_me")[1]


def test_remember_validation_and_forget_unknown(http, writer):
    assert call(http, writer, "remember", content="x", kind="bogus")[0]
    assert call(http, writer, "remember", content="   ", kind="fact")[0]
    assert call(http, writer, "remember", content="x" * 9000, kind="fact")[0]
    is_error, message = call(http, writer, "forget", memory_id="mem_missing")
    assert is_error and "not found" in message


def test_about_me_empty(http, writer):
    assert "No core facts stored yet" in call(http, writer, "about_me")[1]


# --------------------------------------------------------------------------- search / chats / media


def seed_chat():
    return chats.upsert_chat(
        source="t3",
        external_id="thread-1",
        project="gigamind",
        title="Designing the vault",
        importance="high",
        summary_md="## Decision\n\nWe chose AES-256-GCM for the zebra vault.\n\n## Follow-ups\n\nRotate keys yearly.",
        tags=["vault"],
    )


def seed_media(db_conn, chat_id):
    db_conn.execute(
        "INSERT INTO media (id, sha256, r2_key, mime_type, filename, size_bytes, caption) VALUES "
        "('med_1', 'abc', 'media/ab/abc/shot.png', 'image/png', 'shot.png', 10, 'screenshot of the llama dashboard')"
    )
    db_conn.execute(
        "INSERT INTO chat_media (chat_id, media_id, source_message_id, context) VALUES (%s, 'med_1', 'm1', 'dashboard')",
        (chat_id,),
    )
    db_conn.commit()


def test_search_across_sections_with_media_urls(http, writer, db_conn):
    chat = seed_chat()
    seed_media(db_conn, chat["id"])
    memories.add_memory("Aryan loves llama photos", "fact", source="test")
    hits = ok(http, writer, "search", query="llama")["hits"]
    sections = {h["section"] for h in hits}
    assert {"memory", "media"} <= sections
    media_hit = next(h for h in hits if h["section"] == "media")
    assert media_hit["url"] == "https://r2.test/med_1?sig=1"
    chat_hits = ok(http, writer, "search", query="AES-256-GCM zebra", sections=["chats"], project="gigamind")["hits"]
    assert chat_hits and chat_hits[0]["section"] == "chat" and chat_hits[0]["id"] == chat["id"]
    assert not call(http, writer, "search", query="llama", sections=["memories"], limit=1)[0]
    assert call(http, writer, "search", query="llama", sections=["vault"])[0]
    assert call(http, writer, "search", query="  ")[0]
    # Singular names that agents tend to use are accepted.
    singular = ok(http, writer, "search", query="llama", sections=["memory", "images"])["hits"]
    assert {h["section"] for h in singular} <= {"memory", "media"} and singular


def test_get_chat_full_section_and_media(http, writer, db_conn):
    chat = seed_chat()
    seed_media(db_conn, chat["id"])
    full = ok(http, writer, "get_chat", chat_id=chat["id"])
    assert "AES-256-GCM" in full["summary_md"] and "Rotate keys" in full["summary_md"]
    assert full["media"] == [
        {"id": "med_1", "mime_type": "image/png", "filename": "shot.png",
         "caption": "screenshot of the llama dashboard", "context": "dashboard",
         "url": "https://r2.test/med_1?sig=1"}
    ]
    part = ok(http, writer, "get_chat", chat_id=chat["id"], heading="Follow-ups")
    assert "Rotate keys" in part["summary_md"] and "AES" not in part["summary_md"]
    is_error, message = call(http, writer, "get_chat", chat_id="chat_missing")
    assert is_error and "No chat" in message


def test_get_media(http, writer, db_conn):
    seed_media(db_conn, seed_chat()["id"])
    media = ok(http, writer, "get_media", media_id="med_1")
    assert media["caption"] == "screenshot of the llama dashboard" and media["mime_type"] == "image/png"
    assert media["url"] == "https://r2.test/med_1?sig=1"
    assert "r2_key" not in media and "embedding" not in media
    assert call(http, writer, "get_media", media_id="med_nope")[0]


# --------------------------------------------------------------------------- save_chat / jobs


def test_save_chat_t3_enqueues_one_job(http, writer, db_conn):
    queued = ok(http, writer, "save_chat", t3_thread_id="thread-abc")
    assert queued["status"] == "queued" and queued["job_id"].startswith("job_")
    assert ok(http, writer, "save_chat", t3_thread_id="thread-abc")["job_id"] == queued["job_id"]
    job = db_conn.execute("SELECT * FROM jobs").fetchone()
    assert job["kind"] == "save_t3_thread" and job["payload"] == {"thread_id": "thread-abc", "client": "claude-code"}
    status = ok(http, writer, "get_save_status", job_id=queued["job_id"])
    assert status["status"] == "queued" and status["id"] == queued["job_id"]
    assert call(http, writer, "get_save_status", job_id="job_nope")[0]
    assert call(http, writer, "save_chat", t3_thread_id="../etc/passwd")[0]


def test_save_chat_direct_summary(http, writer):
    chat = ok(
        http, writer, "save_chat",
        title="Quick design chat", summary_md="## Outcome\n\nWe picked Neon.", project="GigaMind",
        tags=["db"], importance="high",
    )
    assert chat["title"] == "Quick design chat" and chat["project"] == "gigamind"
    assert chat["importance"] == "high" and chat["source"] == "claude-code" and chat["tags"] == ["db"]
    assert "We picked Neon" in ok(http, writer, "get_chat", chat_id=chat["id"])["summary_md"]


def test_save_chat_argument_rules(http, writer):
    assert call(http, writer, "save_chat")[0]
    assert call(http, writer, "save_chat", title="only title")[0]
    assert call(http, writer, "save_chat", t3_thread_id="t1", title="x", summary_md="y")[0]
    assert call(http, writer, "save_chat", title="x", summary_md="y", importance="urgent")[0]


# --------------------------------------------------------------------------- write gating


def test_read_only_client_cannot_use_write_tools(http, reader, db_conn):
    for name, args in (
        ("remember", {"content": "x", "kind": "fact"}),
        ("forget", {"memory_id": "mem_1"}),
        ("save_chat", {"t3_thread_id": "t1"}),
        ("vault_set", {"label": "l", "value": "v"}),
    ):
        is_error, message = call(http, reader, name, **args)
        assert is_error and "read-only" in message, name
    assert db_conn.execute("SELECT count(*) AS n FROM memories").fetchone()["n"] == 0
    assert db_conn.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0
    assert db_conn.execute("SELECT count(*) AS n FROM vault_items").fetchone()["n"] == 0
    # Read tools still work.
    assert not call(http, reader, "about_me")[0]
    assert not call(http, reader, "search", query="anything")[0]
    assert not call(http, reader, "vault_list")[0]
    rows = activity(db_conn, "remember")
    assert rows and rows[0]["client"] == "readonly-bot" and rows[0]["detail"]["error"] == "read-only client"


# --------------------------------------------------------------------------- activity log


def test_every_call_is_logged_with_truncated_queries(http, writer, db_conn):
    ok(http, writer, "search", query="q" * 500)
    ok(http, writer, "remember", content="Private fact about the user's health", kind="fact")
    ok(http, writer, "about_me")
    rows = activity(db_conn)
    assert [r["action"] for r in rows] == ["search", "remember", "about_me"]
    assert all(r["client"] == "claude-code" for r in rows)
    assert rows[0]["detail"]["query"] == "q" * 200
    assert "health" not in json.dumps(rows[1]["detail"])  # full content is never logged
    assert rows[1]["detail"]["memory_id"].startswith("mem_")


def test_failures_are_logged_too(http, writer, db_conn):
    call(http, writer, "get_chat", chat_id="chat_missing")
    (row,) = activity(db_conn, "get_chat")
    assert "No chat" in row["detail"]["error"]


# --------------------------------------------------------------------------- vault over MCP


def test_vault_tools_end_to_end(http, writer, notifier, db_conn):
    meta = ok(http, writer, "vault_set", label="bank", value=SECRET, category="password", username="al", notes="n")
    assert set(meta) == {"id", "label", "category", "updated_at"}
    assert [i["label"] for i in ok(http, writer, "vault_list")["items"]] == ["bank"]

    pending = ok(http, writer, "vault_request_read", label="bank", reason="log in for the user")
    assert pending["status"] == "pending" and "value" not in pending
    approval = notifier.approvals()[0]
    assert "bank" in approval["action"]["description"] and "claude-code" in approval["action"]["description"]

    assert ok(http, writer, "vault_claim", approval_id=pending["approval_id"])["status"] == "pending"
    notifier.answer(approval["id"], True)
    claimed = ok(http, writer, "vault_claim", approval_id=pending["approval_id"])
    assert claimed["status"] == "approved" and claimed["value"]["value"] == SECRET
    is_error, message = call(http, writer, "vault_claim", approval_id=pending["approval_id"])
    assert is_error and "cannot be claimed" in message

    # The secret is in neither activity nor the audit trail nor notifications.
    dumped = json.dumps([dict(r, created_at=str(r["created_at"])) for r in activity(db_conn)])
    dumped += json.dumps([str(r) for r in db_conn.execute("SELECT * FROM vault_audit").fetchall()])
    assert SECRET not in dumped and "log in for the user" in dumped
    assert SECRET not in notifier.dump()
    assert {"vault_set", "vault_list", "vault_request_read", "vault_claim"} <= {r["action"] for r in activity(db_conn)}


def test_vault_request_approved_inline(http, writer, notifier):
    ok(http, writer, "vault_set", label="bank", value=SECRET)
    notifier.auto = True
    result = ok(http, writer, "vault_request_read", label="bank", reason="needed")
    assert result["status"] == "approved" and result["value"]["value"] == SECRET


def test_vault_denied_over_mcp(http, writer, notifier):
    ok(http, writer, "vault_set", label="bank", value=SECRET)
    notifier.auto = False
    result = ok(http, writer, "vault_request_read", label="bank", reason="needed")
    assert result["status"] == "denied" and "value" not in result


def test_vault_claim_is_bound_to_client_over_mcp(http, writer, notifier):
    _, other = auth.create_client("other-agent")
    ok(http, writer, "vault_set", label="bank", value=SECRET)
    pending = ok(http, writer, "vault_request_read", label="bank", reason="needed")
    notifier.answer(notifier.approvals()[0]["id"], True)
    is_error, message = call(http, other, "vault_claim", approval_id=pending["approval_id"])
    assert is_error and SECRET not in message
    assert ok(http, writer, "vault_claim", approval_id=pending["approval_id"])["value"]["value"] == SECRET


def test_vault_unknown_label_and_unreachable_phone(http, writer, notifier):
    assert call(http, writer, "vault_request_read", label="nope", reason="x")[0]
    ok(http, writer, "vault_set", label="bank", value=SECRET)
    notifier.fail_post = True
    is_error, message = call(http, writer, "vault_request_read", label="bank", reason="x")
    assert is_error and "phone" in message


def test_vault_never_in_search_about_me_or_get_chat(http, writer):
    ok(http, writer, "vault_set", label="zebra-bank-login", value=SECRET, notes="zebra notes")
    for query in ("zebra-bank-login", SECRET, "zebra notes"):
        assert ok(http, writer, "search", query=query)["hits"] == []
    assert "zebra" not in call(http, writer, "about_me")[1]
    assert call(http, writer, "get_chat", chat_id=db.new_id("vlt"))[0]


def test_internal_errors_do_not_leak_details(http, writer, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("postgres://user:password@host/db exploded")

    monkeypatch.setattr(memories, "about_me", boom)
    is_error, message = call(http, writer, "about_me")
    assert is_error and "password" not in message and "RuntimeError" in message


def test_same_named_oauth_registrations_cannot_claim_each_others_vault_grants(cfg, notifier, db_conn):
    def identity(client_id):
        info = auth.OAuthClientInformationFull(
            redirect_uris=["https://a.test/cb"], client_id=client_id, client_name="Claude"
        )
        return auth.ensure_oauth_client(auth.oauth_identity_name(info))

    one, two = identity("aaaaaa-1111"), identity("bbbbbb-2222")
    assert one.id != two.id and one.name != two.name
    vault.vault_set("github", SECRET, client="dashboard", category="password")
    pending = vault.vault_request_read("github", "need it", client=one.name, wait_seconds=0)
    with pytest.raises(vault.VaultError):
        vault.vault_claim(pending["approval_id"], client=two.name)
