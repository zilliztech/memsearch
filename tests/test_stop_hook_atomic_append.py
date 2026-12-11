from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_claude_hooks import _write_claude_transcript

SCRIPT = Path("plugins/codex/hooks/stop.sh")


def _write_executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _bash_exe() -> str:
    # On Windows, bare `bash` is often the WSL stub (no /bin/bash). Prefer Git Bash.
    if os.name == "nt":
        git_bash = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        if git_bash.exists():
            return str(git_bash)
    return shutil.which("bash") or "bash"


def _git_bin_dirs() -> list[str]:
    if os.name != "nt":
        return []
    root = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git"
    return [str(root / "bin"), str(root / "usr" / "bin")]


def _bash_path(path: Path | str) -> str:
    text = str(path)
    if os.name == "nt" and len(text) >= 2 and text[1] == ":":
        return "/" + text[0].lower() + text[2:].replace("\\", "/")
    return text


def _write_work(
    path: Path,
    *,
    memory_file: Path,
    now: str,
    session_id: str,
    user_question: str,
    last_msg: str,
) -> None:
    path.write_text(
        json.dumps(
            {
                "now": now,
                "memory_file": _bash_path(memory_file),
                "session_id": session_id,
                "transcript_path": f"/tmp/{session_id}.jsonl",
                "content": "content",
                "user_question": user_question,
                "last_msg": last_msg,
            }
        ),
        encoding="utf-8",
    )


