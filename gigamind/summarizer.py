"""Transcript summarizer: docs/v2-summary-template.md as the system prompt.

``parse_summary`` is the reader for that template's format: YAML front
matter (required keys validated) plus a markdown body.
"""

from pathlib import Path

import yaml

from gigamind import llm

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "docs" / "v2-summary-template.md"

REQUIRED_KEYS = ("thread_id", "project", "title", "importance")
IMPORTANCES = {"high", "medium", "low", "skip"}

# Transcripts longer than this are summarized in ordered parts, then merged.
LONG_TRANSCRIPT_CHARS = 600_000
_PART_CHARS = 500_000


class SummaryValidationError(ValueError):
    """A summary is missing front matter or a required front-matter key."""


def _load_template() -> str:
    path = Path(TEMPLATE_PATH)
    if not path.exists():
        raise FileNotFoundError(f"Summary template not found: {path}")
    return path.read_text(encoding="utf-8")


def parse_summary(md: str):
    """Split YAML front matter from the body and validate required keys.

    Required: ``thread_id``, ``project``, ``title``, ``importance``.
    Optional: ``memories`` and ``media`` (default to ``[]`` when absent).
    Returns ``(front_matter_dict, body)``.
    """
    if not isinstance(md, str) or not md.strip():
        raise SummaryValidationError("summary is empty")
    text = md.lstrip("\ufeff")
    lines = text.splitlines()
    # Find the opening fence (allow leading blank lines).
    start = None
    for i, line in enumerate(lines[:5]):
        if line.strip() == "---":
            start = i
            break
        if line.strip():
            break
    if start is None:
        raise SummaryValidationError("summary has no YAML front matter")
    end = None
    for j in range(start + 1, len(lines)):
        if lines[j].strip() in ("---", "..."):
            end = j
            break
    if end is None:
        raise SummaryValidationError("summary front matter is not terminated")
    raw_fm = "\n".join(lines[start + 1:end])
    try:
        data = yaml.safe_load(raw_fm) if raw_fm.strip() else None
    except yaml.YAMLError as exc:
        raise SummaryValidationError(f"invalid YAML front matter: {exc}") from None
    if not isinstance(data, dict):
        raise SummaryValidationError("summary front matter is not a mapping")
    body = "\n".join(lines[end + 1:]).strip("\n")
    if body.startswith("\n"):
        body = body[1:]

    for key in REQUIRED_KEYS:
        value = data.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise SummaryValidationError(
                f"summary front matter is missing required key: {key}"
            )
    importance = str(data["importance"]).strip().lower()
    if importance not in IMPORTANCES:
        raise SummaryValidationError(
            f"summary importance must be one of {sorted(IMPORTANCES)}, got {data['importance']!r}"
        )
    data["importance"] = importance
    for key in ("thread_id", "project", "title"):
        data[key] = str(data[key]).strip()
    for optional in ("memories", "media"):
        value = data.get(optional)
        if value is None:
            data[optional] = []
        elif not isinstance(value, list):
            raise SummaryValidationError(
                f"summary front matter key {optional!r} must be a list"
            )
        else:
            for entry in value:
                if entry is not None and not isinstance(entry, dict):
                    raise SummaryValidationError(
                        f"summary front matter {optional} entries must be mappings"
                    )
            data[optional] = [e for e in value if e is not None]
    if data.get("tags") is None:
        data["tags"] = []
    return data, body


def _split_transcript(text: str, limit: int = _PART_CHARS) -> list:
    """Split on message-heading boundaries where possible, preserving order."""
    if len(text) <= limit:
        return [text]
    parts = []
    current = ""
    # Split keeping the heading with the following chunk.
    chunks = []
    pos = 0
    lines = text.splitlines(keepends=True)
    buf = ""
    for line in lines:
        if line.startswith("### ") and buf and len(buf) + len(line) > limit:
            chunks.append(buf)
            buf = line
        else:
            if buf and len(buf) + len(line) > limit and not line.startswith("### "):
                # Hard-split an oversized single message.
                chunks.append(buf)
                buf = ""
                while len(line) > limit:
                    chunks.append(line[:limit])
                    line = line[limit:]
                buf = line
            else:
                buf += line
    if buf:
        chunks.append(buf)
    # Merge tiny boundary chunks back under the limit.
    merged = []
    for chunk in chunks:
        if merged and len(merged[-1]) + len(chunk) <= limit:
            merged[-1] += chunk
        else:
            merged.append(chunk)
    return [p for p in merged if p] or [text]


