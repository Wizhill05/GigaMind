"""Media storage: sha256 dedupe, Cloudflare R2 (boto3), caption + embed.

R2 access is ported from v1 gigamind/services/storage.py, trimmed to what
the spec needs: put, presign, head.
"""

import base64
import hashlib
import os
import re
import secrets
import time

from gigamind import embedding, llm

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
except Exception:  # pragma: no cover - boto3 is in requirements
    boto3 = None
    Config = None
    ClientError = Exception


class StorageUnavailable(RuntimeError):
    """R2 storage is not configured or a request failed."""


# --------------------------------------------------------------------------
# config helpers (Builder A's config.py may not exist yet: env is the fallback)
# --------------------------------------------------------------------------

def _setting(*names, env=None, default=None):
    if env:
        value = os.getenv(env)
        if value:
            return value
    try:
        from gigamind import config

        settings = getattr(config, "settings", None)
        if settings is not None:
            for name in names:
                value = getattr(settings, name, None)
                if value not in (None, ""):
                    return value
    except Exception:
        pass
    return default


def _bucket() -> str:
    return str(
        _setting("r2_bucket_name", "r2_bucket", env="R2_BUCKET_NAME",
                 default="gigamind-storage")
    )


def _new_id(prefix: str) -> str:
    """db.new_id fallback implementing the spec format."""
    try:
        import importlib

        db = importlib.import_module("gigamind.db")
        return db.new_id(prefix)
    except Exception:
        alphabet = "abcdefghijklmnopqrstuvwxyz234567"
        stamp = int(time.time() * 1000)
        raw = stamp.to_bytes(6, "big") + secrets.token_bytes(10)
        encoded = base64.b32encode(raw).decode("ascii").lower().rstrip("=")[:26]
        encoded = "".join(c if c in alphabet else "a" for c in encoded).ljust(26, "a")
        return f"{prefix}_{encoded}"


# --------------------------------------------------------------------------
# database access (lazy: gigamind.db is Builder A's)
# --------------------------------------------------------------------------

def _connect():
    try:
        import importlib

        db = importlib.import_module("gigamind.db")
        return db.connect()
    except Exception:
        import psycopg
        from psycopg.rows import dict_row

        url = _setting("database_url", env="DATABASE_URL", default=None)
        if not url:
            raise StorageUnavailable("DATABASE_URL is not configured") from None
        conn = psycopg.connect(url, row_factory=dict_row)
        try:
            from pgvector.psycopg import register_vector

            register_vector(conn)
        except Exception:
            pass
        return conn


def _fetch_by_sha256(sha256: str):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM media WHERE sha256 = %s", (sha256,))
            return cur.fetchone()
    finally:
        # conn may be pooled/shared by db.connect(); only close our own fallback
        # connections when the module has no pool. Closing is safe either way
        # for a fresh psycopg connection; pooled conns are a risk, so prefer
        # rollback-only release when available.
        _release(conn)


def _fetch_by_id(media_id: str):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM media WHERE id = %s", (media_id,))
            return cur.fetchone()
    finally:
        _release(conn)


def _insert_media(row: dict):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO media (id, sha256, r2_key, mime_type, filename,"
                " size_bytes, caption, embedding)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (
                    row["id"], row["sha256"], row["r2_key"], row["mime_type"],
                    row["filename"], row["size_bytes"], row["caption"],
                    row["embedding"],
                ),
            )
            inserted = cur.fetchone()
        conn.commit()
        return inserted or row
    finally:
        _release(conn)


def _release(conn):
    try:
        conn.rollback()
    except Exception:
        pass
    try:
        conn.close()
    except Exception:
        pass


# --------------------------------------------------------------------------
# R2 (boto3)
# --------------------------------------------------------------------------

_s3_client = None


def _r2_client():
    global _s3_client
    if _s3_client is not None:
        return _s3_client
    if boto3 is None:
        raise StorageUnavailable("boto3 is not installed; R2 storage unavailable")
    access_key = _setting("r2_access_key_id", env="R2_ACCESS_KEY_ID", default="")
    secret = _setting("r2_secret_access_key", env="R2_SECRET_ACCESS_KEY", default="")
    endpoint = _setting("r2_endpoint_url", env="R2_ENDPOINT_URL", default="")
    account_id = _setting("r2_account_id", env="R2_ACCOUNT_ID", default="")
    if not endpoint and account_id:
        endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
    if not (access_key and secret and endpoint):
        raise StorageUnavailable("R2 storage is not configured")
    config = Config(
        signature_version="s3v4",
        retries={"total_max_attempts": 1, "mode": "standard"},
        connect_timeout=5,
        read_timeout=30,
    )
    _s3_client = boto3.client(
        "s3",
        endpoint_url=str(endpoint),
        aws_access_key_id=str(access_key),
        aws_secret_access_key=str(secret),
        region_name="auto",
        config=config,
    )
    return _s3_client


