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


@pytest.mark.parametrize("separator", ["\f", "\v", "\x85", "\u2028"], ids=["form-feed", "vertical-tab", "nel", "ls"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_expand_counts_lines_like_the_chunker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str, newline: str
) -> None:
    """Characters that only str.splitlines() treats as line breaks must not shift the result."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", tmp_path / "no-global.toml")

    text = DAILY_LOG.replace("login redirect", f"login{separator}redirect{separator}loop").replace("\n", newline)
    journal = tmp_path / "memory.md"
    journal.write_bytes(text.encode("utf-8"))
    chunks = chunk_markdown(text, str(journal))
    records = _records_for_chunks(chunks, [[1.0, float(i)] for i in range(len(chunks))], "fixed")
    uri = str(tmp_path / "index.db")
    store = store_module.MilvusStore(uri=uri, dimension=2)
    try:
        store.upsert(records)
    finally:
        store.close()

    chunk_hash = next(r["chunk_hash"] for r in records if r["heading"] == "10:05")
    for view in ("--section", "--no-section"):
        result = CliRunner().invoke(cli, ["expand", chunk_hash, "--milvus-uri", uri, view, "-j"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["content"] == "\n".join(DAILY_LOG.splitlines()[6:])
        assert (data["start_line"], data["end_line"]) == (7, 9)
        assert data["anchor"]["turn"] == "t2"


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


@pytest.mark.parametrize("heading", ["10:05", ""], ids=["turn", "preamble"])
def test_expand_returns_the_chunks_own_section_and_anchor(monkeypatch, tmp_path, heading) -> None:
    intro = "Deployment notes for the staging cluster."
    text = f"{intro}\n\n{DAILY_LOG}"
    source = tmp_path / "2026-09-24.md"
    source.write_text(text, encoding="utf-8")
    chunk = next(c for c in chunk_markdown(text, str(source)) if c.heading == heading)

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
    if heading:
        assert data["start_line"] == 9
        assert data["content"].startswith("### 10:05")
        assert data["anchor"]["turn"] == "t2"
    else:
        assert "anchor" not in data
        assert (data["start_line"], data["end_line"]) == (1, 2)
        assert data["content"] == intro + "\n"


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


@pytest.mark.parametrize("max_chunk_size", [1500, 60], ids=["whole", "split"])
def test_extract_section_keeps_preamble_above_the_first_heading(max_chunk_size: int) -> None:
    preamble = ["---", "title: Deploy notes", "---", "", "Staging is deployed from the release branch.", ""]
    preamble += ["Rollbacks go through the same pipeline.", ""]
    text = "\n".join(preamble) + "\n" + DAILY_LOG
    chunks = [c for c in chunk_markdown(text, "notes.md", max_chunk_size=max_chunk_size) if c.heading_level == 0]
    assert chunks

    for chunk in chunks:
        content, start, end = _extract_section(text.splitlines(), chunk.start_line, chunk.heading_level)

        assert (start, end) == (1, len(preamble))
        assert content == "\n".join(preamble)


def test_extract_section_in_headingless_file_starts_at_matched_chunk() -> None:
    text = "\n\n".join(f"Paragraph {i} about staging and deployment." for i in range(8))
    lines = text.splitlines()
    chunks = chunk_markdown(text, "notes.md", max_chunk_size=100, overlap_lines=0)
    assert len(chunks) >= 3

    for chunk in chunks:
        content, start, end = _extract_section(lines, chunk.start_line, chunk.heading_level)

        assert (start, end) == (chunk.start_line, len(lines))
        assert content == "\n".join(lines[chunk.start_line - 1 :])


def test_extract_section_skips_headings_in_multiline_comments() -> None:
    lines = ["## Plan", "Keep this", "<!--", "## Old plan", "retired", "-->", "Keep that", "## Next", "Next body"]
    expected = ("\n".join(lines[:7]), 1, 7)
    assert _extract_section(lines, 1, 2) == expected
    assert _extract_section(lines, 7, 2) == expected
    assert cli_module._chunk_anchor_context(lines, 6) == expected[0]


@pytest.mark.parametrize(("max_chunk_size", "expected_chunks"), [(1500, 1), (50, 2)], ids=["whole", "split"])
def test_preamble_skips_commented_heading_and_stops_before_first_session(
    max_chunk_size: int, expected_chunks: int
) -> None:
    intro = "Staging deployment notes.\n<!--\n## Old plan\nretired\n-->\nWait 47 minutes before rollback.\n"
    text = intro + "\n" + DAILY_LOG
    chunks = chunk_markdown(text, "notes.md", max_chunk_size=max_chunk_size, overlap_lines=0)
    preamble = [c for c in chunks if c.heading_level == 0]
    assert len(preamble) == expected_chunks
    assert any("47 minutes" in c.content for c in preamble)
    assert all(c.heading != "Old plan" for c in chunks)

    lines = text.splitlines()
    for chunk in preamble:
        assert _extract_section(lines, chunk.start_line, chunk.heading_level) == (intro, 1, 7)
        assert cli_module._chunk_anchor_context(lines, chunk.start_line - 1) == intro


@pytest.mark.parametrize(
    ("path", "closing"),
    [
        ("/home/u/.pi/agent/sessions/--home-u-My Project--/a.jsonl", " -->"),
        (r"C:\Users\Jane Doe\.claude\projects\p\a.jsonl", " -->"),
        ("", " -->"),
        ("", "--> <!-- other -->"),
    ],
    ids=["posix", "windows", "empty-pi-path", "empty-before-comment"],
)
def test_expand_transcript_anchor_paths(monkeypatch, tmp_path, path, closing) -> None:
    text = f"### 10:01\n<!-- session:AAA turn:t1 transcript:{path}{closing}\n- Fixed the login redirect bug.\n"
    source = tmp_path / "2026-09-24.md"
    source.write_text(text, encoding="utf-8")
    chunk = chunk_markdown(text, str(source))[0]

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, **_kwargs):
            return [
                {
                    "source": str(source),
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "heading": chunk.heading,
                    "heading_level": chunk.heading_level,
                }
            ]

        def close(self):
            pass

    monkeypatch.setattr(cli_module, "resolve_config", lambda *a, **k: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)

    result = CliRunner().invoke(cli, ["expand", "abc", "-j"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    if path:
        assert data["anchor"] == {"session": "AAA", "turn": "t1", "transcript": path}
    else:
        assert "anchor" not in data


def test_extract_section_skips_hash_lines_in_fenced_code() -> None:
    lines = [
        "## Deploy",
        "Build:",
        "```bash",
        "# Compile",
        "make build",
        "```",
        "Then restart.",
        "## Next",
        "Next body",
    ]
    expected = ("\n".join(lines[:7]), 1, 7)
    assert _extract_section(lines, 1, 2) == expected
    assert _extract_section(lines, 5, 2) == expected
    assert cli_module._chunk_anchor_context(lines, 4) == expected[0]


@pytest.mark.parametrize("context", [0, 2, 4, 50])
def test_expand_lines_reads_fences_from_the_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context: int
) -> None:
    """The --lines window can start or end inside a code block, so it cannot tell opening and closing fences apart."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", tmp_path / "no-global.toml")

    text = (
        "### 10:01\n<!-- session:S turn:t1 transcript:/tmp/s.jsonl -->\n```bash\n# Compile\nmake build\n```\n"
        "### 10:05\nNo transcript for this one.\n"
        "```bash\n# Test\nmake test\n```\n"
        "### 10:09\n<!-- session:S turn:t3 transcript:/tmp/s.jsonl -->\nDone.\n"
    )
    journal = tmp_path / "memory.md"
    journal.write_text(text, encoding="utf-8")
    chunks = chunk_markdown(text, str(journal))
    assert [c.heading for c in chunks] == ["10:01", "10:05", "10:09"]
    records = _records_for_chunks(chunks, [[1.0, float(i)] for i in range(len(chunks))], "fixed")
    uri = str(tmp_path / "index.db")
    store = store_module.MilvusStore(uri=uri, dimension=2)
    try:
        store.upsert(records)
    finally:
        store.close()

    for record, turn in zip(records, ["t1", None, "t3"], strict=True):
        args = ["expand", record["chunk_hash"], "--milvus-uri", uri, "--lines", str(context), "-j"]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output).get("anchor", {}).get("turn") == turn
