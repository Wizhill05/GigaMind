"""Ingest a parsed summary into chats + media + memories.

Pipeline: summarizer.parse_summary -> media.store_media for each attachment
-> chats.upsert_chat -> memories.add_memory for each front-matter memory
(skipped entirely for importance ``skip``).
"""

import hashlib
import importlib
import mimetypes
import os
import re

from gigamind import summarizer as summarizer_mod

MEMORY_KINDS = {"identity", "preference", "fact", "project", "decision"}


def _slugify_project(name):
    try:
        db = importlib.import_module("gigamind.db")
        slugify = getattr(db, "slugify_project", None)
        if slugify is not None:
            return slugify(name)
    except Exception:
        pass
    if name is None:
        return None
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return slug or None


def _summary_content_hash(summary_md: str) -> str:
    """Hash of the summary body (what chats.summary_md stores)."""
    try:
        _, body = summarizer_mod.parse_summary(summary_md)
    except Exception:
        body = summary_md
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()


def summary_content_hash(summary_md: str) -> str:
    return _summary_content_hash(summary_md)


def find_chat_by_external(source: str, external_id):
    """Existing chat row for (source, external_id), or None.

    Used by the CLI for idempotent ingest-summaries. Best-effort: returns
    None when the database layer is unavailable.
    """
    if not external_id:
        return None
    try:
        db = importlib.import_module("gigamind.db")
        conn = db.connect()
    except Exception:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, source, external_id, summary_md, importance, title"
                " FROM chats WHERE source = %s AND external_id = %s",
                (source, external_id),
            )
            return cur.fetchone()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _read_attachment_bytes(attachment: dict):
    path = attachment.get("path")
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def ingest_summary(summary_md: str, *, meta: dict, attachments: list,
                   source: str = "t3", summarizer: str,
                   memory_source: str | None = None) -> dict:
    """Store one summary: media first, then the chat, then its memories.

    Returns ``{"chat": ..., "media": n_stored, "memories": n_added}``.
    ``memory_source`` defaults to ``meta["memory_source"]``, else
    ``"backfill"`` when ``meta["backfill"]`` is truthy, else ``source``.
    """
    meta = meta or {}
    parsed, body = summarizer_mod.parse_summary(summary_md)

    effective_source = parsed.get("source") or source
    external_id = meta.get("thread_id") or parsed.get("thread_id")
    project = _slugify_project(parsed.get("project") or meta.get("project"))

    media_entries = {}
    for entry in parsed.get("media") or []:
        if isinstance(entry, dict) and entry.get("id"):
            media_entries[entry["id"]] = entry

    media_links = []
    stored = 0
    media_mod = importlib.import_module("gigamind.media")
    for attachment in attachments or []:
        if not isinstance(attachment, dict):
            continue
        att_id = attachment.get("id")
        fm_entry = media_entries.get(att_id, {}) if att_id else {}
        context = fm_entry.get("context") or attachment.get("context") or ""
        data = _read_attachment_bytes(attachment)
        if data is None:
            continue
        mime_type = (
            attachment.get("mime_type")
            or mimetypes.guess_type(attachment.get("name") or "")[0]
            or "application/octet-stream"
        )
        try:
            stored_row = media_mod.store_media(
                data,
                mime_type=mime_type,
                filename=attachment.get("name"),
                caption=None,
                context_hint=context or "",
            )
        except Exception:
            continue
        stored += 1
        media_links.append({
            "media_id": stored_row.get("id") if isinstance(stored_row, dict) else stored_row,
            "source_message_id": attachment.get("message_id"),
            "context": context,
        })

    chats_mod = importlib.import_module("gigamind.chats")
    chat = chats_mod.upsert_chat(
        source=effective_source,
        external_id=external_id,
        project=project,
        title=parsed.get("title") or meta.get("title") or "Untitled chat",
        importance=parsed.get("importance") or "medium",
        summary_md=body,
        tags=tuple(parsed.get("tags") or ()),
        date_start=parsed.get("date_start") or meta.get("date_start"),
        date_end=parsed.get("date_end") or meta.get("date_end"),
        message_count=meta.get("message_count"),
        last_msg_id=meta.get("last_msg_id"),
        summarizer=summarizer,
        media=media_links,
    )
    chat_id = chat.get("id") if isinstance(chat, dict) else None

    memories_added = 0
    if (parsed.get("importance") or "").lower() != "skip":
        if memory_source is None:
            memory_source = (
                meta.get("memory_source")
                or ("backfill" if meta.get("backfill") else None)
                or effective_source
            )
        memories_mod = importlib.import_module("gigamind.memories")
        for entry in parsed.get("memories") or []:
            if not isinstance(entry, dict):
                continue
            content = entry.get("content")
            kind = entry.get("kind")
            if not content or not str(content).strip():
                continue
            if kind not in MEMORY_KINDS:
                continue
            if "project" in entry:
                mem_project = _slugify_project(entry.get("project"))
            else:
                mem_project = project
            result = memories_mod.add_memory(
                content,
                kind,
                project=mem_project,
                source=memory_source,
                source_ref=chat_id,
            )
            if isinstance(result, dict) and result.get("duplicate"):
                continue
            memories_added += 1

    return {"chat": chat, "media": stored, "memories": memories_added}


def save_t3_thread(thread_id: str, *, client: str) -> dict:
    """Export a T3 thread, summarize it, and ingest the summary."""
    t3_mod = importlib.import_module("gigamind.t3")
    exported = t3_mod.export_thread(thread_id)
    meta = dict(exported.get("meta") or {})
    meta.setdefault("thread_id", thread_id)
    summary_md = summarizer_mod.summarize_transcript(
        exported.get("transcript_md", ""), meta=meta
    )
    try:
        from gigamind import llm

        model = llm.default_model()
    except Exception:
        model = "gemini-flash-latest"
    return ingest_summary(
        summary_md,
        meta=meta,
        attachments=exported.get("attachments") or [],
        source="t3",
        summarizer=model,
        memory_source=client,
    )
