"""Dashboard API, session auth, SPA serving, body limits and the background job worker."""

import asyncio
import dataclasses
import json
import time

import httpx
import pytest
from starlette.testclient import TestClient
from test_vault import TOKEN as NOTIFY_TOKEN
from test_vault import FakeNotifier

from gigamind import app as app_module
from gigamind import auth, chats, config, ingest, memories, vault

BASE = "https://memory.test"
PASSPHRASE = "dashboard passphrase"
SECRET = "dash-secret-4242"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    new = dataclasses.replace(
        config.settings,
        admin_passphrase=PASSPHRASE,
        vault_key_file=str(tmp_path / "keys" / "vault.key"),
        public_url=BASE,
        vm_notifications_token=NOTIFY_TOKEN,
    )
    monkeypatch.setattr(config, "settings", new)
    monkeypatch.setattr(app_module, "FAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(app_module, "DASHBOARD_REVEAL_WAIT_SECONDS", 0)
    monkeypatch.setattr(vault.time, "sleep", lambda s: None)
    monkeypatch.setattr(app_module, "FRONTEND_DIST", tmp_path / "no-dist")
    auth.limiter.reset()
    auth.registration_limiter.reset()
    auth._session_key_cache.clear()
    yield new
    auth.limiter.reset()
    auth.registration_limiter.reset()


@pytest.fixture
def notifier(cfg, monkeypatch):
    fake = FakeNotifier()
    monkeypatch.setattr(
        vault,
        "_http_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(fake.handler), timeout=timeout),
    )
    from gigamind import media

    monkeypatch.setattr(media, "presign", lambda media_id, ttl=1800: f"https://r2.test/{media_id}")
    return fake


@pytest.fixture
def anon(cfg, notifier, fake_embedding):
    application = app_module.create_app(run_worker=False)
    with TestClient(application, base_url=BASE, headers={"Origin": BASE}) as client:
        yield client


@pytest.fixture
def bare(cfg, notifier, fake_embedding):
    """A client that sends no Origin header by default."""
    application = app_module.create_app(run_worker=False)
    with TestClient(application, base_url=BASE) as client:
        yield client


@pytest.fixture
def http(anon):
    response = anon.post("/api/login", json={"passphrase": PASSPHRASE})
    assert response.status_code == 200
    return anon


# --------------------------------------------------------------------------- login / session


def test_health_is_public(anon):
    assert anon.get("/health").json() == {"ok": True}


def test_login_sets_a_hardened_cookie(anon):
    response = anon.post("/api/login", json={"passphrase": PASSPHRASE})
    assert response.status_code == 200 and response.json() == {"ok": True}
    cookie = response.headers["set-cookie"]
    for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", f"Max-Age={30 * 24 * 3600}"):
        assert flag.lower() in cookie.lower(), flag
    assert PASSPHRASE not in cookie
    assert anon.get("/api/session").json() == {"ok": True}


def test_wrong_passphrase(anon):
    for body in ({"passphrase": "nope"}, {"passphrase": ""}):
        response = anon.post("/api/login", json=body)
        assert response.status_code == 401
        assert response.json() == {"detail": "That passphrase is not correct."}
        assert "set-cookie" not in response.headers
    assert anon.get("/api/session").status_code == 401


def test_login_validation_error_is_a_sentence(anon):
    response = anon.post("/api/login", json={})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str) and "passphrase" in response.json()["detail"]
    assert anon.post("/api/login", content=b"not json").status_code == 422


def test_login_rate_limit(anon):
    for _ in range(auth.limiter.per_key):
        assert anon.post("/api/login", json={"passphrase": "bad"}).status_code == 401
    locked = anon.post("/api/login", json={"passphrase": PASSPHRASE})
    assert locked.status_code == 429 and "Too many" in locked.json()["detail"]


def test_login_without_configured_passphrase(cfg, monkeypatch, notifier):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, admin_passphrase=""))
    with TestClient(app_module.create_app(run_worker=False), base_url=BASE) as client:
        for body in ({"passphrase": ""}, {"passphrase": "x"}):
            assert client.post("/api/login", json=body, headers={"Origin": BASE}).status_code == 503


