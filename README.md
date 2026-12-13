# GigaMind

GigaMind is Aryan's personal memory for AI agents and chatbots. When an agent lacks context, for example about one of his projects, it searches GigaMind over MCP and answers from what it finds. All data lives in the cloud: Neon Postgres holds text and vectors, and Cloudflare R2 holds images and files.

There are three sections:

- **Memories:** facts about Aryan and his projects. Any connected client can read them.
- **Chats:** detailed summaries of conversations Aryan chose to save, with their media. Nothing is saved automatically.
- **Vault:** passwords and other sensitive data, encrypted with AES-256-GCM using a key that stays on the VM. Every read needs Aryan's approval on his phone, and vault contents never appear in search.

Agent instructions are in [SKILL.md](SKILL.md). The build contract is [docs/v2-spec.md](docs/v2-spec.md), and the summary format is [docs/v2-summary-template.md](docs/v2-summary-template.md).

## How it works

- **Search** fuses vector similarity (Gemini `gemini-embedding-2`, 768 dims, pgvector `halfvec` with HNSW) with Postgres full-text search using reciprocal rank fusion. Chat summaries are split into section-sized chunks. Images are captioned by Gemini and embedded together with the caption.
- **Saving a T3 chat** reads the thread from T3's local database (read-only), summarizes it with Gemini following the template, uploads attachments to R2 and indexes the result. It runs as a background job.
- **The server** is a FastAPI app with an MCP endpoint at `/mcp` (Streamable HTTP, stateless), OAuth 2.1 for chatbot connectors, bearer keys for local agents, and a dashboard at `/`. It runs as a `systemd --user` service on the VM behind a Cloudflare tunnel at `https://memory.aryansingh.space`.

## MCP tools

| Tool | Use |
|---|---|
| `search` | Find memories, chat sections and media |
| `get_chat`, `get_media` | Read a saved chat (or one section), or open a file |
| `about_me` | Aryan's name, email and general preferences |
| `remember`, `forget` | Add or archive a memory, only when Aryan asks |
| `save_chat`, `get_save_status` | Save a chat, only when Aryan asks |
| `vault_list`, `vault_set` | List vault names, or store a secret when Aryan asks |
| `vault_request_read`, `vault_claim` | Read a secret after Aryan approves on his phone |

## Development

```sh
uv venv -p 3.12 .venv
uv pip install -p .venv -r requirements-test.txt
npm ci --prefix frontend && npm run build --prefix frontend
```

The service reads its configuration from `~/.config/gigamind/env` (see `deploy/env.example`). Tests never read that file and never reach the network. They need a local Postgres with pgvector:

```sh
docker run -d --name gigamind-v2-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=gigamind_test \
  -p 127.0.0.1:40331:5432 pgvector/pgvector:pg17
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:40331/gigamind_test .venv/bin/pytest
```

The CLI is `python -m gigamind.cli`. It has the commands `migrate`, `ingest-summaries`, `save-thread`, `search`, `remember`, `reembed`, `export` and `create-client`.

For the dashboard, run `npm run dev --prefix frontend`. It proxies `/api` and `/mcp` to the service on `127.0.0.1:8797`.
