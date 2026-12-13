"""Auth: bearer clients, OAuth 2.1 + DCR + passphrase consent, dashboard session cookies."""

import base64
import dataclasses
import hashlib
import secrets
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from gigamind import app as app_module
from gigamind import auth, config

PASSPHRASE = "correct horse battery staple"
BASE = "https://memory.test"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    new = dataclasses.replace(
        config.settings,
        admin_passphrase=PASSPHRASE,
        vault_key_file=str(tmp_path / "keys" / "vault.key"),
        public_url=BASE,
    )
    monkeypatch.setattr(config, "settings", new)
    monkeypatch.setattr(app_module, "FAIL_DELAY_SECONDS", 0)
    auth.limiter.reset()
    auth.registration_limiter.reset()
    auth._session_key_cache.clear()
    yield new
    auth.limiter.reset()
    auth.registration_limiter.reset()


@pytest.fixture
def http(cfg):
    application = app_module.create_app(run_worker=False)
    application.state.oauth_provider.fail_delay = 0
    with TestClient(application, base_url=BASE) as client:
        yield client


def rpc(client, token, method="tools/list", params=None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
    )


# --------------------------------------------------------------------------- bearer clients


def test_create_client_and_authenticate(cfg, db_conn):
    row, token = auth.create_client("claude-code")
    assert token.startswith("gm_") and len(token) >= 3 + 43
    assert row["name"] == "claude-code" and row["can_write"] is True and row["has_token"] is True
    assert "token_hash" not in row and token not in str(row)
    stored = db_conn.execute("SELECT * FROM clients").fetchone()
    assert stored["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(stored)
    client = auth.authenticate_bearer(token)
    assert client and client.name == "claude-code" and client.can_write and client.id == row["id"]
    db_conn.rollback()
    assert db_conn.execute("SELECT last_used_at FROM clients").fetchone()["last_used_at"]


def test_tokens_are_unique_and_unknown_tokens_fail(cfg):
    _, a = auth.create_client("a")
    _, b = auth.create_client("b")
    assert a != b
    for bad in ("", "gm_", "gm_" + "x" * 43, a[:-1], a + "x", "Bearer " + a, a.replace("gm_", "xx_"), "gm_" + "x" * 500):
        assert auth.authenticate_bearer(bad) is None


def test_revoked_client_is_rejected_immediately(cfg):
    row, token = auth.create_client("temp")
    assert auth.authenticate_bearer(token)
    revoked = auth.revoke_client(row["id"])
    assert revoked["revoked_at"] is not None
    assert auth.authenticate_bearer(token) is None
    assert auth.revoke_client(row["id"])["revoked_at"] == revoked["revoked_at"]  # idempotent
    assert auth.revoke_client("cli_missing") is None


def test_read_only_client_and_name_rules(cfg):
    row, token = auth.create_client("reader", can_write=False)
    assert auth.authenticate_bearer(token).can_write is False
    with pytest.raises(ValueError, match="already exists"):
        auth.create_client("reader")
    for bad in ("", "  ", "x" * 65, "bad\x00name", "dashboard", "Dashboard", "foo (oauth)"):
        with pytest.raises(ValueError):
            auth.create_client(bad)


def test_list_clients_never_includes_hashes(cfg):
    auth.create_client("one")
    items = auth.list_clients()
    assert [i["name"] for i in items] == ["one"]
    assert set(items[0]) == {"id", "name", "can_write", "revoked_at", "last_used_at", "created_at", "has_token"}


# --------------------------------------------------------------------------- passphrase + limiter


def test_passphrase_check(cfg, monkeypatch):
    assert auth.passphrase_ok(PASSPHRASE)
    assert not auth.passphrase_ok("wrong") and not auth.passphrase_ok("")
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, admin_passphrase=""))
    assert not auth.passphrase_ok("") and not auth.passphrase_ok(PASSPHRASE)


