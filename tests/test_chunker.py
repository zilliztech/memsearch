"""Tests for the markdown chunker."""

import pytest

from memsearch import MemSearch
from memsearch.chunker import chunk_markdown, clean_content_for_embedding


def test_simple_heading_split():
    md = """\
# Title

Some intro text.

## Section A

Content A here.

## Section B

Content B here.
"""
    chunks = chunk_markdown(md, source="test.md")
    assert len(chunks) >= 3
    headings = [c.heading for c in chunks]
    assert "Title" in headings
    assert "Section A" in headings
    assert "Section B" in headings


def test_preamble_without_heading():
    md = "Just some text without any heading.\n\nMore text."
    chunks = chunk_markdown(md, source="test.md")
    assert len(chunks) == 1
    assert chunks[0].heading == ""
    assert chunks[0].heading_level == 0


def test_empty_input():
    chunks = chunk_markdown("", source="test.md")
    assert chunks == []


def test_content_hash_is_deterministic():
    md = "# Hello\n\nWorld"
    c1 = chunk_markdown(md, source="a.md")
    c2 = chunk_markdown(md, source="b.md")
    # Same content -> same content_hash, even different source
    assert c1[0].content_hash == c2[0].content_hash


def test_large_section_splitting():
    # Create a section larger than max_chunk_size
    paragraphs = [f"Paragraph {i}. " + "x" * 200 for i in range(20)]
    md = "# Big Section\n\n" + "\n\n".join(paragraphs)
    chunks = chunk_markdown(md, source="test.md", max_chunk_size=500)
    assert len(chunks) > 1
    for c in chunks:
        assert c.heading == "Big Section"


def test_large_section_flushes_rolled_back_tail_line() -> None:
    """The final rolled-back line should still be emitted after the loop."""
    md = "# Big Section\n\n" + "\n".join(
        [
            "alpha " * 18,
            "beta " * 18,
            "tail " * 18,
        ]
    )

    chunks = chunk_markdown(md, source="test.md", max_chunk_size=120, overlap_lines=0)

    assert len(chunks) >= 2
    assert any("tail" in c.content for c in chunks)
    assert chunks[-1].end_line >= chunks[-1].start_line


def test_large_section_splits_long_line_after_forced_line_boundary() -> None:
    """A long line carried forward by rollback should not emit an oversized chunk."""
    max_size = 1500
    md = "\n".join(["short", "x" * 9500, "tail"])

    chunks = chunk_markdown(md, source="long-line.md", max_chunk_size=max_size)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= max_size for chunk in chunks)
    assert any("tail" in chunk.content for chunk in chunks)


@pytest.mark.parametrize("overlap", [0, 1, 2, 5])
def test_oversized_line_is_not_replayed_as_overlap(overlap):
    long_line = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    md = f"short\n{long_line}\ntail"
    chunks = chunk_markdown(md, max_chunk_size=16, overlap_lines=overlap)

    assert chunks[0].content == "short"
    assert chunks[-1].content == "tail"
    assert "".join(chunk.content for chunk in chunks[1:-1]) == long_line
    assert all((chunk.start_line, chunk.end_line) == (2, 2) for chunk in chunks[1:-1])


def test_overlap_that_does_not_fit_is_dropped():
    lines = [letter * 10 for letter in "abcdef"]
    chunks = chunk_markdown("\n".join(lines), max_chunk_size=25, overlap_lines=2)

    assert [chunk.content for chunk in chunks] == ["\n".join(lines[i : i + 2]) for i in range(5)]
    assert [(chunk.start_line, chunk.end_line) for chunk in chunks] == [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6)]


def test_source_and_lines():
    md = "# A\n\nline1\n\n# B\n\nline2"
    chunks = chunk_markdown(md, source="doc.md")
    assert all(c.source == "doc.md" for c in chunks)
    assert chunks[0].start_line >= 1


