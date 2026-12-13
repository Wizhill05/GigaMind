"""Saved chats: detailed summaries with chunks and media links.

Re-saving a chat (same ``source`` + ``external_id``) moves the old summary to
``previous_summary``, bumps ``revision``, and replaces chunks and media
links, all in one transaction. Embeddings are best-effort per chunk:
unavailable embeddings are stored as NULL and the chunk stays FTS-searchable.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timezone

from pgvector import HalfVector

from gigamind import chunking, db

IMPORTANCES = ("high", "medium", "low", "skip")
_EMBEDDING_DIM = 768


@contextmanager
def _transaction(conn):
    if conn is not None:
        yield conn
    else:
        own = db.connect()
        try:
            yield own
            own.commit()
        except Exception:
            own.rollback()
            raise
        finally:
            own.close()


def _row(row: dict | None) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    emb = out.get("embedding")
    if emb is not None and hasattr(emb, "to_list"):
        out["embedding"] = emb.to_list()
    return out


def _embed(text: str) -> list[float] | None:
    try:
        from gigamind import embedding

        vec = embedding.embed_text(text, task_type="RETRIEVAL_DOCUMENT")
    except Exception:
        return None
    if vec is None:
        return None
    try:
        values = [float(v) for v in vec]
    except Exception:
        return None
    return values if len(values) == _EMBEDDING_DIM else None


def _vec_param(vec: list[float] | None):
    return HalfVector(vec) if vec is not None else None


def _coerce_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = datetime.combine(date.fromisoformat(text), time.min)
    else:
        raise TypeError(f"expected datetime/date/str, got {type(value).__name__}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_tags(tags) -> list[str]:
    out: list[str] = []
    for tag in tags or ():
        cleaned = str(tag).strip().lower()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _normalize_media(media) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in media or ():
        if not isinstance(item, dict):
            raise TypeError("media entries must be dicts with a media_id")
        media_id = item.get("media_id") or item.get("id")
        if not media_id:
            raise ValueError("media entry is missing media_id")
        if media_id in seen:
            continue
        seen.add(media_id)
        out.append(
            {
                "media_id": str(media_id),
                "source_message_id": item.get("source_message_id"),
                "context": item.get("context"),
            }
        )
    return out


def upsert_chat(
    *,
    source,
    external_id=None,
    project=None,
    title,
    importance,
    summary_md,
    tags=(),
    date_start=None,
    date_end=None,
    message_count=None,
    last_msg_id=None,
    summarizer=None,
    media=(),
    conn=None,
) -> dict:
    """Create a chat, or revise the existing (source, external_id) chat."""
    title = str(title or "").strip()
    if not title:
        raise ValueError("chat title must be non-empty")
    if importance not in IMPORTANCES:
        raise ValueError(f"invalid importance: {importance!r} (expected one of {IMPORTANCES})")
    slug = db.slugify_project(project)
    start_dt = _coerce_dt(date_start)
    end_dt = _coerce_dt(date_end)
    tag_list = _normalize_tags(tags)
    media_list = _normalize_media(media)
    date_label = None
    for dt in (start_dt, end_dt):
        if dt is not None:
            date_label = dt.date().isoformat()
            break
    pieces = chunking.split_summary(
        summary_md or "", title=title, project=slug, date=date_label
    )
    # Embed outside the write transaction proper (still before any writes);
    # embedding failures degrade to NULL per chunk rather than aborting.
    piece_vectors = [_embed(piece.content) for piece in pieces]

    with _transaction(conn) as c:
        existing = None
        if external_id is not None:
            existing = c.execute(
                "SELECT * FROM chats WHERE source = %s AND external_id = %s",
                (str(source), str(external_id)),
            ).fetchone()
        if existing is not None:
            chat_id = existing["id"]
            row = c.execute(
                """
                UPDATE chats SET
                    project = %s, title = %s, importance = %s,
                    date_start = %s, date_end = %s, tags = %s,
                    previous_summary = %s, summary_md = %s,
                    message_count = %s, last_msg_id = %s, summarizer = %s,
                    revision = revision + 1, archived_at = NULL,
                    updated_at = now()
                WHERE id = %s RETURNING *
                """,
                (
                    slug,
                    title,
                    importance,
                    start_dt,
                    end_dt,
                    tag_list,
                    existing["summary_md"],
                    summary_md or "",
                    message_count,
                    last_msg_id,
                    summarizer,
                    chat_id,
                ),
            ).fetchone()
        else:
            chat_id = db.new_id("chat")
            row = c.execute(
                """
                INSERT INTO chats
                    (id, source, external_id, project, title, importance,
                     date_start, date_end, tags, summary_md, previous_summary,
                     message_count, last_msg_id, summarizer, revision)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, 1)
                RETURNING *
                """,
                (
                    chat_id,
                    str(source),
                    str(external_id) if external_id is not None else None,
                    slug,
                    title,
                    importance,
                    start_dt,
                    end_dt,
                    tag_list,
                    summary_md or "",
                    message_count,
                    last_msg_id,
                    summarizer,
                ),
            ).fetchone()

        c.execute("DELETE FROM chat_chunks WHERE chat_id = %s", (chat_id,))
        for ordinal, (piece, vec) in enumerate(zip(pieces, piece_vectors)):
            c.execute(
                """
                INSERT INTO chat_chunks
                    (chat_id, ordinal, heading, content, source_message_ids, embedding)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    chat_id,
                    ordinal,
                    piece.heading,
                    piece.content,
                    list(piece.source_message_ids),
                    _vec_param(vec),
                ),
            )
        c.execute("DELETE FROM chat_media WHERE chat_id = %s", (chat_id,))
        for item in media_list:
            c.execute(
                "INSERT INTO chat_media (chat_id, media_id, source_message_id, context) "
                "VALUES (%s, %s, %s, %s)",
                (chat_id, item["media_id"], item["source_message_id"], item["context"]),
            )
        return _row(row)