def test_logout_clears_the_session(http):
    assert http.get("/api/overview").status_code == 200
    response = http.post("/api/logout")
    assert response.json() == {"ok": True}
    assert 'gm_session=""' in response.headers["set-cookie"] or "Max-Age=0" in response.headers["set-cookie"]
    http.cookies.clear()
    assert http.get("/api/overview").status_code == 401


PROTECTED = [
    ("GET", "/api/overview"), ("GET", "/api/memories"), ("POST", "/api/memories"),
    ("PATCH", "/api/memories/mem_1"), ("DELETE", "/api/memories/mem_1"), ("GET", "/api/chats"),
    ("GET", "/api/chats/chat_1"), ("DELETE", "/api/chats/chat_1"), ("GET", "/api/search?q=a"),
    ("GET", "/api/media/med_1"), ("GET", "/api/vault"), ("POST", "/api/vault"),
    ("DELETE", "/api/vault/x"), ("POST", "/api/vault/x/reveal"), ("POST", "/api/vault/grants/vgr_1/claim"),
    ("GET", "/api/clients"), ("POST", "/api/clients"), ("POST", "/api/clients/cli_1/revoke"),
    ("POST", "/api/save-thread"),
]


@pytest.mark.parametrize("method,path", PROTECTED)
def test_every_api_route_requires_a_session(anon, method, path):
    response = anon.request(method, path, json={} if method in ("POST", "PATCH") else None)
    assert response.status_code == 401
    assert response.json() == {"detail": "Please sign in to continue."}


def test_forged_and_foreign_credentials_are_not_sessions(anon):
    _, bearer = auth.create_client("agent")
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {bearer}"}).status_code == 401
    cookie = auth.make_session_cookie()
    for bad in (cookie[:-2] + "AA", "v1.e30.AAAA", "x"):
        assert anon.get("/api/overview", cookies={auth.SESSION_COOKIE: bad}).status_code == 401
    assert anon.get("/api/overview", cookies={auth.SESSION_COOKIE: cookie}).status_code == 200


def test_cross_origin_writes_are_refused(http):
    ok = http.post("/api/memories", json={"content": "a", "kind": "fact"}, headers={"Origin": BASE})
    assert ok.status_code == 200
    evil = http.post("/api/memories", json={"content": "b", "kind": "fact"}, headers={"Origin": "https://evil.test"})
    assert evil.status_code == 403 and isinstance(evil.json()["detail"], str)
    assert http.get("/api/overview", headers={"Origin": "https://evil.test"}).status_code == 200  # reads only


def test_api_responses_are_not_cached_and_have_security_headers(http):
    response = http.get("/api/overview")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


# --------------------------------------------------------------------------- overview


def test_overview_shape(http, db_conn):
    memories.add_memory("fact one", "fact", source="test")
    memories.add_memory("archived", "fact", source="test")
    memories.archive_memory(memories.list_memories(q="archived")["items"][0]["id"])
    chats.upsert_chat(source="t3", external_id="t", title="T", importance="low", summary_md="## A\n\nbody")
    vault.vault_set("lbl", "v", client="dashboard")
    vault.vault_request_read("lbl", "why", client="dashboard", wait_seconds=0)
    app_module.mcp_server.enqueue_save_thread("thr-1", "dashboard")
    data = http.get("/api/overview").json()
    assert data["counts"] == {"memories": 1, "chats": 1, "media": 0, "vault": 1}
    assert data["pending_vault_grants"] == 1
    assert data["activity"][0]["action"] == "login"  # newest first
    assert set(data["activity"][0]) == {"id", "client", "action", "detail", "created_at"}
    (job,) = data["jobs"]
    assert set(job) == {"id", "kind", "status", "payload", "result", "error", "created_at", "updated_at"}
    assert job["status"] == "queued" and job["payload"]["thread_id"] == "thr-1"