def test_empty_session_heading_filtered():
    """Headings with no meaningful body text should be dropped."""
    md = """\
## Session 03:16

## Session 03:17

### 03:18
<!-- session:abc-123 turn:def-456 transcript:/path/to/file.jsonl -->
- User asked about something important and Claude provided a detailed answer.
"""
    chunks = chunk_markdown(md, source="daily.md")
    # The two empty "## Session" sections should be filtered out
    assert all("Session 03:16" not in c.heading for c in chunks)
    assert all("Session 03:17" not in c.heading for c in chunks)
    # The section with real content should survive
    assert len(chunks) >= 1
    assert any("something important" in c.content for c in chunks)


def test_html_comment_only_chunk_filtered():
    """A chunk with only a heading and HTML comment should be dropped."""
    md = """\
### 08:00
<!-- session:aaa-bbb turn:ccc-ddd transcript:/tmp/foo.jsonl -->
"""
    chunks = chunk_markdown(md, source="daily.md")
    assert chunks == []


def test_clean_content_for_embedding():
    """HTML comments should be stripped for embedding but content preserved."""
    text = (
        "### 03:18\n"
        "<!-- session:abc-123 turn:def-456 transcript:/path/to/file.jsonl -->\n"
        "- User asked about chunking optimization."
    )
    cleaned = clean_content_for_embedding(text)
    assert "session:abc-123" not in cleaned
    assert "transcript:" not in cleaned
    assert "chunking optimization" in cleaned


def test_clean_content_collapses_blank_lines():
    """Removing comments should not leave excessive blank lines."""
    text = "Line one.\n\n<!-- comment -->\n\n\n\nLine two."
    cleaned = clean_content_for_embedding(text)
    assert "\n\n\n" not in cleaned
    assert "Line one." in cleaned
    assert "Line two." in cleaned


def test_clean_content_handles_adjacent_html_comments() -> None:
    """Back-to-back HTML comments should not leave comment holes behind."""
    text = "Header\n<!-- first comment -->\n<!-- second comment -->\n\nBody text"

    cleaned = clean_content_for_embedding(text)

    assert "first comment" not in cleaned
    assert "second comment" not in cleaned
    assert cleaned == "Header\n\nBody text"


# --- Sentence-boundary splitting for long text without line breaks ---
#
# The chunker falls back to sentence-level splitting when a paragraph is
# longer than `max_chunk_size`. The tests below pin down the expected
# behavior of `_SENTENCE_END_RE`:
#   - CJK punctuation (fullwidth stop/exclaim/question/semicolon + ellipsis)
#     always counts as a boundary.
#   - ASCII punctuation (.!?;) only counts when followed by whitespace,
#     end-of-string, or a CJK character -- so engineering text like emails,
#     URLs, file extensions, and version numbers is not split mid-token.


def test_long_cjk_text_splits_on_cjk_sentence_boundaries() -> None:
    """Long Chinese text should split at CJK full-stop."""
    sentence = "这是一个用于测试中文分句行为的长句子。"
    text = sentence * 8

    chunks = chunk_markdown(text, source="zh.md", max_chunk_size=40)

    assert len(chunks) > 1
    assert all(chunk.content.endswith("。") for chunk in chunks[:-1])
    assert all(len(chunk.content) <= 40 for chunk in chunks)


def test_long_mixed_text_prefers_sentence_boundaries() -> None:
    """Mixed Chinese/English text still splits on sentence punctuation."""
    sentence = "请检查 Redis cache 是否命中。Then verify the fallback path works!"
    text = sentence * 5

    chunks = chunk_markdown(text, source="mixed.md", max_chunk_size=45)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= 45 for chunk in chunks)
    # Each non-final chunk should end at a real sentence boundary.
    assert all(chunk.content.endswith(("。", "!")) for chunk in chunks[:-1])


