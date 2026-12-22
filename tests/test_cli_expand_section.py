from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch import store as store_module
from memsearch.chunker import chunk_markdown
from memsearch.cli import _extract_section, cli
from memsearch.config import MemSearchConfig
from memsearch.core import _records_for_chunks
from memsearch.transcript import parse_transcript

DAILY_LOG = (
    "## Session 10:00\n"
    "\n"
    "### 10:01\n"
    "<!-- session:AAA turn:t1 transcript:/tmp/a.jsonl -->\n"
    "- Fixed the login redirect bug.\n"
    "\n"
    "### 10:05\n"
    "<!-- session:AAA turn:t2 transcript:/tmp/a.jsonl -->\n"
    "- Added rate limiting to the API.\n"
)


def test_expand_lines_keeps_the_selected_turn_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", tmp_path / "no-global.toml")

    transcript = Path(__file__).parent / "fixtures/antigravity/transcript.jsonl"
    turns = parse_transcript(transcript)
    journal = tmp_path / "memory.md"
    sections = []
    for turn in turns:
        if turn.text:
            anchor = f"<!-- session:{transcript.parent.name} turn:{turn.uuid} transcript:{transcript.name} -->"
            sections.append(f"### {turn.role}\n{anchor}\n{turn.text}")
        else:
            # Keep the tool output as an unanchored section between the two spoken turns.
            tool = turn.tools[0]
            sections.append(f"### {tool.name}\n{tool.output}")
    text = "\n\n".join(sections)
    journal.write_text(text, encoding="utf-8")
    chunks = chunk_markdown(text, str(journal))
    # Index locally with character counts so this exercises the real lookup without a model.
    vectors = [[float(c.content.count(letter)) for letter in "abcdefghijklmnopqrstuvwxyz"] for c in chunks]
    records = _records_for_chunks(chunks, vectors, "letter-counts")
    uri = str(tmp_path / "index.db")
    store = store_module.MilvusStore(uri=uri, dimension=len(vectors[0]))
    try:
        store.upsert(records)
    finally:
        store.close()

    for record, turn in zip(records, turns, strict=True):
        result = CliRunner().invoke(
            cli, ["expand", record["chunk_hash"], "--milvus-uri", uri, "--lines", str(len(text.splitlines())), "-j"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["content"] == text
        if turn.text:
            assert data["anchor"]["turn"] == turn.uuid
        else:
            assert "anchor" not in data


def test_extract_section_starts_at_chunk_heading() -> None:
    lines = DAILY_LOG.splitlines()

    content, start, end = _extract_section(lines, 7, 3)

    assert (start, end) == (7, 9)
    assert content.startswith("### 10:05")
    assert "turn:t1" not in content


def test_extract_section_mid_section_chunk_walks_back_to_heading() -> None:
    lines = ["## A", "", "first paragraph", "", "second paragraph", "## B", "other"]

    content, start, end = _extract_section(lines, 5, 2)

    assert (start, end) == (1, 5)
    assert content.startswith("## A")


def test_extract_section_keeps_nested_children_but_excludes_peer() -> None:
    lines = ["## Parent", "intro", "### Child", "detail", "## Peer", "other"]

    content, start, end = _extract_section(lines, 1, 2)

    assert (start, end) == (1, 4)
    assert content == "## Parent\nintro\n### Child\ndetail"


def test_expand_returns_the_chunks_own_section_and_anchor(monkeypatch, tmp_path) -> None:
    source = tmp_path / "2026-09-24.md"
    source.write_text(DAILY_LOG, encoding="utf-8")
    chunk = next(c for c in chunk_markdown(DAILY_LOG, str(source)) if c.heading == "10:05")

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, filter_expr: str):
            return [
                {
                    "source": str(source),
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "heading": chunk.heading,
                    "heading_level": chunk.heading_level,
                }
            ]

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)

    result = CliRunner().invoke(cli, ["expand", "abc123", "--json-output"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["start_line"] == 7
    assert data["content"].startswith("### 10:05")
    assert data["anchor"]["turn"] == "t2"


def test_extract_section_ignores_hash_prefixed_non_heading_lines() -> None:
    para = "Deployment notes for the staging cluster and the rollback steps we agreed on. " * 3
    text = "\n".join(["## Notes", "", para.strip(), "", "#followup " + para.strip(), "", "## Next", "other"])
    chunk = next(
        c
        for c in chunk_markdown(text, "notes.md", max_chunk_size=400, overlap_lines=0)
        if c.content.startswith("#followup")
    )

    content, start, end = _extract_section(text.splitlines(), chunk.start_line, chunk.heading_level)

    assert (start, end) == (1, 6)
    assert content.startswith("## Notes")


def test_extract_section_does_not_end_at_hash_prefixed_non_heading_line() -> None:
    lines = ["## A", "text", "#tag not a heading", "more", "## B", "other"]

    content, start, end = _extract_section(lines, 1, 2)

    assert (start, end) == (1, 4)
    assert content.endswith("more")


def test_extract_section_tolerates_start_line_past_end_of_file() -> None:
    content, start, end = _extract_section(["## A", "text"], 3, 2)

    assert (start, end) == (1, 2)
    assert content == "## A\ntext"


def test_extract_section_ends_at_shallower_parent_level_heading() -> None:
    lines = ["# Root", "root intro", "## Child", "### Grandchild", "grandchild line", "## Sibling"]

    content, start, end = _extract_section(lines, start_line=4, heading_level=3)

    assert (start, end) == (4, 5)
    assert content == "### Grandchild\ngrandchild line"


@pytest.mark.parametrize("separator", ["\u2028", "\x0c", "\x0b", "\x85"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_expand_counts_lines_like_the_chunker(monkeypatch, tmp_path, separator, newline) -> None:
    """Characters that only ``str.splitlines()`` treats as line breaks must not shift the section."""
    text = (
        "## Session 09:00\n\n"
        "<!-- session:s turn:t1 transcript:/tmp/a.jsonl -->\n"
        f"- Pasted text: {separator.join(['one', 'two', 'three', 'four', 'five'])}\n\n"
        "## Session 10:00\n\n"
        "<!-- session:s turn:t2 transcript:/tmp/a.jsonl -->\n"
        "- Token lifetime is 15 minutes.\n"
    ).replace("\n", newline)
    source = tmp_path / "2026-12-22.md"
    source.write_bytes(text.encode())
    chunk = chunk_markdown(text, source=str(source))[1]

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, *, filter_expr=""):
            return _records_for_chunks([chunk], [[0.0]], "fake")

        def close(self):
            pass

    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)
    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None, **_kwargs: MemSearchConfig())

    for extra_args in ([], ["--no-section"]):
        result = CliRunner().invoke(cli, ["expand", "abc123", "--json-output", *extra_args])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert (payload["start_line"], payload["end_line"]) == (6, 9)
        assert payload["content"].splitlines()[0] == "## Session 10:00"
        assert payload["content"].splitlines()[-1] == "- Token lifetime is 15 minutes."
        assert payload["anchor"]["turn"] == "t2"


@pytest.mark.parametrize("extra_args", [[], ["--lines", "2"]], ids=["section", "lines"])
@pytest.mark.parametrize(("start_line", "warns"), [(9, False), (10, True)], ids=["last-line", "past-end"])
def test_expand_warns_only_when_chunk_start_line_is_past_end_of_file(
    monkeypatch, tmp_path, start_line, warns, extra_args
) -> None:
    # DAILY_LOG has 9 lines: start_line 9 is the last line, 10 is the first past EOF.
    source = tmp_path / "2026-09-24.md"
    source.write_text(DAILY_LOG, encoding="utf-8")

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, filter_expr: str):
            return [
                {
                    "source": str(source),
                    "start_line": start_line,
                    "end_line": start_line + 2,
                    "heading": "10:05",
                    "heading_level": 3,
                }
            ]

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)

    result = CliRunner().invoke(cli, ["expand", "abc123", "--json-output", *extra_args])

    assert result.exit_code == 0, result.output
    assert ("past the end" in result.stderr) is warns
    if warns:
        assert f"start_line {start_line}" in result.stderr
        assert f"{source} (9 lines)" in result.stderr
        assert "Re-run 'memsearch index <path>'" in result.stderr
    assert json.loads(result.stdout)["source"] == str(source)


