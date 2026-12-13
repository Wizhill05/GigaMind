# GigaMind v2: overhaul plan

Drafted 9 December 2026 by a two-model council: Claude (Opus 5.5) and Gemini Neon, over three rounds. Each round's answers are in the T3 thread "Neon council: GigaMind overhaul". Every repo or VM fact Neon cited was checked before going into this plan.

## 1. Where the project is

GigaMind started in July 2026 as a personal memory store that every AI could read and write. The 10 November audit found real P0 bugs. The repair work then implemented the audit's entire enterprise trust model across about 200 commits: proposals, manual approval, accepted knowledge, revisions, validity windows, provenance receipts, tombstones, a leased job queue, handoffs, issues, a scope/project credential matrix and an activity log.

Measured today:

| | |
|---|---|
| Backend | 49 Python files, ~370 KB, 77 routes, 24 tables. `services/memory.py` alone is 52 KB |
| Frontend | ~16k lines, 13 sidebar tabs |
| Tests | 4.5 MB |
| Memory stores | Two parallel ones: legacy `memories`/`profile` (embedded) and `trust_*` (approved, lexical `ILIKE` only) |
| Production use | **Every content table holds 0 rows** (memories, proposals, knowledge, conversations, files, handoffs). It was reset on 13 Nov, and in 4 weeks nothing has been written or read. No agent on this VM is configured to use it |
| Hosting | Render web service, Neon Postgres 18 + pgvector 0.8.6 (9.7 MB used), plus a worker container on this VM |

**Diagnosis.** The project failed from friction, not from missing features. Agents can only propose. Every proposal waits for manual review. Agents retrieve only approved knowledge, and only lexically. So the store stays empty and empty means useless. Nothing captures memories automatically, even though the VM holds months of Aryan's AI conversations.

## 2. What the overhaul changes

| v1 | v2 |
|---|---|
| Agents propose, a person approves each item, and only then can anything be retrieved | Memories go live as they're written, with provenance recorded. Review happens afterwards in an Inbox. Pinning is the only gate |
| Memories only get in when an agent remembers to call a tool | A host-side sync reads every T3 thread (10 providers) and extracts memories automatically |
| Agents must call `get_context` and often don't | Pinned memories are pushed into `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`. Everything else is pulled over MCP |
| Lexical `ILIKE` over approved rows | Hybrid retrieval: pgvector + Postgres FTS fused by RRF, in one SQL query |
| 24 tables, two stores | ~8 tables, one store |
| 13 tabs | 3 screens |
| Render + Azure worker + Neon | One container on the VM behind cloudflared + Neon |

## 3. Data on the VM (the capture source)

- **T3** `~/.t3/userdata/statev2.sqlite` (3.8 GB, live WAL), table `orchestration_v2_projection_messages`: 27,968 messages from 26 Sep to today across 10 providers (codex 641 threads, opencode 459, claude 291, pi 172, antigravity 62, ...). 1,657 threads are settled.
  - **Authorship:** use `json_extract(payload_json,'$.createdBy')`. Aryan wrote 3,321 messages (~0.88 MB). Agents wrote 2,370 `role=user` messages (delegation briefs, ~4 MB), and 1,611 of those sit in top-level threads. Filtering on thread ID does **not** isolate Aryan's own words (Neon caught this).
  - Message text lives in `payload_json.text`. `search_text` is NULL on 27,967 of the 27,968 rows.
- **Claude Code memory files:** 53 topic files in `~/.claude/projects/*/memory/`. Skip `MEMORY.md` index files.
- **Raw agent logs outside T3:** `~/.claude/projects/*.jsonl` (1.3 GB), `~/.codex/sessions` (1.1 GB). Phase 2 only; dedupe them against T3's `active_provider_thread_id`.
- **Pre-reset production backup:** 124 conversations and 5 profile rows.

## 4. Architecture

```
 host (systemd --user timer, flock)            container (VM, cloudflared -> memory.aryansingh.space)
 ┌─────────────────────────────────┐           ┌──────────────────────────────────────────┐
 │ gm sync                         │  POST     │ FastAPI                                   │
 │  - T3 adapter (ro, query_only)  │ /ingest   │  - /mcp  Streamable HTTP, OAuth 2.1+DCR   │
 │  - claude memory seed           │──────────>│  - /api  dashboard + ingest + pinned      │
 │  - (P2) jsonl/codex adapters    │ 127.0.0.1 │  - in-process worker: extract, embed,     │
 │ managed-block writer            │<──────────│    consolidate (Postgres SKIP LOCKED q)   │
 │  ~/.claude/CLAUDE.md            │ GET       │  - 3-screen React UI                      │
 │  ~/.codex/AGENTS.md             │ /pinned   └──────────────┬───────────────────────────┘
 └─────────────────────────────────┘ (ETag)                   │
                                                       Neon Postgres (pgvector, FTS)
```