def test_overview_limits(http, db_conn):
    for i in range(60):
        db_conn.execute("INSERT INTO activity (client, action) VALUES ('c', %s)", (f"a{i}",))
    for i in range(25):
        db_conn.execute(
            "INSERT INTO jobs (id, kind, payload, status) VALUES (%s, 'save_t3_thread', '{}', 'done')", (f"job_{i}",)
        )
    db_conn.commit()
    data = http.get("/api/overview").json()
    assert len(data["activity"]) == 50 and len(data["jobs"]) == 20


# --------------------------------------------------------------------------- memories


def test_memories_crud(http, db_conn):
    created = http.post(
        "/api/memories", json={"content": "Aryan likes tea", "kind": "preference", "project": "Home Lab", "pinned": True}
    )
    assert created.status_code == 200
    mem = created.json()
    assert mem["source"] == "dashboard" and mem["project"] == "home-lab" and mem["pinned"] is True
    assert "embedding" not in mem
    assert http.post("/api/memories", json={"content": "Aryan likes tea", "kind": "preference"}).json()["duplicate"] is True
    http.post("/api/memories", json={"content": "Uses Neon", "kind": "project", "project": "gigamind"})
    listing = http.get("/api/memories").json()
    assert listing["total"] == 2 and len(listing["items"]) == 2
    assert [m["content"] for m in http.get("/api/memories", params={"kind": "project"}).json()["items"]] == ["Uses Neon"]
    assert http.get("/api/memories", params={"project": "gigamind"}).json()["total"] == 1
    assert http.get("/api/memories", params={"q": "tea"}).json()["total"] == 1
    assert http.get("/api/memories", params={"limit": 1, "offset": 1}).json()["total"] == 2
    assert http.get("/api/memories", params={"kind": "bogus"}).status_code == 400

    patched = http.patch(f"/api/memories/{mem['id']}", json={"content": "Aryan likes green tea", "pinned": False})
    assert patched.json()["content"] == "Aryan likes green tea" and patched.json()["pinned"] is False
    assert http.patch(f"/api/memories/{mem['id']}", json={"project": None}).json()["project"] is None
    assert http.patch(f"/api/memories/{mem['id']}", json={}).status_code == 400
    assert http.patch("/api/memories/mem_missing", json={"content": "x"}).status_code == 404
    assert http.patch(f"/api/memories/{mem['id']}", json={"kind": "nonsense"}).status_code == 422

    archived = http.delete(f"/api/memories/{mem['id']}")
    assert archived.json()["archived_at"]
    assert http.get("/api/memories").json()["total"] == 1
    assert http.get("/api/memories", params={"include_archived": True}).json()["total"] == 2
    gone = http.delete("/api/memories/mem_missing")
    assert gone.status_code == 404 and isinstance(gone.json()["detail"], str)
    assert http.post("/api/memories", json={"content": "x", "kind": "weird"}).status_code == 422
    assert http.post("/api/memories", json={"content": "", "kind": "fact"}).status_code == 422


# --------------------------------------------------------------------------- chats / search / media


def seed(db_conn):
    chat = chats.upsert_chat(
        source="t3", external_id="th1", project="gigamind", title="Vault design", importance="high",
        summary_md="## Decision\n\nUse AES-GCM for the zebra vault.\n\n## Next\n\nRotate keys.",
    )
    db_conn.execute(
        "INSERT INTO media (id, sha256, r2_key, mime_type, filename, size_bytes, caption) VALUES "
        "('med_1', 'abc', 'k/abc', 'image/png', 'a.png', 5, 'llama diagram')"
    )
    db_conn.execute("INSERT INTO chat_media (chat_id, media_id, context) VALUES (%s, 'med_1', 'diagram')", (chat["id"],))
    db_conn.commit()
    return chat


