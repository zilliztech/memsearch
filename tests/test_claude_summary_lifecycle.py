"""Acceptance cases for #798, using the plugin manifest and a recording summarizer."""

import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.test_claude_hooks import _write_executable

PLUGIN = Path("plugins/claude-code").resolve()
HOOKS = json.loads((PLUGIN / ".claude-plugin/hooks.json").read_text())["hooks"]

COMPACTION_MESSAGES = {
    "compact-stdout": {"message": {"content": "<local-command-stdout>Compacted</local-command-stdout>"}},
    "compact-command": {"message": {"content": [{"type": "text", "text": "<command-name>/compact</command-name>"}]}},
    "compact-summary": {"isCompactSummary": True, "message": {"content": "Summary of the previous conversation."}},
}


@pytest.mark.skipif(os.name != "posix", reason="uses the plugin's POSIX command launcher")
@pytest.mark.parametrize(
    ("mode", "boundary", "expected"),
    [
        ("turn", "end", [[1], [2], [3]]),
        ("session", "end", [[1, 2, 3]]),
        ("session", "compact", [[1, 2], [3]]),
        ("session", "overlap", [[1, 2, 3]]),
        ("session", "late-stop", [[1, 2, 3]]),
        ("session", "retry", [[1, 2], [1, 2, 3]]),
        ("session", "enable-late", [[2, 3]]),
        ("session", "disabled", []),
        ("session", "provider", [[1, 2, 3]]),
        *(("session", boundary, [[1]]) for boundary in COMPACTION_MESSAGES),
    ],
)
def test_summary_batches_preserve_each_turn(tmp_path, mode, boundary, expected):
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "memsearch",
        """#!/bin/sh
case "$1:$2:$3" in
  config:get:embedding.provider) echo onnx ;;
  config:get:plugins.claude-code.summarize.enabled) echo "$TEST_ENABLED" ;;
  config:get:plugins.claude-code.summarize.mode) echo "$TEST_MODE" ;;
  config:get:plugins.claude-code.summarize.provider) echo "$TEST_PROVIDER" ;;
  summarize:--plugin:claude-code) exec recorder ;;
esac
exit 0
""",
    )
    _write_executable(
        bin_dir / "recorder",
        """#!/usr/bin/env python3
import json, os, re, sys
if sys.argv[1:2] == ["--help"]:
    print("Usage: claude")
    sys.exit()

turns = [int(n) for n in re.findall(r"fixture-answer-(\\d+)", sys.stdin.read())]
with open(os.environ["CALL_LOG"], "a") as log:
    print(json.dumps(turns), file=log)
from pathlib import Path
failure_switch = Path(os.environ["CALL_LOG"]).with_name("fail-once")
if failure_switch.exists():
    failure_switch.unlink()
    sys.exit(1)
print("- Captured synthetic evidence.")
""",
    )
    native = '#!/bin/sh\n[ "$TEST_PROVIDER" = native ] || exit 1\nexec recorder "$@"\n'
    _write_executable(bin_dir / "claude", native)
    transcript = tmp_path / "sample.jsonl"
    transcript.write_text(json.dumps({"type": "system", "message": {"content": "start"}}) + "\n")
    calls = tmp_path / "calls.jsonl"
    calls.touch()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(PLUGIN),
        "CLAUDE_PROJECT_DIR": str(tmp_path),
        "MEMSEARCH_DIR": str(tmp_path / ".memsearch"),
        "CALL_LOG": str(calls),
        "TEST_MODE": mode,
        "TEST_PROVIDER": "fixture" if boundary == "provider" else "native",
        "TEST_ENABLED": "false" if boundary == "disabled" else "true",
    }

    def fire(event):
        payload = {
            "hook_event_name": event,
            "session_id": "sample",
            "transcript_path": str(transcript),
            "cwd": str(tmp_path),
        }
        for group in HOOKS.get(event, []):
            for hook in group["hooks"]:
                subprocess.run(
                    ["bash", "-c", hook["command"]],
                    cwd=tmp_path,
                    env=env,
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=15,
                )

    def batches():
        return [json.loads(line) for line in calls.read_text().splitlines()]

    for index in (1, 2, 3):
        with transcript.open("a") as stream:
            print(
                json.dumps(
                    {"type": "user", "uuid": f"turn-{index}", "message": {"content": f"fixture question {index}"}}
                ),
                file=stream,
            )
            print(
                json.dumps(
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": f"fixture-answer-{index}"}]}}
                ),
                file=stream,
            )
        if boundary == "enable-late":
            env["TEST_ENABLED"] = "false" if index == 1 else "true"
        if boundary != "late-stop" or index != 3:
            fire("Stop")
        if index == 1 and mode == "session":
            assert not batches()
            if env["TEST_ENABLED"] == "true":
                assert any("turn:turn-1 " in path.read_text() for path in (tmp_path / ".memsearch/memory").glob("*.md"))
        if boundary == "retry" and index == 2:
            (tmp_path / "fail-once").touch()
        if boundary in ("retry", "compact") and index == 2:
            fire("PreCompact")
        if boundary in COMPACTION_MESSAGES:
            fire("PreCompact")
            with transcript.open("a") as stream:
                entry = {"type": "user", "uuid": "host-compaction", **COMPACTION_MESSAGES[boundary]}
                print(json.dumps(entry), file=stream)
            break  # The user exits immediately after /compact, without sending another message.

    if boundary == "overlap":
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(fire, ["PreCompact", "SessionEnd"]))
    else:
        fire("SessionEnd")
    if mode == "session":
        fire("SessionEnd")  # A repeated boundary must not summarize a turn twice.
    deadline = time.monotonic() + 3
    while len(batches()) < len(expected) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert batches() == expected  # SessionEnd itself must deliver the pending batch.
    if mode == "session":
        # A foreground duplicate waits for any detached worker and returns only when
        # the successful summary has reached the journal.
        fire("PreCompact")
    assert batches() == expected
    journals = sorted((tmp_path / ".memsearch/memory").glob("*.md"))
    text = "\n".join(journal.read_text() for journal in journals)
    expected_turns = {f"turn-{n}" for batch in expected for n in batch}
    assert set(re.findall(r"<!-- session:sample turn:(turn-\d+) ", text)) == expected_turns
    assert text.count("- Captured synthetic evidence.") == len(expected) - (boundary == "retry")
    assert "turn:host-compaction " not in text
    assert "fixture-answer-" not in text
