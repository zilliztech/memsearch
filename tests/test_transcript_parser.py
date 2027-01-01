from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from memsearch import transcript as tr
from memsearch.cli import cli


def _write(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_claude_format_extracts_tool_command_and_output(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "c.jsonl",
        [
            {"type": "user", "uuid": "u1", "message": {"content": "run the tests"}},
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "content": [
                        {"type": "text", "text": "Running them"},
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -x --ff tests/"}},
                    ]
                },
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "5 passed"}]},
            },
        ],
    )
    assert tr.detect_format(tr._load_jsonl(p)) == "claude"
    turns = tr.parse_transcript(p)
    assert [t.role for t in turns] == ["user", "assistant"]
    tc = turns[1].tools[0]
    assert tc.command == "pytest -x --ff tests/"  # full command, not truncated
    assert "5 passed" in tc.output


def test_codex_rollout_extracts_function_call(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "r.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "user_message", "message": "deploy to staging"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "call_id": "c1",
                    "arguments": json.dumps({"command": ["bash", "-lc", "make build-fast && kubectl apply -f k8s/"]}),
                },
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": "deployed"},
            },
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "done"}},
        ],
    )
    assert tr.detect_format(tr._load_jsonl(p)) == "codex"
    turns = tr.parse_transcript(p)
    tools = [tc for t in turns for tc in t.tools]
    assert "make build-fast && kubectl apply -f k8s/" in tools[0].command  # exact command recovered
    assert tools[0].output == "deployed"


def test_codex_response_messages_and_custom_tools(tmp_path: Path) -> None:
    """Current rollouts store dialogue in response items, not message events."""
    rows = [
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "host instructions"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "id": "user-1",
                "content": [
                    {"type": "input_text", "text": "check the release"},
                    {"type": "input_image", "image_url": "ignored"},
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal reasoning"}]},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c1",
                "input": 'await tools.exec_command({cmd: "memsearch --version"})',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c1",
                "output": [{"type": "text", "text": "memsearch, version 0.4.29"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "id": "assistant-1",
                "phase": "final_answer",
                "content": [
                    {"type": "output_text", "text": "Release verified."},
                    {"type": "output_text", "text": "The CLI is available."},
                ],
            },
        },
    ]
    p = _write(tmp_path / "current-codex.jsonl", rows)
    turns = tr.parse_transcript(p)
    assert [(t.role, t.uuid, t.text) for t in turns] == [
        ("user", "user-1", "check the release"),
        ("assistant", "assistant-1", "Release verified.\nThe CLI is available."),
    ]
    assert turns[1].tools == [
        tr.ToolCall("exec", 'await tools.exec_command({cmd: "memsearch --version"})', "memsearch, version 0.4.29")
    ]
    assert tr.select_turns(turns, "user-1", context=0) == [turns[0]]
    assert "internal reasoning" not in tr.format_turns(turns)


@pytest.mark.parametrize("reverse", [False, True])
def test_codex_dual_written_messages_are_not_repeated(tmp_path: Path, reverse: bool) -> None:
    rows = []
    for role, text in [("user", "release please"), ("assistant", "released")]:
        pair = [
            {
                "type": "event_msg",
                "payload": {
                    "type": "user_message" if role == "user" else "agent_message",
                    "id": role + "-1",
                    "message": text,
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": role,
                    "id": role + "-1",
                    "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                },
            },
        ]
        rows.extend(reversed(pair) if reverse else pair)
    turns = tr.parse_transcript(_write(tmp_path / "dual-codex.jsonl", rows))
    assert [(t.role, t.text) for t in turns] == [("user", "release please"), ("assistant", "released")]


@pytest.mark.parametrize("response_id", [None, "different-message"])
def test_codex_preserves_repeated_text_without_matching_ids(tmp_path: Path, response_id: str | None) -> None:
    rows = [
        {"type": "event_msg", "payload": {"type": "user_message", "id": "first-message", "message": "retry"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "id": response_id,
                "content": [{"type": "input_text", "text": "retry"}],
            },
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
        },
    ]
    turns = tr.parse_transcript(_write(tmp_path / "mixed-codex.jsonl", rows))
    assert [(t.role, t.text) for t in turns] == [("user", "retry"), ("user", "retry"), ("assistant", "done")]


def test_openclaw_format_extracts_tool_call(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "o.jsonl",
        [
            {"type": "message", "id": "m1", "message": {"role": "user", "content": [{"type": "text", "text": "lint"}]}},
            {
                "type": "message",
                "id": "m2",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "ok"},
                        {"type": "toolCall", "name": "bash", "input": {"command": "ruff check ."}},
                        {"type": "toolResult", "text": "clean"},
                    ],
                },
            },
        ],
    )
    assert tr.detect_format(tr._load_jsonl(p)) == "openclaw"
    turns = tr.parse_transcript(p)
    tc = turns[1].tools[0]
    assert tc.command == "ruff check ."
    assert tc.output == "clean"