def test_chats_endpoints(http, db_conn):
    chat = seed(db_conn)
    chats.upsert_chat(source="t3", external_id="th2", project="other", title="Other", importance="low", summary_md="## A\n\nx")
    listing = http.get("/api/chats").json()
    assert listing["total"] == 2 and {c["title"] for c in listing["items"]} == {"Vault design", "Other"}
    assert http.get("/api/chats", params={"project": "gigamind"}).json()["total"] == 1
    assert http.get("/api/chats", params={"importance": "high"}).json()["total"] == 1
    assert http.get("/api/chats", params={"q": "zebra"}).json()["total"] == 1
    assert http.get("/api/chats", params={"importance": "meh"}).status_code == 400
    detail = http.get(f"/api/chats/{chat['id']}").json()
    assert "AES-GCM" in detail["summary_md"] and detail["title"] == "Vault design"
    assert detail["media"] == [
        {"id": "med_1", "mime_type": "image/png", "filename": "a.png", "caption": "llama diagram",
         "context": "diagram", "url": "https://r2.test/med_1"}
    ]
    assert http.get("/api/chats/chat_nope").status_code == 404
    assert http.delete(f"/api/chats/{chat['id']}").json()["archived_at"]
    assert http.get("/api/chats").json()["total"] == 1
    assert http.delete("/api/chats/chat_nope").status_code == 404


def test_search_and_media_endpoints(http, db_conn):
    seed(db_conn)
    memories.add_memory("Aryan keeps llama photos", "fact", source="test")
    hits = http.get("/api/search", params={"q": "llama"}).json()["hits"]
    assert {"memory", "media"} <= {h["section"] for h in hits}
    assert next(h for h in hits if h["section"] == "media")["url"] == "https://r2.test/med_1"
    only = http.get("/api/search", params={"q": "zebra", "sections": "chats", "project": "gigamind"}).json()["hits"]
    assert only and {h["section"] for h in only} == {"chat"}
    assert http.get("/api/search", params={"q": "x", "sections": "vault"}).status_code == 400
    assert http.get("/api/search").status_code == 422
    media = http.get("/api/media/med_1").json()
    assert media["caption"] == "llama diagram" and media["url"] == "https://r2.test/med_1"
    assert "r2_key" not in media
    assert http.get("/api/media/med_none").status_code == 404


def test_search_never_returns_vault_items(http):
    http.post("/api/vault", json={"label": "zebra-login", "value": SECRET, "notes": "zebra"})
    assert http.get("/api/search", params={"q": "zebra-login"}).json()["hits"] == []
    assert http.get("/api/search", params={"q": SECRET}).json()["hits"] == []


# --------------------------------------------------------------------------- vault


def test_vault_crud_returns_metadata_only(http, db_conn):
    created = http.post(
        "/api/vault", json={"label": "bank", "value": SECRET, "category": "password", "username": "al", "url": "https://b.test"}
    )
    assert created.status_code == 200 and set(created.json()) == {"id", "label", "category", "updated_at"}
    assert SECRET not in created.text
    listing = http.get("/api/vault").json()
    assert [i["label"] for i in listing["items"]] == ["bank"] and SECRET not in json.dumps(listing)
    assert http.post("/api/vault", json={"label": "x", "value": "v", "category": "bogus"}).status_code == 400
    assert http.post("/api/vault", json={"label": "x"}).status_code == 422
    assert http.delete("/api/vault/bank").json() == {"deleted": True, "label": "bank"}
    assert http.delete("/api/vault/bank").status_code == 404
    assert http.get("/api/vault").json() == {"items": []}


def test_reveal_pending_then_claim(http, notifier, db_conn):
    http.post("/api/vault", json={"label": "bank", "value": SECRET, "username": "al"})
    pending = http.post("/api/vault/bank/reveal", json={"reason": "I want to see it"})
    assert pending.status_code == 200
    body = pending.json()
    assert body["status"] == "pending" and body["approval_id"].startswith("vgr_") and "value" not in body
    approval = notifier.approvals()[0]
    assert "dashboard" in approval["action"]["description"] and "I want to see it" in approval["action"]["description"]
    assert http.post(f"/api/vault/grants/{body['approval_id']}/claim").json()["status"] == "pending"
    notifier.answer(approval["id"], True)
    claimed = http.post(f"/api/vault/grants/{body['approval_id']}/claim").json()
    assert claimed["status"] == "approved" and claimed["value"] == {
        "value": SECRET, "username": "al", "url": None, "notes": None,
    }
    again = http.post(f"/api/vault/grants/{body['approval_id']}/claim")
    assert again.status_code == 400 and SECRET not in again.text
    assert {a["client"] for a in db_conn.execute("SELECT client FROM vault_audit WHERE action IN ('request','claimed')").fetchall()} == {"dashboard"}