def test_failure_limiter_per_source_and_global():
    lim = auth.FailureLimiter(per_key=3, global_limit=5, window=60)
    for _ in range(3):
        assert lim.locked_for("a") == 0
        lim.record_failure("a")
    assert 0 < lim.locked_for("a") <= 61
    assert lim.locked_for("b") == 0
    lim.record_failure("b")
    lim.record_failure("c")
    assert lim.locked_for("d") > 0  # global limit reached
    lim.reset()
    assert lim.locked_for("a") == 0


def test_failure_limiter_window_expires():
    lim = auth.FailureLimiter(per_key=1, global_limit=10, window=1)
    lim.record_failure("a")
    assert lim.locked_for("a")
    lim._by_key["a"] = [time.time() - 5]
    lim._all = [time.time() - 5]
    assert lim.locked_for("a") == 0


# --------------------------------------------------------------------------- session cookie


def test_session_cookie_roundtrip_and_tamper(cfg, monkeypatch):
    cookie = auth.make_session_cookie()
    assert auth.verify_session_cookie(cookie)
    version, payload, sig = cookie.split(".")
    forged_payload = base64.urlsafe_b64encode(b'{"iat":1,"exp":9999999999,"sid":"x"}').rstrip(b"=").decode()
    for bad in (
        None, "", "garbage", cookie + "x", f"{version}.{forged_payload}.{sig}",
        f"v2.{payload}.{sig}", f"{version}.{payload}.", "a.b", "." * 3,
    ):
        assert not auth.verify_session_cookie(bad)
    # Expired.
    assert not auth.verify_session_cookie(cookie, now=time.time() + auth.SESSION_TTL + 10)
    # Changing the passphrase invalidates every session.
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, admin_passphrase="new one"))
    assert not auth.verify_session_cookie(cookie)


def test_session_cookie_needs_a_passphrase(cfg, monkeypatch):
    cookie = auth.make_session_cookie()
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, admin_passphrase=""))
    assert not auth.verify_session_cookie(cookie)
    with pytest.raises(RuntimeError):
        auth.make_session_cookie()


# --------------------------------------------------------------------------- OAuth flow


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(http, name="Claude Test", redirect="https://app.test/callback"):
    response = http.post(
        "/register",
        json={
            "client_name": name,
            "redirect_uris": [redirect],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def start_authorize(http, client_info, challenge, state="st4te"):
    response = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_info["client_id"],
            "redirect_uri": client_info["redirect_uris"][0],
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    location = urlparse(response.headers["location"])
    assert location.path == "/oauth/consent"
    return parse_qs(location.query)["req"][0]


def approve(http, req, passphrase=PASSPHRASE):
    return http.post(
        "/oauth/consent", data={"req": req, "passphrase": passphrase}, follow_redirects=False
    )


def full_login(http, name="Claude Test"):
    info = register(http, name)
    verifier, challenge = pkce()
    req = start_authorize(http, info, challenge)
    response = approve(http, req)
    assert response.status_code == 302
    redirect = urlparse(response.headers["location"])
    query = parse_qs(redirect.query)
    assert redirect.netloc == "app.test" and query["state"] == ["st4te"]
    tokens = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": info["redirect_uris"][0],
            "client_id": info["client_id"],
            "code_verifier": verifier,
        },
    )
    assert tokens.status_code == 200, tokens.text
    return info, query["code"][0], tokens.json()


def test_discovery_documents(http):
    meta = http.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == BASE
    assert meta["authorization_endpoint"] == f"{BASE}/authorize"
    assert meta["registration_endpoint"] == f"{BASE}/register"
    resource = http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{BASE}/mcp"


def test_full_oauth_flow_authenticates_as_named_client(http, db_conn):
    info, code, tokens = full_login(http, "Claude Test")
    assert tokens["token_type"].lower() == "bearer" and tokens["refresh_token"]
    response = rpc(http, tokens["access_token"])
    assert response.status_code == 200 and "tools" in response.json()["result"]
    row = db_conn.execute("SELECT * FROM clients").fetchone()
    assert row["name"] == f"Claude Test ({info['client_id'][:6]})"
    assert row["token_hash"] is None and row["can_write"]