def test_ascii_dot_in_engineering_text_is_not_a_boundary() -> None:
    """Dots inside emails, URLs, file paths, and version numbers should not split."""
    # Each token has ASCII dots immediately followed by non-whitespace, so the
    # lookahead in _SENTENCE_END_RE should reject them as boundaries. The
    # chunker is then forced to hard-split at max_chunk_size.
    tokens = [
        "user@example.com",
        "https://foo.bar/baz",
        "path/to/file.py",
        "memsearch.config.toml",
        "v1.2.3",
    ]
    text = " ".join(tokens * 8)

    chunks = chunk_markdown(text, source="engineering.md", max_chunk_size=60)

    assert len(chunks) > 1
    # No chunk boundary should split any of these tokens in half.
    joined = " || ".join(chunk.content for chunk in chunks)
    for token in tokens:
        assert token in joined, f"token {token!r} was broken across chunks"


def test_ascii_dot_followed_by_space_is_a_boundary() -> None:
    """Regular English sentences still split normally on `. ` / `! ` / `? `."""
    sentence = "This is a complete sentence. And here is another one! Is this a question? "
    text = sentence * 5

    chunks = chunk_markdown(text, source="en.md", max_chunk_size=60)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= 60 for chunk in chunks)
    # Every non-final chunk should end at a sentence-ending punctuation.
    assert all(chunk.content.rstrip().endswith((".", "!", "?")) for chunk in chunks[:-1])


def test_long_cjk_text_splits_on_ellipsis() -> None:
    """Chinese ellipsis (……) acts as a sentence boundary when splitting."""
    sentence = "这个排查过程还没结束……但是系统已经记录了关键上下文……"
    text = sentence * 4

    chunks = chunk_markdown(text, source="ellipsis.md", max_chunk_size=35)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= 35 for chunk in chunks)
    assert all(chunk.content.endswith("……") for chunk in chunks[:-1])


def test_long_cjk_text_splits_on_fullwidth_semicolon() -> None:
    """Chinese fullwidth semicolon (U+FF1B) acts as a sentence boundary."""
    semicolon = "\uff1b"
    sentence = f"先检查缓存命中率{semicolon}再确认索引是否完成{semicolon}"
    text = sentence * 5

    chunks = chunk_markdown(text, source="semicolon.md", max_chunk_size=24)

    assert len(chunks) > 1
    assert all(len(chunk.content) <= 24 for chunk in chunks)
    assert all(chunk.content.endswith(semicolon) for chunk in chunks[:-1])


def test_split_section_drops_comment_only_part():
    # A comment-only paragraph that lands in its own split part is empty once
    # comments are stripped for embedding, and embedding APIs reject "".
    paragraphs = [f"Paragraph {i} " + "x" * 80 for i in range(6)]
    md = "## Session\n\n" + "\n\n".join(paragraphs) + "\n\n<!-- session:abc turn:def -->\n"
    chunks = chunk_markdown(md, max_chunk_size=200, overlap_lines=0)
    assert len(chunks) > 1
    assert all(clean_content_for_embedding(c.content) for c in chunks)


def test_split_section_drops_comment_only_part_with_default_overlap():
    body = "\n\n\n".join(f"- Item {i}: " + "x" * 60 for i in range(20))
    md = "### 10:00\n\n" + body + "\n\n\n<!-- session:abc turn:def -->\n"

    chunks = chunk_markdown(md)

    assert len(md) > 1500
    assert chunks
    assert all(clean_content_for_embedding(c.content) for c in chunks)
    for paragraph in body.split("\n\n\n"):
        assert any(paragraph in chunk.content for chunk in chunks)


@pytest.mark.parametrize("tail", ["7", "中"])
def test_split_long_line_preserves_one_character_remainder(tail):
    md = "a" * 1500 + tail

    chunks = chunk_markdown(md)

    assert "".join(chunk.content for chunk in chunks) == md
    assert chunks[-1].content == tail


def test_split_section_preserves_anchor_with_body():
    anchor = "<!-- session:abc turn:def transcript:/tmp/conversation.jsonl -->"
    paragraphs = [f"Paragraph {i} " + "x" * 80 for i in range(6)]
    md = "### 10:00\n" + anchor + "\n" + "\n\n".join(paragraphs)

    chunks = chunk_markdown(md, source="daily.md", max_chunk_size=200, overlap_lines=0)

    assert len(chunks) > 1
    assert any(anchor in chunk.content and paragraphs[0] in chunk.content for chunk in chunks)
    assert all(clean_content_for_embedding(chunk.content) for chunk in chunks)
    assert all(chunk.source == "daily.md" and chunk.heading == "10:00" for chunk in chunks)


