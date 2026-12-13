"""MCP tools (Streamable HTTP, stateless, JSON responses) for GigaMind.

Every request to ``/mcp`` is authenticated by the SDK's bearer middleware: the provider
accepts ``gm_`` client tokens and OAuth access tokens. Each tool call is written to
``activity`` (queries truncated to 200 chars; never vault secrets or full content).
Write tools require ``can_write``.

Nothing here exposes vault data except through ``gigamind.vault`` (list = labels only;
reads need phone approval); ``search``, ``get_chat`` and ``about_me`` never touch it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from urllib.parse import urlparse

from gigamind import auth, config, db, vault

log = logging.getLogger("gigamind.mcp")

SECTIONS = ("memories", "chats", "media")
KINDS = ("identity", "preference", "fact", "project", "decision")
IMPORTANCE = ("high", "medium", "low", "skip")
MAX_MEMORY_CHARS = 8_000
MAX_SUMMARY_CHARS = 400_000
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
_STRIP_KEYS = {"embedding", "tsv", "ciphertext", "nonce", "r2_key"}

DESCRIPTIONS = {
    "search": (
        "Aryan's personal memory. Call this whenever a question concerns Aryan, his projects, "
        "past work, preferences or decisions and the answer is not already in your context. "
        "Searches his memories, saved chat summaries and media; use get_chat to read a hit in full."
    ),
    "get_chat": (
        "Read a saved chat summary found through search, optionally only one section "
        "(heading), plus its images and files with URLs."
    ),
    "get_media": "Caption, MIME type and a temporary URL for one stored image or file.",
    "about_me": (
        "Core facts about Aryan (identity, preferences, pinned facts) as markdown. "
        "Call this at the start of a conversation that is about him or written for him."
    ),
    "remember": (
        "Store one durable fact about Aryan (identity, preference, fact, project or decision). "
        "Use when he states something worth keeping or asks you to remember it. "
        "Exact duplicates are ignored."
    ),
    "forget": "Archive a memory by id, for example when Aryan says it is wrong or outdated.",
    "save_chat": (
        "Only when Aryan explicitly asks to save this chat. Pass t3_thread_id to save a T3 thread "
        "(summarised in the background; returns a job_id for get_save_status), or pass title and "
        "summary_md (a detailed markdown summary with ## sections) to save a summary you wrote."
    ),
    "get_save_status": "Status and result of a background save started by save_chat.",
    "vault_list": "List the labels and categories of items in Aryan's vault. Never returns secrets.",
    "vault_set": "Only when Aryan explicitly asks to store something in his vault.",
    "vault_request_read": (
        "Only when the task truly needs the secret; Aryan approves each read on his phone. "
        "Returns the value if he approves within about 25 seconds, otherwise an approval_id: "
        "call vault_claim with it after he has approved."
    ),
    "vault_claim": (
        "Claim the value of a vault read that Aryan approved. Works once, only for the client "
        "that asked, and only within 2 minutes of approval."
    ),
}


# --------------------------------------------------------------------------- shared helpers


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, (set, tuple)):
        return list(obj)
    return str(obj)


def _strip(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if k not in _STRIP_KEYS}
    if isinstance(obj, (list, tuple)):
        return [_strip(v) for v in obj]
    return obj


def jsonable(obj: Any) -> Any:
    """Plain JSON-safe copy of a result, without embeddings or storage internals."""
    return json.loads(json.dumps(_strip(obj), default=_json_default))


def log_activity(client: str | None, action: str, detail: dict | None = None) -> None:
    """Append to ``activity``. Failures are logged, never raised."""
    try:
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO activity (client, action, detail) VALUES (%s, %s, %s::jsonb)",
                (client, action, json.dumps(jsonable(detail or {}))),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning("could not write activity: %s", type(exc).__name__)


def _truncate(text: Any, limit: int = 200) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit]


# --------------------------------------------------------------------------- jobs


# Callbacks run after a job is committed (the app's worker registers its wake-up here).
job_enqueued_hooks: set = set()


def _notify_job_enqueued() -> None:
    for hook in list(job_enqueued_hooks):
        try:
            hook()
        except Exception as exc:  # noqa: BLE001 - a wake-up failure must not fail the enqueue
            log.warning("job wake-up hook failed: %s", type(exc).__name__)


def enqueue_save_thread(thread_id: str, client: str) -> dict:
    """Queue (or return the live job for) saving one T3 thread."""
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.match(thread_id):
        raise ValueError("thread_id must be 1-120 characters of letters, digits and _ . : -")
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE kind = 'save_t3_thread' AND status IN ('queued','running') "
            "AND payload->>'thread_id' = %s ORDER BY created_at LIMIT 1",
            (thread_id,),
        ).fetchone()
        created = row is None
        if created:
            row = conn.execute(
                "INSERT INTO jobs (id, kind, payload, status) VALUES (%s, 'save_t3_thread', %s::jsonb, 'queued') "
                "RETURNING *",
                (db.new_id("job"), json.dumps({"thread_id": thread_id, "client": client})),
            ).fetchone()
        conn.commit()
    if created:
        _notify_job_enqueued()
    return row


def get_job(job_id: str) -> dict | None:
    with db.connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


# --------------------------------------------------------------------------- tool bodies (sync)


def _search_impl(query: str, sections, project, limit) -> dict:
    from gigamind import media as media_mod
    from gigamind import search as search_mod

    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must not be empty")
    # Agents often say "chat"/"memory"/"images"; map those instead of failing the call.
    aliases = {"memory": "memories", "chat": "chats", "image": "media", "images": "media",
               "file": "media", "files": "media"}
    if isinstance(sections, str):
        sections = [sections]
    wanted = []
    for s in sections or SECTIONS:
        name = aliases.get(str(s).strip().lower(), str(s).strip().lower())
        if name not in SECTIONS:
            raise ValueError(f"sections must be a subset of {list(SECTIONS)}")
        if name not in wanted:
            wanted.append(name)
    limit = max(1, min(int(limit or 8), 25))
    hits = search_mod.search(query, sections=tuple(wanted), project=project, limit=limit)
    for hit in hits:
        if hit.get("section") == "media":
            try:
                hit["url"] = media_mod.presign(hit["id"])
            except Exception:  # noqa: BLE001 - storage may be unavailable
                hit["url"] = None
    return {"hits": jsonable(hits)}


def _with_media_urls(chat: dict) -> dict:
    from gigamind import media as media_mod

    for item in chat.get("media") or []:
        try:
            item["url"] = media_mod.presign(item["id"])
        except Exception:  # noqa: BLE001
            item["url"] = None
    return chat


def _get_chat_impl(chat_id: str, heading: str | None) -> dict:
    from gigamind import chats

    chat = chats.get_chat(chat_id, heading=heading)
    if chat is None:
        raise LookupError(f"No chat with id {chat_id}.")
    return jsonable(_with_media_urls(chat))


def _get_media_impl(media_id: str) -> dict:
    from gigamind import media as media_mod

    row = media_mod.get_media(media_id)
    if row is None:
        raise LookupError(f"No media with id {media_id}.")
    keep = ("id", "caption", "mime_type", "filename", "size_bytes", "url")
    return jsonable({k: row.get(k) for k in keep})


def about_markdown(rows: list[dict]) -> str:
    groups: dict[str, list[str]] = {"Identity": [], "Preferences": [], "Key facts": []}
    for row in rows:
        title = {"identity": "Identity", "preference": "Preferences"}.get(row.get("kind"), "Key facts")
        tag = f" [{row['project']}]" if row.get("project") else ""
        groups[title].append(f"- {row['content']}{tag} (id: {row['id']})")
    parts = ["# About Aryan"]
    for title, lines in groups.items():
        if lines:
            parts.append(f"\n## {title}\n" + "\n".join(lines))
    if len(parts) == 1:
        parts.append("\nNo core facts stored yet.")
    return "\n".join(parts)


def _about_me_impl() -> str:
    from gigamind import memories

    return about_markdown(memories.about_me())


def _remember_impl(content: str, kind: str, project: str | None, client: str) -> dict:
    from gigamind import memories

    if not isinstance(content, str) or not content.strip():
        raise ValueError("content must not be empty")
    if len(content) > MAX_MEMORY_CHARS:
        raise ValueError(f"content is too long (max {MAX_MEMORY_CHARS} characters)")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {list(KINDS)}")
    return jsonable(
        memories.add_memory(content, kind, project=project, source=client)
    )


def _forget_impl(memory_id: str) -> dict:
    from gigamind import memories

    try:
        return jsonable(memories.archive_memory(memory_id))
    except ValueError as exc:
        raise LookupError(str(exc)) from None


def _save_chat_impl(
    t3_thread_id, title, summary_md, project, tags, importance, client: str
) -> dict:
    direct = title is not None or summary_md is not None
    if t3_thread_id and direct:
        raise ValueError("Pass either t3_thread_id or title + summary_md, not both.")
    if t3_thread_id:
        job = enqueue_save_thread(t3_thread_id, client)
        return {"job_id": job["id"], "status": job["status"]}
    if not (title and title.strip() and summary_md and summary_md.strip()):
        raise ValueError("Pass t3_thread_id, or both title and summary_md.")
    if len(summary_md) > MAX_SUMMARY_CHARS:
        raise ValueError("summary_md is too long.")
    importance = importance or "medium"
    if importance not in IMPORTANCE:
        raise ValueError(f"importance must be one of {list(IMPORTANCE)}")
    tag_list = [str(t).strip()[:60] for t in (tags or []) if str(t).strip()][:20]
    from gigamind import chats

    chat = chats.upsert_chat(
        source=client,
        project=db.slugify_project(project),
        title=title.strip()[:300],
        importance=importance,
        summary_md=summary_md,
        tags=tag_list,
        summarizer=client,
    )
    return jsonable(chat)


def _save_status_impl(job_id: str) -> dict:
    job = get_job(job_id)
    if job is None:
        raise LookupError(f"No job with id {job_id}.")
    keep = ("id", "kind", "status", "result", "error", "attempts", "created_at", "updated_at")
    return jsonable({k: job.get(k) for k in keep})


# --------------------------------------------------------------------------- server factory


def current_client() -> auth.GigaMindAccessToken:
    token = get_access_token()
    if not isinstance(token, auth.GigaMindAccessToken):
        raise ToolError("Authentication required.")
    return token


async def _run(
    action: str,
    detail: dict,
    func: Callable[[str], Any],
    *,
    write: bool = False,
    summarize: Callable[[Any], dict] | None = None,
) -> Any:
    """Authenticate, enforce can_write, run ``func(client_name)`` in a thread, log activity."""
    caller = current_client()
    name = caller.client_name
    if write and not caller.can_write:
        await asyncio.to_thread(log_activity, name, action, {**detail, "error": "read-only client"})
        raise ToolError("This client is read-only and cannot use write tools.")
    try:
        result = await asyncio.to_thread(func, name)
    except (ValueError, LookupError, vault.VaultError) as exc:
        await asyncio.to_thread(log_activity, name, action, {**detail, "error": _truncate(exc)})
        raise ToolError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        log.exception("tool %s failed", action)
        await asyncio.to_thread(log_activity, name, action, {**detail, "error": type(exc).__name__})
        raise ToolError(f"Internal error ({type(exc).__name__}).") from None
    extra = summarize(result) if summarize else {}
    await asyncio.to_thread(log_activity, name, action, {**detail, **extra})
    return result


def _transport_security() -> TransportSecuritySettings:
    public = urlparse(config.settings.public_url)
    host = public.netloc
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[host, "127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=[
            f"{public.scheme}://{host}",
            "https://claude.ai",
            "https://chatgpt.com",
            "https://chat.openai.com",
            "https://gemini.google.com",
            "http://127.0.0.1:*",
            "http://localhost:*",
        ],
    )


def create_mcp(provider: auth.GigaMindOAuthProvider | None = None) -> FastMCP:
    provider = provider or auth.GigaMindOAuthProvider()
    public = config.settings.public_url.rstrip("/")
    mcp = FastMCP(
        name="gigamind",
        instructions=(
            "GigaMind is Aryan's personal memory. Search it before asking him for context about "
            "himself or his projects. Save things only when he explicitly asks."
        ),
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public,
            resource_server_url=f"{public}/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[auth.SCOPE], default_scopes=[auth.SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=_transport_security(),
    )
    mcp.custom_route("/oauth/consent", methods=["GET", "POST"])(provider.consent)

    @mcp.tool(name="search", description=DESCRIPTIONS["search"])
    async def search(
        query: str,
        sections: list[str] | None = None,
        project: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        return await _run(
            "search",
            {"query": _truncate(query), "sections": sections, "project": project},
            lambda _c: _search_impl(query, sections, project, limit),
            summarize=lambda r: {"hits": len(r["hits"])},
        )

    @mcp.tool(name="get_chat", description=DESCRIPTIONS["get_chat"])
    async def get_chat(chat_id: str, heading: str | None = None) -> dict[str, Any]:
        return await _run(
            "get_chat",
            {"chat_id": _truncate(chat_id, 64), "heading": _truncate(heading, 120) or None},
            lambda _c: _get_chat_impl(chat_id, heading),
        )

    @mcp.tool(name="get_media", description=DESCRIPTIONS["get_media"])
    async def get_media(media_id: str) -> dict[str, Any]:
        return await _run(
            "get_media", {"media_id": _truncate(media_id, 64)}, lambda _c: _get_media_impl(media_id)
        )

    @mcp.tool(name="about_me", description=DESCRIPTIONS["about_me"])
    async def about_me() -> str:
        return await _run("about_me", {}, lambda _c: _about_me_impl())

    @mcp.tool(name="remember", description=DESCRIPTIONS["remember"])
    async def remember(content: str, kind: str, project: str | None = None) -> dict[str, Any]:
        return await _run(
            "remember",
            {"kind": kind, "project": project, "chars": len(content or "")},
            lambda c: _remember_impl(content, kind, project, c),
            write=True,
            summarize=lambda r: {"memory_id": r.get("id"), "duplicate": bool(r.get("duplicate"))},
        )

    @mcp.tool(name="forget", description=DESCRIPTIONS["forget"])
    async def forget(memory_id: str) -> dict[str, Any]:
        return await _run(
            "forget",
            {"memory_id": _truncate(memory_id, 64)},
            lambda _c: _forget_impl(memory_id),
            write=True,
        )

    @mcp.tool(name="save_chat", description=DESCRIPTIONS["save_chat"])
    async def save_chat(
        t3_thread_id: str | None = None,
        title: str | None = None,
        summary_md: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
        importance: str | None = None,
    ) -> dict[str, Any]:
        return await _run(
            "save_chat",
            {
                "t3_thread_id": _truncate(t3_thread_id, 120) or None,
                "title": _truncate(title, 120) or None,
                "project": project,
                "chars": len(summary_md or ""),
            },
            lambda c: _save_chat_impl(
                t3_thread_id, title, summary_md, project, tags, importance, c
            ),
            write=True,
            summarize=lambda r: {"job_id": r.get("job_id"), "chat_id": r.get("id")},
        )

    @mcp.tool(name="get_save_status", description=DESCRIPTIONS["get_save_status"])
    async def get_save_status(job_id: str) -> dict[str, Any]:
        return await _run(
            "get_save_status",
            {"job_id": _truncate(job_id, 64)},
            lambda _c: _save_status_impl(job_id),
        )

    @mcp.tool(name="vault_list", description=DESCRIPTIONS["vault_list"])
    async def vault_list() -> dict[str, Any]:
        return await _run(
            "vault_list",
            {},
            lambda c: {"items": jsonable(vault.vault_list(client=c))},
            summarize=lambda r: {"count": len(r["items"])},
        )

    @mcp.tool(name="vault_set", description=DESCRIPTIONS["vault_set"])
    async def vault_set(
        label: str,
        value: str,
        category: str = "other",
        username: str | None = None,
        url: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        # Activity detail deliberately omits value, username, url and notes.
        return await _run(
            "vault_set",
            {"label": _truncate(label, 120), "category": category},
            lambda c: jsonable(
                vault.vault_set(
                    label, value, client=c, category=category, username=username, url=url, notes=notes
                )
            ),
            write=True,
        )

    @mcp.tool(name="vault_request_read", description=DESCRIPTIONS["vault_request_read"])
    async def vault_request_read(label: str, reason: str) -> dict[str, Any]:
        return await _run(
            "vault_request_read",
            {"label": _truncate(label, 120), "reason": _truncate(reason, 200)},
            lambda c: jsonable(vault.vault_request_read(label, reason, client=c)),
            summarize=lambda r: {"status": r.get("status"), "approval_id": r.get("approval_id")},
        )

    @mcp.tool(name="vault_claim", description=DESCRIPTIONS["vault_claim"])
    async def vault_claim(approval_id: str) -> dict[str, Any]:
        return await _run(
            "vault_claim",
            {"approval_id": _truncate(approval_id, 64)},
            lambda c: jsonable(vault.vault_claim(approval_id, client=c)),
            summarize=lambda r: {"status": r.get("status")},
        )

    return mcp
