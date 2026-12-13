"""Single-thread T3 export, read-only (ported from scripts/v2/export_t3.py).

Same transcript format as the batch exporter, for one thread including its
delegated child threads (``lineage.parentThreadId``).
"""

import glob
import json
import os
import sqlite3
import subprocess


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


def db_path():
    value = _setting("t3_db_path", env="T3_DB_PATH", default=None)
    return os.path.expanduser(str(value)) if value else os.path.expanduser(
        "~/.t3/userdata/statev2.sqlite"
    )


def attachments_dir():
    value = _setting("t3_attachments_dir", env="T3_ATTACHMENTS_DIR", default=None)
    return os.path.expanduser(str(value)) if value else os.path.expanduser(
        "~/.t3/userdata/attachments"
    )


# Module constants mirroring the exporter, for callers/tests that patch them.
T3_DB = None  # resolved lazily by db_path() when None
ATTACH_DIR = None  # resolved lazily by attachments_dir() when None


def _resolve_db_path(explicit=None):
    if explicit:
        return os.path.expanduser(str(explicit))
    if T3_DB:
        return os.path.expanduser(str(T3_DB))
    return db_path()


def _resolve_attach_dir(explicit=None):
    if explicit:
        return os.path.expanduser(str(explicit))
    if ATTACH_DIR:
        return os.path.expanduser(str(ATTACH_DIR))
    return attachments_dir()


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


def _attachment_path(att_id, attach_dir):
    if not att_id:
        return None
    hits = sorted(glob.glob(os.path.join(attach_dir, glob.escape(str(att_id)) + "*")))
    return hits[0] if hits else None


def author_label(role, created_by, provider):
    if role == "user":
        return "Aryan" if created_by == "user" else "Agent prompt"
    return f"Assistant ({provider})" if provider else "Assistant"


def _payload(row_value):
    try:
        data = json.loads(row_value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def export_thread(thread_id: str, *, db_path: str | None = None,
                  attachments_dir: str | None = None) -> dict:
    """Export one T3 thread (plus delegated children) as a transcript.

    Returns ``{"meta": {...}, "transcript_md": str, "attachments": [...]}``.
    The database is opened read-only. Raises ``LookupError`` for an unknown
    or deleted thread.
    """
    path = _resolve_db_path(db_path)
    attach_dir = _resolve_attach_dir(attachments_dir)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        conn.execute("PRAGMA query_only=ON")

        row = conn.execute(
            "select thread_id, project_id, payload_json from "
            "orchestration_v2_projection_threads "
            "where thread_id = ? and deleted_at is null",
            (thread_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"T3 thread not found: {thread_id}")
        _, project_id, payload_json = row
        p = _payload(payload_json)
        info = {
            "thread_id": thread_id,
            "project_id": project_id,
            "title": p.get("title") or "",
            "provider": p.get("providerInstanceId"),
            "created_at": p.get("createdAt"),
            "updated_at": p.get("updatedAt"),
            "settled_at": p.get("settledAt"),
            "archived_at": p.get("archivedAt"),
        }

        project_title = None
        remote = None
        if project_id:
            prow = conn.execute(
                "select project_id, title, workspace_root from projection_projects "
                "where project_id = ? and deleted_at is null",
                (project_id,),
            ).fetchone()
            if prow:
                _, project_title, root = prow
                remote = github_remote(root)

        children = []
        for tid, pid, cpayload in conn.execute(
            "select thread_id, project_id, payload_json from "
            "orchestration_v2_projection_threads where deleted_at is null"
        ):
            cp = _payload(cpayload)
            parent = (cp.get("lineage") or {}).get("parentThreadId")
            if parent == thread_id:
                children.append({
                    "thread_id": tid,
                    "project_id": pid,
                    "title": cp.get("title") or "",
                    "provider": cp.get("providerInstanceId"),
                    "created_at": cp.get("createdAt"),
                    "updated_at": cp.get("updatedAt"),
                })
        children.sort(key=lambda k: k["created_at"] or "")

        def messages(tid):
            out = []
            for (mpayload, mcreated) in conn.execute(
                "select payload_json, created_at from "
                "orchestration_v2_projection_messages "
                "where thread_id = ? and streaming = 0 order by created_at, message_id",
                (tid,),
            ):
                m = _payload(mpayload)
                if not m.get("createdAt") and mcreated:
                    m = dict(m, createdAt=mcreated)
                out.append(m)
            return out

        lines = [
            f"# {info['title'] or 'Untitled thread'}",
            "",
            f"- Project: {project_title} ({remote})",
            f"- Thread: {thread_id}",
            f"- Provider: {info['provider']}",
            f"- Created: {info['created_at']}  Updated: {info['updated_at']}",
            "",
        ]
        attachments = []
        rendered_ids = []
        rendered_dates = []

        def render(msg_list, provider, heading_prefix=""):
            for m in msg_list:
                text = m.get("text") or ""
                who = author_label(m.get("role"), m.get("createdBy"), provider)
                rendered_ids.append(m.get("id"))
                rendered_dates.append(m.get("createdAt") or "")
                lines.append(
                    f"### {heading_prefix}[{who}] {m.get('createdAt', '')}  (msg {m.get('id', '')})"
                )
                lines.append("")
                lines.append(text.strip() or "_(no text)_")
                for a in m.get("attachments") or []:
                    fpath = _attachment_path(a.get("id", ""), attach_dir)
                    attachments.append({
                        "id": a.get("id"),
                        "name": a.get("name"),
                        "mime_type": a.get("mimeType"),
                        "path": fpath,
                        "message_id": m.get("id"),
                    })
                    lines.append(
                        f"\n[Attachment: {a.get('name')} ({a.get('mimeType')}) id={a.get('id')} file={fpath}]"
                    )
                lines.append("")

        main_msgs = messages(thread_id)
        render(main_msgs, info["provider"])
        main_last_msg_id = main_msgs[-1].get("id") if main_msgs else None
        for kid in children:
            kmsgs = messages(kid["thread_id"])
            if not kmsgs:
                continue
            lines.append(
                f"## Delegated child thread: {kid['title']} ({kid['provider']})"
            )
            lines.append("")
            render(kmsgs, kid["provider"], heading_prefix="child ")

        dates = [d for d in rendered_dates if d]
        meta = {
            **info,
            "project": project_title,
            "remote": remote,
            "message_count": len(rendered_ids),
            "last_msg_id": main_last_msg_id or (rendered_ids[-1] if rendered_ids else None),
            "date_start": dates[0] if dates else info.get("created_at"),
            "date_end": dates[-1] if dates else info.get("updated_at"),
            "children": [k["thread_id"] for k in children],
        }
        return {
            "meta": meta,
            "transcript_md": "\n".join(lines),
            "attachments": attachments,
        }
    finally:
        conn.close()