def test_reveal_approved_inline_denied_and_default_reason(http, notifier):
    http.post("/api/vault", json={"label": "bank", "value": SECRET})
    notifier.auto = True
    approved = http.post("/api/vault/bank/reveal", json={"reason": "now"}).json()
    assert approved["status"] == "approved" and approved["value"]["value"] == SECRET
    notifier.auto = False
    assert http.post("/api/vault/bank/reveal", json={"reason": "again"}).json()["status"] == "denied"
    assert http.post("/api/vault/nope/reveal", json={"reason": "x"}).status_code == 404
    notifier.auto = None
    http.post("/api/vault/bank/reveal")  # body optional: falls back to a default reason
    assert "dashboard" in notifier.approvals()[-1]["body"]
    notifier.fail_post = True
    http.post("/api/vault", json={"label": "other", "value": "v"})
    broken = http.post("/api/vault/other/reveal", json={"reason": "x"})
    assert broken.status_code == 400 and "phone" in broken.json()["detail"]


def test_dashboard_grants_cannot_be_claimed_by_agents(http, notifier):
    http.post("/api/vault", json={"label": "bank", "value": SECRET})
    approval_id = http.post("/api/vault/bank/reveal", json={"reason": "x"}).json()["approval_id"]
    notifier.answer(notifier.approvals()[0]["id"], True)
    with pytest.raises(vault.VaultError):
        vault.vault_claim(approval_id, client="claude-code")


# --------------------------------------------------------------------------- clients, jobs


def test_clients_lifecycle(http):
    created = http.post("/api/clients", json={"name": "gemini", "can_write": False})
    assert created.status_code == 200
    body = created.json()
    token = body["token"]
    assert token.startswith("gm_") and body["client"]["name"] == "gemini"
    assert body["client"]["can_write"] is False and body["client"]["has_token"] is True
    listing = http.get("/api/clients").json()["items"]
    assert [c["name"] for c in listing] == ["gemini"] and token not in json.dumps(listing)
    assert set(listing[0]) == {"id", "name", "can_write", "revoked_at", "last_used_at", "created_at", "has_token"}
    # The token really authenticates against MCP...
    mcp_call = lambda: http.post(  # noqa: E731
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
    )
    assert mcp_call().status_code == 200
    revoked = http.post(f"/api/clients/{body['client']['id']}/revoke").json()
    assert revoked["revoked_at"] and revoked["id"] == body["client"]["id"]
    assert mcp_call().status_code == 401  # ...until revoked
    assert http.post("/api/clients/cli_nope/revoke").status_code == 404
    assert http.post("/api/clients", json={"name": "gemini"}).status_code == 409
    assert http.post("/api/clients", json={"name": "dashboard"}).status_code == 400
    assert http.post("/api/clients", json={"name": ""}).status_code == 422


def test_save_thread_enqueues_a_job(http, db_conn):
    job = http.post("/api/save-thread", json={"thread_id": "thread-xyz"}).json()
    assert job["status"] == "queued" and job["kind"] == "save_t3_thread" and job["payload"]["client"] == "dashboard"
    assert http.post("/api/save-thread", json={"thread_id": "thread-xyz"}).json()["id"] == job["id"]
    assert http.post("/api/save-thread", json={"thread_id": "bad id!"}).status_code == 400
    assert http.post("/api/save-thread", json={}).status_code == 422


# --------------------------------------------------------------------------- job worker


def queue(db_conn, job_id="job_a", thread="t-1", status="queued", attempts=0):
    db_conn.execute(
        "INSERT INTO jobs (id, kind, payload, status, attempts) VALUES (%s, 'save_t3_thread', %s::jsonb, %s, %s)",
        (job_id, json.dumps({"thread_id": thread, "client": "claude-code"}), status, attempts),
    )
    db_conn.commit()


def job(db_conn, job_id="job_a"):
    db_conn.rollback()
    return db_conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


