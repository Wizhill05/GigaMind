#!/usr/bin/env python3
"""Export T3 Code threads for GitHub-backed projects into a staging folder.

Read-only against T3's live SQLite DB. Writes one markdown transcript per
top-level thread (with its delegated child threads appended), plus
manifest.json describing every exported thread and its attachments.

Usage: python3 scripts/v2/export_t3.py [--out ~/gigamind-staging] [--exclude-thread ID ...]
"""

import argparse
import glob
import json
import os
import re
import sqlite3
import subprocess
from collections import defaultdict

T3_DB = os.path.expanduser("~/.t3/userdata/statev2.sqlite")
ATTACH_DIR = os.path.expanduser("~/.t3/userdata/attachments")


def github_remote(root):
    if not root or not os.path.isdir(root):
        return None
    try:
        url = subprocess.run(
            ["git", "-C", root, "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        return None
    return url if "github.com" in url else None


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "untitled"


def attachment_path(att_id):
    hits = sorted(glob.glob(os.path.join(ATTACH_DIR, glob.escape(att_id) + "*")))
    return hits[0] if hits else None


def author_label(role, created_by, provider):
    if role == "user":
        return "Aryan" if created_by == "user" else "Agent prompt"
    return f"Assistant ({provider})" if provider else "Assistant"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.expanduser("~/gigamind-staging"))
    ap.add_argument("--exclude-thread", action="append", default=[])
    args = ap.parse_args()

    db = sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True, timeout=10)
    db.execute("PRAGMA query_only=ON")

    projects = {}
    for pid, title, root in db.execute(
        "select project_id, title, workspace_root from projection_projects where deleted_at is null"
    ):
        remote = github_remote(root)
        if remote:
            projects[pid] = {"project_id": pid, "title": title, "root": root, "remote": remote}

    threads = {}
    children = defaultdict(list)
    for tid, pid, payload in db.execute(
        "select thread_id, project_id, payload_json from orchestration_v2_projection_threads "
        "where deleted_at is null"
    ):
        if pid not in projects:
            continue
        p = json.loads(payload or "{}")
        info = {
            "thread_id": tid,
            "project_id": pid,
            "title": p.get("title") or "",
            "provider": p.get("providerInstanceId"),
            "created_at": p.get("createdAt"),
            "updated_at": p.get("updatedAt"),
            "settled_at": p.get("settledAt"),
            "archived_at": p.get("archivedAt"),
        }
        parent = (p.get("lineage") or {}).get("parentThreadId")
        if tid.startswith("thread:delegated") or parent:
            if parent:
                children[parent].append(info)
            continue
        if tid in args.exclude_thread:
            continue
        threads[tid] = info

    def messages(tid):
        out = []
        for payload in db.execute(
            "select payload_json from orchestration_v2_projection_messages "
            "where thread_id = ? and streaming = 0 order by created_at, message_id",
            (tid,),
        ):
            m = json.loads(payload[0] or "{}")
            out.append(m)
        return out

    os.makedirs(os.path.join(args.out, "threads"), exist_ok=True)
    manifest = []
    for tid, info in sorted(threads.items(), key=lambda kv: kv[1]["created_at"] or ""):
        proj = projects[info["project_id"]]
        msgs = messages(tid)
        if not msgs:
            continue
        lines = [
            f"# {info['title'] or 'Untitled thread'}",
            "",
            f"- Project: {proj['title']} ({proj['remote']})",
            f"- Thread: {tid}",
            f"- Provider: {info['provider']}",
            f"- Created: {info['created_at']}  Updated: {info['updated_at']}",
            "",
        ]
        stats = {"messages": 0, "aryan_messages": 0, "aryan_chars": 0, "total_chars": 0}
        attachments = []

        def render(msg_list, provider, heading_prefix=""):
            for m in msg_list:
                text = m.get("text") or ""
                who = author_label(m.get("role"), m.get("createdBy"), provider)
                stats["messages"] += 1
                stats["total_chars"] += len(text)
                if who == "Aryan":
                    stats["aryan_messages"] += 1
                    stats["aryan_chars"] += len(text)
                lines.append(f"### {heading_prefix}[{who}] {m.get('createdAt', '')}  (msg {m.get('id', '')})")
                lines.append("")
                lines.append(text.strip() or "_(no text)_")
                for a in m.get("attachments") or []:
                    path = attachment_path(a.get("id", ""))
                    attachments.append({
                        "message_id": m.get("id"),
                        "id": a.get("id"),
                        "name": a.get("name"),
                        "mime_type": a.get("mimeType"),
                        "size_bytes": a.get("sizeBytes"),
                        "path": path,
                    })
                    lines.append(f"\n[Attachment: {a.get('name')} ({a.get('mimeType')}) id={a.get('id')} file={path}]")
                lines.append("")

        render(msgs, info["provider"])
        kids = sorted(children.get(tid, []), key=lambda k: k["created_at"] or "")
        for kid in kids:
            kmsgs = messages(kid["thread_id"])
            if not kmsgs:
                continue
            lines.append(f"## Delegated child thread: {kid['title']} ({kid['provider']})")
            lines.append("")
            render(kmsgs, kid["provider"], heading_prefix="child ")

        proj_dir = os.path.join(args.out, "threads", slug(proj["title"]))
        os.makedirs(proj_dir, exist_ok=True)
        fname = f"{(info['created_at'] or '')[:10]}_{slug(info['title'])[:60]}_{slug(tid)[-8:]}.md"
        path = os.path.join(proj_dir, fname)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        manifest.append({
            **info,
            "project": proj["title"],
            "remote": proj["remote"],
            "transcript": path,
            "children": [k["thread_id"] for k in kids],
            "attachments": attachments,
            **stats,
        })

    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump({"projects": list(projects.values()), "threads": manifest}, fh, indent=1)
    by_proj = defaultdict(lambda: [0, 0])
    for t in manifest:
        by_proj[t["project"]][0] += 1
        by_proj[t["project"]][1] += t["total_chars"]
    for name, (n, chars) in sorted(by_proj.items(), key=lambda kv: -kv[1][1]):
        print(f"{name:20} threads={n:4} chars={chars}")
    print("total threads", len(manifest), "attachments", sum(len(t["attachments"]) for t in manifest))


if __name__ == "__main__":
    main()