def test_expand_no_section_returns_chunk_range_for_mid_section_chunk(monkeypatch, tmp_path) -> None:
    paragraphs = [f"Paragraph {i:02}: fixed factual memory about ordinary indexing behavior." for i in range(1, 7)]
    text = "# Notes\n\n" + "\n\n".join(paragraphs) + "\n"
    source = tmp_path / "notes.md"
    source.write_text(text, encoding="utf-8")

    chunks = chunk_markdown(text, str(source), max_chunk_size=150, overlap_lines=0)
    middle = [c for c in chunks if c.heading == "Notes" and c.start_line > 1]
    assert middle, "expected at least one mid-section chunk under the top-level heading"
    chunk = middle[len(middle) // 2]

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, filter_expr: str):
            return [
                {
                    "source": str(source),
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "heading": chunk.heading,
                    "heading_level": chunk.heading_level,
                }
            ]

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)

    result = CliRunner().invoke(cli, ["expand", "abc123", "--no-section", "--json-output"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    file_lines = text.splitlines()
    expected_end = min(len(file_lines), chunk.end_line)
    assert data["start_line"] == chunk.start_line
    assert data["end_line"] == expected_end
    assert data["content"] == "\n".join(file_lines[chunk.start_line - 1 : expected_end])


@pytest.mark.parametrize("json_output", [False, True], ids=["plain", "json"])
@pytest.mark.parametrize(
    ("lines_arg", "expected_start", "expected_end"),
    [(0, 5, 5), (1, 4, 6)],
    ids=["lines-0", "lines-1"],
)
def test_expand_no_section_explicit_lines_take_precedence(
    monkeypatch, tmp_path, lines_arg, expected_start, expected_end, json_output
) -> None:
    # The chunk covers only line 5, mid-section under "### 10:01" (line 3), so the section
    # view (3-5), the implicit chunk-only view (5-5), and the --lines 1 view (4-6) all differ.
    source = tmp_path / "2026-09-24.md"
    source.write_text(DAILY_LOG, encoding="utf-8")

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, filter_expr: str):
            return [
                {
                    "source": str(source),
                    "start_line": 5,
                    "end_line": 5,
                    "heading": "10:01",
                    "heading_level": 3,
                }
            ]

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)

    args = ["expand", "abc123", "--no-section", "--lines", str(lines_arg)]
    if json_output:
        args.append("--json-output")
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    expected_content = "\n".join(DAILY_LOG.splitlines()[expected_start - 1 : expected_end])
    if json_output:
        data = json.loads(result.output)
        assert data["start_line"] == expected_start
        assert data["end_line"] == expected_end
        assert data["content"] == expected_content
    else:
        assert f"lines {expected_start}-{expected_end}" in result.output
        assert expected_content in result.output
    assert "### 10:01" not in result.output
