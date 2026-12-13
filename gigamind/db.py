"""Postgres access: connections, migrations, ids, project slugs.

Raw SQL via psycopg 3 (no ORM). pgvector types are registered on every
connection so ``halfvec(768)`` columns round-trip as ``HalfVector`` objects.
"""

from __future__ import annotations

import base64
import re
import secrets
import time
import unicodedata
from pathlib import Path

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from gigamind import config

_pool: ConnectionPool | None = None


def _database_url(conninfo: str | None) -> str:
    url = conninfo if conninfo is not None else config.settings.database_url
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set; refusing to guess a database. "
            "Set DATABASE_URL (tests: TEST_DATABASE_URL) in the environment."
        )
    return url


def connect(conninfo: str | None = None) -> psycopg.Connection:
    """Open a connection (dict rows, autocommit off) with pgvector registered."""
    conn = psycopg.connect(
        _database_url(conninfo), row_factory=dict_row, autocommit=False
    )
    register_vector(conn)
    return conn


def pool() -> ConnectionPool:
    """Lazy singleton connection pool. Recreated if previously closed."""
    global _pool
    if _pool is None or _pool.closed:
        _pool = ConnectionPool(
            _database_url(None),
            # min_size=0 + max_idle: hold no connection while idle so Neon can scale to zero.
            min_size=0,
            max_size=10,
            max_idle=60,
            kwargs={"row_factory": dict_row},
            configure=register_vector,
            open=True,
        )
    return _pool


def close_pool() -> None:
    """Close the singleton pool, if any (used by tests/shutdown)."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def migrations_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "migrations"


def migrate(
    conn: psycopg.Connection | None = None,
    *,
    migrations: Path | str | None = None,
) -> list[str]:
    """Apply ``migrations/*.sql`` in name order, once each.

    Tracks applied files (by stem, e.g. ``001_init``) in ``schema_migrations``.
    Returns the versions applied by this call. Commits at the end; a supplied
    ``conn`` is left open, a connection opened here is closed.
    """
    directory = Path(migrations) if migrations is not None else migrations_dir()
    files = sorted(directory.glob("*.sql"))
    own_conn = conn is None
    # A fresh database has no `vector` type until 001_init creates the
    # extension, so connect without registering pgvector here.
    conn = conn if conn is not None else psycopg.connect(
        _database_url(None), row_factory=dict_row, autocommit=False
    )
    applied: list[str] = []
    try:
        cur = conn.cursor()
        cur.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version text PRIMARY KEY, "
            "applied_at timestamptz NOT NULL DEFAULT now())"
        )
        for path in files:
            version = path.stem
            row = cur.execute(
                "SELECT 1 AS x FROM schema_migrations WHERE version = %s",
                (version,),
            ).fetchone()
            if row is not None:
                continue
            sql = path.read_text(encoding="utf-8")
            if sql.strip():
                cur.execute(sql)
            cur.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
            )
            applied.append(version)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if own_conn:
            conn.close()
    return applied


def new_id(prefix: str) -> str:
    """``prefix`` + '_' + 26-char lowercase base32 of (time-ms + randomness).

    6 bytes of millisecond timestamp plus 10 random bytes encode to exactly
    26 base32 characters (padding stripped), so ids sort roughly by time and
    stay unique under bursts.
    """
    prefix = str(prefix).strip()
    if not prefix:
        raise ValueError("new_id prefix must be non-empty")
    time_ms = (time.time_ns() // 1_000_000).to_bytes(6, "big")
    raw = time_ms + secrets.token_bytes(10)
    suffix = base64.b32encode(raw).decode("ascii").lower().rstrip("=")
    assert len(suffix) == 26, suffix  # 16 bytes -> 26 base32 chars
    return f"{prefix}_{suffix}"


_NON_SLUG = re.compile(r"[^a-z0-9]+")


def slugify_project(name: object) -> str | None:
    """Canonical project slug: lowercase ``[a-z0-9-]``, or None when empty."""
    if name is None:
        return None
    text = str(name).strip()
    if not text:
        return None
    # Fold accents (cafe) before dropping non-ASCII bytes.
    folded = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    )
    slug = _NON_SLUG.sub("-", folded.lower()).strip("-")
    return slug or None