- **Host and container split (T1).** A container can't open a live WAL SQLite file through a read-only mount. A read-write mount would give an internet-facing container write access to `~/.t3`, `~/.claude` and `~/.codex`. So the host-side `gm sync` reads local files and talks to the API over loopback, and the container mounts nothing from the host. Linger is already enabled for the user.
- **Auth.** Reuse vm-mcp's single-user OAuth 2.1 + DCR + passphrase provider (`~/vm-mcp/server.py`), which already works with claude.ai and the Gemini app. Local clients use hashed bearer tokens. Each client holds one token, and a `can_write` flag is the only permission.
- **Postgres only.** Tests run against a local Postgres or a Neon branch. Drop the SQLite dialect branches.
- **No separate worker container.** Use an asyncio loop in the FastAPI lifespan, fed by a one-table queue using `FOR UPDATE SKIP LOCKED`.

## 5. Data model

```
memories          id, content (1-3 self-contained sentences), kind [preference|fact|decision|project|task_state],
                  scope (NULL = global; canonical slug), status [active|archived], pinned, verified_by_user,
                  author_basis [user_explicit|assistant_fact], source_client, source_ref, evidence_quote,
                  embedding halfvec(768), tsv (generated), expires_at, last_recalled_at, recall_count,
                  created_at, updated_at
memory_revisions  id, memory_id, previous_content, reason [update|conflict|user_edit|archive], actor, created_at
conflicts         id, memory_id, candidate_json, reason, status [open|resolved], created_at   (or a status on memories)
conversations     id, source, external_id, title, scope, created_at
conversation_messages  id, conversation_id, author [aryan|agent_prompt|assistant], text, tsv, created_at  (FTS only)
thread_summaries  conversation_id, summary, embedding halfvec(768)
sync_watermarks   source, thread_id, last_msg_created_at, last_msg_id, window_summary, updated_at
clients           id, name, token_hash, can_write, revoked, last_used_at
retrieval_logs    id, client_id, tool, query, returned_ids, latency_ms, created_at (prune after 30 days)
scope_aliases     alias -> scope
```

**Embedding budget.** Only memories and thread summaries get vectors, as halfvec(768). That's about 7k vectors and ~25 MB. Raw transcripts are FTS-only, ~30 MB, and that suits exact strings like error messages, filenames and commands. Everything fits well inside the free tier's 512 MB.

## 6. Trust rules (small on purpose)

1. **Pinning is the only path to automatic injection.** Only Aryan can pin, from the dashboard or `gm pin`. A poisoned agent memory can at worst appear in a relevant search result with its source shown. It can never become a global rule.
2. **Preferences and decisions** come only from `createdBy='user'` text (`author_basis=user_explicit`). Assistant text may add `fact`/`project` memories, flagged as lower trust.
3. **No silent overwrite of pinned or verified memories.** Server-side overrides turn an `UPDATE` into a `CONFLICT` when the target is pinned or verified, or when an assistant fact targets a `user_explicit` memory.
4. **Secret redaction** (regex + entropy check for keys, JWTs, private keys and `.env` dumps) runs before any write or embedding.
5. **Agent `forget`** soft-archives unpinned, unverified memories (undoable). On a pinned or verified target it only raises a flag. Hard delete exists only in the dashboard.
6. **Every recalled item carries its age, source and verified flag**, so agents and Aryan can judge whether it's stale.

## 7. Capture and extraction pipeline

1. **Windowing.** A thread becomes eligible when it has new non-streaming messages past its watermark **and** is settled, has been idle for 10 minutes, or has gained 15 or more messages. Windows hold up to 20 messages or ~24k characters. Each window starts with the thread title, the project name (`projection_projects`) and the previous window's summary.
2. **Pre-filter.** Strip large code blocks, tool logs and stack traces. Skip windows with no Aryan text, or under 30 characters of it.
3. **Extract** with a flash-class Gemini model using structured output: `{window_summary, memories[≤5]{content, kind, scope, author_basis, evidence_quote≤160, confidence, ttl_days}}`. The prompt uses a durability test ("still useful in a different session next month?") and 3–4 real negative examples from Aryan's threads. It should expect `[]` for most windows.
4. **Post-filter.** Require confidence ≥ 0.8 for backfill and ≥ 0.7 live. Enforce authorship. Run redaction. Set `task_state` TTL to 14 days.
5. **Consolidate.** Fetch the top 5 vector neighbors (cosine ≥ 0.75) plus the top 3 FTS matches. With no neighbors, add directly. Otherwise one LLM call returns NOOP, ADD, UPDATE or CONFLICT, and the server-side overrides in §6 apply. An UPDATE writes a revision first.
6. **Scope canonicalization** runs on every read and write: a lowercase basename slug plus `scope_aliases`. That makes `GigaMind`, `-home-gujju-azure-GigaMind` and `gigamind-v2` resolve to `gigamind`.
7. **Backfill** runs **oldest to newest**, so later decisions supersede earlier ones. First comes a calibration run on 50 threads (25 oldest, 25 newest) with a hand-checked report and a 20-query precision check. After that, the full run writes `active` memories tagged `source_client=t3_backfill`, with one-click batch archive or re-run. Backfilled memories don't wait in an approval queue.

## 8. Delivery to agents

