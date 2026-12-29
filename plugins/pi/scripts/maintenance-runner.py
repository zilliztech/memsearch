#!/usr/bin/env python3
"""Plugin-local runner for MemSearch maintenance tasks.

This script belongs to the plugin layer. It handles host-native agent
invocations, while the Python package provides shared config, due-state,
prompt, and API-provider logic.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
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
            "or install uv to enable the automatic fallback "
            "(set MEMSEARCH_MAINTENANCE_UV_FALLBACK=0 to disable the unpinned uv bootstrap)."
        )


_MAINTENANCE_TASK_SECTIONS = ("project_review", "user_profile", "memory_to_skill")
_UV_FALLBACK_DISABLED_VALUES = {"0", "false", "off"}


def _read_toml_config(path: Path) -> dict | None:
    """Best-effort TOML read for the due pre-check; ``None`` means "unknown"."""
    try:
        import tomllib
    except ModuleNotFoundError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ModuleNotFoundError:
            return None
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return {}
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _merge_task_table(table: dict, override: object) -> dict:
    """Merge one task table over another, the way config.deep_merge does."""
    if not isinstance(override, dict):
        return table
    merged = dict(table)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_task_table(merged[key], value)
        else:
            merged[key] = value
    return merged


def _maintenance_task_table(platform: str, section: str, *sources: dict | None) -> dict:
    """Collect one maintenance task's TOML table from config sources."""
    table: dict = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        plugins = source.get("plugins")
        platform_data = plugins.get(platform) if isinstance(plugins, dict) else None
        if isinstance(platform_data, dict):
            table = _merge_task_table(table, platform_data.get(section))
    return table


