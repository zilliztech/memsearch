#!/usr/bin/env python3
"""Plugin-local runner for MemSearch maintenance tasks.

This script belongs to the plugin layer. It handles host-native agent
invocations, while the Python package provides shared config, due-state,
prompt, and API-provider logic.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

DEFAULT_NATIVE_MODELS = {
    "claude-code": "sonnet",
    "codex": "",
    "opencode": "",
    "openclaw": "",
    "dsh": "",  # dsh-headless uses the user's agent-default-model from settings.yaml
    "antigravity": "gemini-4-hydrogen-low",
    "pi": "",  # Pi maintenance reuses the user's configured/host default model
}
DSH_MAINTENANCE_TIMEOUT_SECONDS = 600
_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _kill_command_tree(process: subprocess.Popen) -> None:
    import psutil

    try:
        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        return
    # Keep the caller in its host's process group: the outer watchdog can
    # still terminate the entire runner tree if this inner cleanup fails.
    for child in [*reversed(children), parent]:
        with contextlib.suppress(psutil.NoSuchProcess):
            child.kill()


def resolve_executable(cmd: list[str], env: dict[str, str]) -> list[str]:
    """Resolve PATH launchers, including Windows npm .cmd/.bat shims."""
    executable = shutil.which(cmd[0], path=env.get("PATH"))
    return [executable or cmd[0], *cmd[1:]]


def run_command(cmd: list[str], *, env: dict[str, str], cwd: Path, timeout: int, input_text: str | None = None) -> str:
    # File-backed stdin avoids a blocking pipe write before communicate's
    # timeout starts on Windows, even if the CLI never reads its input.
    with contextlib.ExitStack() as stack:
        stdin = None
        if input_text is not None:
            stdin = stack.enter_context(tempfile.TemporaryFile(mode="w+b"))
            stdin.write(input_text.encode("utf-8"))
            stdin.seek(0)
        process = subprocess.Popen(
            resolve_executable(cmd, env),
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(cwd),
            creationflags=_CREATE_NO_WINDOW,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_command_tree(process)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                # An escaped descendant may retain a pipe. Closing a buffered
                # stream here can block on Windows' communicate reader thread;
                # reap the direct child without waiting indefinitely for EOF.
                process.wait(timeout=5)
            raise
    stdout = (stdout or "").strip()
    stderr = (stderr or "").strip()
    if process.returncode != 0:
        detail = "\n".join(part for part in (stdout, stderr) if part)
        if len(detail) > 2000:
            detail = detail[:1975] + "... [truncated]"
        command = " ".join(shlex.quote(_describe_arg(part)) for part in cmd)
        if len(command) > 300:
            command = command[:275] + "... [truncated]"
        message = f"Command failed ({process.returncode}): {command}"
        if detail:
            message = f"{message}\n{detail}"
        raise RuntimeError(message)
    return stdout or stderr


def _describe_arg(arg: str, limit: int = 120) -> str:
    if len(arg) <= limit:
        return arg
    return f"<arg:{len(arg)} chars>"


def split_command_line(command_line: str) -> list[str]:
    """Split a host-owned command line (``MEMSEARCH_PI_BIN``/``DSH_CLI``).

    These may name a launcher plus its script (``node /path/to/bin.js``) so the
    caller can bypass a version-manager shim. Windows keeps backslashes.
    """
    lexer = shlex.shlex(command_line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""  # Preserve Windows paths, including UNC paths.
    return list(lexer)


_CLAUDE_SAFE_MODE_ARGS: list[str] | None = None


# ---------------------------------------------------------------------------
# Reused headless sessions (memsearch#871)
# ---------------------------------------------------------------------------

HEADLESS_SESSIONS_FILE = "dsh-headless-sessions.json"
DEFAULT_HEADLESS_SESSION_MAX_TURNS = 50


def _headless_session_state_path(memsearch_dir) -> Path:
    """State file shared with the JS plugin (kind keys: summarize / maintenance)."""
    return Path(memsearch_dir) / HEADLESS_SESSIONS_FILE


def _read_headless_session(memsearch_dir, kind: str) -> tuple[str, int] | None:
    """Read one kind's `{sessionId, turns}` entry; None when absent or malformed."""
    try:
        entry = json.loads(_headless_session_state_path(memsearch_dir).read_text(encoding="utf-8")).get(kind)
    except (OSError, ValueError, AttributeError):
        return None  # missing file, corrupt JSON, or non-document root
    if not isinstance(entry, dict):
        return None
    session_id = entry.get("sessionId")
    turns = entry.get("turns")
    if not isinstance(session_id, str) or not session_id:
        return None
    if not isinstance(turns, int) or isinstance(turns, bool) or turns < 0:
        return None
    return session_id, turns


