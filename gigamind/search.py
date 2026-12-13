"""Hybrid search across memories, chats and media.

Per section: top-30 by halfvec cosine distance plus top-30 by full-text
rank (``ts_rank_cd`` over ``websearch_to_tsquery``), fused with reciprocal
rank fusion (k=60) into one ranking. Rows whose project matches the
``project`` argument are boosted x1.15 (other projects still return).
Archived memories/chats and ``skip`` chats are excluded. If query embedding
fails, search falls back to FTS only. Chat hits are one per chat (best
chunk), with ``id`` == ``chat_id`` and the winning chunk's ``heading``.
Media hits carry no ``url`` here; the caller adds it via ``media.presign``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime

from pgvector import HalfVector

from gigamind import db

_RRF_K = 60
_PER_LIST = 30
_PROJECT_BOOST = 1.15
_EMBEDDING_DIM = 768
_ALIASES = {
    "memory": "memories",
    "memories": "memories",
    "chat": "chats",
    "chats": "chats",
    "medium": "media",
    "media": "media",
}


@contextmanager
def _connection(conn):
    if conn is not None:
        yield conn
    else:
        own = db.connect()
        try:
            yield own
        finally:
            own.close()


def _embed_query(query: str) -> list[float] | None:
    try:
        from gigamind import embedding

        vec = embedding.embed_text(query, task_type="RETRIEVAL_QUERY")
    except Exception:
        return None
    if vec is None:
        return None
    try:
        values = [float(v) for v in vec]
    except Exception:
        return None
    return values if len(values) == _EMBEDDING_DIM else None


def _normalize_sections(sections) -> list[str]:
    if sections is None:
        return []
    raw = [sections] if isinstance(sections, str) else list(sections)
    out: list[str] = []
    for item in raw:
        canonical = _ALIASES.get(str(item).strip().lower())
        if canonical and canonical not in out:
            out.append(canonical)
    return out


def _date_label(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return text[:10] if len(text) >= 10 else text


def _flat(text: str | None, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _strip_prefix(content: str) -> str:
    if content.startswith("Project:") and "\n\n" in content:
        return content.split("\n\n", 1)[1]
    return content



# websearch_to_tsquery ANDs every term, so natural questions ("how did I deploy
# the resumer backend") rarely match a whole chunk. Rows matching every term
# rank first; rows matching any term follow. Queries that use negation or
# quoted phrases keep strict semantics.
_TSQ = """
    (SELECT a, CASE WHEN a::text ~ '!|<->' THEN a
                    ELSE replace(a::text, ' & ', ' | ')::tsquery END AS o
     FROM websearch_to_tsquery('english', %s) AS a) AS q
"""


def _fts_order(col: str) -> str:
    return f"ORDER BY ({col} @@ q.a) DESC, ts_rank_cd({col}, q.o) DESC"


# --- per-section candidate fetchers (each returns rows in rank order) ---


def _memory_vector(c, vec) -> list[dict]:
    return c.execute(
        """
        SELECT id, content, kind, project, created_at FROM memories
        WHERE archived_at IS NULL AND embedding IS NOT NULL
        ORDER BY embedding <=> %s::halfvec LIMIT 30
        """,
        (HalfVector(vec),),
    ).fetchall()


def _memory_fts(c, query: str) -> list[dict]:
    return c.execute(
        f"""
        SELECT id, content, kind, project, created_at FROM memories, {_TSQ}
        WHERE archived_at IS NULL AND tsv @@ q.o
        {_fts_order("tsv")}, id
        LIMIT 30
        """,
        (query,),
    ).fetchall()


_CHAT_COLUMNS = """
    cc.id AS chunk_id, cc.heading, cc.content,
    c.id AS chat_id, c.title, c.project, c.date_start, c.date_end, c.created_at
"""
_CHAT_FILTER = """
    WHERE c.archived_at IS NULL AND c.importance <> 'skip'
