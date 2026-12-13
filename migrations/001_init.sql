-- GigaMind v2 initial schema. Applied once by gigamind.db.migrate();
-- every statement is also safe to re-run by hand (IF NOT EXISTS).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS schema_migrations (version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());

-- Section (a): memories
CREATE TABLE IF NOT EXISTS memories (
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
CREATE UNIQUE INDEX IF NOT EXISTS memories_hash_active ON memories (content_hash) WHERE archived_at IS NULL;

-- Section (b): saved chats
CREATE TABLE IF NOT EXISTS chats (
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
CREATE UNIQUE INDEX IF NOT EXISTS chats_source_external ON chats (source, external_id) WHERE external_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS chat_chunks (
  id                 bigserial PRIMARY KEY,
  chat_id            text NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  ordinal            int NOT NULL,
  heading            text NOT NULL,             -- "Section > Subsection"
  content            text NOT NULL,             -- prefixed context line + section text, ~2-3.5k chars
  source_message_ids text[] NOT NULL DEFAULT '{}',
  embedding          halfvec(768),
  tsv                tsvector GENERATED ALWAYS AS (to_tsvector('english', heading || ' ' || content)) STORED
);

CREATE TABLE IF NOT EXISTS media (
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

CREATE TABLE IF NOT EXISTS chat_media (
  chat_id           text NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  media_id          text NOT NULL REFERENCES media(id),
  source_message_id text,
  context           text,                        -- why it appeared in the chat (from the summary front matter)
  PRIMARY KEY (chat_id, media_id)
);

-- Section (c): vault. No embedding, no tsvector, never joined into search.
CREATE TABLE IF NOT EXISTS vault_items (
  id          text PRIMARY KEY,                 -- new_id('vlt')
  label       text NOT NULL UNIQUE,             -- non-secret name
  category    text NOT NULL DEFAULT 'other',    -- password | api_key | account | document | note | other
  ciphertext  bytea NOT NULL,                   -- AES-256-GCM of JSON {value, username, url, notes}
  nonce       bytea NOT NULL,
  key_version int NOT NULL DEFAULT 1,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS vault_grants (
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

CREATE TABLE IF NOT EXISTS vault_audit (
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
CREATE TABLE IF NOT EXISTS clients (
  id           text PRIMARY KEY,                -- new_id('cli')
  name         text NOT NULL UNIQUE,
  token_hash   text UNIQUE,                     -- sha256 of bearer token; NULL for OAuth-only
  can_write    boolean NOT NULL DEFAULT true,
  revoked_at   timestamptz,
  last_used_at timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS oauth_state (                       -- persisted OAuth clients/tokens (JSON blobs, like vm-mcp's oauth.json)
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  expires_at timestamptz
);

CREATE TABLE IF NOT EXISTS jobs (                               -- async on-demand saves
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

CREATE TABLE IF NOT EXISTS activity (
  id         bigserial PRIMARY KEY,
  client     text,
  action     text NOT NULL,                     -- search | remember | save_chat | get_chat | vault_* | ...
  detail     jsonb NOT NULL DEFAULT '{}',       -- never vault secrets or full content; queries truncated to 200 chars
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Indexes: HNSW (halfvec_cosine_ops) on memories/chat_chunks/media embedding; GIN on every tsv;
-- btree on memories(project), chats(project), chat_chunks(chat_id), activity(created_at), jobs(status).
CREATE INDEX IF NOT EXISTS memories_embedding_hnsw ON memories USING hnsw (embedding halfvec_cosine_ops);
CREATE INDEX IF NOT EXISTS chat_chunks_embedding_hnsw ON chat_chunks USING hnsw (embedding halfvec_cosine_ops);
CREATE INDEX IF NOT EXISTS media_embedding_hnsw ON media USING hnsw (embedding halfvec_cosine_ops);
CREATE INDEX IF NOT EXISTS memories_tsv_gin ON memories USING gin (tsv);
CREATE INDEX IF NOT EXISTS chat_chunks_tsv_gin ON chat_chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS media_tsv_gin ON media USING gin (tsv);
CREATE INDEX IF NOT EXISTS memories_project_idx ON memories (project);
CREATE INDEX IF NOT EXISTS chats_project_idx ON chats (project);
CREATE INDEX IF NOT EXISTS chat_chunks_chat_id_idx ON chat_chunks (chat_id);
CREATE INDEX IF NOT EXISTS activity_created_at_idx ON activity (created_at);
CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs (status);
CREATE INDEX IF NOT EXISTS vault_grants_item_idx ON vault_grants (vault_item_id);
CREATE INDEX IF NOT EXISTS chat_media_media_id_idx ON chat_media (media_id);
