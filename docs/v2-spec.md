# GigaMind v2: build contract

This is the binding structure for everyone building v2. It supersedes the architecture in `docs/v2-overhaul-plan.md`, which was written before Aryan's revised vision of 9 Dec 2026. Gemini Neon reviewed this design (council round 4).

## Product

GigaMind is Aryan's personal RAG memory. When an agent or chatbot lacks context, for example about one of his projects, it searches GigaMind and answers from what it finds. All storage is in the cloud: Neon Postgres for text and vectors, Cloudflare R2 for media. There are three separate sections:

1. **Memories:** facts about Aryan (name, email, preferences, project facts). Any authenticated client can read them at any time.
2. **Chats:** detailed summaries of saved conversations, with their images and media. A chat is saved only when Aryan explicitly asks. The one exception is a one-time backfill of important threads from his GitHub projects.
3. **Vault:** passwords and other sensitive data. It's written only on Aryan's instruction. Every read needs his approval on his phone. Vault contents are never embedded, never full-text indexed and never appear in search.

No content is captured automatically. Every write is explicit.

## Runtime

- A `systemd --user` service on the Azure VM (like vm-mcp), running `uvicorn gigamind.app:app --host 127.0.0.1 --port 8797`, published through a Cloudflare named tunnel at `memory.aryansingh.space`. The service needs host loopback (the phone-approval API) and read access to T3's live SQLite DB, so there is no Docker.
- Python 3.12. The venv is `.venv` (`uv pip install -p .venv -r requirements-test.txt`). Use the pinned deps in `requirements.txt` and add nothing without saying so in your report.
- Postgres only, through psycopg 3 with raw SQL (no ORM). pgvector `halfvec(768)`.
- Tests: `TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:40331/gigamind_test .venv/bin/pytest`. Tests must never use production env vars or reach the network: monkeypatch embedding/LLM/R2/notification calls. `tests/conftest.py` blocks sockets except to 127.0.0.1.
- Embeddings: `gemini-embedding-2`, 768 dims. `taskType` is RETRIEVAL_DOCUMENT when writing and RETRIEVAL_QUERY when searching; images are embedded multimodally (caption text plus image bytes in one call).
- LLM (summaries of on-demand saves, image captions): Gemini `generateContent`, model from env `GIGAMIND_LLM_MODEL` (default `gemini-flash-latest`), using the same key pool as embeddings.
- v1 code for reference: `git show v1-archive:<path>`. Useful: `gigamind/services/embedding.py` (key pool, validation, multimodal parts), `gigamind/services/storage.py` (R2 via boto3), `gigamind/services/chunking.py`, `gigamind/middleware/body_limits.py`, `tests/conftest.py`, `tests/test_offline_safety.py`. OAuth reference: `/home/gujju-azure/vm-mcp/server.py` (single-user OAuth 2.1 + DCR + passphrase consent with the MCP SDK auth provider).

## Environment (`gigamind/config.py`)

`DATABASE_URL`, `GEMINI_API_KEYS` (comma-separated; fall back to `GEMINI_API_KEY`/`GOOGLE_API_KEY`), `GIGAMIND_LLM_MODEL`, `GEMINI_EMBEDDING_MODEL`, `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `GIGAMIND_ADMIN_PASSPHRASE` (dashboard login and OAuth consent), `GIGAMIND_VAULT_KEY_FILE` (default `~/.config/gigamind/vault.key`: 32 random bytes, mode 0600, created on first use; never stored in Postgres or R2), `VM_NOTIFICATIONS_URL` (default `http://127.0.0.1:10001`), `VM_NOTIFICATIONS_TOKEN`, `GIGAMIND_PUBLIC_URL` (default `https://memory.aryansingh.space`), `T3_DB_PATH` (default `~/.t3/userdata/statev2.sqlite`), `T3_ATTACHMENTS_DIR`.

`config.settings` is a frozen dataclass read once from env. `config.load_env_file(path)` reads a simple KEY=VALUE file (the service uses `~/.config/gigamind/env`).

## Schema (`migrations/001_init.sql`)

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE schema_migrations (version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());