- **Push.** A fenced `<!-- gigamind:start --> … <!-- gigamind:end -->` block of **pinned global memories only**, capped at 1,500 characters, written into `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`, with other targets opt-in. Writes are atomic (tmp file then `os.replace`), a `.bak` is kept on first write, and a corrupt fence aborts the write. Repo-level files are never touched. The footer tells the agent: "Before answering about past decisions, preferences, or prior work on a project, call `gigamind.recall`."
- **Pull (MCP, 5 tools):**
  - `get_context(scope?, query?, limit=10)` returns `{pinned, scoped, relevant}`.
  - `recall(query, scope?, kinds?, limit=8)` runs hybrid RRF (k=60). Global memories are always eligible; the matching scope gets a +15% boost; `project`/`decision` get mild recency weighting.
  - `remember(content, kind, scope?, ttl_days?)` runs redaction, embedding and consolidation, and returns `added|updated|noop|conflict_queued|rejected_secret`.
  - `search_transcripts(query, scope?, limit=5)` searches summaries (hybrid) and messages (FTS).
  - `forget(memory_id, reason)` soft-archives or flags, per §6.
- **Optional (Phase 2):** a Claude Code `SessionStart` hook that injects the top 5 `get_context(scope=<repo>)` results.

## 9. UI: three screens (Claude builds this in the main thread)

1. **Inbox.** The default tab shows only actionable items: conflicts, forget flags, and new preference or decision candidates not yet pinned. Target under 10 per week. A secondary "All recent" feed has a filter for the backfill batch. A retrieval activity strip shows which client asked what and what came back, with one-click archive on a bad recall, so a silent dead zone like the last four weeks shows up immediately.
2. **Search.** Memories plus transcripts, with source, age and score.
3. **Sources & Connections.** Sync status per source, client tokens, OAuth clients, import and export.

## 10. Keep, port, delete

**Port into v2:** `services/embedding.py` (key pool and validation; add `taskType`; drop multimodal), `services/conversation_import.py` (ChatGPT/Claude export normalization), `services/chunking.py`, token hashing from `security.py`, the transport shell from `protocol.py`, `middleware/body_limits.py`, `examples/mcp_smoke.py` (update for 5 tools), `tests/conftest.py` + `tests/test_offline_safety.py` (stop tests from touching production or spending API keys), and a trimmed ~20-line `SKILL.md`.

**Delete (kept in git under the `v1-archive` tag):** trust, coordination, provenance, evidence-inspection, validity and knowledge-list services; the review router; legacy `memory.py`; the jobs/lease/ledger/conversation-index machinery; files, uploads, R2 and the parser; the heuristic reranker; the SQLite backup; demo CLIs; 10 of the 13 tabs; the external-JWKS OAuth code; the Render config and the worker container.

**Add:** `gm export` (daily JSONL dump of memories and revisions, because Neon's free-tier point-in-time restore window is short), and the `gm` CLI (`recall`, `remember`, `pin`, `sync`).

## 11. Phases

**Phase 1, about one week: prove it remembers**
1. Tag `v1-archive`, create the `v2` branch, and lay down the fresh core: 8 tables, hybrid retrieval, 5 MCP tools, OAuth from vm-mcp, a container on the VM, cloudflared at `memory.aryansingh.space`.
2. Build `gm sync` with the T3 adapter, redaction, extractor and consolidator. Seed from the Claude memory files. Run the 50-thread calibration, then the oldest-to-newest backfill and the pre-reset backup import.
3. Build the 3-screen UI and the managed-block writer. Connect T3 agents, claude.ai and the Gemini app. Run the MCP smoke test and a 20-query eval.
4. **Acceptance:** a fresh agent on a new task in any provider gets Aryan's pinned preferences without a tool call. Asking it to recall a decision from an old thread returns that decision with its source. Changing a preference in chat produces a conflict in the Inbox, not a silent overwrite. Retrieval logs show real use within the first days.

**Phase 2, week 2: coverage and hygiene.** Adapters for `~/.claude` jsonl and Codex sessions outside T3, the ChatGPT/Claude/Gemini export importer, the `SessionStart` hook, TTL expiry, and the retrieval-log UI.

**Phase 3, week 3: eval and tools.** The full `gm` CLI, a 25-query golden eval run against the backup and T3 data, and a check on `gm export` and restore.

**Then retire v1:** take down the Render service, stop the worker container, and drop the v1 tables after a final backup.

## 12. Decisions for Aryan

1. **Cut Files/R2** from v2? The council recommends cutting it; no file was ever stored.
2. **Managed block** of pinned memories in `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`: OK? Should any other agent files be included?
3. **Hosting:** one container on this VM at `memory.aryansingh.space`, with Render and the worker retired. OK?
4. **Backfill scope:** all T3 history since 26 Sep, the 53 memory files and the pre-reset backup, extracted by a flash-class Gemini model on the existing key pool. Should any projects or threads be excluded (CTF, job hunting, scratch threads)?
5. **Neon plan:** free tier (512 MB) or paid? The plan fits the free tier either way.