def _meta_block(meta: dict) -> str:
    lines = []
    for key in ("thread_id", "source", "project", "title", "date_start",
                "date_end", "message_count", "last_msg_id", "provider", "remote"):
        value = (meta or {}).get(key)
        if value not in (None, ""):
            lines.append(f"- {key}: {value}")
    return "\n".join(lines)


def _ensure_parseable(md: str, meta: dict) -> str:
    """Repair missing front-matter keys from meta so output stays parseable."""
    try:
        parse_summary(md)
        return md
    except SummaryValidationError:
        pass
    existing, body = _raw_split(md)
    fm = dict(existing)
    for key in REQUIRED_KEYS:
        if not fm.get(key) and meta.get(key):
            fm[key] = meta[key]
    if not fm.get("importance"):
        fm["importance"] = "medium"
    if not fm.get("thread_id"):
        fm["thread_id"] = meta.get("thread_id") or "unknown"
    if not fm.get("project"):
        fm["project"] = meta.get("project") or "unknown"
    if not fm.get("title"):
        fm["title"] = meta.get("title") or "Untitled chat"
    for optional in ("source", "date_start", "date_end", "tags", "memories", "media"):
        if fm.get(optional) is None and meta.get(optional) is not None:
            fm[optional] = meta[optional]
    fm.setdefault("memories", fm.get("memories") or [])
    fm.setdefault("media", fm.get("media") or [])
    repaired = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body.strip() + "\n"
    parse_summary(repaired)  # raises if still invalid
    return repaired


def _raw_split(md: str):
    """Best-effort front-matter split used only for repair (no validation).

    Returns ``(front_matter_dict, body)``; ``({}, md)`` when there is none.
    """
    text = md.lstrip("\ufeff")
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines[:5]):
        if line.strip() == "---":
            start = i
            break
        if line.strip():
            break
    if start is None:
        return {}, md
    for j in range(start + 1, len(lines)):
        if lines[j].strip() in ("---", "..."):
            raw = "\n".join(lines[start + 1:j])
            try:
                data = yaml.safe_load(raw) or {}
            except yaml.YAMLError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            return data, "\n".join(lines[j + 1:])
    return {}, md


def summarize_transcript(transcript_md: str, *, meta: dict) -> str:
    """Summarize a transcript using the template as the system prompt.

    Returns the full summary markdown including YAML front matter.
    Transcripts over ~600k chars are summarized in ordered parts, then merged.
    """
    template = _load_template()
    meta = meta or {}
    if len(transcript_md) <= LONG_TRANSCRIPT_CHARS:
        prompt = (
            "Thread metadata:\n"
            f"{_meta_block(meta)}\n\n"
            "Transcript:\n"
            f"{transcript_md}"
        )
        result = llm.generate(prompt, system=template)
        return _ensure_parseable(result, meta)

    parts = _split_transcript(transcript_md)
    partials = []
    for index, part in enumerate(parts, start=1):
        prompt = (
            "Thread metadata:\n"
            f"{_meta_block(meta)}\n\n"
            f"This is part {index} of {len(parts)} of one transcript, in order. "
            "Produce detailed partial summary notes for this part only, keeping "
            "exact names, paths, errors, decisions and message ids. Do not invent "
            "anything from other parts.\n\n"
            f"Transcript part {index}:\n{part}"
        )
        partials.append(llm.generate(prompt, system=template))
    joined = "\n\n".join(
        f"## Partial summary {i} of {len(partials)}\n\n{p}"
        for i, p in enumerate(partials, start=1)
    )
    merge_prompt = (
        "Thread metadata:\n"
        f"{_meta_block(meta)}\n\n"
        "The partial summaries below cover one transcript in order. Merge them "
        "into ONE final summary following the template exactly: valid YAML "
        "front matter (thread_id, source, project, title, importance, "
        "date_start, date_end, tags, memories, media) plus the template body "
        "sections. Drop duplicated points, keep specifics and Sources lines.\n\n"
        f"{joined}"
    )
    result = llm.generate(merge_prompt, system=template)
    return _ensure_parseable(result, meta)