def test_oauth_state_is_hashed_and_survives_restart(cfg, http, db_conn):
    info, code, tokens = full_login(http)
    dumped = " ".join(r["t"] for r in db_conn.execute("SELECT t::text AS t FROM oauth_state t").fetchall())
    for secret in (tokens["access_token"], tokens["refresh_token"], code):
        assert secret not in dumped
    # A brand-new app instance (a restart) accepts the same token: state lives in Postgres.
    other = app_module.create_app(run_worker=False)
    with TestClient(other, base_url=BASE) as again:
        assert rpc(again, tokens["access_token"]).status_code == 200


def test_authorization_code_is_single_use(http):
    info, code, tokens = full_login(http)
    replay = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": info["redirect_uris"][0],
            "client_id": info["client_id"],
            "code_verifier": "x" * 50,
        },
    )
    assert replay.status_code == 400


def test_pkce_is_enforced(http):
    info = register(http)
    verifier, challenge = pkce()
    req = start_authorize(http, info, challenge)
    code = parse_qs(urlparse(approve(http, req).headers["location"]).query)["code"][0]
    bad = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": info["redirect_uris"][0],
            "client_id": info["client_id"],
            "code_verifier": "not-the-verifier" * 4,
        },
    )
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"


def test_refresh_token_rotates(http):
    info, _, tokens = full_login(http)

    def refresh(token):
        return http.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": token, "client_id": info["client_id"]},
        )

    first = refresh(tokens["refresh_token"])
    assert first.status_code == 200
    new = first.json()
    assert new["access_token"] != tokens["access_token"]
    assert refresh(tokens["refresh_token"]).status_code == 400  # old one is spent
    assert rpc(http, new["access_token"]).status_code == 200


def test_consent_page_names_the_client_and_escapes_it(http):
    info = register(http, name="<script>alert(1)</script>")
    req = start_authorize(http, info, pkce()[1])
    page = http.get("/oauth/consent", params={"req": req})
    assert page.status_code == 200
    assert "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text
    assert page.headers["x-frame-options"] == "DENY" and "no-store" in page.headers["cache-control"]
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_wrong_passphrase_is_refused_then_right_one_works(http):
    info = register(http)
    req = start_authorize(http, info, pkce()[1])
    wrong = approve(http, req, "wrong")
    assert wrong.status_code == 401 and "Wrong passphrase" in wrong.text
    assert "location" not in wrong.headers
    assert approve(http, req, "").status_code == 401
    assert approve(http, req).status_code == 302


def test_five_wrong_passphrases_kill_the_request(http):
    info = register(http)
    req = start_authorize(http, info, pkce()[1])
    statuses = [approve(http, req, f"wrong{i}").status_code for i in range(5)]
    assert statuses == [401, 401, 401, 401, 403]
    # The pending request is gone even for the right passphrase.
    assert approve(http, req).status_code == 400


def test_failed_attempts_lock_the_source_out(http):
    info = register(http)
    for _ in range(auth.limiter.per_key):
        req = start_authorize(http, info, pkce()[1])
        assert approve(http, req, "nope").status_code == 401
    req = start_authorize(http, info, pkce()[1])
    locked = approve(http, req, PASSPHRASE)  # even the right one is refused while locked
    assert locked.status_code == 429 and "Too many" in locked.text


def test_no_configured_passphrase_means_nobody_gets_in(cfg, monkeypatch):
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, admin_passphrase=""))
    application = app_module.create_app(run_worker=False)
    application.state.oauth_provider.fail_delay = 0
    with TestClient(application, base_url=BASE) as http:
        info = register(http)
        req = start_authorize(http, info, pkce()[1])
        assert approve(http, req, "").status_code == 401
        assert approve(http, req, "anything").status_code == 401


def test_unknown_or_expired_consent_request(http):
    assert http.get("/oauth/consent", params={"req": "nope"}).status_code == 400
    assert approve(http, "nope").status_code == 400
    assert http.get("/oauth/consent").status_code == 400


def test_revoking_the_client_kills_its_oauth_tokens(http):
    info, _, tokens = full_login(http, "Gemini")
    assert rpc(http, tokens["access_token"]).status_code == 200
    (row,) = [c for c in auth.list_clients() if c["name"].startswith("Gemini")]
    auth.revoke_client(row["id"])
    assert rpc(http, tokens["access_token"]).status_code == 401
    # A revoked client cannot refresh at all.
    refreshed = http.post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": info["client_id"]},
    )
    assert refreshed.status_code == 400


