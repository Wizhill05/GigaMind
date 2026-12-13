"""Authentication: bearer client tokens, single-user OAuth 2.1 (+DCR), dashboard sessions.

* Bearer tokens are ``gm_`` + 32 random urlsafe bytes; only their SHA-256 is stored.
* OAuth is a port of vm-mcp's provider for the MCP SDK (``mcp==1.26.0``): dynamic client
  registration, PKCE, refresh rotation, and a consent page that asks for
  ``GIGAMIND_ADMIN_PASSPHRASE``. State persists in ``oauth_state`` (codes and tokens are
  stored as SHA-256 hashes). A token issued through OAuth authenticates as the client
  named after the DCR ``client_name``, created on first use.
* Dashboard sessions are HMAC-signed cookies (30 days). The signing key is derived (HKDF)
  from the vault master key and the passphrase hash, so changing the passphrase
  invalidates every session.
* Failed passphrase attempts (dashboard login and OAuth consent) share one rate limiter.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import psycopg
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from gigamind import config, db

log = logging.getLogger("gigamind.auth")

SCOPE = "gigamind"
ACCESS_TTL = 7 * 24 * 3600
REFRESH_TTL = 30 * 24 * 3600
PENDING_TTL = 600
CODE_TTL = 300
MAX_OAUTH_CLIENTS = 500
UNCONSENTED_CLIENT_TTL = 3600  # a registered client that never completes consent is dropped
MAX_TRACKED_REQUESTS = 1024
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SESSION_COOKIE = "gm_session"
SESSION_TTL = 30 * 24 * 3600
TOKEN_PREFIX = "gm_"
RESERVED_CLIENT_NAMES = {"dashboard", "system", "backfill"}


# --------------------------------------------------------------------------- helpers


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def passphrase_ok(candidate: str) -> bool:
    """Constant-time comparison against ``GIGAMIND_ADMIN_PASSPHRASE``; empty never matches."""
    expected = config.settings.admin_passphrase or ""
    if not expected:
        return False
    # Hash both sides first so neither length nor content leaks through timing.
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode("utf-8")).digest(),
        hashlib.sha256(expected.encode("utf-8")).digest(),
    )


class FailureLimiter:
    """Rate limit for wrong passphrases: per source and globally, sliding window.

    Thread-safe. ``attempt`` checks and records in one step so concurrent guesses cannot
    all slip under the limit; ``forgive`` removes the record again after a correct guess.
    """

    def __init__(self, per_key: int = 5, global_limit: int = 20, window: int = 900) -> None:
        self.per_key, self.global_limit, self.window = per_key, global_limit, window
        self._by_key: dict[str, list[float]] = {}
        self._all: list[float] = []
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        self._all = [t for t in self._all if t > cutoff]
        for key in list(self._by_key):
            kept = [t for t in self._by_key[key] if t > cutoff]
            if kept:
                self._by_key[key] = kept
            else:
                del self._by_key[key]

    def _wait(self, key: str, now: float) -> int:
        waits = []
        if len(self._by_key.get(key, [])) >= self.per_key:
            waits.append(self._by_key[key][0] + self.window - now)
        if len(self._all) >= self.global_limit:
            waits.append(self._all[0] + self.window - now)
        return int(max(waits)) + 1 if waits else 0

    def locked_for(self, key: str) -> int:
        """Seconds until another attempt is allowed (0 if allowed now)."""
        with self._lock:
            now = time.time()
            self._prune(now)
            return self._wait(key, now)

    def attempt(self, key: str) -> int:
        """Atomically check the limits and, if allowed, record an attempt. Returns the
        seconds to wait (0 means the attempt was recorded and may proceed)."""
        with self._lock:
            now = time.time()
            self._prune(now)
            wait = self._wait(key, now)
            if wait:
                return wait
            self._by_key.setdefault(key, []).append(now)
            self._all.append(now)
            return 0

    def forgive(self, key: str) -> None:
        """Drop the most recent recorded attempt for ``key`` (it turned out correct)."""
        with self._lock:
            entries = self._by_key.get(key)
            if entries:
                entries.pop()
                if not entries:
                    del self._by_key[key]
                if self._all:
                    self._all.pop()

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.time()
            self._by_key.setdefault(key, []).append(now)
            self._all.append(now)

    def reset(self) -> None:
        with self._lock:
            self._by_key.clear()
            self._all.clear()


limiter = FailureLimiter()


class RegistrationLimiter:
    """Thread-safe hourly cap on OAuth client registrations (per source and global)."""

    def __init__(self, per_key: int = 10, global_limit: int = 50, window: int = 3600) -> None:
        self.per_key, self.global_limit, self.window = per_key, global_limit, window
        self._by_key: dict[str, list[float]] = {}
        self._all: list[float] = []
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """Record a registration attempt; False when over the limits."""
        with self._lock:
            now = time.time()
            cutoff = now - self.window
            self._all = [t for t in self._all if t > cutoff]
            for k in list(self._by_key):
                kept = [t for t in self._by_key[k] if t > cutoff]
                if kept:
                    self._by_key[k] = kept
                else:
                    del self._by_key[k]
            if len(self._all) >= self.global_limit or len(self._by_key.get(key, [])) >= self.per_key:
                return False
            self._by_key.setdefault(key, []).append(now)
            self._all.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._by_key.clear()
            self._all.clear()


registration_limiter = RegistrationLimiter()


def request_source(request: Request) -> str:
    """Best-effort client address (the service only listens on loopback behind cloudflared)."""
    forwarded = request.headers.get("cf-connecting-ip")
    if forwarded:
        return forwarded.strip()[:64]
    return request.client.host if request.client else "unknown"


# --------------------------------------------------------------------------- clients


@dataclass(frozen=True)
class Client:
    id: str
    name: str
    can_write: bool
    revoked_at: datetime | None = None


def _public_client(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "can_write": row["can_write"],
        "revoked_at": row["revoked_at"],
        "last_used_at": row["last_used_at"],
        "created_at": row["created_at"],
        "has_token": row["token_hash"] is not None,
    }


def _as_client(row: dict) -> Client:
    return Client(row["id"], row["name"], row["can_write"], row["revoked_at"])


def create_client(name: str, can_write: bool = True) -> tuple[dict, str]:
    """Create a bearer client. Returns ``(public_row, token)``; the token is shown once."""
    name = re.sub(r"\s+", " ", (name or "").strip())
    if not name or len(name) > 64 or re.search(r"[\x00-\x1f\x7f]", name):
        raise ValueError("Client name must be 1-64 characters without control characters.")
    if name.lower() in RESERVED_CLIENT_NAMES or name.endswith(" (oauth)"):
        raise ValueError(f"'{name}' is a reserved client name.")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    try:
        with db.connect() as conn:
            row = conn.execute(
                "INSERT INTO clients (id, name, token_hash, can_write) "
                "VALUES (%s, %s, %s, %s) RETURNING *",
                (db.new_id("cli"), name, _hash(token), bool(can_write)),
            ).fetchone()
            conn.commit()
    except psycopg.errors.UniqueViolation:
        raise ValueError(f"A client named '{name}' already exists.") from None
    return _public_client(row), token


def list_clients() -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM clients ORDER BY created_at, id").fetchall()
    return [_public_client(r) for r in rows]


def revoke_client(client_id: str) -> dict | None:
    """Revoke a client (bearer and OAuth tokens both stop working). Idempotent."""
    with db.connect() as conn:
        row = conn.execute(
            "UPDATE clients SET revoked_at = COALESCE(revoked_at, now()) WHERE id = %s RETURNING *",
            (client_id,),
        ).fetchone()
        conn.commit()
    return _public_client(row) if row else None


def _touch(conn, client_id: str) -> None:
    conn.execute(
        "UPDATE clients SET last_used_at = now() WHERE id = %s "
        "AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')",
        (client_id,),
    )


def authenticate_bearer(token: str) -> Client | None:
    """Return the client for a valid, unrevoked ``gm_`` token, else None."""
    if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
        return None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM clients WHERE token_hash = %s", (_hash(token),)
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        _touch(conn, row["id"])
        conn.commit()
    return _as_client(row)


def ensure_oauth_client(name: str) -> Client | None:
    """Client row for an OAuth identity, created on first use. None if it was revoked.

    An OAuth client never shares an identity with a bearer-token client: if the name is
    taken by one, the OAuth identity is ``"<name> (oauth)"``.
    """
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM clients WHERE name = %s", (name,)).fetchone()
        if row is not None and row["token_hash"] is not None:
            name = f"{name[:55]} (oauth)"
            row = conn.execute("SELECT * FROM clients WHERE name = %s", (name,)).fetchone()
        if row is None:
            row = conn.execute(
                "INSERT INTO clients (id, name, token_hash, can_write) VALUES (%s, %s, NULL, true) "
                "ON CONFLICT (name) DO NOTHING RETURNING *",
                (db.new_id("cli"), name),
            ).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM clients WHERE name = %s", (name,)).fetchone()
        if row["token_hash"] is not None:  # lost a race against a bearer client of that name
            conn.rollback()
            return None
        if row["revoked_at"] is not None:
            conn.rollback()
            return None
        _touch(conn, row["id"])
        conn.commit()
    return _as_client(row)


def oauth_identity_name(client_info: OAuthClientInformationFull) -> str:
    """Name of the GigaMind client an OAuth client authenticates as.

    Unique per registration: two DCR clients with the same ``client_name`` must never
    share a ``clients`` row (vault grants are bound to it).
    """
    raw = re.sub(r"[\x00-\x1f\x7f]+", " ", client_info.client_name or "")
    name = re.sub(r"\s+", " ", raw).strip()
    short = (client_info.client_id or "")[:6]
    if not name:
        return f"oauth-{client_info.client_id[:8]}"
    return f"{name[:50]} ({short})"


def _oauth_revoked(client_info: OAuthClientInformationFull) -> bool:
    """True if the ``clients`` row behind this OAuth client has been revoked."""
    name = oauth_identity_name(client_info)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT 1 AS x FROM clients WHERE name IN (%s, %s) AND token_hash IS NULL "
            "AND revoked_at IS NOT NULL",
            (name, f"{name[:55]} (oauth)"),
        ).fetchone()
    return row is not None


def validate_redirect_uri(uri: str) -> bool:
    """https with a host and no fragment, or http only for loopback hosts."""
    try:
        parts = urlsplit(uri)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return False
    if not host or parts.fragment or "#" in uri or parts.username is not None:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and host.lower() in LOOPBACK_HOSTS


def redirect_destination(uri: str) -> str:
    """``scheme://host[:port]`` of a redirect URI, for the consent page."""
    parts = urlsplit(uri)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