def test_unknown_format_raises(tmp_path: Path) -> None:
    p = _write(tmp_path / "x.jsonl", [{"foo": "bar"}, {"baz": 1}])
    with pytest.raises(tr.UnknownTranscriptFormat):
        tr.parse_transcript(p)


def test_format_turns_includes_command(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "c.jsonl",
        [
            {"type": "user", "uuid": "u1", "message": {"content": "go"}},
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "uv run pytest"}}]
                },
            },
        ],
    )
    rendered = tr.format_turns(tr.parse_transcript(p))
    assert "uv run pytest" in rendered


def test_select_turns_by_id(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "c.jsonl",
        [
            {"type": "user", "uuid": "aaaa1111", "message": {"content": "one"}},
            {"type": "user", "uuid": "bbbb2222", "message": {"content": "two"}},
            {"type": "user", "uuid": "cccc3333", "message": {"content": "three"}},
        ],
    )
    turns = tr.parse_transcript(p)
    sel = tr.select_turns(turns, "bbbb2222", context=0)
    assert [t.text for t in sel] == ["two"]


def test_select_turns_rejects_reverse_prefix_and_prefers_exact() -> None:
    short_turns = [
        tr.Turn(role="user", uuid="1", text="first"),
        tr.Turn(role="assistant", uuid="2", text="reply 1"),
        tr.Turn(role="user", uuid="11", text="eleventh"),
    ]
    with pytest.raises(ValueError, match="Turn not found"):
        tr.select_turns(short_turns, "12", context=0)
    with pytest.raises(ValueError, match="Turn not found"):
        tr.select_turns(short_turns[1:], "1", context=0)

    uuid_turns = [
        tr.Turn(role="user", uuid="12345678-aaaa", text="collision"),
        tr.Turn(role="user", uuid="99999999-zzzz", text="other"),
    ]
    with pytest.raises(ValueError, match="Turn not found"):
        tr.select_turns(uuid_turns, "12345678-bbbb", context=0)
    assert tr.select_turns(uuid_turns, "12345678", context=0) == [uuid_turns[0]]

    with_exact = [
        *short_turns,
        tr.Turn(role="user", uuid="120", text="hundred-twenty"),
        tr.Turn(role="user", uuid="12", text="twelfth"),
    ]
    assert tr.select_turns(with_exact, "12", context=0) == [with_exact[4]]


def test_select_turns_keeps_unfiltered_and_idless_transcripts() -> None:
    turns = [tr.Turn(role="user", text="question"), tr.Turn(role="assistant", text="reply")]
    assert tr.select_turns(turns, "missing", context=0) == turns
    turns[0].uuid = "known"
    assert tr.select_turns(turns, None, context=0) == turns
    with pytest.raises(ValueError, match="Turn not found"):
        tr.select_turns(turns, "missing", context=0)


