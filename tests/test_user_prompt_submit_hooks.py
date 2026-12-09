from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

CAPABILITY_MARKER = "[memsearch] Recall available if needed"
HOOKS = {
    "claude-code": Path("plugins/claude-code/hooks/user-prompt-submit.sh"),
    "codex": Path("plugins/codex/hooks/user-prompt-submit.sh"),
}


def _write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def _run_hook(
    tmp_path: Path,
    platform: str,
    prompt: str,
    *,
    with_memsearch: bool,
    session_id: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[bytes], Path]:
    case_dir = tmp_path / platform
    home = case_dir / "home"
    fake_bin = case_dir / "bin"
    project = case_dir / "project"
    call_log = case_dir / "memsearch-calls.txt"
    home.mkdir(parents=True, exist_ok=True)
    fake_bin.mkdir(exist_ok=True)
    project.mkdir(exist_ok=True)

    if with_memsearch:
        _write_executable(
            fake_bin / "memsearch",
            '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$MEMSEARCH_TEST_CALL_LOG"\nexit 0\n',
        )

    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "CLAUDE_PROJECT_DIR": str(project),
        "MEMSEARCH_PROJECT_DIR": str(project),
        "MEMSEARCH_DIR": "",
        "MEMSEARCH_TEST_CALL_LOG": str(call_log),
        **(extra_env or {}),
    }
    payload: dict[str, str] = {"prompt": prompt}
    if session_id is not None:
        payload["session_id"] = session_id
    result = subprocess.run(
        ["bash", str(HOOKS[platform].resolve())],
        cwd=project,
        input=json.dumps(payload).encode(),
        capture_output=True,
        env=env,
        check=False,
    )
    return result, call_log


@pytest.mark.parametrize("platform", HOOKS)
def test_user_prompt_submit_long_prompt_emits_capability_without_search(tmp_path: Path, platform: str) -> None:
    result, call_log = _run_hook(
        tmp_path,
        platform,
        "Explain the current project status without using memory.",
        with_memsearch=True,
    )

    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout.endswith(b"\n")
    expected = {"systemMessage": CAPABILITY_MARKER}
    if platform == "claude-code":
        project = (call_log.parent / "project").resolve()
        digest = hashlib.sha256(os.fsencode(project)).hexdigest()[:8]
        expected["hookSpecificOutput"] = {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": f"{CAPABILITY_MARKER}. For this project use --default-collection ms_project_{digest} for search and expand.",
        }
    assert json.loads(result.stdout) == expected
    assert not call_log.exists(), "The capability hook must not invoke memsearch search or any other CLI command"


@pytest.mark.parametrize("platform", HOOKS)
def test_user_prompt_submit_short_prompt_is_noop(tmp_path: Path, platform: str) -> None:
    result, call_log = _run_hook(tmp_path, platform, "2+2?", with_memsearch=True)

    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == b"{}\n"
    assert result.stdout[-1:] == b"\n"
    assert not call_log.exists()


@pytest.mark.parametrize("platform", HOOKS)
def test_user_prompt_submit_without_cli_is_noop(tmp_path: Path, platform: str) -> None:
    result, call_log = _run_hook(
        tmp_path,
        platform,
        "This prompt is long enough to reach the CLI availability gate.",
        with_memsearch=False,
    )

    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == b"{}\n"
    assert result.stdout[-1:] == b"\n"
    assert not call_log.exists()


def test_hint_off_suppresses_the_capability_hint(tmp_path: Path) -> None:
    result, call_log = _run_hook(
        tmp_path,
        "claude-code",
        "Explain the current project status without using memory.",
        with_memsearch=True,
        session_id="session-off",
        extra_env={"MEMSEARCH_HINT": "off"},
    )

    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == b"{}\n"
    assert not call_log.exists()


def test_hint_once_shows_only_on_the_first_prompt_of_a_session(tmp_path: Path) -> None:
    prompt = "Explain the current project status without using memory."
    first, _ = _run_hook(
        tmp_path,
        "claude-code",
        prompt,
        with_memsearch=True,
        session_id="session-once",
        extra_env={"MEMSEARCH_HINT": "once"},
    )
    second, _ = _run_hook(
        tmp_path,
        "claude-code",
        prompt,
        with_memsearch=True,
        session_id="session-once",
        extra_env={"MEMSEARCH_HINT": "once"},
    )

    assert first.returncode == 0, first.stderr.decode(errors="replace")
    assert CAPABILITY_MARKER in json.loads(first.stdout)["systemMessage"]
    assert second.returncode == 0, second.stderr.decode(errors="replace")
    assert second.stdout == b"{}\n"


def test_hint_once_is_isolated_between_sessions(tmp_path: Path) -> None:
    prompt = "Explain the current project status without using memory."
    for session_id in ("session-a", "session-b"):
        result, _ = _run_hook(
            tmp_path,
            "claude-code",
            prompt,
            with_memsearch=True,
            session_id=session_id,
            extra_env={"MEMSEARCH_HINT": "once"},
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert CAPABILITY_MARKER in json.loads(result.stdout)["systemMessage"]


def test_hint_unknown_mode_keeps_showing_the_hint(tmp_path: Path) -> None:
    prompt = "Explain the current project status without using memory."
    for _ in range(2):
        result, _ = _run_hook(
            tmp_path,
            "claude-code",
            prompt,
            with_memsearch=True,
            session_id="session-unknown",
            extra_env={"MEMSEARCH_HINT": "sometimes"},
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert CAPABILITY_MARKER in json.loads(result.stdout)["systemMessage"]


def test_capability_marker_is_synchronized_across_direct_consumers() -> None:
    consumers = [
        Path("CLAUDE.md"),
        Path("plugins/claude-code/hooks/user-prompt-submit.sh"),
        Path("plugins/claude-code/skills/memory-recall/SKILL.md"),
        Path("plugins/claude-code/README.md"),
        Path("docs/platforms/claude-code/how-it-works.md"),
        Path("docs/platforms/claude-code/troubleshooting.md"),
        Path("plugins/codex/hooks/user-prompt-submit.sh"),
        Path("plugins/codex/skills/memory-recall/SKILL.md"),
        Path("plugins/codex/README.md"),
        Path("plugins/dsh/index.js"),
        Path("docs/platforms/codex/how-it-works.md"),
    ]

    for consumer in consumers:
        assert CAPABILITY_MARKER in consumer.read_text(encoding="utf-8"), consumer
