"""End-to-end checks of the managed read boundary using temporary agent stores."""

from __future__ import annotations

import json
import runpy
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from memsearch import maintenance, skills
from memsearch._maintenance_reads import UNAVAILABLE, journal_anchors
from memsearch.config import LLMProviderConfig, MemSearchConfig, MilvusConfig, PluginMaintenanceTaskConfig
from memsearch.maintenance import run_memory_command
from tests.opencode_v2_fixtures import Fixture, capture

ROOT = Path(__file__).parents[1]


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR", raising=False)
    for env in ("PI_CODING_AGENT_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "DSH_HOME"):
        monkeypatch.setenv(env, str(tmp_path / env))
    project = tmp_path / "checkout"
    directory = project / ".memsearch"
    logs = directory / "memory"
    logs.mkdir(parents=True)
    return maintenance.TaskContext(
        "pi",
        "project_review",
        PluginMaintenanceTaskConfig(),
        project,
        directory,
        logs,
        directory / "PROJECT.md",
        "test",
    )


def log(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item) + "\n" for item in entries), encoding="utf8")
    return path


def journal(ctx, reference):
    body = f"### 14:30\n<!-- {reference} -->\n- Check the signed release.\n"
    (ctx.input_dir / "today.md").write_text(body, encoding="utf8")
    maintenance._build_prompt(ctx, MemSearchConfig())


def claude(ctx, tmp_path):
    path = log(
        tmp_path / "CLAUDE_CONFIG_DIR/projects/My 项目 %/cc.jsonl",
        {
            "type": "user",
            "uuid": "turn-a",
            "sessionId": "cc",
            "cwd": str(ctx.project_dir),
            "message": {"content": "发布步骤"},
        },
        {"type": "assistant", "uuid": "turn-b", "message": {"content": [{"type": "text", "text": "verified"}]}},
    )
    journal(ctx, f"session:cc turn:turn-a transcript:{path}")
    return path


@pytest.mark.parametrize(
    "command",
    [
        "",
        "find",
        "grep",
        "python3",
        "memsearch search query",
        "memsearch expand example",
        "memsearch expand deadbeef --collection other",
        "memsearch expand 12345678 extra",
        "memsearch transcript file --context 4",
        "memsearch transcript file -c 1 --context=2",
        "memsearch transcript file --turn",
        "memsearch transcript file --for-summary",
        'memsearch transcript "missing',
        "memsearch transcript x | command",
    ],
)
def test_rejected_before_any_executor(ctx, command):
    def forbidden(*args):
        pytest.fail("invalid request reached the host executor")

    assert run_memory_command(command, ctx, executor=forbidden).startswith("Error:")


def test_agent_store_outside_project_utf8_json_without_process(ctx, tmp_path, monkeypatch):
    path = claude(ctx, tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("unexpected process"))
    result = run_memory_command(f'memsearch transcript "{path}" --turn=turn-a -c 0 -j', ctx)
    turns = json.loads(result)
    assert [t["text"] for t in turns] == ["发布步骤"]
    assert "verified" in run_memory_command(f'memsearch transcript "{path}"', ctx)
    assert "verified" in run_memory_command(f'memsearch transcript --session cc "{path}"', ctx)
    assert "limit" in run_memory_command(f'memsearch transcript "{path}"', ctx)


def test_only_current_journal_and_matching_turn(ctx, tmp_path):
    path = claude(ctx, tmp_path)
    assert run_memory_command(f'memsearch transcript "{path}" --turn turn-b', ctx) == UNAVAILABLE
    assert run_memory_command(f'memsearch transcript "{path}" --session other', ctx) == UNAVAILABLE
    ctx.output_file.write_text((ctx.input_dir / "today.md").read_text(encoding="utf8"), encoding="utf8")
    (ctx.input_dir / "today.md").write_text("no references", encoding="utf8")
    maintenance._build_prompt(ctx, MemSearchConfig())
    assert run_memory_command(f'memsearch transcript "{path}"', ctx) == UNAVAILABLE