# --------------------------------------------------------------------------- OAuth state


def _state_put(key: str, value: dict, expires_at: float | None = None) -> None:
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO oauth_state (key, value, expires_at) VALUES (%s, %s::jsonb, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, expires_at = EXCLUDED.expires_at",
            (key, json.dumps(value), _utc(expires_at) if expires_at else None),
        )
        conn.execute(
            "DELETE FROM oauth_state WHERE expires_at IS NOT NULL AND expires_at < now()"
        )
        conn.commit()


def _state_get(key: str) -> dict | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT value FROM oauth_state WHERE key = %s AND (expires_at IS NULL OR expires_at > now())",
            (key,),
        ).fetchone()
    return row["value"] if row else None


def _state_pop(key: str) -> dict | None:
    """Atomically take a value (single use)."""
    with db.connect() as conn:
        row = conn.execute(
            "DELETE FROM oauth_state WHERE key = %s AND (expires_at IS NULL OR expires_at > now()) "
            "RETURNING value",
            (key,),
        ).fetchone()
        conn.commit()
    return row["value"] if row else None


def _state_delete(key: str) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM oauth_state WHERE key = %s", (key,))
        conn.commit()


def _state_persist(key: str) -> None:
    """Clear a row's expiry so it lives on (used when a client completes consent)."""
    with db.connect() as conn:
        conn.execute(
            "UPDATE oauth_state SET expires_at = NULL WHERE key = %s "
            "AND (expires_at IS NULL OR expires_at > now())",
            (key,),
        )
        conn.commit()