def test_heading_inside_multiline_comment_keeps_section_intact():
    md = "## Plan\nKeep this\n<!--\n## Old plan\nretired\n-->\nKeep that\n## Next\nNext body"
    chunks = chunk_markdown(md)
    assert [chunk.heading for chunk in chunks] == ["Plan", "Next"]
    first = chunks[0]
    assert (first.start_line, first.end_line) == (1, 7)
    assert first.content == md.split("\n## Next")[0]
    assert clean_content_for_embedding(first.content) == "## Plan\nKeep this\n\nKeep that"


def test_unclosed_comment_does_not_hide_later_headings():
    chunks = chunk_markdown("## Plan\nStart\n<!-- unfinished\n## Next\nNext body")
    assert [chunk.heading for chunk in chunks] == ["Plan", "Next"]


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("```bash", "```"),
        ("~~~", "~~~"),
        ("````md", "````"),
        ("```", "`````"),
        ("   ```bash", "  ```  "),
        ("~~~ a`b", "~~~"),
    ],
    ids=["backticks", "tildes", "long", "longer-closing", "indented", "backtick-in-tilde-info"],
)
def test_hash_line_in_fenced_code_keeps_section_intact(opening, closing):
    md = f"## Deploy\nBuild:\n{opening}\n# Compile\nmake build\n{closing}\nThen restart.\n## Next\nNext body"
    chunks = chunk_markdown(md)
    assert [(c.heading, c.start_line, c.end_line) for c in chunks] == [("Deploy", 1, 7), ("Next", 8, 9)]
    assert chunks[0].content == md.split("\n## Next")[0]


def test_shorter_or_other_fence_does_not_close_code_block():
    md = "## Docs\n````md\n```bash\n# one\n```\n~~~\n# two\n````\n## Next\nNext body"
    assert [c.heading for c in chunk_markdown(md)] == ["Docs", "Next"]


@pytest.mark.parametrize(
    "text",
    ["```bash\nmake build", "```inline``` code", "    ```\n    indented code", "```bash\nmake\n```bash"],
    ids=["unclosed", "inline-code", "four-spaces", "closing-with-info"],
)
def test_incomplete_fence_does_not_hide_later_headings(text):
    chunks = chunk_markdown(f"## Deploy\n{text}\n## Next\nNext body")
    assert [c.heading for c in chunks] == ["Deploy", "Next"]


def test_fence_and_comment_markers_inside_each_other_are_plain_text():
    commented_fence = "## A\n<!--\n```\n-->\nbody\n## B\nbody\n```\n# code\n```"
    assert [c.heading for c in chunk_markdown(commented_fence)] == ["A", "B"]
    fenced_comment = "## A\n```html\n<!--\n```\n## B\nbody\n-->\n## C\nbody"
    assert [c.heading for c in chunk_markdown(fenced_comment)] == ["A", "B", "C"]


@pytest.mark.parametrize("size", [0, -1])
def test_invalid_chunk_size_rejected_before_splitting(size):
    with pytest.raises(ValueError, match="max_chunk_size"):
        chunk_markdown("", max_chunk_size=size)


@pytest.mark.parametrize("size", [0, -1, True, 1.5])
def test_memsearch_rejects_invalid_chunk_size_before_provider_setup(monkeypatch, size):
    def unexpected_provider(*args, **kwargs):
        pytest.fail("Invalid chunk sizes must be rejected before loading an embedding provider")

    monkeypatch.setattr("memsearch.core.get_provider", unexpected_provider)
    with pytest.raises(ValueError, match="max_chunk_size"):
        MemSearch(max_chunk_size=size)


def test_minimum_chunk_size():
    assert [chunk.content for chunk in chunk_markdown("ab", max_chunk_size=1)] == ["a", "b"]