def test_revoke_endpoint_invalidates_token(http):
    info, _, tokens = full_login(http)
    response = http.post("/revoke", data={"token": tokens["access_token"], "client_id": info["client_id"], "client_secret": ""})
    assert response.status_code == 200
    assert rpc(http, tokens["access_token"]).status_code == 401


def test_oauth_identity_cannot_impersonate_bearer_or_reserved_clients(http, db_conn):
    row, bearer = auth.create_client("claude-code", can_write=False)
    _, _, tokens = full_login(http, "claude-code")
    assert rpc(http, tokens["access_token"]).status_code == 200  # identity is created on first use
    names = {r["name"]: r for r in db_conn.execute("SELECT * FROM clients").fetchall()}
    assert len(names) == 2
    (oauth_name,) = [n for n in names if n != "claude-code"]
    assert oauth_name.startswith("claude-code (")
    assert names[oauth_name]["token_hash"] is None
    assert names["claude-code"]["can_write"] is False and names[oauth_name]["can_write"] is True
    _, _, tokens2 = full_login(http, "dashboard")
    assert rpc(http, tokens2["access_token"]).status_code == 200
    db_conn.rollback()
    assert "dashboard" not in {r["name"] for r in db_conn.execute("SELECT name FROM clients").fetchall()}
    assert auth.oauth_identity_name(
        auth.OAuthClientInformationFull(redirect_uris=["https://a.test/cb"], client_id="abcdef1234567890")
    ) == "oauth-abcdef12"


def test_dcr_is_capped(http, monkeypatch):
    monkeypatch.setattr(auth, "MAX_OAUTH_CLIENTS", 1)
    register(http, "one")
    second = http.post(
        "/register",
        json={"client_name": "two", "redirect_uris": ["https://a.test/cb"], "token_endpoint_auth_method": "none"},
    )
    assert second.status_code == 400


# --------------------------------------------------------------------------- bearer on /mcp


def test_mcp_endpoint_requires_a_valid_token(http):
    assert http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    unauth = rpc(http, "gm_nonsense")
    assert unauth.status_code == 401 and "www-authenticate" in unauth.headers
    row, token = auth.create_client("cli")
    ok = rpc(http, token)
    assert ok.status_code == 200
    auth.revoke_client(row["id"])
    assert rpc(http, token).status_code == 401


# --------------------------------------------------------------------------- security fixes


def _register_raw(http, redirects, name="X"):
    return http.post(
        "/register",
        json={"client_name": name, "redirect_uris": redirects, "token_endpoint_auth_method": "none"},
    )


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "http://127.0.0.1:8123/cb",
        "http://localhost/cb",
        "http://[::1]:9/cb",
    ],
)
def test_dcr_accepts_https_and_loopback_http(http, uri):
    assert _register_raw(http, [uri]).status_code == 201


@pytest.mark.parametrize(
    "uri",
    [
        "javascript:alert(1)",
        "data:text/html,hi",
        "file:///etc/passwd",
        "http://evil.test/cb",
        "http://127.0.0.1.evil.test/cb",
        "myapp://callback",
        "https://app.test/cb#frag",
    ],
)
def test_dcr_rejects_unsafe_redirect_uris(http, uri):
    response = _register_raw(http, [uri])
    assert response.status_code == 400, response.text
    assert response.json()["error"] in {"invalid_redirect_uri", "invalid_client_metadata"}
    # None of the rejected registrations were stored.
    assert auth._state_count("client:") == 0


def test_dcr_rejects_when_any_redirect_is_bad(http):
    assert _register_raw(http, ["https://ok.test/cb", "http://evil.test/cb"]).status_code == 400


def test_validate_redirect_uri_directly():
    assert auth.validate_redirect_uri("https://a.test/cb")
    assert not auth.validate_redirect_uri("http://a.test/cb")
    assert not auth.validate_redirect_uri("https://user@a.test/cb")
    assert auth.redirect_destination("https://a.test:8443/cb?x=1") == "https://a.test:8443"
    assert auth.redirect_destination("http://[::1]:9/cb") == "http://[::1]:9"


