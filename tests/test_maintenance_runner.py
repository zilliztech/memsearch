from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_runner():
    path = Path(__file__).resolve().parents[1] / "plugins" / "_shared" / "scripts" / "maintenance-runner.py"
    spec = importlib.util.spec_from_file_location("memsearch_plugin_maintenance_runner", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plugin_maintenance_runner_copies_match_shared() -> None:
    root = Path(__file__).resolve().parents[1]
    shared = (root / "plugins" / "_shared" / "scripts" / "maintenance-runner.py").read_text(encoding="utf-8")
    for platform in ["claude-code", "codex", "openclaw", "opencode", "dsh", "antigravity", "pi"]:
        copied = (root / "plugins" / platform / "scripts" / "maintenance-runner.py").read_text(encoding="utf-8")
        assert copied == shared


@pytest.mark.parametrize(
    ("shebang", "override", "expected"),
    [
        ("#!/opt/venv/bin/python3", "", "/opt/venv/bin/python3"),
        ("#!/usr/bin/env python3", "", "python3"),
        ("#!/usr/bin/env -S python3 -I", "", "python3"),
        ("#!/opt/venv/bin/pypy3", "", "/opt/venv/bin/pypy3"),
        ("#!/usr/bin/env bash", "", "/usr/bin/uv"),
        ("#!/bin/sh", "", "/usr/bin/uv"),
        ("#!/usr/bin/python-wrapper", "", "/usr/bin/uv"),
        ("", "", "/usr/bin/uv"),
        ("#!/bin/bash", "/opt/pipx/bin/python", "/opt/pipx/bin/python"),
        ("#!/usr/bin/env python3", "/opt/pipx/bin/python", "/opt/pipx/bin/python"),
        ("#!/bin/bash", '["/Python Env/python", "-I"]', "/Python Env/python"),
        ("#!/bin/bash", '"/Python Env/python" -I', "/Python Env/python"),
    ],
)
def test_runner_restarts_only_under_a_python_interpreter(
    tmp_path: Path, monkeypatch, shebang: str, override: str, expected: str
) -> None:
    runner = _load_runner()
    cli = tmp_path / "memsearch"
    cli.write_text(f"{shebang}\n", encoding="utf-8")
    paths = {"memsearch": str(cli), "uv": "/usr/bin/uv"}
    started: list[str] = []

    def fake_reexec(argv, env):
        started.append(argv[0])
        if "-I" in shebang or "-I" in override:
            assert argv[1] == "-I"
        raise SystemExit(0)

    monkeypatch.setitem(sys.modules, "memsearch", None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("MEMSEARCH_PYTHON", override)
    monkeypatch.delenv("MEMSEARCH_MAINTENANCE_UV_BOOTSTRAP", raising=False)
    monkeypatch.setattr(runner.shutil, "which", lambda name: paths.get(name, name))
    monkeypatch.setattr(runner, "_reexec", fake_reexec)

    with pytest.raises(SystemExit):
        runner.ensure_memsearch_importable(tmp_path / "entry.py")

    assert started == [expected]


@pytest.mark.parametrize("override", ["", "[]", '["python", 1]', '"unterminated', "/missing/python"])
def test_runner_reports_unavailable_python_without_shell_fallback(tmp_path: Path, monkeypatch, override: str) -> None:
    runner = _load_runner()
    cli = tmp_path / "memsearch"
    cli.write_text("#!/bin/bash\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "memsearch", None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("MEMSEARCH_PYTHON", override)
    monkeypatch.delenv("MEMSEARCH_MAINTENANCE_UV_BOOTSTRAP", raising=False)
    monkeypatch.setattr(runner.shutil, "which", lambda name: str(cli) if name == "memsearch" else None)
    monkeypatch.setattr(runner, "_reexec", lambda *args: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(runner.MemSearchPythonError, match="MEMSEARCH_PYTHON"):
        runner.ensure_memsearch_importable()


def test_runner_reports_failed_bootstrap_without_restarting_again(monkeypatch) -> None:
    runner = _load_runner()
    monkeypatch.setitem(sys.modules, "memsearch", None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("MEMSEARCH_MAINTENANCE_UV_BOOTSTRAP", "1")
    with pytest.raises(runner.MemSearchPythonError, match="MEMSEARCH_PYTHON"):
        runner.ensure_memsearch_importable()


def test_reexec_keeps_stdin_connected_to_the_child() -> None:
    runner = Path(__file__).resolve().parents[1] / "plugins" / "_shared" / "scripts" / "maintenance-runner.py"
    parent = (
        "import os,runpy,sys\n"
        "module = runpy.run_path(sys.argv[1])\n"
        "module['_reexec']([sys.executable, '-c', 'print(input())'], os.environ.copy())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", parent, str(runner)], input="host reply\n", capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "host reply"


def test_plugin_maintenance_runner_uses_global_config(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    project = tmp_path / "repo"
    memory = project / ".memsearch" / "memory"
    memory.mkdir(parents=True)
    (memory / "2026-05-28.md").write_text("- Project decision: test shared runner.\n", encoding="utf-8")
    from memsearch import config as config_module

    global_cfg = tmp_path / "global.toml"
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_PATH", global_cfg)
    config_module.save_config(
        {"plugins": {"codex": {"project_review": {"enabled": True, "provider": "native"}}}},
        global_cfg,
    )

    def fake_native(ctx, prompt: str, cfg=None) -> str:
        assert ctx.project_dir == project
        assert "test shared runner" in prompt
        return json.dumps(
            {
                "action": "replace",
                "reason": "test",
                "content": "# Project Memory\n\n## Decisions\n- Test shared runner.",
            }
        )

    monkeypatch.setattr(runner, "run_native_provider", fake_native)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "maintenance-runner.py",
            "--platform",
            "codex",
            "--project-dir",
            str(project),
            "--json-output",
        ],
    )

    assert runner.main() == 0
    assert (project / ".memsearch" / "PROJECT.md").read_text(encoding="utf-8").startswith("# Project Memory")


def test_codex_native_runner_uses_profile_and_last_message(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    captured = {}

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        captured["cmd"] = cmd
        captured["input"] = input_text
        captured["env"] = env
        captured["cwd"] = cwd
        output_path = Path(cmd[cmd.index("-o") + 1])
        output_path.write_text('{"action":"none","reason":"ok"}', encoding="utf-8")
        return "diagnostic output that is not JSON"

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    monkeypatch.setenv("MEMSEARCH_CODEX_PROFILE", "zilliz")

    ctx = SimpleNamespace(
        platform="codex",
        project_dir=tmp_path,
        task_config=SimpleNamespace(model=""),
    )

    result = runner.run_native_provider(ctx, "prompt")

    assert json.loads(result) == {"action": "none", "reason": "ok"}
    assert captured["cmd"][0:2] == ["codex", "exec"]
    assert captured["cmd"][-1] == "-"
    assert captured["input"] == "prompt"
    assert captured["cmd"][captured["cmd"].index("-p") + 1] == "zilliz"
    assert "-o" in captured["cmd"]
    assert "features.hooks=false" in captured["cmd"]
    assert captured["env"]["MEMSEARCH_IN_STOP_WORKER"] == "1"


def test_claude_native_runner_passes_prompt_as_user_input(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    captured = {}

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        captured["cmd"] = cmd
        captured["input"] = input_text
        captured["env"] = env
        captured["cwd"] = cwd
        return '{"action":"none","reason":"ok"}'

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    ctx = SimpleNamespace(
        platform="claude-code",
        project_dir=tmp_path,
        task_config=SimpleNamespace(model="sonnet"),
    )

    result = runner.run_native_provider(ctx, "maintenance prompt")

    assert json.loads(result) == {"action": "none", "reason": "ok"}
    assert captured["env"]["MEMSEARCH_DISABLE"] == "1"
    assert captured["cmd"][0:2] == ["claude", "-p"]
    assert captured["input"] == "maintenance prompt"
    assert "maintenance prompt" not in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--system-prompt") + 1] != "maintenance prompt"
    assert captured["env"]["CLAUDECODE"] == ""


def test_openclaw_native_runner_extracts_json_from_noisy_output(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        return "\n".join(
            [
                "[plugins] [memsearch] Plugin loaded.",
                '{"action":"none","reason":"ok"}',
                "[plugins] [memsearch] Captured turn summary.",
            ]
        )

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    ctx = SimpleNamespace(
        platform="openclaw",
        project_dir=tmp_path,
        task_config=SimpleNamespace(model=""),
    )

    result = runner.run_native_provider(ctx, "maintenance prompt")

    assert json.loads(result) == {"action": "none", "reason": "ok"}


@pytest.mark.parametrize("provider", ["native", "managed"])
def test_opencode_maintenance_uses_injected_native_or_shared_api(tmp_path, monkeypatch, provider):
    from memsearch import maintenance
    from memsearch.config import MemSearchConfig

    runner = _load_runner()
    cfg = MemSearchConfig()
    cfg.plugins.opencode.project_review.enabled = True
    cfg.plugins.opencode.project_review.provider = provider
    cfg.plugins.opencode.project_review.model = "task-model"
    memory = tmp_path / ".memsearch/memory"
    memory.mkdir(parents=True)
    (memory / "2026-10-20.md").write_text("- Durable project decision: synthetic test.\n")
    calls = []

    def reply(ctx, prompt):
        calls.append((ctx.task, ctx.task_config.model))
        assert "synthetic test" in prompt
        return json.dumps(
            {"action": "replace", "reason": "test", "content": "# Project Memory\n\n- Synthetic decision."}
        )

    def native(ctx, prompt):
        assert provider == "native"
        return reply(ctx, prompt)

    def managed(ctx, prompt, config):
        assert provider == "managed" and config is cfg
        return reply(ctx, prompt)

    monkeypatch.setattr(maintenance, "run_task_llm", managed)
    runner.run_maintenance("opencode", tmp_path, str(tmp_path / ".memsearch"), cfg, native_runner=native)
    assert calls == [("project_review", "task-model")]
    assert "Synthetic decision" in (tmp_path / ".memsearch/PROJECT.md").read_text()
    runner.run_maintenance("opencode", tmp_path, str(tmp_path / ".memsearch"), cfg, native_runner=native)
    assert len(calls) == 1  # Shared input digest / due-state retained.


def test_opencode_cli_native_requires_live_callback(tmp_path):
    runner = _load_runner()
    ctx = SimpleNamespace(platform="opencode", project_dir=tmp_path, task_config=SimpleNamespace(model=""))
    with pytest.raises(RuntimeError, match="generation callback"):
        runner.run_native_provider(ctx, "prompt")


def test_dsh_native_runner_uses_headless_profile_and_dsh_cli(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    captured = {}

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        assert timeout == 600
        captured["cmd"] = cmd
        captured["input"] = input_text
        captured["env"] = env
        captured["cwd"] = cwd
        return '{"action":"none","reason":"ok"}'

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    monkeypatch.setenv("DSH_CLI", "node /opt/dsh/bin.js --flag")
    ctx = SimpleNamespace(
        platform="dsh",
        project_dir=tmp_path,
        task_config=SimpleNamespace(model=""),
    )

    result = runner.run_native_provider(ctx, "maintenance prompt")

    assert json.loads(result) == {"action": "none", "reason": "ok"}
    # Reused session (memsearch#871): the managed id rides along as --session-id.
    assert captured["cmd"][:5] == ["node", "/opt/dsh/bin.js", "--flag", "--profile", "headless"]
    assert captured["cmd"][5] == "--session-id"
    uuid.UUID(captured["cmd"][6])  # plugin-managed session ids are UUIDs
    assert len(captured["cmd"]) == 7
    assert captured["input"] == "maintenance prompt"
    assert captured["cwd"] == tmp_path
    assert captured["env"]["DSH_CLI"] == "node /opt/dsh/bin.js --flag"
    assert captured["env"]["MEMSEARCH_DSH_SUMMARIZE"] == "1"  # plugin inert inside the sub-agent
    assert captured["env"]["MEMSEARCH_DISABLE"] == "1"


def test_dsh_native_runner_defaults_to_plain_dsh_command(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    captured = {}

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        captured["cmd"] = cmd
        captured["input"] = input_text
        return '{"action":"none","reason":"ok"}'

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    monkeypatch.delenv("DSH_CLI", raising=False)
    ctx = SimpleNamespace(
        platform="dsh",
        project_dir=tmp_path,
        task_config=SimpleNamespace(model=""),
    )

    result = runner.run_native_provider(ctx, "maintenance prompt")

    assert json.loads(result) == {"action": "none", "reason": "ok"}
    assert captured["cmd"][:3] == ["dsh", "--profile", "headless"]
    assert captured["cmd"][3] == "--session-id"
    assert captured["input"] == "maintenance prompt"


def test_dsh_native_runner_reuses_one_session_across_runs(tmp_path: Path) -> None:
    runner = _load_runner()
    commands = []

    def fake_run_command(cmd, **_):
        commands.append(cmd)
        return '{"action":"none"}'

    runner.run_command = fake_run_command
    ctx = SimpleNamespace(
        platform="dsh",
        project_dir=tmp_path,
        memsearch_dir=tmp_path / ".memsearch",
        task_config=SimpleNamespace(model=""),
    )

    for _ in range(2):
        runner.run_native_provider(ctx, "maintenance prompt")

    ids = [cmd[cmd.index("--session-id") + 1] for cmd in commands]
    assert ids[0] and ids[1] == ids[0], "the second run adopts the first run's session"
    state = json.loads((tmp_path / ".memsearch" / runner.HEADLESS_SESSIONS_FILE).read_text(encoding="utf-8"))
    assert state["maintenance"] == {"sessionId": ids[0], "turns": 2}


def test_dsh_native_runner_rotates_after_maintenance_session_max_turns(tmp_path: Path) -> None:
    runner = _load_runner()
    commands = []

    def fake_run_command(cmd, **_):
        commands.append(cmd)
        return '{"action":"none"}'

    runner.run_command = fake_run_command
    ctx = SimpleNamespace(
        platform="dsh",
        project_dir=tmp_path,
        memsearch_dir=tmp_path / ".memsearch",
        task_config=SimpleNamespace(model=""),
    )
    cfg = SimpleNamespace(
        plugins=SimpleNamespace(dsh=SimpleNamespace(maintenance_session_id="", maintenance_session_max_turns=1)),
    )

    for _ in range(3):
        runner.run_native_provider(ctx, "maintenance prompt", cfg)

    ids = [cmd[cmd.index("--session-id") + 1] for cmd in commands]
    assert len(set(ids)) == 3, "a limit of 1 rotates on every run"
    state = json.loads((tmp_path / ".memsearch" / runner.HEADLESS_SESSIONS_FILE).read_text(encoding="utf-8"))
    assert state["maintenance"] == {"sessionId": ids[2], "turns": 1}


def test_dsh_native_runner_pins_maintenance_session_id_without_state(tmp_path: Path) -> None:
    runner = _load_runner()
    commands = []

    def fake_run_command(cmd, **_):
        commands.append(cmd)
        return '{"action":"none"}'

    runner.run_command = fake_run_command
    ctx = SimpleNamespace(
        platform="dsh",
        project_dir=tmp_path,
        memsearch_dir=tmp_path / ".memsearch",
        task_config=SimpleNamespace(model=""),
    )
    cfg = SimpleNamespace(
        plugins=SimpleNamespace(
            dsh=SimpleNamespace(maintenance_session_id="session-fixed", maintenance_session_max_turns=1)
        ),
    )

    for _ in range(2):
        runner.run_native_provider(ctx, "maintenance prompt", cfg)

    assert [cmd[cmd.index("--session-id") + 1] for cmd in commands] == ["session-fixed", "session-fixed"]
    assert not (tmp_path / ".memsearch" / runner.HEADLESS_SESSIONS_FILE).exists(), (
        "a pinned session is user-owned; no managed state"
    )


def test_dsh_native_runner_state_survives_a_corrupt_file(tmp_path: Path) -> None:
    runner = _load_runner()
    commands = []

    def fake_run_command(cmd, **_):
        commands.append(cmd)
        return '{"action":"none"}'

    runner.run_command = fake_run_command
    memsearch_dir = tmp_path / ".memsearch"
    memsearch_dir.mkdir()
    (memsearch_dir / runner.HEADLESS_SESSIONS_FILE).write_text("{not json", encoding="utf-8")
    ctx = SimpleNamespace(
        platform="dsh",
        project_dir=tmp_path,
        memsearch_dir=memsearch_dir,
        task_config=SimpleNamespace(model=""),
    )

    runner.run_native_provider(ctx, "maintenance prompt")

    state = json.loads((memsearch_dir / runner.HEADLESS_SESSIONS_FILE).read_text(encoding="utf-8"))
    assert state["maintenance"] == {"sessionId": commands[0][commands[0].index("--session-id") + 1], "turns": 1}


def _pi_ctx(tmp_path: Path, model: str = ""):
    return SimpleNamespace(platform="pi", project_dir=tmp_path, task_config=SimpleNamespace(model=model))


def test_pi_native_runner_uses_one_shot_pi_command(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    captured = {}

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        captured["cmd"] = cmd
        captured["env"] = env
        captured["cwd"] = cwd
        captured["timeout"] = timeout
        return 'Here you go:\n{"action":"none","reason":"ok"}'

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    monkeypatch.delenv("MEMSEARCH_PI_BIN", raising=False)

    result = runner.run_native_provider(_pi_ctx(tmp_path), "maintenance prompt")

    assert json.loads(result) == {"action": "none", "reason": "ok"}  # JSON extracted from noise
    assert captured["cmd"] == [
        "pi",
        "-p",
        "--no-session",
        "--no-tools",
        "--no-skills",
        "--no-context-files",
        "--system-prompt",
        "You are a maintenance task runner. Output only the requested JSON object.",
        "maintenance prompt",
    ]
    assert captured["env"]["MEMSEARCH_DISABLE"] == "1"  # plugin inert inside the child process
    assert captured["cwd"] == tmp_path
    assert captured["timeout"] == 120


def test_pi_native_runner_honours_invocation_and_model(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()
    captured = {}

    def fake_run_command(cmd, *, env, cwd, timeout, input_text=None):
        captured["cmd"] = cmd
        return '{"action":"none"}'

    monkeypatch.setattr(runner, "run_command", fake_run_command)
    monkeypatch.setenv("MEMSEARCH_PI_BIN", "node /opt/pi/dist/cli.js --flag")

    runner.run_native_provider(_pi_ctx(tmp_path, model="anthropic/claude-haiku-4-5"), "prompt")

    assert captured["cmd"][:4] == ["node", "/opt/pi/dist/cli.js", "--flag", "-p"]
    assert "--model" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--model") + 1] == "anthropic/claude-haiku-4-5"
    assert captured["cmd"][-1] == "prompt"


def test_pi_is_a_native_maintenance_platform(tmp_path: Path) -> None:
    runner = _load_runner()
    assert runner.DEFAULT_NATIVE_MODELS["pi"] == ""

    from memsearch.config import MemSearchConfig

    cfg = MemSearchConfig()
    seen = {}

    def fake_native(ctx, prompt):
        seen["platform"] = ctx.platform
        return '{"action":"none"}'

    results, skill_result = runner.run_maintenance(
        "pi",
        tmp_path,
        tmp_path / ".memsearch",
        cfg,
        native_runner=fake_native,
        force=True,
    )
    # Tasks are disabled by default, so nothing runs; the platform must still be
    # accepted (previously an unknown platform raised KeyError before this point).
    assert {r.task for r in results} == {"project_review", "user_profile"}
    assert all(r.action == "disabled" for r in results)
    assert skill_result.action == "disabled"
    assert seen == {}


def test_run_command_raises_with_exit_details(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()

    def fake_run(*_args, **_kwargs):
        return SimpleNamespace(returncode=2, communicate=lambda **kwargs: ("partial output", "bad credentials"))

    monkeypatch.setattr(runner.subprocess, "Popen", fake_run)

    with pytest.raises(RuntimeError) as exc_info:
        runner.run_command(["tool", "run", "x" * 200], env={}, cwd=tmp_path, timeout=1)

    message = str(exc_info.value)
    assert "Command failed (2): tool run '<arg:200 chars>'" in message
    assert "partial output" in message
    assert "bad credentials" in message
    assert "x" * 120 not in message


def test_run_command_success_prefers_stdout(tmp_path: Path, monkeypatch) -> None:
    runner = _load_runner()

    def fake_run(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, communicate=lambda **kwargs: ('{"ok": true}', "warning"))

    monkeypatch.setattr(runner.subprocess, "Popen", fake_run)

    assert runner.run_command(["tool"], env={}, cwd=tmp_path, timeout=1) == '{"ok": true}'


@pytest.mark.parametrize("task", ["project_review", "memory_to_skill"])
def test_timed_out_maintenance_records_failure_and_retries(tmp_path, task):
    from memsearch.config import MemSearchConfig

    runner = _load_runner()
    memory = tmp_path / ".memsearch/memory"
    memory.mkdir(parents=True)
    (memory / "2026-11-18.md").write_text("- Retry this synthetic maintenance task.\n")
    output = tmp_path / ".memsearch/PROJECT.md"
    output.write_text("Existing project memory.\n")
    cfg = MemSearchConfig()
    getattr(cfg.plugins.dsh, task).enabled = True

    def slow(ctx, prompt):
        return runner.run_command(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            env=os.environ.copy(),
            cwd=tmp_path,
            timeout=0.2,
        )

    with pytest.raises(subprocess.TimeoutExpired):
        runner.run_maintenance("dsh", tmp_path, None, cfg, native_runner=slow)
    state_path = tmp_path / ".memsearch/.maintenance-state.json"
    state = json.loads(state_path.read_text())[f"dsh.{task}"]
    assert state["last_action"] == "error"
    assert "TimeoutExpired" in state["last_error"]
    assert output.read_text() == "Existing project memory.\n"
    assert not (tmp_path / f".memsearch/.maintenance-dsh-{task}.lock").exists()
    response = json.dumps({"action": "none", "reason": "retry succeeded", "skills": []})
    calls = []

    def success(ctx, prompt):
        calls.append(ctx.task)
        return response

    runner.run_maintenance("dsh", tmp_path, None, cfg, native_runner=success)
    state = json.loads(state_path.read_text())[f"dsh.{task}"]
    assert state["last_success_at"]
    assert "last_error" not in state
    runner.run_maintenance("dsh", tmp_path, None, cfg, native_runner=success)
    assert calls == [task], "a completed retry must restore the normal due-state gate"
