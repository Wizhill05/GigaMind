"""chunking.split_summary: headings, prefix, Sources, fences, oversize."""

from gigamind.chunking import TARGET_MAX, Chunk, split_summary


def _split(md, **kw):
    kw.setdefault("title", "My Chat")
    kw.setdefault("project", "resumer")
    kw.setdefault("date", "2026-12-01")
    return split_summary(md, **kw)


def test_heading_split_prefix_and_nesting():
    md = (
        "## Overview & Outcome\n"
        "Built the thing.\n\n"
        "## Topic Deep-Dives\n"
        "Intro to topics.\n\n"
        "### Auth Work\n"
        "Fixed the login token check.\n"
    )
    chunks = _split(md)
    assert [c.heading for c in chunks] == [
        "Overview & Outcome",
        "Topic Deep-Dives",
        "Topic Deep-Dives > Auth Work",
    ]
    assert chunks[0].content.startswith(
        "Project: resumer | Chat: My Chat (2026-12-01) | Section: Overview & Outcome\n\n"
        "Built the thing."
    )
    assert isinstance(chunks[0], Chunk)


def test_prefix_without_project_or_date():
    chunks = _split("## Overview\nhello world\n", project=None, date=None)
    assert chunks[0].content.startswith("Project: general | Chat: My Chat | Section: Overview\n\n")


def test_sources_parsed_and_stripped():
    md = (
        "## Overview\n"
        "Something happened.\n"
        "Sources: msg abc123, msg def-456\n\n"
        "## Details\n"
        "More text here.\n"
        "Sources: msg xyz_9\n"
    )
    chunks = _split(md)
    assert chunks[0].source_message_ids == ["abc123", "def-456"]
    assert chunks[1].source_message_ids == ["xyz_9"]
    for chunk in chunks:
        assert "Sources:" not in chunk.content
        assert "msg abc123" not in chunk.content


def test_sources_variants():
    md = "## Overview\nBody text.\nSources: msg one,msg two.\n"
    chunks = _split(md)
    assert chunks[0].source_message_ids == ["one", "two"]


def test_code_fence_never_split_and_headings_inside_ignored():
    fence = "```python\n# not a heading\n## also not a heading\n" + ("x = 1  # filler line\n" * 120) + "```"
    md = f"## Code\nBefore fence.\n\n{fence}\n\nAfter fence.\n"
    chunks = _split(md)
    assert len(chunks) == 1
    assert chunks[0].heading == "Code"
    assert fence in chunks[0].content


def test_oversized_fence_kept_intact_over_target():
    fence = "```\n" + ("y" * 100 + "\n") * 60 + "```"  # >3500 chars
    assert len(fence) > TARGET_MAX
    md = f"## Big Code\n{fence}\n"
    chunks = _split(md)
    assert len(chunks) == 1
    assert fence in chunks[0].content


def test_oversized_section_subsplits_on_paragraphs_within_target():
    paras = ["Paragraph %d %s" % (i, "word " * 60) for i in range(35)]  # ~310 chars each
    md = "## Long\n" + "\n\n".join(paras) + "\nSources: msg m1\n"
    chunks = _split(md)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk.content) <= TARGET_MAX
        assert chunk.heading == "Long"
        assert chunk.source_message_ids == ["m1"]
    joined = "\n".join(c.content for c in chunks)
    assert "Paragraph 0" in joined and "Paragraph 34" in joined


def test_oversized_single_paragraph_subsplits():
    para = " ".join(["lorem"] * 2000)  # ~12k chars, no blank lines
    md = f"## Wall\n{para}\n"
    chunks = _split(md)
    assert len(chunks) >= 3
    assert all(len(c.content) <= TARGET_MAX for c in chunks)
    assert "".join(c.content.split("\n\n", 1)[1] for c in chunks).count("lorem") >= 1999


def test_preamble_and_empty():
    chunks = _split("Lead paragraph before headings.\n\n## Overview\nBody.\n")
    assert chunks[0].heading == "Introduction"
    assert chunks[1].heading == "Overview"
    assert _split("") == []
    assert _split("## Empty\n\n## Also Empty\n") == []
    assert _split("---\ntitle: x\n---\n## Overview\nBody.\n")[0].heading == "Overview"