def test_consent_page_shows_redirect_destination(http):
    info = register(http, name="Evil <b>Corp</b>", redirect="https://callback.example.test:8443/cb?x=1")
    req = start_authorize(http, info, pkce()[1])
    page = http.get("/oauth/consent", params={"req": req}).text
    assert "https://callback.example.test:8443" in page
    assert "<b>Corp</b>" not in page and "&lt;b&gt;" in page


def test_unconsented_clients_expire_and_consent_makes_them_permanent(http, db_conn):
    info = register(http)
    key = f"client:{info['client_id']}"
    row = db_conn.execute("SELECT expires_at FROM oauth_state WHERE key = %s", (key,)).fetchone()
    assert row["expires_at"] is not None
    req = start_authorize(http, info, pkce()[1])
    assert approve(http, req).status_code == 302
    db_conn.rollback()
    row = db_conn.execute("SELECT expires_at FROM oauth_state WHERE key = %s", (key,)).fetchone()
    assert row["expires_at"] is None


def test_expired_state_is_ignored_counted_out_and_pruned(cfg, db_conn):
    db_conn.execute(
        "INSERT INTO oauth_state (key, value, expires_at) VALUES "
        "('client:old', '{}'::jsonb, now() - interval '1 minute')"
    )
    db_conn.commit()
    assert auth._state_get("client:old") is None
    assert auth._state_count("client:") == 0
    auth._state_put("misc:new", {"a": 1}, time.time() + 60)
    db_conn.rollback()
    assert db_conn.execute("SELECT 1 FROM oauth_state WHERE key = 'client:old'").fetchone() is None


def test_dcr_flood_does_not_fill_permanent_capacity(http, db_conn):
    for i in range(3):
        register(http, f"flood{i}")
    db_conn.execute("UPDATE oauth_state SET expires_at = now() - interval '1 second' WHERE key LIKE 'client:%'")
    db_conn.commit()
    assert auth._state_count("client:") == 0


def test_same_client_name_gets_distinct_identities(http, db_conn):
    a, _, ta = full_login(http, "Twin")
    b, _, tb = full_login(http, "Twin")
    assert rpc(http, ta["access_token"]).status_code == 200
    assert rpc(http, tb["access_token"]).status_code == 200
    rows = db_conn.execute("SELECT id, name FROM clients ORDER BY name").fetchall()
    assert len(rows) == 2 and rows[0]["id"] != rows[1]["id"]
    # Revoking one registration does not affect the other.
    auth.revoke_client(rows[0]["id"])
    assert {rpc(http, ta["access_token"]).status_code, rpc(http, tb["access_token"]).status_code} == {200, 401}


def test_failure_limiter_attempt_is_atomic_under_threads():
    import threading

    lim = auth.FailureLimiter(per_key=5, global_limit=100, window=900)
    allowed = []

    def worker():
        allowed.append(lim.attempt("src") == 0)

    threads = [threading.Thread(target=worker) for _ in range(40)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(allowed) == 5
    assert lim.locked_for("src") > 0
    lim.reset()
    assert lim.attempt("src") == 0
    lim.forgive("src")
    assert lim.locked_for("src") == 0 and not lim._all


def test_registration_limiter_per_source_and_global():
    lim = auth.RegistrationLimiter(per_key=2, global_limit=3)
    assert [lim.allow("a"), lim.allow("a"), lim.allow("a")] == [True, True, False]
    assert lim.allow("b") is True
    assert lim.allow("c") is False  # global cap


def test_request_failure_tracking_is_bounded(cfg, monkeypatch, http):
    monkeypatch.setattr(auth, "MAX_TRACKED_REQUESTS", 3)
    info = register(http)
    for _ in range(6):
        req = start_authorize(http, info, pkce()[1])
        approve(http, req, "wrong")
        auth.limiter.reset()
    assert len(http.app.state.oauth_provider._request_failures) <= 3