def _write_headless_session(memsearch_dir, kind: str, session_id: str, turns: int) -> bool:
    """Merge-write one kind's entry (tmp + rename, so readers never see a partial file)."""
    path = _headless_session_state_path(memsearch_dir)
    tmp: Path | None = None
    try:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        state["version"] = 1
        state[kind] = {"sessionId": session_id, "turns": turns}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        return False


def _dsh_headless_session_config(cfg) -> tuple[str, int]:
    """`[plugins.dsh]` maintenance session pin and rotation limit (defaults when unset)."""
    platform_cfg = getattr(getattr(cfg, "plugins", None), "dsh", None)
    pinned = str(getattr(platform_cfg, "maintenance_session_id", "") or "").strip()
    max_turns = getattr(platform_cfg, "maintenance_session_max_turns", DEFAULT_HEADLESS_SESSION_MAX_TURNS)
    if not isinstance(max_turns, int) or isinstance(max_turns, bool) or max_turns < 0:
        max_turns = DEFAULT_HEADLESS_SESSION_MAX_TURNS
    return pinned, max_turns


def _claim_dsh_headless_session(ctx, cfg) -> tuple[str, bool, Path | None, int]:
    """Resolve the `--session-id` for one maintenance job.

    Returns `(session_id, pinned, memsearch_dir, max_turns)`. A pinned
    `maintenance_session_id` is used verbatim (the user owns that session; no
    rotation and no state writes). Otherwise the plugin-managed id from the
    shared state file is reused until `maintenance_session_max_turns` uses,
    then rotated to a fresh id so context growth stays bounded.
    """
    pinned, max_turns = _dsh_headless_session_config(cfg)
    if pinned:
        return pinned, True, None, max_turns
    memsearch_dir = getattr(ctx, "memsearch_dir", None) or Path(ctx.project_dir) / ".memsearch"
    state = _read_headless_session(memsearch_dir, "maintenance")
    if state and (max_turns == 0 or state[1] < max_turns):
        return state[0], False, memsearch_dir, max_turns
    return str(uuid.uuid4()), False, memsearch_dir, max_turns


def _record_dsh_headless_session_use(session) -> None:
    """Count one completed job against its session (best-effort: an unwritable
    state file just degrades reuse to one session per turn until it becomes
    writable; the jobs themselves are unaffected)."""
    session_id, pinned, memsearch_dir, _max_turns = session
    if pinned or memsearch_dir is None:
        return
    state = _read_headless_session(memsearch_dir, "maintenance")
    turns = state[1] + 1 if state and state[0] == session_id else 1
    _write_headless_session(memsearch_dir, "maintenance", session_id, turns)