def _env(tmp_path: Path) -> dict[str, str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    for name in ("codex", "memsearch"):
        fake = fake_bin / name
        if not fake.exists():
            _write_executable(fake, "#!/usr/bin/env bash\nexit 0\n")
    # Git Bash on Windows often lacks a working `python3`; hooks call python3 for JSON.
    if os.name == "nt":
        shim = fake_bin / "python3"
        _write_executable(shim, f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n')
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    path_parts = [str(fake_bin), *_git_bin_dirs(), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    if os.name == "nt":
        path_parts.append(str(Path(sys.executable).parent))
    return {
        **os.environ,
        "HOME": _bash_path(home),
        "MEMSEARCH_PROJECT_DIR": _bash_path(tmp_path),
        "MEMSEARCH_SKIP_HOOK_STDIN": "1",
        "PATH": os.pathsep.join(path_parts),
    }


def _block_for_session(lines: list[str], session_id: str) -> list[str]:
    marker = f"session:{session_id}"
    for index, line in enumerate(lines):
        if marker in line:
            start = index
            while start > 0 and not lines[start].startswith("### "):
                start -= 1
            end = index + 1
            while end < len(lines) and not lines[end].startswith("### ") and not lines[end].startswith("<!-- session:"):
                end += 1
            return lines[start:end]
    raise AssertionError(f"session marker not found: {session_id}")


def test_codex_stop_worker_writes_entry_as_contiguous_block(tmp_path: Path) -> None:
    memory_dir = tmp_path / ".memsearch" / "memory"
    memory_dir.mkdir(parents=True)
    memory_file = memory_dir / "2026-09-10.md"
    env = _env(tmp_path)

    for now, session_id, question, msg in (
        ("10:00", "session-alpha", "alpha question?", "alpha summary line"),
        ("10:00", "session-beta", "beta question?", "beta summary line"),
    ):
        work_file = tmp_path / f"work-{session_id}.json"
        _write_work(
            work_file,
            memory_file=memory_file,
            now=now,
            session_id=session_id,
            user_question=question,
            last_msg=msg,
        )
        subprocess.run([_bash_exe(), str(SCRIPT), "--worker", str(work_file)], check=True, env=env)

    lines = [line for line in memory_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    for session_id, msg in (
        ("session-alpha", "alpha summary line"),
        ("session-beta", "beta summary line"),
    ):
        block = _block_for_session(lines, session_id)
        assert block[0].startswith("### ")
        assert f"session:{session_id}" in block[1]
        assert msg in "\n".join(block)
        assert block.index(block[1]) == 1


def _interleaving_env(env: dict[str, str], memory_file: Path) -> dict[str, str]:
    # Exported bash functions shadow the echo/printf builtins inside the hook.
    # After every call, a foreign line lands in the memory file, the way a
    # concurrent session's append would between two separate writes.
    intrude = '{ builtin %s "$@"; [ -e "$SEAM_FILE" ] && builtin echo SEAM >> "$SEAM_FILE"; return 0; }'
    return {
        **env,
        "SEAM_FILE": _bash_path(memory_file),
        "BASH_FUNC_echo%%": "() " + intrude % "echo",
        "BASH_FUNC_printf%%": "() " + intrude % "printf",
    }


def _entry_lines(memory_file: Path, marker: str) -> list[str]:
    lines = memory_file.read_text(encoding="utf-8").splitlines()
    anchor = next(i for i, line in enumerate(lines) if marker in line)
    start = max(i for i in range(anchor) if lines[i].startswith("### "))
    end = next((i for i in range(anchor, len(lines)) if not lines[i].strip()), len(lines))
    return lines[start:end]


def test_codex_stop_worker_entry_survives_interleaving_appender(tmp_path: Path) -> None:
    memory_dir = tmp_path / ".memsearch" / "memory"
    memory_dir.mkdir(parents=True)
    memory_file = memory_dir / "2026-09-10.md"
    work_file = tmp_path / "work.json"
    _write_work(
        work_file,
        memory_file=memory_file,
        now="11:22",
        session_id="session-seam",
        user_question="q?",
        last_msg="seam summary line",
    )
    env = _interleaving_env(_env(tmp_path), memory_file)

    subprocess.run([_bash_exe(), str(SCRIPT), "--worker", str(work_file)], check=True, env=env)

    entry = _entry_lines(memory_file, "session:session-seam")
    assert "SEAM" not in entry
    assert entry[0] == "### 11:22"
    assert "seam summary line" in "\n".join(entry)


@pytest.mark.skipif(os.name == "nt", reason="backslashes in this POSIX filename exercise literal path preservation")
def test_claude_stop_hook_entry_survives_interleaving_appender(tmp_path: Path) -> None:
    home = tmp_path / "home"
    fake_bin = tmp_path / "bin"
    memsearch_dir = tmp_path / ".memsearch"
    transcript = tmp_path / "C:\\Users\\me\\t.jsonl"
    home.mkdir()
    fake_bin.mkdir()
    _write_claude_transcript(transcript, turn_uuid="turn-seam")
    _write_executable(fake_bin / "memsearch", "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(
        fake_bin / "claude",
        '#!/usr/bin/env bash\n[ "${1:-}" = "--help" ] && exit 0\nbuiltin echo "- Captured a session summary."\n',
    )
    _write_executable(
        fake_bin / "date",
        '#!/usr/bin/env bash\ncase "${1:-}" in\n  +%Y-%m-%d) builtin echo 2026-07-23 ;;\n'
        '  +%H:%M) builtin echo 12:34 ;;\n  *) /bin/date "$@" ;;\nesac\n',
    )
    memory_file = memsearch_dir / "memory" / "2026-07-23.md"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "CLAUDE_PLUGIN_ROOT": str(Path("plugins/claude-code").resolve()),
        "CLAUDE_PROJECT_DIR": str(tmp_path),
        "MEMSEARCH_DIR": str(memsearch_dir),
    }

    subprocess.run(
        ["bash", "plugins/claude-code/hooks/stop.sh"],
        input=json.dumps({"transcript_path": str(transcript)}),
        capture_output=True,
        text=True,
        env=_interleaving_env(env, memory_file),
        check=True,
    )

    entry = _entry_lines(memory_file, "session:")
    assert "SEAM" not in entry
    assert entry[0] == "### 12:34"
    assert f"transcript:{transcript} -->" in entry[1]
    assert entry[2] == "- Captured a session summary."


@pytest.mark.parametrize("padding", [32, 8192, 262144])
def test_concurrent_hooks_keep_complete_entries(tmp_path: Path, padding: int) -> None:
    """Run actual CC, WorkBuddy and Codex hooks with synchronized summaries."""
    env = _env(tmp_path)
    bindir = tmp_path / "bin"
    state = tmp_path / "shared memory"
    memory_dir = state / "memory"
    memory_dir.mkdir(parents=True)
    memory_file = memory_dir / "2026-12-11.md"
    memory_file.write_bytes(b"# Existing memory\n\n")
    release = tmp_path / "release"
    summarizer = """#!/usr/bin/env bash
[ "${1:-}" = "--help" ] && exit 0
: > "$TEST_READY"
for ((i=0; i<6000; i++)); do
  [ -f "$TEST_RELEASE" ] && exec cat "$TEST_SUMMARY"
  sleep 0.01
done
exit 1
"""
    for name in ("claude", "codex", "summary"):
        _write_executable(bindir / name, summarizer)
    _write_executable(
        bindir / "memsearch",
        """#!/usr/bin/env bash
case "$1 $2" in
  'config get') case "$3" in
    embedding.provider) echo onnx ;;
    plugins.workbuddy.summarize.provider) echo test ;;
  esac ;;
  'transcript '*) echo '{"turn":"turn-test","text":"[User]: record this"}' ;;
  'summarize '*) exec summary ;;
esac
exit 0
""",
    )
    # A function also takes precedence over date.exe in Git Bash on Windows.
    env["BASH_FUNC_date%%"] = (
        '() { case "${1:-}" in +%Y-%m-%d) builtin echo 2026-12-11 ;; '
        '+%H:%M) builtin echo 12:34 ;; *) command date "$@" ;; esac; }'
    )
    env.update(
        MEMSEARCH_DIR=_bash_path(state),
        CLAUDE_PROJECT_DIR=_bash_path(tmp_path),
        CODEBUDDY_PROJECT_DIR=_bash_path(tmp_path),
        TEST_RELEASE=_bash_path(release),
    )
    processes = []
    expected = []
    ready_paths = []
    try:
        for index in range(12):
            platform = ("claude-code", "codex", "workbuddy")[index % 3]
            session = f"session-{index:02d}"
            transcript = tmp_path / f"{session}.jsonl"
            _write_claude_transcript(transcript, turn_uuid="turn-test")
            summary = f"- BEGIN {session} 中文 café \\t \\n %s\n- " + (f"{index:02d}" * padding)
            summary += f"\n- END {session}"
            summary_path = tmp_path / f"summary-{index}.txt"
            summary_path.write_text(summary, encoding="utf-8", newline="\n")
            ready = tmp_path / f"ready-{index}"
            ready_paths.append(ready)
            child_env = {**env, "TEST_READY": _bash_path(ready), "TEST_SUMMARY": _bash_path(summary_path)}
            if platform == "codex":
                work = tmp_path / f"work-{index}.json"
                _write_work(
                    work,
                    memory_file=memory_file,
                    now="12:34",
                    session_id=session,
                    user_question="question",
                    last_msg="answer",
                )
                cmd = [_bash_exe(), str(SCRIPT), "--worker", _bash_path(work)]
                anchor = f"<!-- session:{session} rollout:/tmp/{session}.jsonl -->"
                stdin = ""
            else:
                cmd = [_bash_exe(), "plugins/claude-code/hooks/stop.sh"]
                if platform == "workbuddy":
                    cmd.append("workbuddy")
                anchor = f"<!-- session:{session} turn:turn-test transcript:{_bash_path(transcript)} -->"
                stdin = json.dumps({"cwd": _bash_path(tmp_path), "transcript_path": _bash_path(transcript)})
            expected.append(f"### 12:34\n{anchor}\n{summary}\n\n".encode())
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                text=True,
                encoding="utf-8",
            )
            processes.append(process)
            process.stdin.write(stdin)
            process.stdin.close()
            process.stdin = None

        deadline = time.monotonic() + 60
        while not all(path.exists() for path in ready_paths) and time.monotonic() < deadline:
            if any(process.poll() is not None for process in processes):
                break
            time.sleep(0.02)
        assert all(path.exists() for path in ready_paths), "a hook did not reach the summary barrier"
        release.touch()
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            assert process.returncode == 0, (stdout, stderr)
    finally:
        release.touch()
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)

    content = memory_file.read_bytes()
    assert content.startswith(b"# Existing memory\n\n")
    assert content.count(b"<!-- session:") == len(expected)
    assert content.count(b"### 12:34\n") == len(expected)
    for entry in expected:
        assert content.count(entry) == 1, "a heading, anchor, or summary was split, overwritten, or duplicated"