def test_window_and_skill_prompt_limit_eligible_anchors(ctx, tmp_path):
    claude(ctx, tmp_path)
    body = (ctx.input_dir / "today.md").read_text(encoding="utf8")
    (ctx.input_dir / "today.md").write_text(body + "x" * 90000, encoding="utf8")
    maintenance._build_prompt(ctx, MemSearchConfig())
    assert not ctx.anchors
    skills._build_distill_prompt(ctx, min_occurrences=1, existing=[])
    assert not ctx.anchors
    (ctx.input_dir / "today.md").write_text(body, encoding="utf8")
    skills._build_distill_prompt(ctx, min_occurrences=1, existing=[])
    assert ctx.anchors == journal_anchors(body)


def test_metadata_and_real_path_must_agree(ctx, tmp_path):
    path = claude(ctx, tmp_path)
    request = f'memsearch transcript "{path}"'
    assert run_memory_command(request, replace(ctx, project_dir=tmp_path / "elsewhere")) == UNAVAILABLE
    dest = tmp_path / "outside.jsonl"
    path.rename(dest)
    assert run_memory_command(request, ctx) == UNAVAILABLE
    journal(ctx, f"session:cc turn:turn-a transcript:{dest}")
    assert run_memory_command(f'memsearch transcript "{dest}"', ctx) == UNAVAILABLE
    try:
        path.symlink_to(dest)
        (ctx.input_dir / "link.md").symlink_to(dest)
    except OSError:
        pytest.skip("symlinks not available")
    journal(ctx, f"session:cc turn:turn-a transcript:{path}")
    assert run_memory_command(request, ctx) == UNAVAILABLE
    assert "发布步骤" not in maintenance._read_recent_journals(ctx.input_dir)


def test_session_only_codex_and_pi_short_id(ctx, tmp_path):
    path = log(
        tmp_path / "CODEX_HOME/sessions/rollout-1.jsonl",
        {"type": "session_meta", "payload": {"id": "session-1", "cwd": str(ctx.project_dir)}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "codex note"}},
    )
    journal(ctx, f"session:session-1 rollout:{path}")
    assert "codex note" in run_memory_command(f'memsearch transcript "{path}"', ctx)
    pi = log(
        tmp_path / "PI_CODING_AGENT_DIR/sessions/test.jsonl",
        {"type": "session", "id": "pi", "cwd": str(ctx.project_dir)},
        {"type": "message", "id": "af0102bb9", "message": {"role": "user", "content": "pi note"}},
    )
    journal(ctx, f"session:pi turn:af0102bb transcript:{pi}")
    assert "pi note" in run_memory_command(f'memsearch transcript "{pi}" -t af0102bb', ctx)
    journal(ctx, f"session:other turn:af0102bb transcript:{pi}")
    assert run_memory_command(f'memsearch transcript "{pi}"', ctx) == UNAVAILABLE


def test_expand_checks_resolved_source_and_preserves_unicode(ctx, tmp_path, monkeypatch):
    from memsearch import store

    cfg = MilvusConfig(uri=str(tmp_path / "offline.db"), collection="test_scope")
    ctx.milvus = cfg
    source = ctx.input_dir / "today.md"
    source.write_text("# Notes\n发布步骤\n# Other\nsecond", encoding="utf8")

    class Index:
        def __init__(self, **kwargs):
            assert kwargs["collection"] == cfg.collection and kwargs["uri"] == cfg.uri

        def query(self, *, filter_expr):
            assert filter_expr == 'chunk_hash == "deadbeef"'
            return [{"source": str(source), "heading_level": 1, "start_line": 2}]

        def close(self):
            pass

    monkeypatch.setattr(store, "MilvusStore", Index)
    result = json.loads(run_memory_command("memsearch expand deadbeef -j", ctx))
    assert result["content"] == "# Notes\n发布步骤"
    source = source.rename(tmp_path / "other.md")
    assert run_memory_command("memsearch expand deadbeef", ctx) == UNAVAILABLE
    source = tmp_path / "missing.md"
    assert run_memory_command("memsearch expand deadbeef", ctx) == UNAVAILABLE