"""


def _chat_vector(c, vec) -> list[dict]:
    return c.execute(
        f"SELECT {_CHAT_COLUMNS} FROM chat_chunks cc JOIN chats c ON c.id = cc.chat_id "
        f"{_CHAT_FILTER} AND cc.embedding IS NOT NULL "
        "ORDER BY cc.embedding <=> %s::halfvec LIMIT 30",
        (HalfVector(vec),),
    ).fetchall()


def _chat_fts(c, query: str) -> list[dict]:
    return c.execute(
        f"SELECT {_CHAT_COLUMNS} FROM chat_chunks cc JOIN chats c ON c.id = cc.chat_id "
        f"CROSS JOIN {_TSQ} {_CHAT_FILTER} AND cc.tsv @@ q.o "
        f"{_fts_order('cc.tsv')}, cc.id LIMIT 30",
        (query,),
    ).fetchall()


# Media is only findable through a live chat: archived or "skip" chats hide theirs.
_MEDIA_VISIBLE = """EXISTS (SELECT 1 FROM chat_media cm JOIN chats ch ON ch.id = cm.chat_id
                       WHERE cm.media_id = media.id AND ch.archived_at IS NULL
                         AND ch.importance <> 'skip')"""


def _media_vector(c, vec) -> list[dict]:
    return c.execute(
        f"""
        SELECT id, mime_type, filename, caption, created_at FROM media
        WHERE embedding IS NOT NULL AND {_MEDIA_VISIBLE}
        ORDER BY embedding <=> %s::halfvec LIMIT 30
        """,
        (HalfVector(vec),),
    ).fetchall()


def _media_fts(c, query: str) -> list[dict]:
    return c.execute(
        f"""
        SELECT id, mime_type, filename, caption, created_at FROM media, {_TSQ}
        WHERE tsv @@ q.o AND {_MEDIA_VISIBLE}
        {_fts_order("tsv")}, id
        LIMIT 30
        """,
        (query,),
    ).fetchall()


_FETCHERS = {
    "memories": (_memory_vector, _memory_fts),
    "chats": (_chat_vector, _chat_fts),
    "media": (_media_vector, _media_fts),
}


def _candidate_key(section: str, row: dict):
    if section == "chats":
        return (section, row["chunk_id"])
    return (section, row["id"])


def _hit(section: str, row: dict, score: float) -> dict:
    if section == "memories":
        content = row["content"] or ""
        return {
            "section": "memory",
            "id": row["id"],
            "title": _flat(content, 120),
            "snippet": content[:600],
            "project": row.get("project"),
            "date": _date_label(row.get("created_at")),
            "score": float(score),
            "kind": row.get("kind"),
        }
    if section == "chats":
        when = row.get("date_start") or row.get("date_end") or row.get("created_at")
        return {
            "section": "chat",
            "id": row["chat_id"],
            "chat_id": row["chat_id"],
            "title": row.get("title") or "",
            "heading": row.get("heading") or "",
            "snippet": _strip_prefix(row.get("content") or "")[:600],
            "project": row.get("project"),
            "date": _date_label(when),
            "score": float(score),
        }
    caption = row.get("caption") or ""
    return {
        "section": "media",
        "id": row["id"],
        "title": row.get("filename") or _flat(caption, 120) or row["id"],
        "snippet": (caption or row.get("filename") or "")[:600],
        "project": None,
        "date": _date_label(row.get("created_at")),
        "score": float(score),
        "mime_type": row.get("mime_type"),
    }


def search(
    query: str,
    *,
    sections=("memories", "chats", "media"),
    project=None,
    limit=8,
    conn=None,
) -> list[dict]:
    """Hybrid RRF search. See module docstring for ranking/exclusions."""
    text = str(query or "")
    if not text.strip():
        return []
    wanted = _normalize_sections(sections)
    if not wanted:
        return []
    if limit is None:
        limit = 8
    limit = max(0, int(limit))
    if limit == 0:
        return []
    boost_slug = db.slugify_project(project)
    query_vec = _embed_query(text)

    scores: dict = {}
    infos: dict = {}
    with _connection(conn) as c:
        for section in wanted:
            vector_fn, fts_fn = _FETCHERS[section]
            ranked_lists: list[list[dict]] = []
            if query_vec is not None:
                ranked_lists.append(vector_fn(c, query_vec))
            ranked_lists.append(fts_fn(c, text))
            for rows in ranked_lists:
                for rank, row in enumerate(rows, start=1):
                    key = _candidate_key(section, row)
                    scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank)
                    infos.setdefault(key, (section, row))

    hits: list[dict] = []
    for (section, _key), (sec, row) in infos.items():
        score = scores[(section, _key)]
        row_project = row.get("project") if sec in ("memories", "chats") else None
        if boost_slug is not None and row_project == boost_slug:
            score *= _PROJECT_BOOST
        hits.append(_hit(sec, row, score))

    # One hit per chat: keep the best-scoring chunk's hit for each chat_id.
    best_by_chat: dict[str, dict] = {}
    others: list[dict] = []
    for hit in hits:
        if hit["section"] == "chat":
            current = best_by_chat.get(hit["chat_id"])
            if current is None or hit["score"] > current["score"]:
                best_by_chat[hit["chat_id"]] = hit
        else:
            others.append(hit)
    merged = others + list(best_by_chat.values())
    merged.sort(key=lambda h: (-h["score"], h["id"]))
    return merged[:limit]
