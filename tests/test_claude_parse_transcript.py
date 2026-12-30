from __future__ import annotations

import json
import subprocess
from pathlib import Path

SCRIPT = Path("plugins/claude-code/hooks/parse-transcript.sh")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def _run_parse(path: Path) -> str:
    result = subprocess.run(
        ["bash", str(SCRIPT), str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _run_for_stop(path: Path, event: dict) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), str(path), "--for-stop"],
        input=json.dumps(event),
        check=True,
        capture_output=True,
        text=True,
    )


def test_claude_parse_transcript_omits_successful_tool_output_content(tmp_path: Path) -> None:
    transcript = tmp_path / "claude.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "uuid": "u1", "message": {"content": "Check the current version"}},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Bash", "input": {"command": "tail memory.md"}},
                        {"type": "text", "text": "Checking"},
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "content": "stale fact from old journal: memsearch 0.4.4",
                        }
                    ]
                },
            },
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Current version is 0.4.5."}]},
            },
        ],
    )

    output = _run_parse(transcript)

    assert "[User]: Check the current version" in output
    assert "[Claude Code calls tool]" not in output
    assert "[Tool output]" not in output
    assert "stale fact" not in output
    assert "0.4.4" not in output
    assert "Current version is 0.4.5." in output


def test_claude_parse_transcript_omits_tool_error_content(tmp_path: Path) -> None:
    transcript = tmp_path / "claude-error.jsonl"
    error_text = "prefix " + ("x" * 1200) + " final traceback marker"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "uuid": "u1", "message": {"content": "Debug the failure"}},
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "is_error": True,
                            "content": error_text,
                        }
                    ]
                },
            },
        ],
    )

    output = _run_parse(transcript)

    assert "[Tool error]" not in output
    assert "final traceback marker" not in output
    assert "prefix " not in output


def test_claude_parse_transcript_for_stop_task_notification_turn(tmp_path: Path) -> None:
    transcript = tmp_path / "task-notification.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "uuid": "u1", "promptId": "p1", "message": {"role": "user", "content": "QUESTION-ONE"}},
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "ANSWER-ONE"}]},
            },
            {
                "type": "user",
                "uuid": "u2",
                "promptId": "p2",
                "message": {
                    "role": "user",
                    "content": "<task-notification>\n<task-id>t1</task-id>\n<status>completed</status>\n</task-notification>",
                },
            },
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "REPORT-ON-THE-TASK"}]},
            },
        ],
    )

    result = _run_for_stop(transcript, {"prompt_id": "p2", "last_assistant_message": "REPORT-ON-THE-TASK"})
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["turn"] == "u2"
    assert "[User]: (no typed prompt: a background task finished)" in payload["text"]
    assert "[Claude Code]: REPORT-ON-THE-TASK" in payload["text"]
    assert "<task-notification>" not in payload["text"]
    assert "QUESTION-ONE" not in payload["text"]
    assert "ANSWER-ONE" not in payload["text"]

    # Earlier typed turn remains intact and does not absorb the task notification reply.
    first = _run_for_stop(transcript, {"prompt_id": "p1", "last_assistant_message": "ANSWER-ONE"})
    assert first.stderr == ""
    first_payload = json.loads(first.stdout)
    assert first_payload["turn"] == "u1"
    assert first_payload["text"] == (
        "=== Transcript of a conversation between User and Claude Code ===\n"
        "[User]: QUESTION-ONE\n"
        "[Claude Code]: ANSWER-ONE"
    )

    # Standalone mode still returns the last typed user turn.
    standalone = _run_parse(transcript)
    assert "[User]: QUESTION-ONE" in standalone
    assert "REPORT-ON-THE-TASK" not in standalone


def test_claude_parse_transcript_for_stop_is_meta_turn(tmp_path: Path) -> None:
    transcript = tmp_path / "is-meta.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "uuid": "u1", "promptId": "p1", "message": {"role": "user", "content": "QUESTION-ONE"}},
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "ANSWER-ONE"}]},
            },
            {
                "type": "user",
                "uuid": "u2",
                "promptId": "p2",
                "isMeta": True,
                "message": {"role": "user", "content": "Another Claude session sent a message: please check the build"},
            },
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "REPLY-TO-THE-MESSAGE"}]},
            },
        ],
    )

    result = _run_for_stop(transcript, {"prompt_id": "p2", "last_assistant_message": "REPLY-TO-THE-MESSAGE"})
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["turn"] == "u2"
    assert "[User]: (no typed prompt: an injected message arrived)" in payload["text"]
    assert "[Claude Code]: REPLY-TO-THE-MESSAGE" in payload["text"]
    assert "please check the build" not in payload["text"]
    assert "QUESTION-ONE" not in payload["text"]

    # Earlier typed turn does not absorb the reply to the later isMeta prompt.
    first = _run_for_stop(transcript, {"prompt_id": "p1", "last_assistant_message": "ANSWER-ONE"})
    assert first.stderr == ""
    first_payload = json.loads(first.stdout)
    assert first_payload["turn"] == "u1"
    assert "REPLY-TO-THE-MESSAGE" not in first_payload["text"]
    assert "[Claude Code]: ANSWER-ONE" in first_payload["text"]


def test_claude_parse_transcript_for_stop_synthetic_turn_write_lag(tmp_path: Path) -> None:
    transcript = tmp_path / "lag-synthetic.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "uuid": "u1", "promptId": "p1", "message": {"role": "user", "content": "QUESTION-ONE"}},
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "ANSWER-ONE"}]},
            },
            {
                "type": "user",
                "uuid": "u2",
                "promptId": "p2",
                "message": {"role": "user", "content": "<task-notification>done</task-notification>"},
            },
        ],
    )

    result = _run_for_stop(transcript, {"prompt_id": "p2", "last_assistant_message": "LAGGED-REPORT"})
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["turn"] == "u2"
    assert "[User]: (no typed prompt: a background task finished)" in payload["text"]
    assert "[Claude Code]: LAGGED-REPORT" in payload["text"]


def test_claude_parse_transcript_for_stop_preserves_replies_across_same_prompt_id_records(tmp_path: Path) -> None:
    transcript = tmp_path / "compaction.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "uuid": "u1", "promptId": "p1", "message": {"role": "user", "content": "QUESTION-ONE"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Note one."}]}},
            {
                "type": "user",
                "uuid": "u2",
                "promptId": "p1",
                "isCompactSummary": True,
                "message": {
                    "role": "user",
                    "content": "This session is being continued from a previous conversation that ran out of context.",
                },
            },
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Note two."}]}},
            {
                "type": "user",
                "uuid": "u3",
                "promptId": "p1",
                "message": {"role": "user", "content": "<bash-stdout>build ok</bash-stdout>"},
            },
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Note three."}]},
            },
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "FINAL-ANSWER"}]},
            },
        ],
    )

    result = _run_for_stop(transcript, {"prompt_id": "p1", "last_assistant_message": "FINAL-ANSWER"})
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["turn"] == "u1"
    assert payload["text"] == (
        "=== Transcript of a conversation between User and Claude Code ===\n"
        "[User]: QUESTION-ONE\n"
        "[Claude Code]: Note one.\n"
        "[Claude Code]: Note two.\n"
        "[Claude Code]: Note three.\n"
        "[Claude Code]: FINAL-ANSWER"
    )
