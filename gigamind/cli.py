"""GigaMind v2 CLI: ``python -m gigamind.cli <command> ...``.

Commands: migrate, ingest-summaries, save-thread, search, remember,
reembed, export, create-client.
"""

import argparse
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path


def _import(name):
    return importlib.import_module(name)


def _print_json(value):
    print(json.dumps(value, default=str, indent=2))


def _find_existing_chat(source: str, external_id):
    """Existing chat for (source, external_id) — delegates to ingest helper."""
    try:
        ingest = _import("gigamind.ingest")
        finder = getattr(ingest, "find_chat_by_external", None)
        if finder is not None:
            return finder(source, external_id)
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# ingest-summaries
# ---------------------------------------------------------------------------

def _resolve_attachment_path(raw_path, manifest_path, summaries_dir):
    if not raw_path:
        return None
    candidate = Path(str(raw_path))
    if candidate.is_absolute():
        return str(candidate) if candidate.exists() else str(candidate)
    bases = []
    if manifest_path:
        bases.append(Path(manifest_path).resolve().parent)
    if summaries_dir:
        bases.append(Path(summaries_dir).resolve())
        bases.append(Path(summaries_dir).resolve().parent)
    bases.append(Path.cwd())
    for base in bases:
        hit = base / candidate
        if hit.exists():
            return str(hit)
    return str(bases[0] / candidate) if bases else str(candidate)


def _manifest_meta(entry: dict, manifest_path, summaries_dir) -> dict:
    meta = dict(entry or {})
    meta.setdefault("thread_id", entry.get("thread_id") if entry else None)
    if meta.get("message_count") is None and entry.get("messages") is not None:
        meta["message_count"] = entry.get("messages")
    attachments = []
    for att in entry.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        attachments.append({
            "id": att.get("id"),
            "name": att.get("name"),
            "mime_type": att.get("mime_type") or att.get("mimeType"),
            "path": _resolve_attachment_path(
                att.get("path"), manifest_path, summaries_dir
            ),
            "message_id": att.get("message_id"),
        })
    return meta, attachments


def ingest_summaries_dir(summaries_dir, manifest_path=None) -> dict:
    """Ingest every summary under <dir>/<project-slug>/<name>.md.

    Matches summaries to the manifest by front-matter ``thread_id``.
    Idempotent: a summary whose body hash matches the stored chat for
    ``(source, external_id)`` is skipped. Per-file errors are reported and
    processing continues. Prints one report line per file plus a total.
    """
    from gigamind import summarizer as summarizer_mod

    summaries_dir = Path(summaries_dir)
    if manifest_path is None:
        for candidate in (summaries_dir / "manifest.json",
                          summaries_dir.parent / "manifest.json"):
            if candidate.exists():
                manifest_path = candidate
                break
    manifest_by_thread = {}
    if manifest_path:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest_data = json.load(fh)
        threads = (
            manifest_data.get("threads", [])
            if isinstance(manifest_data, dict)
            else manifest_data
        )
        for entry in threads or []:
            if isinstance(entry, dict) and entry.get("thread_id"):
                manifest_by_thread[entry["thread_id"]] = entry

    files = sorted(summaries_dir.rglob("*.md"))
    report = {"ok": 0, "skipped": 0, "errors": 0, "total": len(files),
              "error_details": []}
    ingest = _import("gigamind.ingest")

    for path in files:
        label = str(path)
        try:
            text = path.read_text(encoding="utf-8")
            parsed, body = summarizer_mod.parse_summary(text)
        except Exception as exc:
            report["errors"] += 1
            report["error_details"].append({"path": label, "error": str(exc)})
            print(f"ERROR {label}: {exc}")
            continue

        thread_id = parsed.get("thread_id")
        source = parsed.get("source") or "t3"
        entry = manifest_by_thread.get(thread_id, {})
        meta, attachments = _manifest_meta(entry, manifest_path, summaries_dir)
        meta.update({
            "thread_id": thread_id,
            "project": parsed.get("project") or meta.get("project"),
            "title": parsed.get("title") or meta.get("title"),
            "date_start": parsed.get("date_start") or meta.get("created_at"),
            "date_end": parsed.get("date_end") or meta.get("settled_at") or meta.get("updated_at"),
        })

        existing = _find_existing_chat(source, thread_id)
        if existing:
            existing_body = existing.get("summary_md", "") if isinstance(existing, dict) else ""
            new_hash = hashlib.sha256(body.strip().encode("utf-8")).hexdigest()
            old_hash = hashlib.sha256(str(existing_body).strip().encode("utf-8")).hexdigest()
            if new_hash == old_hash:
                report["skipped"] += 1
                chat_id = existing.get("id") if isinstance(existing, dict) else ""
                print(f"SKIP {label} unchanged chat={chat_id}")
                continue

        try:
            result = ingest.ingest_summary(
                text,
                meta=meta,
                attachments=attachments,
                source=source,
                summarizer="backfill",
                memory_source="backfill",
            )
        except Exception as exc:
            report["errors"] += 1
            report["error_details"].append({"path": label, "error": str(exc)})
            print(f"ERROR {label}: {exc}")
            continue

        chat = result.get("chat") if isinstance(result, dict) else None
        chat_id = chat.get("id") if isinstance(chat, dict) else chat
        report["ok"] += 1
        print(
            f"OK {label} chat={chat_id} media={result.get('media', 0)} "
            f"memories={result.get('memories', 0)}"
        )

    print(
        f"done: {report['ok']} ingested, {report['skipped']} skipped, "
        f"{report['errors']} errors, {report['total']} files"
    )
    return report