def test_opencode_binds_current_workspace_and_database(ctx, tmp_path):
    f = Fixture(ctx.project_dir, tmp_path / "opencode.db")
    try:
        f.turn()
        f.session("other", workspace="unrelated")
        f.turn(session="other")
        ctx.read_db_turn = capture.maintenance_reader(f.scope, str(f.path))
        journal(ctx, f"session:session turn:msg2 db:{f.path}")
        request = f'memsearch transcript "{f.path}" --turn msg2'
        assert "synthetic answer" in run_memory_command(request, ctx)
        journal(ctx, f"session:other turn:msg2 db:{f.path}")
        assert run_memory_command(request, ctx) == UNAVAILABLE
        journal(ctx, f"session:session turn:msg2 db:{__file__}")
        assert run_memory_command(f'memsearch transcript "{__file__}"', ctx) == UNAVAILABLE
    finally:
        f.conn.close()


@pytest.mark.parametrize("name", ["session.jsonl", "session.v4.jsonl"])
@pytest.mark.parametrize("compressed", [False, True])
def test_dsh_bound_reader_checks_session_and_project(ctx, tmp_path, name, compressed):
    runner = runpy.run_path(str(ROOT / "plugins/dsh/scripts/maintenance-runner.py"))
    path = log(
        tmp_path / "DSH_HOME/sessions/checkout/s1" / name,
        {"type": "session", "id": "s1", "cwd": str(ctx.project_dir)},
        {"type": "turn/start", "data": {"turn": 1}},
        {
            "type": "user/message",
            "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "DSH 笔记"}]},
        },
    )
    if compressed:
        zstd = shutil.which("zstd")
        if not zstd:
            pytest.skip("zstd binary not installed")
        data = subprocess.check_output([zstd, "-c"], input=path.read_bytes())
        path.unlink()
        path = path.with_suffix(".jsonl.zstd")
        path.write_bytes(data)
    journal(ctx, f"session:s1 turn:1 db:{path}")
    request = f'memsearch transcript "{path}" --turn 1'
    assert run_memory_command(request, ctx) == UNAVAILABLE
    ctx.read_db_turn = runner["_dsh_reader"](ctx.project_dir)
    assert "DSH 笔记" in run_memory_command(request, ctx)
    ctx.read_db_turn = runner["_dsh_reader"](tmp_path / "other")
    assert run_memory_command(request, ctx) == UNAVAILABLE


def test_missing_evidence_keeps_journal_maintenance_working(ctx, tmp_path, monkeypatch):
    import openai

    missing = claude(ctx, tmp_path)
    missing.unlink()
    cfg = MemSearchConfig()
    cfg.llm.providers["gateway"] = LLMProviderConfig(type="openai-compatible", api_key="test")
    task = cfg.plugins.pi.project_review
    task.enabled, task.provider = True, "gateway"
    calls = []

    def create(*, messages, **kwargs):
        calls.append(messages[-1]["role"])
        if len(calls) == 1:
            assert "Check the signed release." in messages[0]["content"]
            args = json.dumps({"command": f'memsearch transcript "{missing}"'})
            call = SimpleNamespace(id="read", function=SimpleNamespace(arguments=args))
            msg = SimpleNamespace(tool_calls=[call], model_dump=lambda **kw: {"role": "assistant"})
        else:
            assert messages[-1]["content"] == UNAVAILABLE
            result = {"action": "replace", "content": "# Project\nCheck the signed release."}
            msg = SimpleNamespace(tool_calls=[], content=json.dumps(result))
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: client)
    results = maintenance.run_due_tasks(platform="pi", project_dir=ctx.project_dir, cfg=cfg)
    assert calls == ["user", "tool"]
    assert results[0].action == "replace"
    assert ctx.output_file.read_text(encoding="utf8") == "# Project\nCheck the signed release.\n"
    assert maintenance.run_due_tasks(platform="pi", project_dir=ctx.project_dir, cfg=cfg)[0].skipped
