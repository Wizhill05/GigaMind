"""FastAPI application: MCP + OAuth endpoints, dashboard API, SPA, background job worker.

Layout (outermost first): body-size limits, security headers, an MCP/OAuth dispatcher
(``/mcp``, ``/authorize``, ``/token``, ``/register``, ``/revoke``, ``/oauth/consent``,
``/.well-known/*`` go to the MCP SDK's Starlette app), then FastAPI for ``/api/*``,
``/health`` and the built frontend (``frontend/dist`` with SPA fallback).

Dashboard API calls need the signed session cookie from ``POST /api/login``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import time
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from gigamind import auth, config, db, mcp_server, vault

log = logging.getLogger("gigamind.app")

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
MAX_JOB_ATTEMPTS = 2
# The worker sleeps until a job is enqueued in this process (wake_job_worker). The fallback
# check only catches jobs queued by something else; keep it long so an idle Neon compute can
# scale to zero (a short poll keeps the database awake around the clock).
JOB_POLL_SECONDS = 300.0
DASHBOARD_REVEAL_WAIT_SECONDS = 10
FAIL_DELAY_SECONDS = 1.0  # pause after a wrong dashboard passphrase (tests set 0)

MCP_PATHS = ("/mcp", "/authorize", "/token", "/register", "/revoke", "/oauth/consent")
MCP_PREFIXES = ("/mcp/", "/.well-known/")


# --------------------------------------------------------------------------- body limits
# Ported from v1 (gigamind/middleware/body_limits.py): bounds request bodies, including
# chunked and mismatched Content-Length bodies, before application code sees them.

DEFAULT_LIMIT = 4 * 1024 * 1024
SPOOL_MEMORY_LIMIT = 1024 * 1024
PATH_LIMITS = {
    "/api/login": 8 * 1024,
    "/oauth/consent": 8 * 1024,
    "/register": 64 * 1024,
}


class BodyLimitMiddleware:
    def __init__(self, app, default_limit=DEFAULT_LIMIT, path_limits=None):
        self.app = app
        self.default_limit = default_limit
        self.path_limits = dict(PATH_LIMITS if path_limits is None else path_limits)
        if any(
            type(value) is not int or value <= 0
            for value in (default_limit, *self.path_limits.values())
        ):
            raise ValueError("Body limits must be positive integers")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.path_limits.get(scope["path"], self.default_limit)
        headers = scope.get("headers", [])
        lengths = [value for name, value in headers if name.lower() == b"content-length"]
        transfer = any(name.lower() == b"transfer-encoding" for name, _ in headers)
        if (
            len(lengths) > 1
            or (lengths and transfer)
            or (lengths and (not lengths[0] or not lengths[0].isdigit()))
        ):
            await JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)(
                scope, receive, send
            )
            return
        if lengths and (
            len(lengths[0].lstrip(b"0")) > len(str(limit))
            or (
                len(lengths[0].lstrip(b"0")) == len(str(limit))
                and lengths[0].lstrip(b"0") > str(limit).encode()
            )
        ):
            await JSONResponse({"detail": "Request body too large."}, status_code=413)(
                scope, receive, send
            )
            return
        expected = int(lengths[0].lstrip(b"0") or b"0") if lengths else None
        with SpooledTemporaryFile(max_size=SPOOL_MEMORY_LIMIT) as body:
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message["type"] != "http.request":
                    raise RuntimeError("Unexpected ASGI request message")
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > limit:
                    await JSONResponse({"detail": "Request body too large."}, status_code=413)(
                        scope, receive, send
                    )
                    return
                if expected is not None and size > expected:
                    await JSONResponse({"detail": "Content-Length mismatch."}, status_code=400)(
                        scope, receive, send
                    )
                    return
                if size > SPOOL_MEMORY_LIMIT:
                    await run_in_threadpool(body.write, chunk)
                else:
                    body.write(chunk)
                if not message.get("more_body", False):
                    break
            if expected is not None and size != expected:
                await JSONResponse({"detail": "Content-Length mismatch."}, status_code=400)(
                    scope, receive, send
                )
                return
            spilled = size > SPOOL_MEMORY_LIMIT
            if spilled:
                await run_in_threadpool(body.seek, 0)
            else:
                body.seek(0)
            remaining = size
            finished = False

            async def replay():
                nonlocal remaining, finished
                if finished:
                    return await receive()
                read_size = min(remaining, 64 * 1024)
                chunk = (
                    await run_in_threadpool(body.read, read_size) if spilled else body.read(read_size)
                )
                remaining -= len(chunk)
                finished = remaining == 0
                return {"type": "http.request", "body": chunk, "more_body": not finished}

            await self.app(scope, replay, send)


class SecurityHeadersMiddleware:
    """nosniff / referrer / framing headers everywhere; no caching of API responses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_api = scope["path"].startswith("/api/")

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                extra = {
                    b"x-content-type-options": b"nosniff",
                    b"referrer-policy": b"no-referrer",
                    b"x-frame-options": b"DENY",
                }
                if is_api:
                    extra[b"cache-control"] = b"no-store"
                headers += [(k, v) for k, v in extra.items() if k not in present]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class MCPDispatchMiddleware:
    """Send MCP and OAuth paths to the SDK's Starlette app; everything else to FastAPI."""

    def __init__(self, app, mcp_app):
        self.app = app
        self.mcp_app = mcp_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            if path in MCP_PATHS or path.startswith(MCP_PREFIXES):
                if path == "/register" and scope["method"] == "POST":
                    source = auth.request_source(Request(scope))
                    if not auth.registration_limiter.allow(source):
                        await JSONResponse(
                            {
                                "error": "invalid_client_metadata",
                                "error_description": "Too many registrations. Try again later.",
                            },
                            status_code=429,
                            headers={"Retry-After": "3600"},
                        )(scope, receive, send)
                        return
                await self.mcp_app(scope, receive, send)
                return
        await self.app(scope, receive, send)


