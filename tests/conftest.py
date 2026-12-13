"""Test harness (Builder A).

Safety, established before any ``gigamind`` import:
- Only ``TEST_DATABASE_URL`` (loopback) may name a database; production-ish
  env vars (``DATABASE_URL`` secrets, Gemini/R2/AWS keys, proxies) are wiped
  and ``DATABASE_URL`` is pointed at the test database (or emptied).
- Sockets/DNS are blocked except to 127.0.0.1/localhost (v1 pattern).

Fixtures:
- ``_migrated_db`` (session): drops and recreates the public schema on the
  test DB and applies migrations once per session (None when no test DB
  URL, so pure-unit tests like chunking still run).
- ``_clean_tables`` (autouse): truncates all data tables between tests.
- ``db_conn``: a live connection for direct-SQL helpers in tests.
- ``fake_embedding``: opt-in deterministic embedding module (token-hashing
  768-dim unit vectors, no network). Tests request it explicitly, e.g.
  ``pytestmark = pytest.mark.usefixtures("fake_embedding")``.
"""

import hashlib
import ipaddress
import math
import os
import re
import socket
import sys
import types
from urllib.parse import urlparse

import pytest

# Never let the CLI load the real service env file (it holds production credentials).
os.environ["GIGAMIND_NO_ENV_FILE"] = "1"
os.environ["GIGAMIND_ENV_FILE"] = "/nonexistent/gigamind-test-env"

# Repo root on sys.path so `import gigamind` works under a bare `pytest`
# invocation (conftest loads before test modules in this directory).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# --- environment isolation (must run before gigamind imports elsewhere) ---
_TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "")
for _name in list(os.environ):
    if _name.startswith(("R2_", "GEMINI_", "GOOGLE_", "AWS_", "VOYAGE_", "COHERE_")) or _name in {
        "DATABASE_URL",
        "GIGAMIND_ADMIN_PASSPHRASE",
        "GIGAMIND_LLM_MODEL",
        "VM_NOTIFICATIONS_TOKEN",
        "PYTHON_DOTENV_DISABLED",
    }:
        os.environ.pop(_name, None)
for _name in list(os.environ):
    if _name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
        os.environ.pop(_name, None)
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["DATABASE_URL"] = _TEST_DB_URL  # "" when unset: config reads test DB only

# --- offline socket guard (v1 pattern: loopback only) ---
_original_getaddrinfo = socket.getaddrinfo
_original_connect = socket.socket.connect
_original_connect_ex = socket.socket.connect_ex


def _loopback_host(host) -> bool:
    if host is None or host in ("localhost", b"localhost", ""):
        return True
    try:
        return ipaddress.ip_address(
            host.decode("ascii") if isinstance(host, bytes) else host
        ).is_loopback
    except (ValueError, UnicodeError):
        return False


def _local_address(address) -> bool:
    return isinstance(address, str) or (
        isinstance(address, tuple) and _loopback_host(address[0])
    )


def _getaddrinfo(host, *args, **kwargs):
    if not _loopback_host(host):
        raise RuntimeError("External DNS resolution is disabled in offline tests")
    return _original_getaddrinfo(host, *args, **kwargs)


def _connect(self, address):
    if not _local_address(address):
        raise RuntimeError("External network access is disabled in offline tests")
    return _original_connect(self, address)


def _connect_ex(self, address):
    if not _local_address(address):
        raise RuntimeError("External network access is disabled in offline tests")
    return _original_connect_ex(self, address)


socket.getaddrinfo = _getaddrinfo
socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex


def _loopback_url(url: str) -> bool:
    try:
        host = urlparse(url).hostname
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


# --- deterministic fake embedding (token hashing -> 768-dim unit vector) ---
_TOKEN_RE = re.compile(r"[a-z0-9]+")


class FakeEmbeddingUnavailable(RuntimeError):
    pass


class FakeEmbedding:
    """Hash-based bag-of-words vectors: shared tokens => high cosine."""

    dim = 768

    def __init__(self) -> None:
        self.fail = False
        self.calls: list[tuple[str, str]] = []

    def vector_for(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = _TOKEN_RE.findall(str(text or "").lower())
        if not tokens:
            digest = hashlib.sha256(str(text or "").encode()).digest()
            vec[int.from_bytes(digest[:4], "big") % self.dim] = 1.0
            return vec
        for token in tokens:
            digest = hashlib.sha256(token.encode()).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return vec
        return [v / norm for v in vec]

    def embed_text(self, text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[float]:
        self.calls.append((text, task_type))
        if self.fail:
            raise FakeEmbeddingUnavailable("fake embedding unavailable")
        return self.vector_for(text)

    def embed_media(self, data: bytes, mime_type: str, caption: str = "") -> list[float]:
        self.calls.append((caption or mime_type, "RETRIEVAL_DOCUMENT"))
        if self.fail:
            raise FakeEmbeddingUnavailable("fake embedding unavailable")
        return self.vector_for(caption or mime_type)


@pytest.fixture
def fake_embedding(monkeypatch):
    fake = FakeEmbedding()
    module = types.ModuleType("gigamind.embedding")
    module.embed_text = fake.embed_text
    module.embed_media = fake.embed_media
    module.EmbeddingUnavailable = FakeEmbeddingUnavailable
    module.__package__ = "gigamind"
    monkeypatch.setitem(sys.modules, "gigamind.embedding", module)
    try:
        import gigamind as _pkg

        monkeypatch.setattr(_pkg, "embedding", module, raising=False)
    except Exception:
        pass
    return fake


# --- database fixtures ---
_TABLES = (
    "memories, chats, chat_chunks, media, chat_media, "
    "vault_items, vault_grants, vault_audit, clients, oauth_state, jobs, activity"
)


@pytest.fixture(scope="session")
def _migrated_db():
    url = _TEST_DB_URL
    if not url or not _loopback_url(url):
        return None
    from gigamind import db

    conn = db.connect(url)
    try:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.commit()
        db.migrate(conn)
    finally:
        conn.close()
    return url


@pytest.fixture(autouse=True)
def _clean_tables(_migrated_db):
    if _migrated_db is None:
        yield
        return
    import psycopg

    conn = psycopg.connect(_migrated_db)
    try:
        conn.execute(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE")
        conn.commit()
    finally:
        conn.close()
    yield


@pytest.fixture
def db_conn(_migrated_db):
    if _migrated_db is None:
        pytest.skip("TEST_DATABASE_URL is not set to a loopback database")
    from gigamind import db

    conn = db.connect(_migrated_db)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture(scope="session")
def test_database_url(_migrated_db):
    if _migrated_db is None:
        pytest.skip("TEST_DATABASE_URL is not set to a loopback database")
    return _migrated_db