-- Section (a): memories
CREATE TABLE memories (
  id           text PRIMARY KEY,                -- new_id('mem')
  content      text NOT NULL,
  kind         text NOT NULL CHECK (kind IN ('identity','preference','fact','project','decision')),
  project      text,                             -- canonical slug (lowercase, [a-z0-9-]); NULL = about Aryan generally
  pinned       boolean NOT NULL DEFAULT false,   -- core facts returned by about_me
  source       text NOT NULL,                    -- client name, 'backfill', 'dashboard'
  source_ref   text,                             -- chat id when derived from a saved chat
  content_hash text NOT NULL,                    -- sha256 of normalized content; exact-duplicate guard
  embedding    halfvec(768),
  tsv          tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
  archived_at  timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX memories_hash_active ON memories (content_hash) WHERE archived_at IS NULL;

-- Section (b): saved chats
CREATE TABLE chats (
  id               text PRIMARY KEY,            -- new_id('chat')
  source           text NOT NULL,               -- 't3' | 'claude_ai' | 'chatgpt' | 'gemini' | client name
  external_id      text,                        -- T3 thread id etc.
  project          text,
  title            text NOT NULL,
  importance       text NOT NULL CHECK (importance IN ('high','medium','low','skip')),
  date_start       timestamptz,
  date_end         timestamptz,
  tags             text[] NOT NULL DEFAULT '{}',
  summary_md       text NOT NULL,               -- full detailed summary (body without front matter)
  previous_summary text,                        -- prior revision's summary_md on re-save
  message_count    int,
  last_msg_id      text,
  summarizer       text,                        -- model that wrote it
  revision         int NOT NULL DEFAULT 1,
  archived_at      timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX chats_source_external ON chats (source, external_id) WHERE external_id IS NOT NULL;

CREATE TABLE chat_chunks (
  id                 bigserial PRIMARY KEY,
  chat_id            text NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  ordinal            int NOT NULL,
  heading            text NOT NULL,             -- "Section > Subsection"
  content            text NOT NULL,             -- prefixed context line + section text, ~2-3.5k chars
  source_message_ids text[] NOT NULL DEFAULT '{}',
  embedding          halfvec(768),
  tsv                tsvector GENERATED ALWAYS AS (to_tsvector('english', heading || ' ' || content)) STORED
);

CREATE TABLE media (
  id          text PRIMARY KEY,                -- new_id('med')
  sha256      text NOT NULL UNIQUE,
  r2_key      text NOT NULL,
  mime_type   text NOT NULL,
  filename    text,
  size_bytes  bigint NOT NULL,
  caption     text,                             -- what it shows (vision caption + chat context)
  embedding   halfvec(768),
  tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(caption,'') || ' ' || coalesce(filename,''))) STORED,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE chat_media (
  chat_id           text NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  media_id          text NOT NULL REFERENCES media(id),
  source_message_id text,
  context           text,                        -- why it appeared in the chat (from the summary front matter)
  PRIMARY KEY (chat_id, media_id)
);

-- Section (c): vault. No embedding, no tsvector, never joined into search.
CREATE TABLE vault_items (
  id          text PRIMARY KEY,                 -- new_id('vlt')
  label       text NOT NULL UNIQUE,             -- non-secret name
  category    text NOT NULL DEFAULT 'other',    -- password | api_key | account | document | note | other
  ciphertext  bytea NOT NULL,                   -- AES-256-GCM of JSON {value, username, url, notes}
  nonce       bytea NOT NULL,
  key_version int NOT NULL DEFAULT 1,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE vault_grants (
  id            text PRIMARY KEY,               -- new_id('vgr'); returned to the client as approval_id
  vault_item_id text NOT NULL REFERENCES vault_items(id) ON DELETE CASCADE,
  client        text NOT NULL,
  reason        text NOT NULL,
  notification_ref text,                        -- id from the notification service
  status        text NOT NULL CHECK (status IN ('pending','approved','denied','expired','consumed')),
  expires_at    timestamptz NOT NULL,           -- approval window: 5 min from creation
  decided_at    timestamptz,
  consumed_at   timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE vault_audit (
  id            bigserial PRIMARY KEY,
  vault_item_id text,
  label         text,
  client        text NOT NULL,
  action        text NOT NULL,                  -- set | list | request | approved | denied | expired | claimed | delete
  reason        text,
  grant_id      text,
  created_at    timestamptz NOT NULL DEFAULT now()
);

-- Infra
CREATE TABLE clients (
  id           text PRIMARY KEY,                -- new_id('cli')
  name         text NOT NULL UNIQUE,
  token_hash   text UNIQUE,                     -- sha256 of bearer token; NULL for OAuth-only
  can_write    boolean NOT NULL DEFAULT true,
  revoked_at   timestamptz,
  last_used_at timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE oauth_state (                       -- persisted OAuth clients/tokens (JSON blobs, like vm-mcp's oauth.json)
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  expires_at timestamptz
);

CREATE TABLE jobs (                               -- async on-demand saves
  id          text PRIMARY KEY,                -- new_id('job')
  kind        text NOT NULL,                   -- 'save_t3_thread'
  payload     jsonb NOT NULL,
  status      text NOT NULL CHECK (status IN ('queued','running','done','failed')),
  result      jsonb,
  error       text,
  attempts    int NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE activity (
  id         bigserial PRIMARY KEY,
  client     text,
  action     text NOT NULL,                     -- search | remember | save_chat | get_chat | vault_* | ...
  detail     jsonb NOT NULL DEFAULT '{}',       -- never vault secrets or full content; queries truncated to 200 chars
  created_at timestamptz NOT NULL DEFAULT now()
);
-- Indexes: HNSW (halfvec_cosine_ops) on memories/chat_chunks/media embedding; GIN on every tsv;
-- btree on memories(project), chats(project), chat_chunks(chat_id), activity(created_at), jobs(status).
```

## Module interfaces

All ids come from `db.new_id(prefix) -> str` (`prefix + '_' + 26-char lowercase base32 of time+random`). Timestamps are timezone-aware UTC. Functions take an optional `conn` for transactions and otherwise open their own.

**`gigamind/db.py`** (A)
- `connect() -> psycopg.Connection` (dict_row, autocommit off) using `settings.database_url`; `pool()` gives a lazy `psycopg_pool.ConnectionPool`.
- `migrate(conn=None)` applies `migrations/*.sql` in name order, once each.
- `new_id(prefix)`, `slugify_project(name) -> str|None`.

**`gigamind/embedding.py`** (B)
- `embed_text(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[float]` (768 floats).
- `embed_media(data: bytes, mime_type: str, caption: str = "") -> list[float]`.
- `class EmbeddingUnavailable(RuntimeError)`. Callers store `embedding=NULL` on failure. The row stays FTS-searchable, and `cli.py reembed` fills it in later.

**`gigamind/llm.py`** (B)
- `generate(prompt: str, *, system: str | None = None, images: list[tuple[bytes, str]] = (), max_output_tokens: int = 65536, temperature: float = 0.2) -> str`.
- `class LLMUnavailable(RuntimeError)`.

**`gigamind/chunking.py`** (A)
- `split_summary(summary_md: str, *, title: str, project: str | None, date: str | None) -> list[Chunk]`, where `Chunk(heading: str, content: str, source_message_ids: list[str])`. Split on `##`/`###` headings. Target 2,000–3,500 chars; sub-split oversized sections on paragraph boundaries, never inside a code fence. Each chunk's content starts with `Project: <p> | Chat: <title> (<date>) | Section: <heading>\n\n`. Parse `Sources: msg <id>, ...` lines into `source_message_ids` and strip them from the content.

**`gigamind/memories.py`** (A)
- `add_memory(content, kind, *, project=None, source, source_ref=None, pinned=False) -> dict`. Normalizes the content and hashes it; an exact active duplicate returns the existing row with `"duplicate": True`. Embeds via `embedding.embed_text`.
- `update_memory(id, *, content=None, kind=None, project=None, pinned=None) -> dict` (re-embeds when the content changes); `archive_memory(id) -> dict`; `get_memory(id) -> dict|None`.
- `list_memories(*, kind=None, project=None, q=None, include_archived=False, limit=50, offset=0) -> {"items": [...], "total": n}`.
- `about_me() -> list[dict]`: every active pinned memory, plus all `identity` and `preference` memories with `project IS NULL`.

**`gigamind/chats.py`** (A)
- `upsert_chat(*, source, external_id=None, project=None, title, importance, summary_md, tags=(), date_start=None, date_end=None, message_count=None, last_msg_id=None, summarizer=None, media=()) -> dict`. `media` is a list of `{"media_id", "source_message_id", "context"}`. When (source, external_id) already exists, the call moves the old `summary_md` to `previous_summary`, bumps `revision`, and replaces chunks and media links, all in one transaction. Chunks via `chunking.split_summary`, embedded via `embedding.embed_text`.
- `get_chat(id, *, heading=None) -> dict|None` returns the summary or just the matching section, plus `media: [{id, mime_type, filename, caption, context}]`.
- `list_chats(*, project=None, q=None, importance=None, include_archived=False, limit=50, offset=0) -> {"items", "total"}`; `archive_chat(id)`; `delete_chat(id)`.

**`gigamind/media.py`** (B)
- `store_media(data: bytes, *, mime_type: str, filename: str | None = None, caption: str | None = None, context_hint: str = "") -> dict`. Deduplicates by sha256 (returns the existing row). Uploads to R2 at `media/<sha256[:2]>/<sha256>/<safe filename>`. For images with no caption, it captions with `llm.generate` (vision; describe visible text, UI and diagrams, using `context_hint`), then calls `embedding.embed_media`. PDFs and other files get a caption from `context_hint` + filename and are embedded as text.
- `presign(media_id: str, ttl: int = 1800) -> str`; `get_media(media_id) -> dict|None` (row + `url`).

**`gigamind/search.py`** (A)
- `search(query: str, *, sections=("memories","chats","media"), project=None, limit=8) -> list[dict]`. Embeds the query (RETRIEVAL_QUERY). If embedding fails, it falls back to FTS only. For each section: top 30 by vector distance plus top 30 by `ts_rank_cd(tsv, websearch_to_tsquery('english', q))`, fused with RRF (k=60) across all sections. Rows whose project matches the `project` argument get ×1.15 (other projects still return). Archived rows are excluded.
- Hit shape: `{"section": "memory"|"chat"|"media", "id", "chat_id"?, "title", "heading"?, "snippet" (≤600 chars), "project", "date", "score", "kind"?, "mime_type"?}`. Media hits get `url` added by the caller via `media.presign` (search must not import boto3).

**`gigamind/summarizer.py`** (B)
- `TEMPLATE_PATH = docs/v2-summary-template.md`.
- `summarize_transcript(transcript_md: str, *, meta: dict) -> str`. Runs `llm.generate` with the template as the system prompt and returns the full summary markdown with front matter. Transcripts over ~600k chars are summarized in ordered parts, then merged.
- `parse_summary(md: str) -> tuple[dict, str]` splits YAML front matter from the body and validates the required keys.

**`gigamind/t3.py`** (B), ported from `scripts/v2/export_t3.py` for a single thread
- `export_thread(thread_id: str) -> dict` returns `{"meta": {...thread info, project, remote, message_count, last_msg_id, date_start, date_end}, "transcript_md": str, "attachments": [{"id","name","mime_type","path","message_id"}]}`. The DB is opened read-only (`mode=ro`, `PRAGMA query_only=ON`). Delegated child threads are included.

**`gigamind/ingest.py`** (B)
- `ingest_summary(summary_md: str, *, meta: dict, attachments: list[dict], source="t3", summarizer: str) -> dict`. It parses the front matter, stores each attachment via `media.store_media` (with `context_hint` from the front matter's `media[].context`), calls `chats.upsert_chat`, then adds each front-matter memory via `memories.add_memory(source="backfill" or the client, source_ref=chat_id)`. Chats marked `skip` are stored with importance `skip` and no memories, and search excludes them. It returns `{"chat": ..., "media": n, "memories": n}`.
- `save_t3_thread(thread_id: str, *, client: str) -> dict` = `t3.export_thread`, then `summarizer.summarize_transcript`, then `ingest_summary`.

**`gigamind/vault.py`** (C)
- `vault_set(label, value, *, client, category="other", username=None, url=None, notes=None) -> dict` (metadata only). Encrypts with AES-256-GCM, using a key from HKDF(master, salt=item id) and AAD `f"{id}:{label}:{key_version}"`. Upserts by label. Sends a passive phone notification.
- `vault_list() -> list[{id, label, category, updated_at}]`; `vault_delete(label, *, client)`.
- `vault_request_read(label, reason, *, client, wait_seconds=25) -> dict`. Creates a grant and sends `request_approval` to the phone showing the client, label and reason, expiring in 5 minutes. It polls for up to `wait_seconds`. If approved, it consumes the grant and returns `{"status": "approved", "value": {...}}`. Otherwise it returns `{"status": "pending"|"denied"|"expired", "approval_id"}`.
- `vault_claim(approval_id, *, client) -> dict`. Only the same client can claim, only once, and only within 2 minutes of approval.
- Every action writes `vault_audit`. Plaintext is never logged.

**`gigamind/auth.py`** (C)
- Bearer client tokens: `create_client(name, can_write=True) -> (client_row, token)` (token = `gm_` + 32 random urlsafe bytes, stored as sha256); `revoke_client(id)`; `authenticate_bearer(token) -> Client|None`.
- An OAuth 2.1 + DCR provider for the MCP SDK, ported from vm-mcp. The consent page asks for `GIGAMIND_ADMIN_PASSPHRASE`, and state persists in `oauth_state`. Tokens issued through OAuth authenticate as a client named after the DCR `client_name`, created on first use.
- Dashboard sessions: `POST /api/login {passphrase}` sets an HttpOnly, Secure, SameSite=Strict signed cookie for 30 days.

**`gigamind/mcp_server.py`** (C): MCP tools, Streamable HTTP, stateless, JSON responses. Every call is authenticated (bearer or OAuth) and logged to `activity`.

| Tool | Args | Returns |
|---|---|---|
| `search` | query, sections?, project?, limit? | hits; media hits include `url` |
| `get_chat` | chat_id, heading? | summary (or one section) + media with URLs |
| `get_media` | media_id | caption, mime, url |
| `about_me` | (none) | the `memories.about_me()` list as markdown |
| `remember` | content, kind, project? | memory (duplicates are no-ops) |
| `forget` | memory_id | archived memory |
| `save_chat` | t3_thread_id **or** (title, summary_md, project?, tags?, importance?) | T3: `{job_id, status: "queued"}`; direct: the chat |
| `get_save_status` | job_id | job status/result |
| `vault_list` | (none) | labels + categories |
| `vault_set` | label, value, category?, username?, url?, notes? | metadata |
| `vault_request_read` | label, reason | approved value or pending approval_id |
| `vault_claim` | approval_id | value |

Tool descriptions matter, because agents decide from them. `search`: "Aryan's personal memory. Call this whenever a question concerns Aryan, his projects, past work, preferences or decisions and the answer is not already in your context." `save_chat`: "Only when Aryan explicitly asks to save this chat." `vault_set`: "Only when Aryan explicitly asks to store something in his vault." `vault_request_read`: "Only when the task truly needs the secret; Aryan approves each read on his phone." Write tools require `can_write`.

**`gigamind/app.py`** (C): FastAPI. Mounts `/mcp`; OAuth discovery/authorize/token/register routes; `/health`; and serves `frontend/dist` at `/` (SPA fallback). Dashboard API under `/api`, all requiring a dashboard session:
- `GET /api/overview` → counts per section, recent activity (50), pending vault grants, recent jobs.
- `GET/POST /api/memories`, `PATCH/DELETE /api/memories/{id}` (DELETE archives).
- `GET /api/chats`, `GET /api/chats/{id}`, `DELETE /api/chats/{id}` (archive).
- `GET /api/search?q=&sections=&project=`.
- `GET /api/media/{id}` (row + url).
- `GET /api/vault` (list), `POST /api/vault` (set), `DELETE /api/vault/{label}`. `POST /api/vault/{label}/reveal` → `vault_request_read` with client `dashboard`. `GET /api/vault/grants/{id}` → `vault_claim`.
- `GET/POST /api/clients`, `POST /api/clients/{id}/revoke`.
- `POST /api/save-thread {thread_id}` → enqueues a job.
- A background asyncio worker in the lifespan claims `jobs` with `FOR UPDATE SKIP LOCKED` and runs `ingest.save_t3_thread` in a thread executor.

**`gigamind/cli.py`** (B), run as `python -m gigamind.cli`:
- `migrate`; `ingest-summaries <summaries_dir> --manifest <manifest.json>` (idempotent: an unchanged summary skips by `(source, external_id)` plus a content hash); `save-thread [THREAD_ID]` (defaults to `$T3CODE_THREAD_ID`; runs the save directly); `search <query>`; `remember <content> --kind K [--project P]`; `reembed` (fills NULL embeddings); `export <out.jsonl>` (memories + chats + media metadata; never the vault); `create-client <name>`.

## Build ownership (no one edits another builder's files)

- **Builder A:** `gigamind/__init__.py`, `config.py`, `db.py`, `chunking.py`, `memories.py`, `chats.py`, `search.py`, `migrations/001_init.sql`, `tests/conftest.py`, `tests/test_db.py`, `tests/test_chunking.py`, `tests/test_memories.py`, `tests/test_chats.py`, `tests/test_search.py`.
- **Builder B:** `embedding.py`, `llm.py`, `media.py`, `summarizer.py`, `t3.py`, `ingest.py`, `cli.py`, `tests/test_embedding.py`, `tests/test_media.py`, `tests/test_summarizer.py`, `tests/test_t3.py`, `tests/test_ingest.py`.
- **Builder C:** `auth.py`, `vault.py`, `mcp_server.py`, `app.py`, `deploy/` (systemd unit, cloudflared config template, env example), `tests/test_auth.py`, `tests/test_vault.py`, `tests/test_mcp.py`, `tests/test_app.py`.
- **Claude (main thread):** `frontend/`, `README.md`, `SKILL.md`, integration and review.

If you need something from another builder's module before it exists, code against the interface above and monkeypatch it in your tests. Do not create or edit the other builders' files.