def test_select_turns_exact_id_wins_over_ambiguous_prefix() -> None:
    turns = [tr.Turn(role="user", uuid=uid) for uid in ("abcd-1", "abcd-2", "abcd")]
    assert tr.select_turns(turns, "abcd", context=0) == [turns[-1]]
    with pytest.raises(ValueError, match="longer"):
        tr.select_turns(turns[:-1], "abcd", context=0)


@pytest.mark.parametrize(("target", "error"), [("missing", "Turn not found"), ("abcd", "longer"), ("", "empty")])
@pytest.mark.parametrize("output_flags", [[], ["--json-output"]])
def test_transcript_cli_rejects_unresolved_turns(
    tmp_path: Path, target: str, error: str, output_flags: list[str]
) -> None:
    path = _write(
        tmp_path / "session.jsonl",
        [{"type": "user", "uuid": uid, "message": {"content": "unrelated text"}} for uid in ("abcd-1", "abcd-2")],
    )
    result = CliRunner().invoke(cli, ["transcript", str(path), "--turn", target, *output_flags])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert error in result.stderr
    assert "unrelated text" not in result.stderr


def test_tool_output_is_clipped(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "c.jsonl",
        [
            {"type": "user", "uuid": "u1", "message": {"content": "go"}},
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "x"}}]},
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Z" * 5000}]},
            },
        ],
    )
    turns = tr.parse_transcript(p)
    assert len(turns[1].tools[0].output) <= tr.MAX_OUTPUT_CHARS + 20  # clipped, not the full 5000


def test_render_is_capped(tmp_path: Path) -> None:
    rows = [{"type": "user", "uuid": f"u{i}", "message": {"content": "x" * 60}} for i in range(2000)]
    out = tr.format_turns(tr.parse_transcript(_write(tmp_path / "big.jsonl", rows)))
    assert len(out) <= tr.MAX_RENDER_CHARS + 80
    assert "truncated" in out


@pytest.mark.parametrize("turn_id", ["target-turn", "target"])
def test_transcript_cli_shows_requested_turn_after_long_context(tmp_path: Path, turn_id: str) -> None:
    command = "cat > seed.sql <<'EOF'\n" + "INSERT INTO prices VALUES (1);\n" * 500 + "EOF"
    p = _write(
        tmp_path / "c.jsonl",
        [
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]
                },
            },
            {"type": "assistant", "uuid": "a2", "message": {"content": [{"type": "text", "text": "Seeded."}]}},
            {"type": "user", "uuid": "target-turn", "message": {"content": "Which port does Redis use?"}},
            {"type": "assistant", "uuid": "a3", "message": {"content": [{"type": "text", "text": "Port 6390."}]}},
        ],
    )
    result = CliRunner().invoke(cli, ["transcript", str(p), "--turn", turn_id])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("…[earlier turns truncated]\n")
    assert "EOF\n\n### Assistant\nSeeded.\n\n### User\nWhich port does Redis use?" in result.output
    assert result.output.rstrip().endswith("Port 6390.")
    # Maintenance cuts command output at the same length, so the marker must fit too.
    assert len(result.output.strip()) <= tr.MAX_RENDER_CHARS


def test_render_cap_keeps_start_of_long_requested_turn() -> None:
    turns = [tr.Turn("user", "u1", "earlier"), tr.Turn("user", "u2", "START " + "x" * 20_000)]
    out = tr.format_turns(turns, "u2")
    assert out.startswith("…[earlier turns truncated]\n\n### User\nSTART x")
    assert out.endswith("…[transcript truncated]\n")
    assert len(out) <= tr.MAX_RENDER_CHARS + 80


def test_render_cap_keeps_transcript_start_without_ids() -> None:
    turns = [tr.Turn("user", text=f"message {i} " + "x" * 5000) for i in range(4)]
    assert tr.format_turns(turns, "u1") == tr.format_turns(turns)
    assert tr.format_turns(turns).startswith("### User\nmessage 0 ")