def _precheck_input_digest(input_dir: Path) -> str:
    """Mirror ``memsearch.maintenance._input_digest`` exactly."""
    digest = hashlib.sha256()
    if not input_dir.is_dir():
        return "sha256:empty"
    for path in sorted(input_dir.rglob("*.md")):
        if not path.is_file():
            continue
        relative = str(path.relative_to(input_dir))
        digest.update(relative.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def _precheck_task_due(state_entry: dict, digest: str, min_interval_hours: int) -> bool:
    """Mirror ``memsearch.maintenance._is_due`` (without the force shortcut)."""
    if state_entry.get("last_input_digest") == digest:
        return False  # inputs unchanged since the last run — never due
    last_success = state_entry.get("last_success_at")
    if not last_success:
        return True
    try:
        last_run = datetime.fromisoformat(str(last_success).replace("Z", "+00:00"))
    except ValueError:
        return True
    try:
        age_hours = (datetime.now(timezone.utc) - last_run).total_seconds() / 3600
    except TypeError:
        return True  # naive timestamp — the real _is_due would raise; stay conservative
    return age_hours >= max(0, min_interval_hours)


def _precheck_mem_root(memsearch_dir, project_dir: Path) -> Path:
    """Mirror ``run_due_tasks``' memsearch-directory resolution."""
    raw = memsearch_dir or os.environ.get("MEMSEARCH_DIR", project_dir / ".memsearch")
    mem_root = Path(raw).expanduser()
    if not mem_root.is_absolute():
        mem_root = project_dir / mem_root
    return mem_root.resolve()


def _precheck_input_dir(raw_path: object, project_dir: Path, mem_root: Path) -> Path | None:
    """Mirror ``memsearch.maintenance._resolve_task_path`` after env-ref resolution.

    ``resolve_config`` resolves ``env:VAR`` strings in every config value
    before the runner sees them, so the pre-check resolves them here too.
    Returns None when the raw value is ambiguous — a non-string shape, or an
    ``env:VAR`` reference whose variable is unset — and the caller must keep
    the fallback available.
    """
    if raw_path is None or not raw_path:
        # Mirrors the real runner's ``input_dir or str(mem_root / "memory")``.
        raw_path = str(mem_root / "memory")
    if not isinstance(raw_path, str):
        return None
    if raw_path.startswith("env:"):
        resolved = os.environ.get(raw_path[len("env:") :])
        if resolved is None:
            return None
        raw_path = resolved
    if not raw_path or raw_path == ".memsearch/memory":
        # ``resolve_env_ref`` may return an empty string; the real chain's
        # ``input_dir or str(mem_root / "memory")`` then uses the default.
        return (mem_root / "memory").resolve()
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = project_dir / path
    return path.resolve()


def _maintenance_maybe_due(platform: str, project_dir: Path, memsearch_dir, force: bool) -> bool:
    """Conservative stdlib-only check for "might a maintenance task be due?".

    Mirrors the due-state logic of ``memsearch.maintenance`` without importing
    the package, so the interpreter fallback chain — in particular the unpinned
    ``uv run --with memsearch[onnx]`` bootstrap — is only entered when a task
    can actually be due. Any ambiguity (missing tomllib, unreadable config,
    unusual value shapes) returns True, which keeps the fallback available.
    """
    if force:
        return True
    global_cfg = _read_toml_config(Path("~/.memsearch/config.toml").expanduser())
    # The real chain reads the project file from project_dir (main() chdirs
    # there before resolve_config()) and _filter_project_config drops every
    # [plugins.*] table from the project layer, so plugin task tables come
    # from the global config only. The project file is read here only to
    # detect unreadable/ambiguous TOML, never for task values.
    project_cfg = _read_toml_config(project_dir / ".memsearch.toml")
    if global_cfg is None or project_cfg is None:
        return True
    mem_root = _precheck_mem_root(memsearch_dir, project_dir)
    try:
        state = json.loads((mem_root / ".maintenance-state.json").read_text(encoding="utf-8"))
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    for section in _MAINTENANCE_TASK_SECTIONS:
        table = _maintenance_task_table(platform, section, global_cfg)
        enabled = table.get("enabled", False)
        if enabled is False:
            continue  # default or explicitly disabled — cannot be due
        if enabled is not True:
            return True  # unusual value (e.g. an env reference) — let the real runner decide
        min_interval_hours = table.get("min_interval_hours", 24)
        if type(min_interval_hours) is not int or min_interval_hours < 0:
            return True
        input_dir = _precheck_input_dir(table.get("input_dir"), project_dir, mem_root)
        if input_dir is None:
            return True  # ambiguous shape — let the real runner decide
        try:
            digest = _precheck_input_digest(input_dir)
        except OSError:
            return True
        entry = state.get(f"{platform}.{section}", {})
        if not isinstance(entry, dict) or _precheck_task_due(entry, digest, min_interval_hours):
            return True
    return False


def ensure_memsearch_importable(
    entrypoint: Path | None = None,
    *,
    platform: str = "",
    project_dir: Path | None = None,
    memsearch_dir: Path | None = None,
    force: bool = False,
) -> None:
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

    if platform and not _maintenance_maybe_due(
        platform, (project_dir or Path.cwd()).expanduser().resolve(), memsearch_dir, force
    ):
        sys.stderr.write("MemSearch maintenance: no enabled task is due; skipping interpreter fallback.\n")
        raise SystemExit(0)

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

    uv_fallback = os.environ.get("MEMSEARCH_MAINTENANCE_UV_FALLBACK", "").strip().lower()
    if uv_fallback in _UV_FALLBACK_DISABLED_VALUES:
        raise MemSearchPythonError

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


def run_native_provider(ctx, prompt: str) -> str:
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
        cmd = [*command, "--profile", "headless"]
        if model:
            cmd += ["--patch", f"agent-default-model={{model:{model}}}"]
        env["MEMSEARCH_DSH_SUMMARIZE"] = "1"  # keep the plugin inert inside the sub-agent
        env["MEMSEARCH_DISABLE"] = "1"
        out = run_command(cmd, env=env, cwd=ctx.project_dir, timeout=DSH_MAINTENANCE_TIMEOUT_SECONDS, input_text=prompt)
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
        ]
        env["MEMSEARCH_DISABLE"] = "1"
        # `pi -p` reads a piped stdin as the prompt. Keep the (potentially large)
        # prompt off argv so it cannot hit command-line limits or leak via ps.
        out = run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120, input_text=prompt)
        return extract_task_json_output(out)

    raise RuntimeError(f"Unsupported native maintenance platform {ctx.platform!r}")


def run_maintenance(platform, project_dir, memsearch_dir, cfg, *, native_runner=None, force=False):
    """Run shared maintenance with an optional host-owned stateless generator."""
    from memsearch.maintenance import run_due_tasks, run_task_llm

    apply_plugin_prompt_defaults(cfg)

    def llm_runner(ctx, prompt: str) -> str:
        provider_name = (ctx.task_config.provider or "native").strip()
        if provider_name in {"", "native"}:
            return (native_runner or run_native_provider)(ctx, prompt)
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
    project_dir = Path(args.project_dir or old_cwd).expanduser().resolve()
    try:
        if args.platform == "antigravity":
            from bootstrap import bootstrap, require_core

            bootstrap(Path(__file__).resolve())
            require_core()
        else:
            ensure_memsearch_importable(
                platform=args.platform,
                project_dir=project_dir,
                memsearch_dir=args.memsearch_dir,
                force=args.force,
            )
        from memsearch.config import resolve_config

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
