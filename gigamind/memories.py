"""Memories: facts about Aryan. Any authenticated client can read them.

Embeddings are best-effort: if ``embedding.embed_text`` is unavailable the
row is stored with ``embedding=NULL`` and stays full-text searchable.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager

from pgvector import HalfVector

from gigamind import db

KINDS = ("identity", "preference", "fact", "project", "decision")
_EMBEDDING_DIM = 768
_UNSET = object()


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


def _normalize(content: str) -> str:
    return " ".join(str(content or "").split())


def _hash(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _embed(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[float] | None:
    try:
        from gigamind import embedding

        vec = embedding.embed_text(text, task_type=task_type)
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


def add_memory(
    content,
    kind,
    project=None,
    source="unknown",
    source_ref=None,
    pinned=False,
    conn=None,
) -> dict:
    """Add a memory. An exact active duplicate is a no-op returning the
    existing row with ``"duplicate": True``."""
    normalized = _normalize(content)
    if not normalized:
        raise ValueError("memory content must be non-empty")
    if kind not in KINDS:
        raise ValueError(f"invalid memory kind: {kind!r} (expected one of {KINDS})")
    slug = db.slugify_project(project)
    content_hash = _hash(normalized)
    with _transaction(conn) as c:
        existing = c.execute(
            "SELECT * FROM memories WHERE content_hash = %s AND archived_at IS NULL",
            (content_hash,),
        ).fetchone()
        if existing is not None:
            row = _row(existing)
            row["duplicate"] = True
            return row
        embedding = _embed(normalized)
        memory_id = db.new_id("mem")
        inserted = c.execute(
            """
            INSERT INTO memories
                (id, content, kind, project, pinned, source, source_ref,
                 content_hash, embedding)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (content_hash) WHERE archived_at IS NULL DO NOTHING
            RETURNING *
            """,
            (
                memory_id,
                normalized,
                kind,
                slug,
                bool(pinned),
                str(source),
                source_ref,
                content_hash,
                _vec_param(embedding),
            ),
        ).fetchone()
        if inserted is None:  # lost a concurrent-insert race
            existing = c.execute(
                "SELECT * FROM memories WHERE content_hash = %s AND archived_at IS NULL",
                (content_hash,),
            ).fetchone()
            row = _row(existing)
            row["duplicate"] = True
            return row
        row = _row(inserted)
        row["duplicate"] = False
        return row


def update_memory(
    id,
    *,
    content=None,
    kind=None,
    project=_UNSET,
    pinned=None,
    conn=None,
) -> dict:
    """Update fields of a memory; re-embeds when the content changes.

    ``project`` uses a sentinel default: omitting it leaves the project
    unchanged, passing ``project=None`` explicitly clears it.
    """
    if kind is not None and kind not in KINDS:
        raise ValueError(f"invalid memory kind: {kind!r} (expected one of {KINDS})")
    with _transaction(conn) as c:
        existing = c.execute("SELECT * FROM memories WHERE id = %s", (id,)).fetchone()
        if existing is None:
            raise ValueError(f"memory not found: {id}")
        assignments: list[str] = []
        params: list = []
        embedding_changed = False
        embedding: list[float] | None = None
        if content is not None:
            normalized = _normalize(content)
            if not normalized:
                raise ValueError("memory content must be non-empty")
            if normalized != existing["content"]:
                content_hash = _hash(normalized)
                dup = c.execute(
                    "SELECT id FROM memories WHERE content_hash = %s "
                    "AND archived_at IS NULL AND id <> %s",
                    (content_hash, id),
                ).fetchone()
                if dup is not None:
                    raise ValueError("duplicate content: an active memory already has this content")
                assignments += ["content = %s", "content_hash = %s"]
                params += [normalized, content_hash]
                embedding = _embed(normalized)
                assignments.append("embedding = %s")
                params.append(_vec_param(embedding))
                embedding_changed = True
        if kind is not None:
            assignments.append("kind = %s")
            params.append(kind)
        if project is not _UNSET:
            assignments.append("project = %s")
            params.append(db.slugify_project(project))
        if pinned is not None:
            assignments.append("pinned = %s")
            params.append(bool(pinned))
        assignments.append("updated_at = now()")
        params.append(id)
        updated = c.execute(
            f"UPDATE memories SET {', '.join(assignments)} WHERE id = %s RETURNING *",
            tuple(params),
        ).fetchone()
        return _row(updated)


def archive_memory(id, conn=None) -> dict:
    """Archive a memory (sets ``archived_at``). Idempotent."""
    with _transaction(conn) as c:
        row = c.execute(
            "UPDATE memories SET archived_at = COALESCE(archived_at, now()), "
            "updated_at = now() WHERE id = %s RETURNING *",
            (id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"memory not found: {id}")
        return _row(row)


def get_memory(id, conn=None) -> dict | None:
    with _transaction(conn) as c:
        return _row(c.execute("SELECT * FROM memories WHERE id = %s", (id,)).fetchone())


def list_memories(
    *,
    kind=None,
    project=None,
    q=None,
    include_archived=False,
    limit=50,
    offset=0,
    conn=None,
) -> dict:
    clauses: list[str] = []
    params: list = []
    if not include_archived:
        clauses.append("archived_at IS NULL")
    if kind is not None:
        clauses.append("kind = %s")
        params.append(kind)
    if project is not None:
        slug = db.slugify_project(project)
        if slug is None:
            clauses.append("project IS NULL")
        else:
            clauses.append("project = %s")
            params.append(slug)
    if q is not None and str(q).strip():
        clauses.append("tsv @@ websearch_to_tsquery('english', %s)")
        params.append(str(q))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit = max(0, int(limit))
    offset = max(0, int(offset))
    with _transaction(conn) as c:
        total = c.execute(
            f"SELECT COUNT(*) AS n FROM memories {where}", tuple(params)
        ).fetchone()["n"]
        items = c.execute(
            f"SELECT * FROM memories {where} "
            "ORDER BY pinned DESC, updated_at DESC, id ASC LIMIT %s OFFSET %s",
            (*params, limit, offset),
        ).fetchall()
        return {"items": [_row(r) for r in items], "total": int(total)}


def about_me(conn=None) -> list[dict]:
    """Every active pinned memory, plus identity/preference memories with
    ``project IS NULL`` (deduplicated by construction of the predicate)."""
    with _transaction(conn) as c:
        rows = c.execute(
            """
            SELECT * FROM memories
            WHERE archived_at IS NULL
              AND (pinned = true
                   OR (kind IN ('identity', 'preference') AND project IS NULL))
            ORDER BY pinned DESC, created_at ASC, id ASC
            """
        ).fetchall()
        return [_row(r) for r in rows]