# --- Pi (pi-coding-agent) logs share the OpenClaw reader -------------------

_PI_HEADER = {
    "type": "session",
    "version": 3,
    "id": "0f3a1c2e-aaaa-bbbb-cccc-1234567890ab",
    "timestamp": "2026-12-03T06:20:00.000Z",
    "cwd": "/repo",
}


def _pi_message(entry_id: str, parent_id: str | None, message: dict, ts: str = "2026-12-03T06:21:00.000Z") -> dict:
    return {"type": "message", "id": entry_id, "parentId": parent_id, "timestamp": ts, "message": message}


def _pi_session(entries: list[dict], header: dict | None = None) -> list[dict]:
    return [header or dict(_PI_HEADER), *entries]


@pytest.mark.parametrize("version", [1, 2, 3])
def test_pi_session_header_uses_the_shared_openclaw_reader(tmp_path: Path, version: int) -> None:
    """A Pi header must not select a Pi-only parser: OpenClaw logs carry the
    same header, so both are read by the same shape-based reader."""
    p = _write(
        tmp_path / f"pi-v{version}.jsonl",
        _pi_session(
            [_pi_message("aaaaaaaa", None, {"role": "user", "content": "hi"})], dict(_PI_HEADER, version=version)
        ),
    )
    assert tr.detect_format(tr._load_jsonl(p)) == "openclaw"


def test_pi_extracts_text_tool_call_and_result(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "pi.jsonl",
        _pi_session(
            [
                _pi_message("u0a1b2c3", None, {"role": "user", "content": "why is the lock racy?"}),
                _pi_message(
                    "a1020304",
                    "u0a1b2c3",
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "internal reasoning"},
                            {"type": "text", "text": "Let me check the tests."},
                            {
                                "type": "toolCall",
                                "id": "call_1",
                                "name": "bash",
                                "arguments": {"command": "uv run python -m pytest tests/test_store.py -q"},
                            },
                        ],
                        "stopReason": "toolUse",
                    },
                ),
                _pi_message(
                    "t1020305",
                    "a1020304",
                    {
                        "role": "toolResult",
                        "toolCallId": "call_1",
                        "toolName": "bash",
                        "content": [{"type": "text", "text": "3 passed"}],
                        "isError": False,
                    },
                ),
                _pi_message(
                    "a2020304", "t1020305", {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}
                ),
            ]
        ),
    )
    turns = tr.parse_transcript(p)

    assert [t.role for t in turns] == ["user", "assistant", "assistant"]
    assert turns[0].text == "why is the lock racy?"
    assert turns[0].uuid == "u0a1b2c3"  # 8-char entry id, matches markdown anchors
    assert "internal reasoning" not in turns[1].text  # thinking blocks are skipped
    assert turns[1].text == "Let me check the tests."
    tool = turns[1].tools[0]
    assert tool.name == "bash"
    assert tool.command == "uv run python -m pytest tests/test_store.py -q"
    assert tool.output == "3 passed"  # back-filled from the separate toolResult entry
    assert turns[2].text == "Done."
    assert turns[2].tools == []


@pytest.mark.parametrize("field", ["arguments", "input", "parameters"])
def test_openclaw_and_pi_tool_argument_spellings(tmp_path: Path, field: str) -> None:
    """One reader: Pi's ``arguments`` and OpenClaw's ``input``/``parameters``
    all render to the same command, so neither field variant regresses."""
    p = _write(
        tmp_path / f"{field}.jsonl",
        [
            {"type": "message", "id": "u1", "message": {"role": "user", "content": "check"}},
            {
                "type": "message",
                "id": "a1",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "id": "c1", "name": "bash", field: {"command": "ls -la"}}],
                },
            },
        ],
    )
    assert tr.parse_transcript(p)[1].tools[0].command == "ls -la"