def claude_safe_mode_args() -> list[str]:
    """Return Claude args that suppress hooks when supported."""
    global _CLAUDE_SAFE_MODE_ARGS
    if _CLAUDE_SAFE_MODE_ARGS is not None:
        return _CLAUDE_SAFE_MODE_ARGS
    try:
        result = subprocess.run(
            resolve_executable(["claude", "--help"], dict(os.environ)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        _CLAUDE_SAFE_MODE_ARGS = []
    else:
        help_text = f"{result.stdout}\n{result.stderr}"
        _CLAUDE_SAFE_MODE_ARGS = ["--safe-mode"] if "--safe-mode" in help_text else []
    return _CLAUDE_SAFE_MODE_ARGS


def extract_task_json_output(output: str) -> str:
    """Extract the first maintenance JSON object from noisy host output."""
    for line in output.splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "action" in parsed:
            return json.dumps(parsed, ensure_ascii=False)
    return output


def _reexec(argv: list[str], env: dict[str, str]) -> None:
    """Windows exec launches a child; wait and propagate its actual exit status."""
    if os.name == "nt":
        # Suppress console allocation and keep the standard handles connected to the host.
        # GUI hosts may provide no usable stdout/stderr handles.
        streams = {}
        for name, stream in (("stdin", sys.stdin), ("stdout", sys.stdout), ("stderr", sys.stderr)):
            try:
                stream.fileno()
            except (AttributeError, OSError, ValueError):
                stream = subprocess.DEVNULL
            streams[name] = stream
        raise SystemExit(
            subprocess.run(
                argv,
                env=env,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
                **streams,
            ).returncode
        )
    os.execvpe(argv[0], argv, env)


class MemSearchPythonError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(
            "MemSearch is unavailable in the helper's Python environment. "
            "Set MEMSEARCH_PYTHON to the Python executable in the environment containing MemSearch, "
            "or install uv to enable the automatic fallback."
        )


def ensure_memsearch_importable(entrypoint: Path | None = None) -> None:
    entrypoint = entrypoint or Path(__file__).resolve()
    user_paths = [
        str(Path.home() / ".local" / "bin"),
        str(Path.home() / ".cargo" / "bin"),
        str(Path.home() / "bin"),
        "/usr/local/bin",
    ]
    existing_path = os.environ.get("PATH", "")
    path_parts = existing_path.split(os.pathsep) if existing_path else []
    for user_path in reversed(user_paths):
        if Path(user_path).is_dir() and user_path not in path_parts:
            path_parts.insert(0, user_path)
    os.environ["PATH"] = os.pathsep.join(path_parts)

    for parent in Path(__file__).resolve().parents:
        src_dir = parent / "src"
        if (src_dir / "memsearch").is_dir():
            sys.path.insert(0, str(src_dir))
            break

    try:
        import memsearch  # noqa: F401

        return
    except ModuleNotFoundError:
        pass

    if os.environ.get("MEMSEARCH_MAINTENANCE_UV_BOOTSTRAP") == "1":
        raise MemSearchPythonError

    env = {**os.environ, "MEMSEARCH_MAINTENANCE_UV_BOOTSTRAP": "1"}
    override = os.environ.get("MEMSEARCH_PYTHON", "").strip()
    if override:
        try:
            # Match the existing DSH setting: executable path, command line or JSON argv.
            command = (
                json.loads(override)
                if override.startswith("[")
                else ([override] if Path(override).is_file() else split_command_line(override))
            )
            if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
                raise ValueError("Invalid Python command")
            _reexec([*command, str(entrypoint), *sys.argv[1:]], env)
        except (OSError, ValueError):
            raise MemSearchPythonError from None

    memsearch_bin = shutil.which("memsearch")
    if memsearch_bin:
        with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
            with Path(memsearch_bin).open(encoding="utf-8", errors="ignore") as launcher:
                first_line = launcher.readline()
            if first_line.startswith("#!"):
                words = split_command_line(first_line[2:].strip())
                if words and Path(words[0]).name == "env":
                    words = words[1:]
                    if words[:1] == ["-S"]:
                        words = words[1:]
                if words and re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?", Path(words[0]).name):
                    _reexec([*words, str(entrypoint), *sys.argv[1:]], env)

    uv = shutil.which("uv")
    if not uv:
        raise MemSearchPythonError

    _reexec(
        [
            uv,
            "run",
            "--with",
            "memsearch[onnx]",
            "python",
            str(entrypoint),
            *sys.argv[1:],
        ],
        env,
    )


def apply_plugin_prompt_defaults(cfg) -> None:
    plugin_dir = Path(__file__).resolve().parent.parent
    prompts_dir = plugin_dir / "prompts"
    for task in ("project_review", "user_profile", "memory_to_skill"):
        if getattr(cfg.prompts, task, ""):
            continue
        prompt_file = prompts_dir / f"{task}.txt"
        if prompt_file.is_file():
            setattr(cfg.prompts, task, str(prompt_file))


def run_native_provider(ctx, prompt: str, cfg=None) -> str:
    model = ctx.task_config.model or DEFAULT_NATIVE_MODELS.get(ctx.platform, "")
    env = {**os.environ, "MEMSEARCH_NO_WATCH": "1"}

    if ctx.platform == "antigravity":
        # This branch is only used by the dedicated Antigravity bundle.
        from agy_maintenance import generate_task

        return generate_task(ctx, prompt)

    if ctx.platform == "claude-code":
        cmd = [
            "claude",
            "-p",
            *claude_safe_mode_args(),
            "--strict-mcp-config",
            "--no-session-persistence",
            "--no-chrome",
        ]
        # Skill distillation needs to read original transcripts for exact commands.
        # Open a narrow hole — Bash limited to the two read-only memsearch drill
        # commands — only for that task; other maintenance keeps all tools off.
        if getattr(ctx, "task", "") == "memory_to_skill":
            cmd += ["--tools", "Bash", "--allowed-tools", "Bash(memsearch transcript:*) Bash(memsearch expand:*)"]
        else:
            cmd += ["--tools", ""]
        if model:
            cmd += ["--model", model]
        cmd += [
            "--system-prompt",
            "You are a maintenance task runner. Output only the requested JSON object.",
        ]
        env["CLAUDECODE"] = ""
        env["MEMSEARCH_DISABLE"] = "1"
        # Journal prompts can exceed Windows command-line limits. Keep content
        # on stdin, where batch launchers cannot expand shell metacharacters.
        return run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120, input_text=prompt)

    if ctx.platform == "codex":
        with tempfile.NamedTemporaryFile(
            prefix="memsearch-codex-maintenance-", suffix=".txt", delete=False
        ) as output_file:
            output_path = Path(output_file.name)
        cmd = [
            "codex",
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "-c",
            "features.hooks=false",
            "-c",
            'model_reasoning_effort="medium"',
            "-o",
            str(output_path),
        ]
        profile = os.environ.get("MEMSEARCH_CODEX_PROFILE", "").strip()
        if profile:
            cmd += ["-p", profile]
        if model:
            cmd += ["-m", model]
        cmd.append("-")
        env["MEMSEARCH_IN_STOP_WORKER"] = "1"
        try:
            run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120, input_text=prompt)
            return output_path.read_text(encoding="utf-8", errors="replace").strip()
        finally:
            output_path.unlink(missing_ok=True)

    if ctx.platform == "openclaw":
        cmd = ["openclaw", "agent", "--local", "--session-id", "memsearch-maintenance"]
        if model:
            cmd += ["--model", model]
        cmd += ["-m", prompt]
        env["MEMSEARCH_DISABLE"] = "1"
        return extract_task_json_output(run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120))

    if ctx.platform == "opencode":
        raise RuntimeError("OpenCode native maintenance requires the running V2 plugin's generation callback.")

    if ctx.platform == "dsh":
        # One-shot DSH headless agent; the model is the user's DSH default
        # (agent-default-model in ~/.dsh/settings.yaml). The headless runner
        # prints the final assistant text to stdout; for maintenance the agent
        # is instructed to output only a JSON object, which we then extract.
        # DSH_CLI may be a full command line (e.g. `node /path/to/bin.js`).
        cli = os.environ.get("DSH_CLI", "dsh").strip()
        command = split_command_line(cli)
        if not command:
            raise ValueError("DSH_CLI must name an executable")
        # Reuse one dedicated session instead of spawning a new persisted
        # session per task (memsearch#871): a user-pinned id wins, otherwise a
        # plugin-managed id rotates after maintenance_session_max_turns uses.
        session_id, pinned, session_memsearch_dir, session_max_turns = _claim_dsh_headless_session(ctx, cfg)
        cmd = [*command, "--profile", "headless", "--session-id", session_id]
        if model:
            cmd += ["--patch", f"agent-default-model={{model:{model}}}"]
        env["MEMSEARCH_DSH_SUMMARIZE"] = "1"  # keep the plugin inert inside the sub-agent
        env["MEMSEARCH_DISABLE"] = "1"
        out = run_command(cmd, env=env, cwd=ctx.project_dir, timeout=DSH_MAINTENANCE_TIMEOUT_SECONDS, input_text=prompt)
        _record_dsh_headless_session_use((session_id, pinned, session_memsearch_dir, session_max_turns))
        return extract_task_json_output(out)

    if ctx.platform == "pi":
        # One-shot Pi agent. The extension passes the absolute invocation it
        # resolved (process.execPath + argv[1]) via MEMSEARCH_PI_BIN so a
        # version-manager shim on PATH cannot refuse to run; bare `pi` is the
        # fallback. -p/--no-session keeps the run out of `pi -r`, --no-tools
        # --no-skills --no-context-files keeps the task runner isolated, and
        # extensions stay enabled so custom/virtual providers still resolve.
        cli = os.environ.get("MEMSEARCH_PI_BIN", "").strip() or "pi"
        cmd = split_command_line(cli)
        if not cmd:
            raise ValueError("MEMSEARCH_PI_BIN must name an executable")
        cmd += ["-p", "--no-session", "--no-tools", "--no-skills", "--no-context-files"]
        if model:
            cmd += ["--model", model]
        cmd += [
            "--system-prompt",
            "You are a maintenance task runner. Output only the requested JSON object.",
            prompt,
        ]
        env["MEMSEARCH_DISABLE"] = "1"
        out = run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120)
        return extract_task_json_output(out)

    raise RuntimeError(f"Unsupported native maintenance platform {ctx.platform!r}")