# ---------------------------------------------------------------------------
# other commands
# ---------------------------------------------------------------------------

def _cmd_migrate(_args) -> int:
    db = _import("gigamind.db")
    db.migrate()
    print("migrations applied")
    return 0


def _cmd_save_thread(args) -> int:
    thread_id = args.thread_id or os.getenv("T3CODE_THREAD_ID")
    if not thread_id:
        print("error: no thread id given and $T3CODE_THREAD_ID is not set",
              file=sys.stderr)
        return 2
    ingest = _import("gigamind.ingest")
    result = ingest.save_t3_thread(thread_id, client="cli")
    _print_json(result)
    return 0


def _cmd_search(args) -> int:
    search_mod = _import("gigamind.search")
    hits = search_mod.search(args.query)
    for hit in hits or []:
        print(json.dumps(hit, default=str))
    return 0


def _cmd_remember(args) -> int:
    memories = _import("gigamind.memories")
    result = memories.add_memory(
        args.content, args.kind, project=args.project, source="cli"
    )
    _print_json(result)
    return 0


def _cmd_reembed(_args) -> int:
    from gigamind import embedding

    db = _import("gigamind.db")
    conn = db.connect()
    counts = {"memories": 0, "chat_chunks": 0, "media": 0}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, content FROM memories WHERE embedding IS NULL AND archived_at IS NULL")
            rows = cur.fetchall()
        for row in rows:
            try:
                vector = embedding.embed_text(row["content"])
            except embedding.EmbeddingUnavailable:
                continue
            with conn.cursor() as cur:
                cur.execute("UPDATE memories SET embedding = %s WHERE id = %s",
                            (vector, row["id"]))
            counts["memories"] += 1

        with conn.cursor() as cur:
            cur.execute("SELECT id, content FROM chat_chunks WHERE embedding IS NULL")
            rows = cur.fetchall()
        for row in rows:
            try:
                vector = embedding.embed_text(row["content"])
            except embedding.EmbeddingUnavailable:
                continue
            with conn.cursor() as cur:
                cur.execute("UPDATE chat_chunks SET embedding = %s WHERE id = %s",
                            (vector, row["id"]))
            counts["chat_chunks"] += 1

        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, caption, filename FROM media WHERE embedding IS NULL"
            )
            rows = cur.fetchall()
        for row in rows:
            text = " ".join(p for p in (row.get("caption"), row.get("filename")) if p)
            if not text.strip():
                continue
            try:
                vector = embedding.embed_text(text)
            except embedding.EmbeddingUnavailable:
                continue
            with conn.cursor() as cur:
                cur.execute("UPDATE media SET embedding = %s WHERE id = %s",
                            (vector, row["id"]))
            counts["media"] += 1
        conn.commit()
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
    _print_json(counts)
    return 0