# --------------------------------------------------------------------------- background jobs


def _claim_job() -> dict | None:
    with db.connect() as conn:
        row = conn.execute(
            "UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_at = now() "
            "WHERE id = (SELECT id FROM jobs WHERE status = 'queued' "
            "ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *"
        ).fetchone()
        conn.commit()
    return row


def _finish_job(job_id: str, status: str, *, result: dict | None = None, error: str | None = None):
    with db.connect() as conn:
        conn.execute(
            "UPDATE jobs SET status = %s, result = %s::jsonb, error = %s, updated_at = now() "
            "WHERE id = %s",
            (status, json.dumps(result) if result is not None else None, error, job_id),
        )
        conn.commit()


def recover_stale_jobs() -> int:
    """After a restart no job can still be running: requeue them (or fail past the limit)."""
    with db.connect() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status = CASE WHEN attempts < %s THEN 'queued' ELSE 'failed' END, "
            "error = COALESCE(error, 'Interrupted by a restart'), updated_at = now() "
            "WHERE status = 'running'",
            (MAX_JOB_ATTEMPTS,),
        )
        conn.commit()
        return cur.rowcount


def process_one_job() -> bool:
    """Claim and run one queued job. Returns False when the queue is empty."""
    job = _claim_job()
    if job is None:
        return False
    payload = job["payload"] or {}
    try:
        if job["kind"] != "save_t3_thread":
            raise ValueError(f"Unknown job kind: {job['kind']}")
        from gigamind import ingest  # lazy: pulls in the LLM/R2 stack

        outcome = ingest.save_t3_thread(
            payload["thread_id"], client=payload.get("client") or "t3"
        )
        chat = (outcome or {}).get("chat") or {}
        result = mcp_server.jsonable(
            {
                "chat_id": chat.get("id"),
                "title": chat.get("title"),
                "revision": chat.get("revision"),
                "media": (outcome or {}).get("media"),
                "memories": (outcome or {}).get("memories"),
            }
        )
        _finish_job(job["id"], "done", result=result)
        mcp_server.log_activity(
            payload.get("client"), "save_chat_job", {"job_id": job["id"], "status": "done", **result}
        )
    except Exception as exc:  # noqa: BLE001 - a job failure must never kill the worker
        message = f"{type(exc).__name__}: {exc}"[:2000]
        log.warning("job %s failed (attempt %s): %s", job["id"], job["attempts"], message)
        retry = job["attempts"] < MAX_JOB_ATTEMPTS
        _finish_job(job["id"], "queued" if retry else "failed", error=message)
        mcp_server.log_activity(
            payload.get("client"),
            "save_chat_job",
            {"job_id": job["id"], "status": "retry" if retry else "failed", "error": message[:200]},
        )
    return True