def run_maintenance(platform, project_dir, memsearch_dir, cfg, *, native_runner=None, force=False):
    """Run shared maintenance with an optional host-owned stateless generator."""
    from memsearch.maintenance import run_due_tasks, run_task_llm

    apply_plugin_prompt_defaults(cfg)

    def llm_runner(ctx, prompt: str) -> str:
        provider_name = (ctx.task_config.provider or "native").strip()
        if provider_name in {"", "native"}:
            if native_runner is not None:
                return native_runner(ctx, prompt)
            return run_native_provider(ctx, prompt, cfg)
        return run_task_llm(ctx, prompt, cfg)

    results = run_due_tasks(
        platform=platform,
        project_dir=project_dir,
        memsearch_dir=memsearch_dir,
        cfg=cfg,
        force=force,
        llm_runner=llm_runner,
    )

    # Distill recurring workflows into candidate skills (procedural memory).
    # Same session-end trigger, due-state, and llm_runner as the tasks above;
    # this only ever touches the candidate store, never an agent's skills dir.
    from memsearch.skills import distill as distill_skills

    skill_result = distill_skills(
        platform=platform,
        project_dir=project_dir,
        memsearch_dir=memsearch_dir,
        cfg=cfg,
        force=force,
        llm_runner=llm_runner,
    )
    return results, skill_result