def test_worker_runs_job_and_stores_result(cfg, db_conn, monkeypatch):
    calls = []

    def fake_save(thread_id, *, client):
        calls.append((thread_id, client))
        return {"chat": {"id": "chat_1", "title": "Saved", "revision": 2}, "media": 3, "memories": 4}

    monkeypatch.setattr(ingest, "save_t3_thread", fake_save)
    queue(db_conn)
    assert app_module.process_one_job() is True
    assert calls == [("t-1", "claude-code")]
    row = job(db_conn)
    assert row["status"] == "done" and row["attempts"] == 1 and row["error"] is None
    assert row["result"] == {"chat_id": "chat_1", "title": "Saved", "revision": 2, "media": 3, "memories": 4}
    assert app_module.process_one_job() is False  # queue is empty
    db_conn.rollback()
    assert db_conn.execute("SELECT detail FROM activity WHERE action = 'save_chat_job'").fetchone()["detail"]["status"] == "done"


def test_worker_retries_once_then_fails(cfg, db_conn, monkeypatch):
    def boom(thread_id, *, client):
        raise RuntimeError("LLM unavailable")

    monkeypatch.setattr(ingest, "save_t3_thread", boom)
    queue(db_conn)
    assert app_module.process_one_job() is True
    row = job(db_conn)
    assert row["status"] == "queued" and row["attempts"] == 1 and "LLM unavailable" in row["error"]
    assert app_module.process_one_job() is True
    row = job(db_conn)
    assert row["status"] == "failed" and row["attempts"] == app_module.MAX_JOB_ATTEMPTS
    assert app_module.process_one_job() is False


def test_worker_claims_in_order_and_skips_locked_rows(cfg, db_conn, test_database_url, monkeypatch):
    import psycopg

    seen = []
    monkeypatch.setattr(ingest, "save_t3_thread", lambda t, *, client: seen.append(t) or {"chat": {}})
    queue(db_conn, "job_1", "first")
    time.sleep(0.01)
    queue(db_conn, "job_2", "second")
    # Another worker holds job_1's row lock: SKIP LOCKED means we take job_2 instead of waiting.
    locker = psycopg.connect(test_database_url)
    try:
        locker.execute("SELECT * FROM jobs WHERE id = 'job_1' FOR UPDATE")
        assert app_module.process_one_job() is True
        assert seen == ["second"]
    finally:
        locker.rollback()
        locker.close()
    assert app_module.process_one_job() is True and seen == ["second", "first"]


def test_unknown_job_kind_fails_cleanly(cfg, db_conn):
    db_conn.execute("INSERT INTO jobs (id, kind, payload, status, attempts) VALUES ('job_x', 'mystery', '{}', 'queued', 1)")
    db_conn.commit()
    assert app_module.process_one_job() is True
    row = job(db_conn, "job_x")
    assert row["status"] == "failed" and "Unknown job kind" in row["error"]


def test_recover_stale_jobs_after_restart(cfg, db_conn):
    queue(db_conn, "job_run", status="running", attempts=1)
    queue(db_conn, "job_spent", status="running", attempts=app_module.MAX_JOB_ATTEMPTS)
    queue(db_conn, "job_done", status="done", attempts=1)
    assert app_module.recover_stale_jobs() == 2
    assert job(db_conn, "job_run")["status"] == "queued"
    assert job(db_conn, "job_spent")["status"] == "failed"
    assert job(db_conn, "job_done")["status"] == "done"


def test_lifespan_worker_drains_the_queue(cfg, notifier, fake_embedding, db_conn, monkeypatch):
    monkeypatch.setattr(app_module, "JOB_POLL_SECONDS", 0.05)
    monkeypatch.setattr(ingest, "save_t3_thread", lambda t, *, client: {"chat": {"id": "chat_9", "title": t}})
    queue(db_conn, "job_bg", "bg-thread")
    with TestClient(app_module.create_app(run_worker=True), base_url=BASE):
        deadline = time.time() + 10
        while time.time() < deadline and job(db_conn, "job_bg")["status"] != "done":
            time.sleep(0.05)
    row = job(db_conn, "job_bg")
    assert row["status"] == "done" and row["result"]["chat_id"] == "chat_9"