_job_wake: asyncio.Event | None = None
_job_wake_loop: asyncio.AbstractEventLoop | None = None


def wake_job_worker() -> None:
    """Thread-safe: tell the lifespan worker a job was queued. No-op when no worker runs."""
    loop, event = _job_wake_loop, _job_wake
    if loop is None or event is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:  # loop shut down between the check and the call
        pass


async def job_worker(poll_seconds: float | None = None) -> None:
    """Lifespan task: drain the jobs table, then sleep until woken or the fallback check."""
    global _job_wake, _job_wake_loop
    poll = JOB_POLL_SECONDS if poll_seconds is None else poll_seconds
    loop = asyncio.get_running_loop()
    _job_wake, _job_wake_loop = asyncio.Event(), loop
    mcp_server.job_enqueued_hooks.add(wake_job_worker)
    try:
        try:
            await loop.run_in_executor(None, recover_stale_jobs)
        except Exception:  # noqa: BLE001
            log.exception("could not recover stale jobs")
        while True:
            _job_wake.clear()
            try:
                busy = await loop.run_in_executor(None, process_one_job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("job worker iteration failed")
                busy = False
            if not busy:
                try:
                    await asyncio.wait_for(_job_wake.wait(), timeout=poll)
                except asyncio.TimeoutError:
                    pass
    finally:
        mcp_server.job_enqueued_hooks.discard(wake_job_worker)
        _job_wake, _job_wake_loop = None, None


# --------------------------------------------------------------------------- request models


class LoginBody(BaseModel):
    passphrase: str = Field(max_length=1024)


class MemoryCreate(BaseModel):
    content: str = Field(min_length=1, max_length=mcp_server.MAX_MEMORY_CHARS)
    kind: Literal["identity", "preference", "fact", "project", "decision"]
    project: str | None = None
    pinned: bool = False


class MemoryUpdate(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=mcp_server.MAX_MEMORY_CHARS)
    kind: Literal["identity", "preference", "fact", "project", "decision"] | None = None
    project: str | None = None
    pinned: bool | None = None


class VaultSetBody(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=vault.MAX_VALUE_CHARS)
    category: str = "other"
    username: str | None = Field(default=None, max_length=vault.MAX_FIELD_CHARS)
    url: str | None = Field(default=None, max_length=vault.MAX_FIELD_CHARS)
    notes: str | None = Field(default=None, max_length=vault.MAX_FIELD_CHARS)


class RevealBody(BaseModel):
    reason: str = Field(default="Revealed from the dashboard", min_length=1, max_length=300)


class ClientCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    can_write: bool = True


class SaveThreadBody(BaseModel):
    thread_id: str = Field(min_length=1, max_length=120)


# --------------------------------------------------------------------------- dashboard API

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _origin_allowed(origin: str) -> bool:
    """Public origin from settings, or a loopback origin. Never derived from Host."""
    try:
        parsed = urlparse(origin)
        public = urlparse(config.settings.public_url)
        host = parsed.hostname
    except ValueError:
        return False
    if not parsed.scheme or not host or parsed.path not in ("", "/") or parsed.query:
        return False
    if public.scheme and public.netloc and origin.rstrip("/").lower() == (
        f"{public.scheme}://{public.netloc}".lower()
    ):
        return True
    return parsed.scheme == "http" and host.lower() in LOOPBACK_HOSTS


def check_same_origin(request: Request) -> None:
    """CSRF guard for state-changing requests."""
    if request.method in SAFE_METHODS:
        return
    origin = request.headers.get("origin")
    if origin:
        if _origin_allowed(origin):
            return
    elif request.headers.get("sec-fetch-site", "").lower() == "same-origin":
        return
    raise HTTPException(403, "Cross-site requests are not allowed.")


def require_session(request: Request) -> None:
    if not auth.verify_session_cookie(request.cookies.get(auth.SESSION_COOKIE)):
        raise HTTPException(401, "Please sign in to continue.")
    check_same_origin(request)


def _not_found(message: str) -> HTTPException:
    return HTTPException(404, message)


def build_api() -> APIRouter:
    router = APIRouter(prefix="/api")
    guarded = APIRouter(dependencies=[Depends(require_session)])

    # ---- session

    @router.post("/login")
    async def login(body: LoginBody, request: Request):
        check_same_origin(request)
        source = auth.request_source(request)
        if not config.settings.admin_passphrase:
            raise HTTPException(503, "The dashboard passphrase is not configured on the server.")
        wait = auth.limiter.attempt(source)
        if wait:
            raise HTTPException(
                429, f"Too many failed attempts. Try again in about {wait // 60 + 1} minutes."
            )
        if not auth.passphrase_ok(body.passphrase):
            await asyncio.to_thread(
                mcp_server.log_activity, "dashboard", "login_failed", {"source": source}
            )
            if FAIL_DELAY_SECONDS:
                await asyncio.sleep(FAIL_DELAY_SECONDS)
            raise HTTPException(401, "That passphrase is not correct.")
        auth.limiter.forgive(source)
        response = JSONResponse({"ok": True})
        auth.set_session_cookie(response)
        await asyncio.to_thread(mcp_server.log_activity, "dashboard", "login", {"source": source})
        return response

    @router.get("/session")
    def session(request: Request):
        if not auth.verify_session_cookie(request.cookies.get(auth.SESSION_COOKIE)):
            raise HTTPException(401, "Please sign in to continue.")
        return {"ok": True}

    @router.post("/logout")
    def logout(request: Request):
        check_same_origin(request)
        response = JSONResponse({"ok": True})
        auth.clear_session_cookie(response)
        return response

    # ---- overview

    @guarded.get("/overview")
    def overview():
        with db.connect() as conn:
            counts = {
                "memories": conn.execute(
                    "SELECT count(*) AS n FROM memories WHERE archived_at IS NULL"
                ).fetchone()["n"],
                "chats": conn.execute(
                    "SELECT count(*) AS n FROM chats WHERE archived_at IS NULL"
                ).fetchone()["n"],
                "media": conn.execute("SELECT count(*) AS n FROM media").fetchone()["n"],
                "vault": conn.execute("SELECT count(*) AS n FROM vault_items").fetchone()["n"],
            }
            activity = conn.execute(
                "SELECT id, client, action, detail, created_at FROM activity ORDER BY id DESC LIMIT 50"
            ).fetchall()
            jobs = conn.execute(
                "SELECT id, kind, status, payload, result, error, created_at, updated_at "
                "FROM jobs ORDER BY created_at DESC, id DESC LIMIT 20"
            ).fetchall()
            pending = conn.execute(
                "SELECT count(*) AS n FROM vault_grants WHERE status = 'pending' AND expires_at > now()"
            ).fetchone()["n"]
        return mcp_server.jsonable(
            {"counts": counts, "activity": activity, "jobs": jobs, "pending_vault_grants": pending}
        )

    # ---- memories

    @guarded.get("/memories")
    def list_memories(
        kind: str | None = None,
        project: str | None = None,
        q: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ):
        from gigamind import memories

        if kind is not None and kind not in mcp_server.KINDS:
            raise HTTPException(400, f"kind must be one of {list(mcp_server.KINDS)}.")
        return mcp_server.jsonable(
            memories.list_memories(
                kind=kind,
                project=project,
                q=q,
                include_archived=include_archived,
                limit=max(1, min(limit, 200)),
                offset=max(0, offset),
            )
        )

    @guarded.post("/memories")
    def create_memory(body: MemoryCreate):
        from gigamind import memories

        try:
            row = memories.add_memory(
                body.content, body.kind, project=body.project, source="dashboard", pinned=body.pinned
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        mcp_server.log_activity(
            "dashboard", "remember", {"memory_id": row.get("id"), "duplicate": bool(row.get("duplicate"))}
        )
        return mcp_server.jsonable(row)

    @guarded.patch("/memories/{memory_id}")
    def update_memory(memory_id: str, body: MemoryUpdate):
        from gigamind import memories

        changes: dict[str, Any] = {}
        for field in ("content", "kind", "pinned"):
            if field in body.model_fields_set and getattr(body, field) is not None:
                changes[field] = getattr(body, field)
        if "project" in body.model_fields_set:
            changes["project"] = body.project  # explicit null clears the project
        if not changes:
            raise HTTPException(400, "Nothing to update.")
        try:
            row = memories.update_memory(memory_id, **changes)
        except ValueError as exc:
            raise _not_found(str(exc)) from None
        mcp_server.log_activity("dashboard", "update_memory", {"memory_id": memory_id})
        return mcp_server.jsonable(row)

    @guarded.delete("/memories/{memory_id}")
    def archive_memory(memory_id: str):
        from gigamind import memories

        try:
            row = memories.archive_memory(memory_id)
        except ValueError as exc:
            raise _not_found(str(exc)) from None
        mcp_server.log_activity("dashboard", "forget", {"memory_id": memory_id})
        return mcp_server.jsonable(row)

    # ---- chats

    @guarded.get("/chats")
    def list_chats(
        project: str | None = None,
        q: str | None = None,
        importance: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ):
        from gigamind import chats

        if importance is not None and importance not in mcp_server.IMPORTANCE:
            raise HTTPException(400, f"importance must be one of {list(mcp_server.IMPORTANCE)}.")
        return mcp_server.jsonable(
            chats.list_chats(
                project=project,
                q=q,
                importance=importance,
                include_archived=include_archived,
                limit=max(1, min(limit, 200)),
                offset=max(0, offset),
            )
        )

    @guarded.get("/chats/{chat_id}")
    def get_chat(chat_id: str, heading: str | None = None):
        from gigamind import chats

        chat = chats.get_chat(chat_id, heading=heading)
        if chat is None:
            raise _not_found("That chat does not exist.")
        return mcp_server.jsonable(mcp_server._with_media_urls(chat))

    @guarded.delete("/chats/{chat_id}")
    def archive_chat(chat_id: str):
        from gigamind import chats

        try:
            row = chats.archive_chat(chat_id)
        except ValueError as exc:
            raise _not_found(str(exc)) from None
        mcp_server.log_activity("dashboard", "archive_chat", {"chat_id": chat_id})
        return mcp_server.jsonable(row)

    # ---- search / media

    @guarded.get("/search")
    def search(q: str, sections: str | None = None, project: str | None = None, limit: int = 12):
        wanted = [s.strip() for s in sections.split(",") if s.strip()] if sections else None
        try:
            result = mcp_server._search_impl(q, wanted, project, limit)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        mcp_server.log_activity(
            "dashboard", "search", {"query": q[:200], "hits": len(result["hits"])}
        )
        return result

    @guarded.get("/media/{media_id}")
    def get_media(media_id: str):
        from gigamind import media as media_mod

        row = media_mod.get_media(media_id)
        if row is None:
            raise _not_found("That media item does not exist.")
        return mcp_server.jsonable(row)

    # ---- vault

    @guarded.get("/vault")
    def vault_list():
        return {"items": mcp_server.jsonable(vault.vault_list(client="dashboard"))}

    @guarded.post("/vault")
    def vault_set(body: VaultSetBody):
        try:
            meta = vault.vault_set(
                body.label,
                body.value,
                client="dashboard",
                category=body.category,
                username=body.username,
                url=body.url,
                notes=body.notes,
            )
        except vault.VaultError as exc:
            raise HTTPException(400, str(exc)) from None
        mcp_server.log_activity("dashboard", "vault_set", {"label": body.label[:120]})
        return mcp_server.jsonable(meta)

    @guarded.delete("/vault/{label}")
    def vault_delete(label: str):
        out = vault.vault_delete(label, client="dashboard")
        mcp_server.log_activity("dashboard", "vault_delete", {"label": label[:120]})
        return out

    @guarded.post("/vault/{label}/reveal")
    def vault_reveal(label: str, body: RevealBody | None = None):
        reason = (body.reason if body else None) or "Revealed from the dashboard"
        result = vault.vault_request_read(
            label, reason, client="dashboard", wait_seconds=DASHBOARD_REVEAL_WAIT_SECONDS
        )
        mcp_server.log_activity(
            "dashboard", "vault_request_read", {"label": label[:120], "status": result.get("status")}
        )
        return mcp_server.jsonable(result)

    @guarded.post("/vault/grants/{approval_id}/claim")
    def vault_grant(approval_id: str):
        result = vault.vault_claim(approval_id, client="dashboard")
        mcp_server.log_activity(
            "dashboard", "vault_claim", {"status": result.get("status")}
        )
        return mcp_server.jsonable(result)

    # ---- clients

    @guarded.get("/clients")
    def clients():
        return {"items": mcp_server.jsonable(auth.list_clients())}

    @guarded.post("/clients")
    def create_client(body: ClientCreate):
        try:
            row, token = auth.create_client(body.name, body.can_write)
        except ValueError as exc:
            raise HTTPException(409 if "already exists" in str(exc) else 400, str(exc)) from None
        mcp_server.log_activity("dashboard", "create_client", {"client": row["name"]})
        return {"client": mcp_server.jsonable(row), "token": token}

    @guarded.post("/clients/{client_id}/revoke")
    def revoke_client(client_id: str):
        row = auth.revoke_client(client_id)
        if row is None:
            raise _not_found("That client does not exist.")
        mcp_server.log_activity("dashboard", "revoke_client", {"client": row["name"]})
        return mcp_server.jsonable(row)

    # ---- jobs

    @guarded.post("/save-thread")
    def save_thread(body: SaveThreadBody):
        try:
            job = mcp_server.enqueue_save_thread(body.thread_id, "dashboard")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        mcp_server.log_activity("dashboard", "save_chat", {"job_id": job["id"]})
        return mcp_server.jsonable(job)

    router.include_router(guarded)
    return router


# --------------------------------------------------------------------------- application


def _spa_response(path: str) -> Response:
    dist = FRONTEND_DIST.resolve()
    if not (dist / "index.html").is_file():
        return JSONResponse({"detail": "The dashboard frontend has not been built."}, status_code=404)
    relative = path.lstrip("/")
    if relative:
        candidate = (dist / relative).resolve()
        if candidate.is_file() and candidate.is_relative_to(dist):
            headers = {}
            if relative.startswith("assets/"):
                headers["Cache-Control"] = "public, max-age=31536000, immutable"
            media_type = mimetypes.guess_type(candidate.name)[0]
            return FileResponse(candidate, media_type=media_type, headers=headers)
        if "." in Path(relative).name:  # a missing asset is a 404, not the SPA shell
            return JSONResponse({"detail": "Not found."}, status_code=404)
    return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})