def _strip_prefix(content: str) -> str:
    if content.startswith("Project:") and "\n\n" in content:
        return content.split("\n\n", 1)[1]
    return content


def get_chat(id, *, heading=None, conn=None) -> dict | None:
    """Chat row plus ``media`` links. With ``heading``, ``summary_md`` holds
    only the matching section(s) (prefix stripped) and ``chunks`` /
    ``section_heading`` describe the match; no match yields an empty
    ``summary_md`` with ``chunks == []``."""
    with _transaction(conn) as c:
        row = c.execute("SELECT * FROM chats WHERE id = %s", (id,)).fetchone()
        if row is None:
            return None
        result = _row(row)
        media_rows = c.execute(
            """
            SELECT m.id AS id, m.mime_type, m.filename, m.caption, cm.context AS context
            FROM chat_media cm JOIN media m ON m.id = cm.media_id
            WHERE cm.chat_id = %s ORDER BY m.id ASC
            """,
            (id,),
        ).fetchall()
        result["media"] = [dict(r) for r in media_rows]
        if heading is not None:
            chunks = c.execute(
                "SELECT id, ordinal, heading, content, source_message_ids "
                "FROM chat_chunks WHERE chat_id = %s ORDER BY ordinal ASC, id ASC",
                (id,),
            ).fetchall()
            wanted = str(heading).strip()
            matched = [ch for ch in chunks if ch["heading"] == wanted]
            if not matched:
                matched = [ch for ch in chunks if ch["heading"].lower() == wanted.lower()]
            if not matched:
                needle = wanted.lower()
                matched = [
                    ch
                    for ch in chunks
                    if ch["heading"].split(" > ")[-1].lower() == needle
                    or ch["heading"].lower().endswith(" > " + needle)
                ]
            result["chunks"] = [
                {
                    "ordinal": ch["ordinal"],
                    "heading": ch["heading"],
                    "content": ch["content"],
                    "source_message_ids": list(ch["source_message_ids"] or []),
                }
                for ch in matched
            ]
            result["section_heading"] = matched[0]["heading"] if matched else None
            result["summary_md"] = "\n\n".join(
                _strip_prefix(ch["content"]).strip() for ch in matched
            )
        return result


def list_chats(
    *,
    project=None,
    q=None,
    importance=None,
    include_archived=False,
    limit=50,
    offset=0,
    conn=None,
) -> dict:
    clauses: list[str] = []
    params: list = []
    if not include_archived:
        clauses.append("c.archived_at IS NULL")
    if project is not None:
        slug = db.slugify_project(project)
        if slug is None:
            clauses.append("c.project IS NULL")
        else:
            clauses.append("c.project = %s")
            params.append(slug)
    if importance is not None:
        clauses.append("c.importance = %s")
        params.append(importance)
    if q is not None and str(q).strip():
        needle = "%" + str(q).strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append(
            "(c.title ILIKE %s ESCAPE '\\' OR c.summary_md ILIKE %s ESCAPE '\\' "
            "OR EXISTS (SELECT 1 FROM chat_chunks cc WHERE cc.chat_id = c.id "
            "AND cc.tsv @@ websearch_to_tsquery('english', %s)))"
        )
        params += [needle, needle, str(q)]
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit = max(0, int(limit))
    offset = max(0, int(offset))
    with _transaction(conn) as c:
        total = c.execute(
            f"SELECT COUNT(*) AS n FROM chats c {where}", tuple(params)
        ).fetchone()["n"]
        items = c.execute(
            f"SELECT c.* FROM chats c {where} "
            "ORDER BY c.updated_at DESC, c.id ASC LIMIT %s OFFSET %s",
            (*params, limit, offset),
        ).fetchall()
        return {"items": [_row(r) for r in items], "total": int(total)}


def archive_chat(id, conn=None) -> dict:
    """Archive a chat. Idempotent."""
    with _transaction(conn) as c:
        row = c.execute(
            "UPDATE chats SET archived_at = COALESCE(archived_at, now()), "
            "updated_at = now() WHERE id = %s RETURNING *",
            (id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"chat not found: {id}")
        return _row(row)


def delete_chat(id, conn=None) -> bool:
    """Hard-delete a chat (chunks and media links cascade). True if deleted."""
    with _transaction(conn) as c:
        cur = c.execute("DELETE FROM chats WHERE id = %s", (id,))
        return cur.rowcount > 0
