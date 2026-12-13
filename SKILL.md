---
name: gigamind
description: Aryan's personal memory. Search it whenever a question concerns Aryan, his projects, past work, preferences or decisions and the answer isn't already in your context. Save a chat or a vault secret only when Aryan explicitly asks.
---

# GigaMind

GigaMind is Aryan's personal memory, served as an MCP server at `https://memory.aryansingh.space/mcp`. It has three sections:

- **Memories:** short facts about Aryan and his projects. You can read them at any time.
- **Chats:** detailed summaries of conversations Aryan chose to keep, with their images and files.
- **Vault:** passwords and other sensitive data. You can see the names, but Aryan approves every read on his phone.

## When to read

Call `search` before answering whenever the question is about Aryan, one of his projects, something he built or decided before, or how he likes things done, and the answer isn't already in your context. Ask in plain language, for example "how is resumer deployed". Pass `project` when you know it, because it ranks that project's results higher.

- If a chat hit looks relevant, call `get_chat` with its `chat_id`, and with `heading` to read only the section that matched.
- Media hits and chat media come with a temporary `url` you can open.
- Call `about_me` when you need Aryan's name, email or general preferences.
- Answer from what you find and say which saved chat or memory it came from. If GigaMind has nothing, say so and don't guess.

## When to write

Nothing gets saved automatically. Write only when Aryan asks you to.

- **"Save this chat to GigaMind"** (in T3 Code): call `save_chat` with `t3_thread_id` set to the value of the `T3CODE_THREAD_ID` environment variable. Saving runs in the background, so report the `job_id` and check it with `get_save_status` if Aryan wants to know when it's done. Saving the same thread again updates its summary.
- **"Save this chat"** (any other chatbot, such as claude.ai, ChatGPT or Gemini): write the summary yourself following the template in `docs/v2-summary-template.md` (the "Overview & Outcome", "Key Decisions & Rationale" and other sections, about 15–25% of the conversation's length). Then call `save_chat` with `title`, `summary_md`, and `project` and `importance` if you know them.
- **"Remember that …"**: call `remember` with the fact as one self-contained sentence, a `kind` (`identity`, `preference`, `fact`, `project` or `decision`), and `project` when it belongs to one. Use `forget` with a memory id when Aryan says something is no longer true.
- **"Put this in my vault"**: call `vault_set` with a clear `label` and the `value`. Never put secrets in `remember`, `save_chat` or summaries; write `[REDACTED]` there instead.

## Vault reads

Call `vault_request_read` only when the task can't be done without the secret, and give a `reason` Aryan will understand on his phone. If it returns `pending`, tell Aryan to approve it on his phone, then call `vault_claim` with the `approval_id`. A grant works once, for the client that asked, within 2 minutes of approval. Use the value for the task and don't repeat it back unless Aryan asks to see it.

## Connecting

- Claude, ChatGPT and Gemini: add a custom MCP connector with the URL above and sign in with Aryan's passphrase.
- T3 Code, Claude Code and Codex on the VM: use the same URL with a key from the dashboard's Connections page as `Authorization: Bearer gm_…`. On the VM itself, `python -m gigamind.cli save-thread` and `python -m gigamind.cli search "<query>"` work too.
