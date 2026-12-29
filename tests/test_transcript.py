from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

# transcript.py was moved from memsearch core to the Claude Code plugin directory
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins" / "claude-code"))

from transcript import (
    Turn,
    _extract_time,
    _strip_hook_tags,
    _summarize_tool_input,
    find_turn_context,
    format_turn_index,
    parse_transcript,
)


def test_parse_transcript_skips_invalid_and_tool_result(tmp_path: Path) -> None:
    transcript = tmp_path / "sample.jsonl"
    transcript.write_text(
        "\n".join(
            [
                "{not valid json",
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u1",
                        "timestamp": "2026-03-07T05:00:00Z",
                        "message": {"content": [{"type": "tool_result", "content": "ok"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u2",
                        "timestamp": "2026-03-07T05:00:01Z",
                        "message": {"content": "<system-reminder>ignore</system-reminder>Hello"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "text", "text": "World"},
                                {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}},
                            ]
                        },
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )

    turns = parse_transcript(transcript)

    assert len(turns) == 1
    assert turns[0].uuid == "u2"
    assert "Hello" in turns[0].content
    assert "Assistant" in turns[0].content
    assert turns[0].tool_calls == ["Bash(ls -la)"]


def test_find_turn_context_supports_uuid_prefix() -> None:
    turns = [
        type("T", (), {"uuid": "aaaabbbb-1"})(),
        type("T", (), {"uuid": "ccccdddd-2"})(),
        type("T", (), {"uuid": "eeeeffff-3"})(),
    ]

    context, idx = find_turn_context(turns, "ccccdddd", context=1)

    assert len(context) == 3
    assert idx == 1


def test_find_turn_context_prefers_exact_match_and_rejects_reverse_prefix() -> None:
    turns = [Turn(uuid=uid, timestamp="", role="user", content="") for uid in ("", "1", "120", "12", "12345678-aaaa")]

    assert find_turn_context(turns, "12", context=0) == ([turns[3]], 0)
    assert find_turn_context(turns, "13", context=0) == ([], -1)
    assert find_turn_context(turns[2:4], "1", context=0) == ([], -1)
    assert find_turn_context(turns, "12345678-bbbb", context=0) == ([], -1)
    assert find_turn_context(turns, "", context=0) == ([], -1)


def test_find_turn_context_exact_id_wins_over_ambiguous_prefix() -> None:
    turns = [Turn(uuid=uid, timestamp="", role="user", content="") for uid in ("abcd-1", "abcd-2", "abcd")]
    assert find_turn_context(turns, "abcd", context=0) == ([turns[-1]], 0)
    with pytest.raises(ValueError, match="longer"):
        find_turn_context(turns[:-1], "abcd")


@pytest.mark.parametrize(("target", "error"), [("missing", "Turn not found"), ("abcd", "longer"), ("", "empty")])
def test_standalone_transcript_rejects_unresolved_turns(tmp_path: Path, target: str, error: str) -> None:
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "".join(
            json.dumps({"type": "user", "uuid": uid, "message": {"content": "unrelated text"}}) + "\n"
            for uid in ("abcd-1", "abcd-2")
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "plugins/claude-code/transcript.py", str(transcript), "--turn", target, "--json-output"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert error in result.stderr
    assert "Traceback" not in result.stderr


def test_helpers_format_and_summarize() -> None:
    assert _strip_hook_tags("<command-x>rm</command-x>keep") == "keep"
    assert _extract_time("2026-03-07T05:10:11.123Z") == "05:10:11"
    assert _summarize_tool_input("Read", {"file_path": "a.md"}) == "Read(a.md)"
    assert _summarize_tool_input("Unknown", {"k": "v"}) == "Unknown(k=v)"


def test_format_turn_index_includes_tool_count() -> None:
    turns = [
        type(
            "T",
            (),
            {
                "uuid": "12345678-abcd",
                "timestamp": "2026-03-07T05:10:11Z",
                "content": "line1\nline2",
                "tool_calls": ["Read(a.md)", "Edit(a.md)"],
            },
        )(),
    ]

    output = format_turn_index(turns)

    assert "12345678-abcd"[:12] in output
    assert "05:10:11" in output
    assert "line1 line2" in output
    assert "[2 tools]" in output
