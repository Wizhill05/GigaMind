# GigaMind chat summary template

Use this for every saved chat: the T3 backfill, on-demand saves, and summaries that web chatbots write themselves. A summary is what Aryan's future agents will read through RAG instead of the original chat. It has to keep everything important and drop only filler.

## Length

- The length follows the chat: about 15–25% of the transcript, never padded.
- Typical sizes: a 5k-character chat gets ~1k characters; a 100k-character chat gets ~20k characters; the very longest chats can run up to ~50k tokens (~200k characters). **Hard cap: 50k tokens.**
- Low-importance chats get a short summary (a few lines to a few paragraphs). Chats marked `skip` get front matter plus one or two sentences.

## File format

Markdown with YAML front matter, exactly as below. Leave out any body section that would be empty.

```markdown
---
thread_id: <T3 thread id, or the chatbot's conversation id>
source: t3            # t3 | claude_ai | chatgpt | gemini | <client name>
project: <project name, e.g. resumer>
title: <descriptive title of what the chat actually covered (better than an auto-title)>
importance: high      # high | medium | low | skip
date_start: <ISO date of first message>
date_end: <ISO date of last message>
tags: [short, lowercase, topic, tags]
memories:             # 0-8 durable facts worth knowing outside this chat (they seed GigaMind's memory section)
  - kind: project     # identity | preference | fact | project | decision
    project: resumer  # or null when it's about Aryan generally
    content: "Resumer's backend is served at https://resumer-backend.aryansingh.space via a Cloudflare named tunnel."
media:                # one entry per attachment in the transcript ([Attachment: ...] lines)
  - id: <attachment id>
    context: "<what the image/file shows and why Aryan shared it, inferred from the surrounding messages>"
---

## Overview & Outcome
What the chat set out to do, what was actually done, and the final state. Say plainly whether it finished, was abandoned, or is still open.

## Key Decisions & Rationale
Each decision Aryan made or approved, with the reason. Keep Aryan's instructions and preferences (his own words carry the most weight) separate from what an agent merely proposed.

## Technical Details & Changes
Exact file paths, modules, schemas, endpoints, URLs, ports, services, env var NAMES, commands, models used, PRs, commits and deployments.

## Bugs, Root Causes & Fixes
Exact error messages, their root causes, and the fixes that worked, plus what didn't work.

## Artifacts & Media
Things that were produced (docs, PRs, published links, files) and each attachment, referenced as [media:<attachment id>] with a one-line description.

## Topic Deep-Dives
For long chats covering several topics, one ### subsection per topic, in the same spirit as above.

## Open Items
Unfinished work, known problems, and next steps as they stood when the chat ended.
```

End each section with a line `Sources: msg <id>, msg <id>` listing 1–5 message ids (taken from the `(msg <id>)` headers in the transcript) that best support that section.

## Rules

1. **Only write what the transcript actually says.** Never invent details. If the outcome is unclear, say so.
2. **Prefer specifics over generalities:** names, numbers, paths, URLs, errors, versions and dates. "Fixed the login bug" is useless; "Fixed 401 on /api/v1/stats caused by prefix-only token check in gigamind/main.py:78" is useful.
3. **Never copy secrets.** Write `[REDACTED]` in place of passwords, API keys, tokens, private keys, cookies and connection strings with credentials. Env var names are fine; their values are not.
4. **Final state over journey.** Mention abandoned approaches briefly, as lessons ("tried X; failed because Y").
5. **Authorship:** messages headed `[Aryan]` are Aryan's own words. `[Agent prompt]` is one agent instructing another. `[Assistant (...)]` is the model's reply. `child` headings are delegated sub-agent threads; fold their results into the main summary.
6. **Importance:**
   - `high`: architecture, major features, deployments, important decisions, hard bugs, anything an agent on this project would need in three months.
   - `medium`: real but narrower work (a feature tweak, a contained fix, research with conclusions).
   - `low`: minor edits or small questions that still have some reusable fact.
   - `skip`: no lasting value (empty, aborted immediately, "hi", pure chit-chat, a duplicate of another chat).
7. **Memories:** only durable facts that will still be true and useful next month. Never one-off task state. Never secrets. Personal info about Aryan (name, email, preferences about how he likes to work) is `identity`/`preference` with `project: null`.