def test_enqueue_wakes_idle_worker_without_polling(cfg, notifier, fake_embedding, db_conn, monkeypatch):
    # With an hour-long fallback, only the in-process wake-up can run the job in time.
    monkeypatch.setattr(app_module, "JOB_POLL_SECONDS", 3600.0)
    monkeypatch.setattr(ingest, "save_t3_thread", lambda t, *, client: {"chat": {"id": "chat_w", "title": t}})
    with TestClient(app_module.create_app(run_worker=True), base_url=BASE):
        time.sleep(0.3)  # let the worker drain the empty queue and go idle
        queued = app_module.mcp_server.enqueue_save_thread("wake-thread", "dashboard")
        deadline = time.time() + 10
        while time.time() < deadline and job(db_conn, queued["id"])["status"] != "done":
            time.sleep(0.05)
        assert job(db_conn, queued["id"])["status"] == "done"
    assert app_module.wake_job_worker not in app_module.mcp_server.job_enqueued_hooks
    app_module.wake_job_worker()  # no worker running: must be a harmless no-op


# --------------------------------------------------------------------------- SPA


@pytest.fixture
def dist(monkeypatch, tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>GigaMind SPA</title>")
    (root / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "secret.txt").write_text("top secret")
    monkeypatch.setattr(app_module, "FRONTEND_DIST", root)
    return root


def test_spa_serves_index_assets_and_falls_back(anon, dist):
    index = anon.get("/")
    assert index.status_code == 200 and "GigaMind SPA" in index.text
    assert index.headers["cache-control"] == "no-cache"
    assert "GigaMind SPA" in anon.get("/memories").text  # client-side route
    assert "GigaMind SPA" in anon.get("/vault/some/deep/route").text
    asset = anon.get("/assets/app.js")
    assert asset.status_code == 200 and "console.log" in asset.text
    assert "immutable" in asset.headers["cache-control"] and "javascript" in asset.headers["content-type"]
    assert anon.get("/assets/missing.js").status_code == 404
    assert anon.get("/favicon.ico").status_code == 404


def test_spa_does_not_shadow_api_mcp_or_oauth(anon, dist):
    assert anon.get("/api/unknown").status_code == 404 and anon.get("/api/unknown").json() == {"detail": "Not found."}
    assert anon.get("/health").json() == {"ok": True}
    meta = anon.get("/.well-known/oauth-authorization-server")
    assert meta.status_code == 200 and meta.json()["registration_endpoint"] == f"{BASE}/register"
    assert anon.post("/mcp", json={}).status_code == 401


def test_spa_blocks_path_traversal(anon, dist):
    for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/assets/../../secret.txt", "/..%2fsecret.txt", "/assets/%2e%2e/%2e%2e/secret.txt"):
        response = anon.get(path)
        assert "top secret" not in response.text, path


def test_missing_frontend_build_is_a_404_not_a_crash(anon):
    response = anon.get("/")
    assert response.status_code == 404 and "not been built" in response.json()["detail"]


def test_no_swagger_ui(anon, dist):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert "swagger" not in anon.get(path).text.lower()


# --------------------------------------------------------------------------- body limits


def test_oversized_login_body_is_rejected(anon):
    response = anon.post("/api/login", content=b"x" * 9000, headers={"content-type": "application/json"})
    assert response.status_code == 413 and response.json() == {"detail": "Request body too large."}
    assert anon.post("/oauth/consent", content=b"x" * 9000).status_code == 413


def test_invalid_content_length_is_rejected(anon):
    response = anon.post("/api/login", content=b"{}", headers={"content-length": "abc"})
    assert response.status_code == 400


def run_asgi(middleware, headers, chunks, path="/x"):
    sent = []

    async def app(scope, receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    queue_ = list(chunks)

    async def receive():
        body = queue_.pop(0) if queue_ else b""
        return {"type": "http.request", "body": body, "more_body": bool(queue_)}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": path, "headers": headers, "method": "POST"}
    asyncio.run(middleware(app)(scope, receive, send))
    return sent


def test_body_limit_middleware_unit():
    limited = lambda app: app_module.BodyLimitMiddleware(app, default_limit=10, path_limits={})  # noqa: E731
    status = lambda sent: sent[0]["status"]  # noqa: E731
    assert status(run_asgi(limited, [], [b"12345", b"67890"])) == 200  # chunked, exactly at the limit
    assert status(run_asgi(limited, [], [b"12345", b"678901"])) == 413  # chunked, over the limit
    assert status(run_asgi(limited, [(b"content-length", b"11")], [b"x" * 11])) == 413
    assert status(run_asgi(limited, [(b"content-length", b"5")], [b"x" * 8])) == 400  # longer than declared
    assert status(run_asgi(limited, [(b"content-length", b"8")], [b"x" * 5])) == 400  # shorter than declared
    assert status(run_asgi(limited, [(b"content-length", b"-1")], [b""])) == 400
    assert status(run_asgi(limited, [(b"content-length", b"5"), (b"transfer-encoding", b"chunked")], [b"x" * 5])) == 400
    assert status(run_asgi(limited, [(b"content-length", b"5"), (b"content-length", b"5")], [b"x" * 5])) == 400
    sent = run_asgi(limited, [(b"content-length", b"5")], [b"hello"])
    assert status(sent) == 200 and sent[1]["body"] == b"hello"
    with pytest.raises(ValueError):
        app_module.BodyLimitMiddleware(lambda *a: None, default_limit=0)


# --------------------------------------------------------------------------- CSRF / claim method


def test_login_and_logout_require_a_trusted_origin(bare):
    body = {"passphrase": PASSPHRASE}
    assert bare.post("/api/login", json=body).status_code == 403
    assert bare.post("/api/login", json=body, headers={"Origin": "https://evil.test"}).status_code == 403
    # Host-header spoofing does not make an origin trusted.
    assert bare.post("/api/login", json=body, headers={"Origin": "https://evil.test", "Host": "evil.test"}).status_code == 403
    assert bare.post("/api/login", json=body, headers={"Origin": BASE}).status_code == 200
    assert bare.post("/api/login", json=body, headers={"Origin": "http://127.0.0.1:8000"}).status_code == 200
    assert bare.post("/api/login", json=body, headers={"Origin": "http://localhost:3000"}).status_code == 200
    assert bare.post("/api/login", json=body, headers={"Origin": "http://memory.test"}).status_code == 403
    assert bare.post("/api/login", json=body, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert bare.post("/api/login", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert bare.post("/api/logout").status_code == 403
    assert bare.post("/api/logout", headers={"Origin": "https://evil.test"}).status_code == 403
    assert bare.post("/api/logout", headers={"Origin": BASE}).status_code == 200


def test_writes_without_origin_need_same_origin_fetch_metadata(http, bare):
    bare.cookies.update(http.cookies)
    payload = {"content": "a", "kind": "fact"}
    assert bare.post("/api/memories", json=payload).status_code == 403
    assert bare.post("/api/memories", json=payload, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert bare.post("/api/memories", json=payload, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_vault_claim_is_not_a_get(http):
    assert http.get("/api/vault/grants/vgr_1").status_code != 200
    assert http.post("/api/vault/grants/vgr_1/claim", headers={"Origin": "https://evil.test"}).status_code == 403


def test_login_failure_does_not_block_the_event_loop(anon, monkeypatch):
    sleeps = []
    real = asyncio.sleep

    async def fake_sleep(delay):
        sleeps.append(delay)
        await real(0)

    monkeypatch.setattr(app_module, "FAIL_DELAY_SECONDS", 0.5)
    monkeypatch.setattr(app_module.asyncio, "sleep", fake_sleep)
    assert anon.post("/api/login", json={"passphrase": "nope"}).status_code == 401
    assert sleeps == [0.5]


def test_register_endpoint_is_rate_limited(cfg, notifier, fake_embedding, monkeypatch):
    monkeypatch.setattr(auth, "registration_limiter", auth.RegistrationLimiter(per_key=2, global_limit=50))
    application = app_module.create_app(run_worker=False)
    meta = {"client_name": "Rate", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}
    with TestClient(application, base_url=BASE) as client:
        codes = [client.post("/register", json=meta).status_code for _ in range(3)]
    assert codes == [201, 201, 429]