def _put_object(key: str, data: bytes, mime_type: str):
    client = _r2_client()
    client.put_object(
        Bucket=_bucket(), Key=key, Body=data, ContentType=mime_type
    )


def _head_object(key: str) -> bool:
    client = _r2_client()
    try:
        client.head_object(Bucket=_bucket(), Key=key)
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return False
        raise StorageUnavailable(f"R2 head_object failed ({code})") from None


def sanitize_filename(filename) -> str:
    """v1 port: basename only, safe characters."""
    clean = os.path.basename(filename or "file").strip()
    clean = re.sub(r"[^a-zA-Z0-9_.\-]", "_", clean)
    clean = re.sub(r"_+", "_", clean)
    return clean or "file"


def _is_image(mime_type: str) -> bool:
    return (mime_type or "").lower().startswith("image/")


_VISION_PROMPT = (
    "Describe this image for a personal memory search index. Cover, in one "
    "short paragraph: what it shows, any visible text (transcribe it exactly), "
    "any user interface elements, logos, diagrams or charts and what they "
    "depict, and anything notable about colours or layout. Be factual; do not "
    "speculate about people or context you cannot see."
)


def _caption_for_image(data: bytes, mime_type: str, context_hint: str) -> str:
    prompt = _VISION_PROMPT
    if context_hint:
        prompt += f"\n\nChat context (use it to disambiguate, do not invent details): {context_hint}"
    return llm.generate(prompt, images=[(data, mime_type)]).strip()


def _fallback_caption(mime_type: str, filename, context_hint: str) -> str:
    parts = [p.strip() for p in (context_hint or "", filename or "") if p and p.strip()]
    caption = " ".join(parts).strip()
    return caption or mime_type or "media attachment"


def store_media(data: bytes, *, mime_type: str, filename: str | None = None,
                caption: str | None = None, context_hint: str = "") -> dict:
    """Store media deduped by sha256; caption images when needed; embed.

    Identical bytes return the existing row without re-uploading,
    re-captioning or re-embedding. Embedding failures store NULL (the row
    stays searchable by caption/filename text).
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ValueError("store_media requires non-empty bytes")
    data = bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()

    existing = _fetch_by_sha256(sha256)
    if existing:
        return dict(existing)

    safe_name = sanitize_filename(filename)
    r2_key = f"media/{sha256[:2]}/{sha256}/{safe_name}"

    _put_object(r2_key, data, mime_type)

    final_caption = (caption or "").strip() or None
    vector = None
    if _is_image(mime_type):
        if not final_caption:
            try:
                final_caption = _caption_for_image(data, mime_type, context_hint) or None
            except Exception:
                final_caption = None
        if not final_caption:
            final_caption = _fallback_caption(mime_type, filename, context_hint)
        try:
            vector = embedding.embed_media(data, mime_type, final_caption)
        except embedding.EmbeddingUnavailable:
            vector = None
    else:
        if not final_caption:
            final_caption = _fallback_caption(mime_type, filename, context_hint)
        try:
            vector = embedding.embed_text(final_caption)
        except embedding.EmbeddingUnavailable:
            vector = None

    row = {
        "id": _new_id("med"),
        "sha256": sha256,
        "r2_key": r2_key,
        "mime_type": mime_type,
        "filename": filename,
        "size_bytes": len(data),
        "caption": final_caption,
        "embedding": vector,
    }
    inserted = _insert_media(row)
    return dict(inserted) if inserted else row


def presign(media_id: str, ttl: int = 1800) -> str:
    """Presigned GET URL for a stored media row."""
    row = _fetch_by_id(media_id)
    if not row:
        raise LookupError(f"media not found: {media_id}")
    client = _r2_client()
    safe_name = sanitize_filename(row.get("filename") or row["r2_key"].rsplit("/", 1)[-1])
    return client.generate_presigned_url(
        ClientMethod="get_object",
        Params={
            "Bucket": _bucket(),
            "Key": row["r2_key"],
            "ResponseContentDisposition": f'inline; filename="{safe_name}"',
        },
        ExpiresIn=ttl,
    )


def get_media(media_id: str):
    """Media row plus a presigned ``url`` (None if R2 is unavailable)."""
    row = _fetch_by_id(media_id)
    if not row:
        return None
    result = dict(row)
    try:
        result["url"] = presign(media_id)
    except (StorageUnavailable, LookupError):
        result["url"] = None
    return result