def main() -> int:
    parser = argparse.ArgumentParser(description="Run plugin-local MemSearch maintenance tasks.")
    parser.add_argument(
        "--platform",
        required=True,
        choices=["claude-code", "codex", "opencode", "openclaw", "dsh", "antigravity", "pi"],
    )
    parser.add_argument("--project-dir", default=None)
    parser.add_argument("--memsearch-dir", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--json-output", action="store_true")
    args = parser.parse_args()

    old_cwd = Path.cwd()
    try:
        if args.platform == "antigravity":
            from bootstrap import bootstrap, require_core

            bootstrap(Path(__file__).resolve())
            require_core()
        else:
            ensure_memsearch_importable()
        from memsearch.config import resolve_config

        project_dir = Path(args.project_dir or old_cwd).expanduser().resolve()
        os.chdir(project_dir)
        if args.platform == "antigravity":
            from runtime import collection, config, roots

            if args.memsearch_dir:
                os.environ["MEMSEARCH_DIR"] = args.memsearch_dir
            project_dir, memory = roots({"workspacePaths": [str(project_dir)]})
            args.memsearch_dir = str(memory)
            cfg = config(project_dir, memory, collection(project_dir, memory))
        else:
            cfg = resolve_config()

        results, skill_result = run_maintenance(
            args.platform,
            project_dir,
            args.memsearch_dir,
            cfg,
            force=args.force,
        )
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"Maintenance error: {exc}\n")
        return 1
    finally:
        with contextlib.suppress(OSError):
            os.chdir(old_cwd)

    payload = [result.__dict__ for result in results]
    payload.append({"task": "memory_to_skill", **skill_result.__dict__})
    if args.json_output:
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    else:
        for result in results:
            detail = f": {result.reason}" if result.reason else ""
            sys.stdout.write(f"{result.task}: {result.action}{detail}\n")
        skill_detail = f": {skill_result.reason}" if skill_result.reason else ""
        sys.stdout.write(f"memory_to_skill: {skill_result.action}{skill_detail}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