def test_openclaw_inline_tool_result_still_pairs(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "o.jsonl",
        [
            {"type": "message", "id": "u1", "message": {"role": "user", "content": "lint"}},
            {
                "type": "message",
                "id": "a1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "toolCall", "name": "bash", "input": {"command": "ruff check ."}},
                        {"type": "toolResult", "text": "clean"},
                    ],
                },
            },
        ],
    )
    tool = tr.parse_transcript(p)[1].tools[0]
    assert (tool.command, tool.output) == ("ruff check .", "clean")


def test_pi_skips_bookkeeping_entries(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "pi.jsonl",
        _pi_session(
            [
                _pi_message("u1", None, {"role": "user", "content": "start"}),
                {"type": "model_change", "id": "m1", "parentId": "u1", "provider": "anthropic", "modelId": "x"},
                {"type": "thinking_level_change", "id": "m2", "parentId": "m1", "thinkingLevel": "high"},
                {"type": "custom", "id": "m3", "parentId": "m2", "customType": "note", "data": {}},
                {
                    "type": "custom_message",
                    "id": "m4",
                    "parentId": "m3",
                    "customType": "ctx",
                    "content": "injected",
                    "display": False,
                },
                {
                    "type": "compaction",
                    "id": "m5",
                    "parentId": "m4",
                    "summary": "earlier turns summarized",
                    "firstKeptEntryId": "u1",
                    "tokensBefore": 1000,
                },
                _pi_message("a1", "m5", {"role": "assistant", "content": [{"type": "text", "text": "answer"}]}),
                {"type": "label", "id": "m6", "parentId": "a1", "targetId": "a1", "label": "checkpoint"},
            ]
        ),
    )
    turns = tr.parse_transcript(p)

    assert [t.role for t in turns] == ["user", "assistant"]
    assert turns[1].text == "answer"


def test_pi_keeps_history_in_file_order_after_rewind(tmp_path: Path) -> None:
    """Rewound branches stay readable: an anchor written before the rewind can
    still resolve to its own turn instead of the live branch's lookalike."""
    p = _write(
        tmp_path / "pi.jsonl",
        _pi_session(
            [
                _pi_message("u1aaaaaa", None, {"role": "user", "content": "first question"}),
                _pi_message(
                    "a1aaaaaa", "u1aaaaaa", {"role": "assistant", "content": [{"type": "text", "text": "first answer"}]}
                ),
                _pi_message("u2aaaaaa", "a1aaaaaa", {"role": "user", "content": "abandoned question"}),
                _pi_message(
                    "a2aaaaaa",
                    "u2aaaaaa",
                    {"role": "assistant", "content": [{"type": "text", "text": "abandoned answer"}]},
                ),
                _pi_message("u3aaaaaa", "a1aaaaaa", {"role": "user", "content": "second question"}),
                _pi_message(
                    "a3aaaaaa",
                    "u3aaaaaa",
                    {"role": "assistant", "content": [{"type": "text", "text": "second answer"}]},
                ),
            ]
        ),
    )
    turns = tr.parse_transcript(p)

    assert [t.text for t in turns if t.role == "user"] == [
        "first question",
        "abandoned question",
        "second question",
    ]
    historical = tr.select_turns(turns, "a2aaaaaa", context=0)
    assert [t.text for t in historical] == ["abandoned answer"]


def test_pi_turn_selection_matches_short_id_prefix(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "pi.jsonl",
        _pi_session(
            [
                _pi_message(
                    "11112222-3333-4444-5555-666677778888", None, {"role": "user", "content": "target question"}
                ),
                _pi_message(
                    "99998888",
                    "11112222-3333-4444-5555-666677778888",
                    {"role": "assistant", "content": [{"type": "text", "text": "target answer"}]},
                ),
            ]
        ),
    )
    turns = tr.parse_transcript(p)
    selected = tr.select_turns(turns, "11112222", context=0)

    assert selected
    assert "target question" in tr.format_turns(selected)
