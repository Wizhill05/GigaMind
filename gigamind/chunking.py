"""Split a saved-chat summary (markdown body, no front matter) into chunks.

Headings (``##`` / ``###``) define sections; heading paths look like
``"Section > Subsection"``. Each chunk's content is prefixed with a context
line and targets 2,000-3,500 chars: oversized sections are sub-split on
paragraph boundaries, and a split never falls inside a fenced code block
(a single fence larger than the target is kept intact as one chunk).
Trailing ``Sources: msg <id>, ...`` lines are parsed into
``source_message_ids`` and stripped from the content; a section's sources
are attached to every chunk derived from that section.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TARGET_MIN = 2000
TARGET_MAX = 3500

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SOURCES_RE = re.compile(r"^sources\s*:\s*(.*)$", re.IGNORECASE)
_MSG_ID_RE = re.compile(r"\bmsg\s+([A-Za-z0-9][A-Za-z0-9._-]*)", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class Chunk:
    heading: str
    content: str
    source_message_ids: list[str] = field(default_factory=list)


def _strip_front_matter(text: str) -> str:
    lines = text.lstrip("\ufeff").splitlines(keepends=True)
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() in ("---", "..."):
                return "".join(lines[idx + 1 :])
    return text


def _is_fence_line(line: str) -> bool:
    stripped = line.lstrip()
    return stripped.startswith("```") or stripped.startswith("~~~")


def _context_prefix(*, title: str, project: str | None, date: str | None, heading: str) -> str:
    project_part = project or "general"
    title_part = title or "Untitled"
    date_part = f" ({date})" if date else ""
    return f"Project: {project_part} | Chat: {title_part}{date_part} | Section: {heading}\n\n"


def _split_sections(text: str) -> list[tuple[str, list[str]]]:
    """Return (heading_path, body_lines) pairs; preamble becomes Introduction."""
    sections: list[tuple[str, list[str]]] = []
    top: str | None = None
    heading = "Introduction"
    body: list[str] = []
    started = False
    in_fence = False

    def flush() -> None:
        if started or any(line.strip() for line in body):
            sections.append((heading, list(body)))

    for line in text.splitlines():
        if _is_fence_line(line):
            in_fence = not in_fence
            body.append(line)
            continue
        match = None if in_fence else _HEADING_RE.match(line)
        if match:
            flush()
            level = len(match.group(1))
            title = match.group(2).strip()
            if level <= 2:
                top = title
                heading = title
            else:
                heading = f"{top} > {title}" if top else title
            body = []
            started = True
            continue
        body.append(line)
    flush()
    return sections


def _extract_sources(lines: list[str]) -> tuple[list[str], list[str]]:
    """Strip Sources: lines (outside fences). Return (kept_lines, msg_ids)."""
    kept: list[str] = []
    ids: list[str] = []
    in_fence = False
    for line in lines:
        if _is_fence_line(line):
            in_fence = not in_fence
            kept.append(line)
            continue
        match = None if in_fence else _SOURCES_RE.match(line.strip())
        if match:
            rest = match.group(1)
            found = [m.rstrip(".,;") for m in _MSG_ID_RE.findall(rest)]
            if not found:
                found = [
                    tok.rstrip(".,;")
                    for tok in _TOKEN_RE.findall(rest)
                    if tok.lower() != "msg"
                ]
            for msg_id in found:
                if msg_id and msg_id not in ids:
                    ids.append(msg_id)
            continue
        kept.append(line)
    return kept, ids


def _is_fence_block(block: str) -> bool:
    first = block.lstrip().splitlines()[0] if block.strip() else ""
    return first.lstrip().startswith("```") or first.lstrip().startswith("~~~")


def _paragraph_blocks(body: str) -> list[str]:
    """Split on blank lines, keeping fenced blocks (incl. blank lines) whole."""
    blocks: list[str] = []
    current: list[str] = []
    in_fence = False
    fence_block: list[str] = []

    def flush_current() -> None:
        if current:
            text = "\n".join(current).strip()
            if text:
                blocks.append(text)
            current.clear()

    for line in body.splitlines():
        if in_fence:
            fence_block.append(line)
            if _is_fence_line(line):
                blocks.append("\n".join(fence_block).strip())
                fence_block = []
                in_fence = False
            continue
        if _is_fence_line(line):
            flush_current()
            in_fence = True
            fence_block = [line]
            continue
        if not line.strip():
            flush_current()
            continue
        current.append(line)
    if in_fence and fence_block:
        blocks.append("\n".join(fence_block).strip())
    flush_current()
    return blocks


def _hard_wrap(text: str, max_len: int) -> list[str]:
    """Wrap one oversized non-fence block: lines, then sentences, then words/chars."""
    pieces: list[str] = []

    def pack_units(units: list[str], joiner: str) -> list[str]:
        out: list[str] = []
        acc = ""
        for unit in units:
            if len(unit) > max_len:
                if acc:
                    out.append(acc)
                    acc = ""
                out.extend(_hard_wrap(unit, max_len))
            elif not acc:
                acc = unit
            elif len(acc) + len(joiner) + len(unit) <= max_len:
                acc = acc + joiner + unit
            else:
                out.append(acc)
                acc = unit
        if acc:
            out.append(acc)
        return out

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) > 1:
        return pack_units(lines, "\n")
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
    if len(sentences) > 1:
        return pack_units(sentences, " ")
    words = text.split()
    if len(words) > 1 and max_len >= 20:
        packed = pack_units(words, " ")
        # A single word longer than max_len still needs char slicing.
        result: list[str] = []
        for piece in packed:
            if len(piece) <= max_len:
                result.append(piece)
            else:
                result.extend(piece[i : i + max_len] for i in range(0, len(piece), max_len))
        return result
    return [text.strip()] if len(text.strip()) <= max_len else [
        text.strip()[i : i + max_len] for i in range(0, len(text.strip()), max_len)
    ]


def _sub_split(body: str, max_body: int) -> list[str]:
    pieces: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            pieces.append(current.strip())
        current = ""

    for block in _paragraph_blocks(body):
        if _is_fence_block(block):
            if len(block) > max_body:
                flush()
                pieces.append(block)  # never split inside a fence
                continue
        if len(block) <= max_body:
            if current and len(current) + 2 + len(block) > max_body:
                flush()
            current = block if not current else current + "\n\n" + block
        else:
            flush()
            # A non-fence oversized block: _hard_wrap never sees fence blocks
            # because fence blocks are handled above (and _hard_wrap is only
            # called on plain paragraphs/lines/sentences).
            pieces.extend(_hard_wrap(block, max_body))
    flush()
    return pieces


def split_summary(
    summary_md: str,
    *,
    title: str,
    project: str | None,
    date: str | None,
) -> list[Chunk]:
    """Split summary markdown into headed chunks with a context prefix line."""
    text = _strip_front_matter(summary_md or "")
    chunks: list[Chunk] = []
    for heading, lines in _split_sections(text):
        kept_lines, source_ids = _extract_sources(lines)
        body = "\n".join(kept_lines).strip()
        if not body:
            continue
        prefix = _context_prefix(title=title, project=project, date=date, heading=heading)
        max_body = max(500, TARGET_MAX - len(prefix))
        for piece in _sub_split(body, max_body):
            chunks.append(
                Chunk(
                    heading=heading,
                    content=prefix + piece,
                    source_message_ids=list(source_ids),
                )
            )
    return chunks