def create_app(*, run_worker: bool = True) -> FastAPI:
    provider = auth.GigaMindOAuthProvider()
    mcp = mcp_server.create_mcp(provider)
    mcp_app = mcp.streamable_http_app()  # also creates mcp.session_manager

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp.session_manager.run():
            worker = asyncio.create_task(job_worker()) if run_worker else None
            try:
                yield
            finally:
                if worker is not None:
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass

    app = FastAPI(
        title="GigaMind", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.mcp = mcp
    app.state.oauth_provider = provider

    @app.exception_handler(RequestValidationError)
    async def _validation(_request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()) if p not in ("body", "query", "path"))
        message = first.get("msg", "Invalid request")
        return JSONResponse(
            {"detail": f"Invalid request{' (' + where + ')' if where else ''}: {message}."},
            status_code=422,
        )

    @app.exception_handler(vault.VaultNotFound)
    async def _vault_not_found(_request: Request, exc: vault.VaultNotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(vault.VaultError)
    async def _vault_error(_request: Request, exc: vault.VaultError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            {"detail": "Something went wrong on the server. Please try again."}, status_code=500
        )

    @app.get("/health")
    def health():
        return {"ok": True}

    app.include_router(build_api())

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse({"detail": "Not found."}, status_code=404)
        return _spa_response(full_path)

    # Last added = outermost: body limits -> security headers -> MCP dispatch -> FastAPI.
    app.add_middleware(MCPDispatchMiddleware, mcp_app=mcp_app)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(BodyLimitMiddleware)
    return app


app = create_app()