def _cmd_export(args) -> int:
    db = _import("gigamind.db")
    conn = db.connect()
    try:
        out = Path(args.out)
        with open(out, "w", encoding="utf-8") as fh:
            queries = [
                ("memory", "SELECT id, content, kind, project, pinned, source,"
                            " source_ref, archived_at, created_at, updated_at FROM memories"),
                ("chat", "SELECT id, source, external_id, project, title, importance,"
                          " date_start, date_end, tags, summary_md, previous_summary,"
                          " message_count, last_msg_id, summarizer, revision,"
                          " archived_at, created_at, updated_at FROM chats"),
                ("media", "SELECT id, sha256, r2_key, mime_type, filename, size_bytes,"
                           " caption, created_at FROM media"),
            ]
            for kind, sql in queries:
                with conn.cursor() as cur:
                    cur.execute(sql)
                    rows = cur.fetchall()
                for row in rows or []:
                    record = {"type": kind}
                    record.update(dict(row))
                    fh.write(json.dumps(record, default=str) + "\n")
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return 0


def _cmd_create_client(args) -> int:
    auth = _import("gigamind.auth")
    row, token = auth.create_client(args.name)
    _print_json({"client": row, "token": token})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gigamind")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply database migrations")

    p = sub.add_parser("ingest-summaries", help="ingest backfill summaries")
    p.add_argument("summaries_dir")
    p.add_argument("--manifest", default=None)

    p = sub.add_parser("save-thread", help="summarize and save a T3 thread")
    p.add_argument("thread_id", nargs="?")

    p = sub.add_parser("search", help="search memories, chats and media")
    p.add_argument("query")

    p = sub.add_parser("remember", help="add a memory")
    p.add_argument("content")
    p.add_argument("--kind", required=True)
    p.add_argument("--project", default=None)

    sub.add_parser("reembed", help="fill NULL embeddings")

    p = sub.add_parser("export", help="export memories/chats/media as JSONL")
    p.add_argument("out")

    p = sub.add_parser("create-client", help="create an API client")
    p.add_argument("name")
    return parser


def _load_service_env() -> None:
    """Load ~/.config/gigamind/env (or $GIGAMIND_ENV_FILE) for CLI use.

    Variables already set in the environment win over the file, so callers
    and tests can still override anything explicitly.
    """
    path = os.environ.get("GIGAMIND_ENV_FILE") or os.path.expanduser("~/.config/gigamind/env")
    if not os.path.isfile(path):
        return
    from gigamind import config

    before = dict(os.environ)
    parsed = config.load_env_file(path)
    for key in parsed:
        if key in before:
            os.environ[key] = before[key]
    config.settings = config._load_from_env()


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if os.environ.get("GIGAMIND_NO_ENV_FILE") != "1":
        _load_service_env()
    if args.command == "migrate":
        return _cmd_migrate(args)
    if args.command == "ingest-summaries":
        report = ingest_summaries_dir(args.summaries_dir, args.manifest)
        return 1 if report["errors"] else 0
    if args.command == "save-thread":
        return _cmd_save_thread(args)
    if args.command == "search":
        return _cmd_search(args)
    if args.command == "remember":
        return _cmd_remember(args)
    if args.command == "reembed":
        return _cmd_reembed(args)
    if args.command == "export":
        return _cmd_export(args)
    if args.command == "create-client":
        return _cmd_create_client(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