def _state_count(prefix: str) -> int:
    with db.connect() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM oauth_state WHERE key LIKE %s "
            "AND (expires_at IS NULL OR expires_at > now())",
            (prefix + "%",),
        ).fetchone()["n"]


# --------------------------------------------------------------------------- OAuth provider


class GigaMindAccessToken(AccessToken):
    """Access token that also carries the resolved GigaMind client."""

    client_name: str = ""
    client_row_id: str = ""
    can_write: bool = False


def _access_for(
    client: Client,
    token: str,
    *,
    expires_at: int | None,
    resource: str | None,
    oauth_client_id: str | None = None,
):
    return GigaMindAccessToken(
        token=token,
        client_id=oauth_client_id or client.name,
        scopes=[SCOPE],
        expires_at=expires_at,
        resource=resource,
        client_name=client.name,
        client_row_id=client.id,
        can_write=client.can_write,
    )


CONSENT_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Authorize GigaMind</title>
<style>body{{font:16px system-ui;background:#111;color:#eee;max-width:28rem;margin:4rem auto;padding:0 1rem}}
input,button{{font:inherit;padding:.6rem;width:100%;box-sizing:border-box;margin:.4rem 0;border-radius:6px;border:1px solid #444;background:#1b1b1b;color:#eee}}
button{{background:#eee;color:#111;cursor:pointer}}.err{{color:#f77}}code{{background:#222;padding:.1rem .3rem;border-radius:4px}}</style>
<h2>Authorize GigaMind</h2>
<p><strong>{client_name}</strong> (redirects to <strong><code>{destination}</code></strong>) wants to use your personal memory (search, remember, save chats, and vault requests that you approve on your phone).</p>
{error}
<form method=post><input type=hidden name=req value="{req}">
<input type=password name=passphrase placeholder="Passphrase" autofocus required autocomplete=current-password>
<button>Authorize</button></form>"""

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status, headers=_SECURITY_HEADERS)


class GigaMindOAuthProvider:
    """OAuthAuthorizationServerProvider + token verifier backed by ``oauth_state``/``clients``."""

    def __init__(self, fail_delay: float = 1.0) -> None:
        self.fail_delay = fail_delay
        self._request_failures: OrderedDict[str, int] = OrderedDict()

    # ---- client registration

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        value = await asyncio.to_thread(_state_get, f"client:{client_id}")
        return OAuthClientInformationFull.model_validate(value) if value else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if await asyncio.to_thread(_state_count, "client:") >= MAX_OAUTH_CLIENTS:
            raise RegistrationError("invalid_client_metadata", "Too many registered clients.")
        for uri in client_info.redirect_uris or []:
            if not validate_redirect_uri(str(uri)):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "redirect_uris must be https URLs (http is allowed only for localhost).",
                )
        await asyncio.to_thread(
            _state_put,
            f"client:{client_info.client_id}",
            client_info.model_dump(mode="json"),
            time.time() + UNCONSENTED_CLIENT_TTL,
        )

    # ---- authorization

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        req = secrets.token_urlsafe(24)
        await asyncio.to_thread(
            _state_put,
            f"pending:{req}",
            {"client_id": client.client_id, "params": params.model_dump(mode="json")},
            time.time() + PENDING_TTL,
        )
        return f"{config.settings.public_url.rstrip('/')}/oauth/consent?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        value = await asyncio.to_thread(_state_get, f"code:{_hash(authorization_code)}")
        if not value:
            return None
        code = AuthorizationCode.model_validate(value)
        if code.client_id != client.client_id or code.expires_at <= time.time():
            return None
        return code

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        _state_put(
            f"access:{_hash(access)}",
            {"client_id": client_id, "scopes": scopes, "resource": resource},
            now + ACCESS_TTL,
        )
        _state_put(
            f"refresh:{_hash(refresh)}",
            {"client_id": client_id, "scopes": scopes, "resource": resource},
            now + REFRESH_TTL,
        )
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode):
        taken = await asyncio.to_thread(_state_pop, f"code:{_hash(authorization_code.code)}")
        if taken is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return await asyncio.to_thread(
            self._issue, client.client_id, authorization_code.scopes, authorization_code.resource
        )

    async def load_refresh_token(self, client, refresh_token: str):
        value = await asyncio.to_thread(_state_get, f"refresh:{_hash(refresh_token)}")
        if not value or value["client_id"] != client.client_id:
            return None
        if await asyncio.to_thread(_oauth_revoked, client):
            return None
        return RefreshToken(
            token=refresh_token, client_id=value["client_id"], scopes=value["scopes"]
        )

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]):
        if await asyncio.to_thread(_oauth_revoked, client):
            raise TokenError("invalid_grant", "client has been revoked")
        value = await asyncio.to_thread(_state_pop, f"refresh:{_hash(refresh_token.token)}")
        if value is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return await asyncio.to_thread(
            self._issue, client.client_id, scopes or refresh_token.scopes, value.get("resource")
        )

    async def revoke_token(self, token) -> None:
        for kind in ("access", "refresh"):
            await asyncio.to_thread(_state_delete, f"{kind}:{_hash(token.token)}")

    # ---- token verification (MCP SDK calls this for every request to /mcp)

    def _load_access_token(self, token: str) -> GigaMindAccessToken | None:
        if token.startswith(TOKEN_PREFIX):
            client = authenticate_bearer(token)
            return _access_for(client, token, expires_at=None, resource=None) if client else None
        value = _state_get(f"access:{_hash(token)}")
        if not value:
            return None
        info = _state_get(f"client:{value['client_id']}")
        if not info:
            return None
        client = ensure_oauth_client(
            oauth_identity_name(OAuthClientInformationFull.model_validate(info))
        )
        if client is None:
            return None
        return _access_for(
            client,
            token,
            expires_at=None,
            resource=value.get("resource"),
            oauth_client_id=value["client_id"],
        )

    async def load_access_token(self, token: str) -> GigaMindAccessToken | None:
        return await asyncio.to_thread(self._load_access_token, token)

    # ---- consent page (passphrase)

    def _lookup_pending(self, req: str) -> tuple[dict | None, str, str]:
        pending = _state_get(f"pending:{req}") if req else None
        if not pending:
            return None, "", ""
        info = _state_get(f"client:{pending['client_id']}")
        name = (
            oauth_identity_name(OAuthClientInformationFull.model_validate(info))
            if info
            else "An application"
        )
        try:
            destination = redirect_destination(str(pending["params"]["redirect_uri"]))
        except Exception:  # noqa: BLE001
            destination = "unknown destination"
        return pending, name, destination

    async def consent(self, request: Request) -> Response:
        expired = _page("Authorization request expired. Start again from your app.", 400)
        if request.method == "GET":
            req = request.query_params.get("req", "")
            pending, name, destination = await asyncio.to_thread(self._lookup_pending, req)
            if not pending:
                return expired
            return _page(
                CONSENT_PAGE.format(
                    req=html.escape(req),
                    client_name=html.escape(name),
                    destination=html.escape(destination),
                    error="",
                )
            )

        form = await request.form()
        req = str(form.get("req", ""))
        pending, name, destination = await asyncio.to_thread(self._lookup_pending, req)
        if not pending:
            return expired
        source = request_source(request)
        wait = limiter.attempt(source)
        if wait:
            return _page(
                f"Too many failed attempts. Try again in about {wait // 60 + 1} minutes.", 429
            )
        if not passphrase_ok(str(form.get("passphrase", ""))):
            self._request_failures[req] = self._request_failures.get(req, 0) + 1
            self._request_failures.move_to_end(req)
            while len(self._request_failures) > MAX_TRACKED_REQUESTS:
                self._request_failures.popitem(last=False)
            if self._request_failures[req] >= 5:
                self._request_failures.pop(req, None)
                await asyncio.to_thread(_state_delete, f"pending:{req}")
                return _page("Too many attempts. Start again from your app.", 403)
            if self.fail_delay:
                await asyncio.sleep(self.fail_delay)
            return _page(
                CONSENT_PAGE.format(
                    req=html.escape(req),
                    client_name=html.escape(name),
                    destination=html.escape(destination),
                    error='<p class=err>Wrong passphrase.</p>',
                ),
                401,
            )

        limiter.forgive(source)
        taken = await asyncio.to_thread(_state_pop, f"pending:{req}")
        if taken is None:  # raced with another submit
            return expired
        await asyncio.to_thread(_state_persist, f"client:{taken['client_id']}")
        self._request_failures.pop(req, None)
        params = AuthorizationParams.model_validate(taken["params"])
        code = secrets.token_urlsafe(32)
        auth_code = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=time.time() + CODE_TTL,
            client_id=taken["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        await asyncio.to_thread(
            _state_put, f"code:{_hash(code)}", auth_code.model_dump(mode="json"), auth_code.expires_at
        )
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
            302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )


# --------------------------------------------------------------------------- dashboard sessions

_session_key_cache: dict[tuple[str, str], bytes] = {}


def _session_key() -> bytes | None:
    passphrase = config.settings.admin_passphrase or ""
    if not passphrase:
        return None
    from gigamind import vault  # local import: the vault owns the master key file

    cache_key = (config.settings.vault_key_file, _hash(passphrase))
    key = _session_key_cache.get(cache_key)
    if key is None:
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=hashlib.sha256(passphrase.encode("utf-8")).digest(),
            info=b"gigamind-dashboard-session-v1",
        ).derive(vault._master_key())
        _session_key_cache.clear()
        _session_key_cache[cache_key] = key
    return key


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_session_cookie(now: float | None = None) -> str:
    key = _session_key()
    if key is None:
        raise RuntimeError("GIGAMIND_ADMIN_PASSPHRASE is not configured")
    now = time.time() if now is None else now
    payload = _b64(
        json.dumps(
            {"iat": int(now), "exp": int(now) + SESSION_TTL, "sid": secrets.token_hex(8)},
            separators=(",", ":"),
        ).encode()
    )
    signature = _b64(hmac.new(key, f"v1.{payload}".encode(), hashlib.sha256).digest())
    return f"v1.{payload}.{signature}"


def verify_session_cookie(value: str | None, now: float | None = None) -> bool:
    if not value or len(value) > 512:
        return False
    try:
        key = _session_key()
        if key is None:
            return False
        version, payload, signature = value.split(".")
        if version != "v1":
            return False
        expected = hmac.new(key, f"v1.{payload}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(signature)):
            return False
        data: dict[str, Any] = json.loads(_unb64(payload))
        return int(data["exp"]) > (time.time() if now is None else now)
    except Exception:  # noqa: BLE001 - any malformed cookie is simply invalid
        return False


def set_session_cookie(response: Response) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        make_session_cookie(),
        max_age=SESSION_TTL,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
