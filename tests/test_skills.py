from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from memsearch import skills as skills_mod
from memsearch.config import MemSearchConfig
from memsearch.maintenance import run_due_tasks


def _assert_offset_timestamp(value: str) -> None:
    assert re.search(r"[+-]\d{2}:\d{2}$", value), value
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == datetime.now().astimezone().utcoffset()


def _enable(cfg: MemSearchConfig, *, min_occurrences: int = 3) -> None:
    cfg.plugins.claude_code.memory_to_skill.enabled = True
    cfg.plugins.claude_code.memory_to_skill.min_occurrences = min_occurrences


def _seed_memory(project: Path) -> Path:
    memory = project / ".memsearch" / "memory"
    memory.mkdir(parents=True)
    (memory / "2026-06-12.md").write_text("### 10:00\n- Ran the test suite with pytest.\n", encoding="utf-8")
    return memory


def _one_skill_runner(name: str = "run-tests"):
    def runner(ctx, prompt: str) -> str:
        assert "Recent memory journal entries" in prompt
        return json.dumps(
            {
                "skills": [
                    {
                        "name": name,
                        "description": "Run the project's test suite. Use when asked to run or check tests.",
                        "body": "## Run the tests\n\n1. Run pytest\n2. Report failures",
                        "occurrences": 3,
                        "sources": ["2026-06-12.md"],
                        "reason": "Recurred across sessions.",
                    }
                ]
            }
        )

    return runner


def test_distill_creates_candidate_and_commits(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    result = skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=_one_skill_runner())

    assert result.action == "distilled"
    assert result.created == ["run-tests"]

    skill_dir = project / ".memsearch" / "skill-candidates" / "run-tests"
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\nname: run-tests\n")
    assert "description:" in skill_md

    meta = json.loads((skill_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "candidate"
    assert meta["content_hash"].startswith("gitblob:")
    assert meta["occurrences"] == 3
    _assert_offset_timestamp(meta["created_at"])
    _assert_offset_timestamp(meta["updated_at"])
    state = json.loads((project / ".memsearch" / ".maintenance-state.json").read_text(encoding="utf-8"))
    _assert_offset_timestamp(state["claude-code.memory_to_skill"]["last_checked_at"])
    _assert_offset_timestamp(state["claude-code.memory_to_skill"]["last_success_at"])
    listed = skills_mod.list_candidates(project / ".memsearch")
    assert listed[0]["pending_install"] is True
    assert listed[0]["pending_reason"] == "new"

    # The store is a git repo with at least one commit.
    git_dir = project / ".memsearch" / "skill-candidates" / ".git"
    assert git_dir.is_dir()
    log = subprocess.run(
        ["git", "-C", str(project / ".memsearch" / "skill-candidates"), "log", "--oneline"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "distill" in log.stdout


def test_distill_prompt_preserves_newest_journal_when_corpus_exceeds_budget(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    memory = project / ".memsearch" / "memory"
    memory.mkdir(parents=True)

    oldest = memory / "2026-07-30.md"
    newest = memory / "2026-07-31.md"
    oldest.write_text(
        "OLDEST_JOURNAL_MARKER\n" + "x" * (skills_mod.MAX_PROMPT_CHARS + 1_000),
        encoding="utf-8",
    )
    newest.write_text("NEWEST_JOURNAL_MARKER\n", encoding="utf-8")
    os.utime(oldest, (100, 100))
    os.utime(newest, (200, 200))

    ctx = skills_mod.TaskContext(
        platform="codex",
        task=skills_mod.TASK,
        task_config=skills_mod.PluginMemoryToSkillConfig(),
        project_dir=project,
        memsearch_dir=project / ".memsearch",
        input_dir=memory,
        output_file=project / ".memsearch" / "skill-candidates",
        input_digest="sha256:test",
    )

    prompt = skills_mod._build_distill_prompt(
        ctx,
        min_occurrences=3,
        existing=[],
        cfg=MemSearchConfig(),
    )

    assert "NEWEST_JOURNAL_MARKER" in prompt
    assert "OLDEST_JOURNAL_MARKER" not in prompt
    assert "[older journal entries truncated]" in prompt
    assert len(prompt) <= skills_mod.MAX_PROMPT_CHARS


def test_render_skill_md_has_only_standard_frontmatter() -> None:
    md = skills_mod._render_skill_md("deploy", "Deploy the app", "## Deploy\n\n1. push")
    header = md.split("---", 2)[1]
    # Only name + description in frontmatter; no tracking fields leak in.
    assert "name:" in header
    assert "description:" in header
    for leaked in ("status", "occurrences", "sources", "confidence"):
        assert leaked not in header


def test_skill_body_ignores_dashes_inside_frontmatter_values() -> None:
    md = skills_mod._render_skill_md("deploy", "Build --- then deploy", "## Deploy\n\n1. push")
    assert skills_mod._skill_body(md) == "## Deploy\n\n1. push"


def test_skill_body_without_frontmatter_returns_text() -> None:
    assert skills_mod._skill_body("## Deploy\n\n1. push\n") == "## Deploy\n\n1. push"


@pytest.mark.parametrize("outer", ["review", "distill"])
@pytest.mark.parametrize("fail", [False, True])
def test_overlapping_tasks_preserve_each_others_state(tmp_path: Path, outer: str, fail: bool) -> None:
    _seed_memory(tmp_path)
    cfg = MemSearchConfig()
    _enable(cfg)
    cfg.plugins.claude_code.project_review.enabled = True
    kwargs = {"platform": "claude-code", "project_dir": tmp_path, "cfg": cfg}

    def review(runner):
        return run_due_tasks(**kwargs, llm_runner=runner)[0]

    def distill(runner):
        return skills_mod.distill(**kwargs, llm_runner=runner)

    def complete(ctx, prompt):
        return '{"action": "none"}' if ctx.task == "project_review" else '{"skills": []}'

    first, second = (review, distill) if outer == "review" else (distill, review)

    def interleave(ctx, prompt):
        # Another task finishes after the first read its state but before it saves.
        assert second(complete).action == "none"
        if fail:
            raise RuntimeError("provider timeout")
        return complete(ctx, prompt)

    if fail:
        with pytest.raises(RuntimeError, match="provider timeout"):
            first(interleave)
    else:
        assert first(interleave).action == "none"

    assert second(complete).action == "skip"
    assert first(complete).action == ("none" if fail else "skip")


def test_distill_skips_unchanged_input(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    calls = {"n": 0}

    def counting_runner(ctx, prompt: str) -> str:
        calls["n"] += 1
        return _one_skill_runner()(ctx, prompt)

    first = skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=counting_runner)
    second = skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=counting_runner)

    assert first.action == "distilled"
    assert second.action == "skip"
    assert calls["n"] == 1


def test_distill_disabled_by_default(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()  # memory_to_skill disabled by default

    result = skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=_one_skill_runner())

    assert result.action == "disabled"
    assert result.skipped is True


def test_distill_failure_records_state(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    calls = 0

    def runner(ctx, prompt: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("native runner failed")
        return json.dumps({"skills": []})

    with pytest.raises(RuntimeError, match="native runner failed"):
        skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=runner)

    state = json.loads((project / ".memsearch" / ".maintenance-state.json").read_text(encoding="utf-8"))
    task_state = state["claude-code.memory_to_skill"]
    assert task_state["last_action"] == "error"
    _assert_offset_timestamp(task_state["last_checked_at"])
    _assert_offset_timestamp(task_state["last_failed_at"])
    assert task_state["failed_input_digest"].startswith("sha256:")
    assert "native runner failed" in task_state["last_error"]

    retry = skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=runner)
    assert retry.action == "none"
    assert calls == 2


def test_install_copies_to_paths_and_updates_meta(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)
    skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=_one_skill_runner())

    dest = project / ".claude" / "skills"
    installed = skills_mod.install("run-tests", [str(dest)], project_dir=project)

    assert installed == [str(dest / "run-tests" / "SKILL.md")]
    assert (dest / "run-tests" / "SKILL.md").is_file()

    meta_path = project / ".memsearch" / "skill-candidates" / "run-tests" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["status"] == "installed"
    assert meta["content_hash"].startswith("gitblob:")
    assert meta["installed_hash"] == meta["content_hash"]
    _assert_offset_timestamp(meta["installed_at"])
    _assert_offset_timestamp(meta["updated_at"])
    assert meta["installed_paths"] == installed
    listed = skills_mod.list_candidates(project / ".memsearch")
    assert listed[0]["pending_install"] is False


def test_install_missing_candidate_raises(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    with pytest.raises(ValueError, match="no candidate skill"):
        skills_mod.install("nope", [str(project / ".claude" / "skills")], project_dir=project)


def test_install_empty_paths_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no install paths"):
        skills_mod.install("x", [], project_dir=tmp_path)


def test_parse_distill_response_filters_incomplete() -> None:
    raw = json.dumps(
        {
            "skills": [
                {"name": "ok", "description": "d", "body": "b"},
                {"name": "no-body", "description": "d", "body": ""},
                {"name": "no-desc", "description": "", "body": "b"},
                "not-a-dict",
            ]
        }
    )
    parsed = skills_mod._parse_distill_response(raw)
    assert [p["name"] for p in parsed] == ["ok"]


def _body_runner(body: str, name: str = "run-tests"):
    def runner(ctx, prompt: str) -> str:
        return json.dumps(
            {
                "skills": [
                    {
                        "name": name,
                        "description": "Run the project's test suite.",
                        "body": body,
                        "occurrences": 3,
                        "sources": ["2026-06-12.md"],
                    }
                ]
            }
        )

    return runner


def test_distill_evolves_existing_candidate_body(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    skills_mod.distill(
        platform="claude-code", project_dir=project, cfg=cfg, llm_runner=_body_runner("## v1\n\n1. pytest")
    )
    second = skills_mod.distill(
        platform="claude-code",
        project_dir=project,
        cfg=cfg,
        force=True,  # force, since the input journals are unchanged
        llm_runner=_body_runner("## v2\n\n1. pytest -x --ff"),
    )

    assert second.updated == ["run-tests"]
    assert second.created == []
    body = (project / ".memsearch" / "skill-candidates" / "run-tests" / "SKILL.md").read_text(encoding="utf-8")
    assert "pytest -x --ff" in body  # evolved in place


def test_installed_skill_source_keeps_evolving(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    skills_mod.distill(
        platform="claude-code", project_dir=project, cfg=cfg, llm_runner=_body_runner("## v1\n\n1. pytest")
    )
    skills_mod.install("run-tests", [str(project / ".claude" / "skills")], project_dir=project)

    # The store source keeps evolving even after install; the installed copy is a
    # snapshot that only changes on a later, deliberate re-install.
    result = skills_mod.distill(
        platform="claude-code",
        project_dir=project,
        cfg=cfg,
        force=True,
        llm_runner=_body_runner("## v2\n\n1. pytest -x --ff"),
    )

    assert result.updated == ["run-tests"]
    source = (project / ".memsearch" / "skill-candidates" / "run-tests" / "SKILL.md").read_text(encoding="utf-8")
    assert "pytest -x --ff" in source  # source evolved
    installed_copy = (project / ".claude" / "skills" / "run-tests" / "SKILL.md").read_text(encoding="utf-8")
    assert "pytest -x --ff" not in installed_copy  # snapshot unchanged until re-install
    listed = skills_mod.list_candidates(project / ".memsearch")
    assert listed[0]["pending_install"] is True
    assert listed[0]["pending_reason"] == "updated"
    assert listed[0]["installed_hash"] != listed[0]["content_hash"]


def test_candidate_review_summary_counts_pending_versions(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    skills_mod.distill(
        platform="claude-code",
        project_dir=project,
        cfg=cfg,
        llm_runner=_body_runner("## v1\n\n1. pytest", name="installed-skill"),
    )
    skills_mod.install("installed-skill", [str(project / ".claude" / "skills")], project_dir=project)
    skills_mod.distill(
        platform="claude-code",
        project_dir=project,
        cfg=cfg,
        force=True,
        llm_runner=_body_runner("## v2\n\n1. pytest -x --ff", name="installed-skill"),
    )
    skills_mod.add(
        "New Flow",
        "Capture a new flow. Use when asked to capture this flow.",
        "## New flow\n\n1. Do the thing",
        project_dir=project,
    )

    summary = skills_mod.candidate_review_summary(project / ".memsearch")

    assert summary["candidate_count"] == 2
    assert summary["pending_count"] == 2
    assert summary["new_count"] == 1
    assert summary["updated_count"] == 1
    assert summary["pending_names"] == ["installed-skill", "new-flow"]
    assert skills_mod.format_candidate_hint(summary).startswith("SKILLS: 2 candidate skill version(s) pending install")


def test_installed_candidate_with_legacy_meta_is_pending(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    skill_dir = project / ".memsearch" / "skill-candidates" / "legacy"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: legacy\n---\n\n## Legacy\n", encoding="utf-8")
    (skill_dir / "meta.json").write_text(
        json.dumps(
            {
                "name": "legacy",
                "status": "installed",
                "description": "Legacy installed skill.",
                "installed_paths": [str(project / ".agents" / "skills" / "legacy" / "SKILL.md")],
            }
        ),
        encoding="utf-8",
    )

    listed = skills_mod.list_candidates(project / ".memsearch")

    assert listed[0]["content_hash"].startswith("gitblob:")
    assert listed[0]["pending_install"] is True
    assert listed[0]["pending_reason"] == "updated"


def test_skill_file_hash_normalizes_crlf(tmp_path: Path) -> None:
    path = tmp_path / "SKILL.md"
    path.write_bytes(b"---\r\nname: demo\r\n---\r\n\r\n## Body\r\n")
    expected = skills_mod._git_blob_hash("---\nname: demo\n---\n\n## Body\n")
    assert skills_mod._skill_file_hash(path) == expected


def test_installed_crlf_store_is_not_flagged_pending(tmp_path: Path) -> None:
    """A store written by Windows text mode (CRLF bytes) must not stay pending."""
    project = tmp_path / "repo"
    skills_mod.add("demo", "Demo skill. Use when testing.", "## Demo\n\n1. step", project_dir=project)
    skill_dir = project / ".memsearch" / "skill-candidates" / "demo"
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")

    # Simulate an affected Windows store: CRLF bytes on disk while the hashes
    # in meta.json were recorded from LF-normalized text.
    (skill_dir / "SKILL.md").write_bytes(skill_md.replace("\n", "\r\n").encode("utf-8"))
    meta_path = skill_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["status"] = "installed"
    meta["content_hash"] = skills_mod._git_blob_hash(skill_md)
    meta["installed_hash"] = meta["content_hash"]
    meta["installed_paths"] = [str(project / ".claude" / "skills" / "demo" / "SKILL.md")]
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    listed = skills_mod.list_candidates(project / ".memsearch")
    assert listed[0]["pending_install"] is False
    assert "pending_reason" not in listed[0]


def test_skill_md_writes_keep_lf_line_endings(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=_one_skill_runner())
    store_md = project / ".memsearch" / "skill-candidates" / "run-tests" / "SKILL.md"
    assert b"\r\n" not in store_md.read_bytes()

    dest = project / ".claude" / "skills"
    skills_mod.install("run-tests", [str(dest)], project_dir=project)
    assert b"\r\n" not in (dest / "run-tests" / "SKILL.md").read_bytes()


def test_cli_skills_status_outputs_hint(tmp_path: Path, monkeypatch) -> None:
    from click.testing import CliRunner

    from memsearch.cli import cli

    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    skills_mod.add(
        "Review Me",
        "Review this candidate. Use when testing skill status.",
        "## Review\n\n1. Check it",
        project_dir=project,
    )

    result = CliRunner().invoke(cli, ["skills", "status", "--hint"])

    assert result.exit_code == 0
    assert "SKILLS: 1 candidate skill version(s) pending install" in result.output


def test_load_template_respects_custom_prompt(tmp_path: Path) -> None:
    custom = tmp_path / "my_distill.txt"
    custom.write_text("CUSTOM DISTILL TEMPLATE {{MIN_OCCURRENCES}}", encoding="utf-8")
    cfg = MemSearchConfig()
    cfg.prompts.memory_to_skill = str(custom)

    assert skills_mod._load_template(cfg).startswith("CUSTOM DISTILL TEMPLATE")
    # Falls back to the packaged default when no override is configured.
    assert "distilling reusable skills" in skills_mod._load_template()


def test_config_set_paths_parses_json_list(tmp_path: Path, monkeypatch) -> None:
    from memsearch.config import GLOBAL_CONFIG_PATH, load_config_file, set_config_value

    monkeypatch.chdir(tmp_path)
    set_config_value(
        "plugins.claude-code.memory_to_skill.paths",
        '[".claude/skills", "~/.codex/skills"]',
    )
    data = load_config_file(GLOBAL_CONFIG_PATH)
    assert data["plugins"]["claude-code"]["memory_to_skill"]["paths"] == [".claude/skills", "~/.codex/skills"]


def test_add_persists_candidate_without_llm(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    slug = skills_mod.add(
        "My Deploy Flow", "Deploy to staging. Use when asked to deploy.", "## Deploy\n\n1. push", project_dir=project
    )

    assert slug == "my-deploy-flow"
    skill_dir = project / ".memsearch" / "skill-candidates" / "my-deploy-flow"
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8").startswith("---\nname: my-deploy-flow\n")
    meta = json.loads((skill_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "candidate"
    assert (project / ".memsearch" / "skill-candidates" / ".git").is_dir()


def test_add_rejects_empty_body(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="description and a body"):
        skills_mod.add("x", "desc", "   ", project_dir=tmp_path)


def test_distill_runs_when_disabled_if_require_enabled_false(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()  # memory_to_skill disabled by default

    result = skills_mod.distill(
        platform="claude-code", project_dir=project, cfg=cfg, require_enabled=False, llm_runner=_one_skill_runner()
    )

    assert result.action == "distilled"
    assert result.created == ["run-tests"]


def test_distill_honors_custom_input_dir(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)  # default location, with different content
    custom = tmp_path / "journals"
    custom.mkdir()
    (custom / "2026-06-13.md").write_text("### 11:00\n- CUSTOM-INPUT-DIR marker.\n", encoding="utf-8")

    cfg = MemSearchConfig()
    _enable(cfg)
    cfg.plugins.claude_code.memory_to_skill.input_dir = str(custom)

    captured = {}

    def runner(ctx, prompt: str) -> str:
        captured["prompt"] = prompt
        return json.dumps({"skills": []})

    skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, llm_runner=runner)
    assert "CUSTOM-INPUT-DIR marker" in captured["prompt"]


def test_revision_prompt_includes_current_body(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    _seed_memory(project)
    cfg = MemSearchConfig()
    _enable(cfg)

    skills_mod.distill(
        platform="claude-code",
        project_dir=project,
        cfg=cfg,
        llm_runner=_body_runner("## v1 body\n\n1. UNIQUE-OLD-STEP"),
    )

    captured = {}

    def checking_runner(ctx, prompt: str) -> str:
        captured["prompt"] = prompt
        return json.dumps({"skills": []})

    skills_mod.distill(platform="claude-code", project_dir=project, cfg=cfg, force=True, llm_runner=checking_runner)
    # The model must see the current body when revising, not just name/description.
    assert "UNIQUE-OLD-STEP" in captured["prompt"]


def test_cli_distill_native_gives_guidance_not_crash(monkeypatch) -> None:
    from click.testing import CliRunner

    from memsearch import cli as cli_module
    from memsearch.cli import cli

    # Default config => native provider; standalone CLI distill cannot run native.
    monkeypatch.setattr(cli_module, "resolve_config", lambda *_a, **_k: MemSearchConfig())
    result = CliRunner().invoke(cli, ["skills", "distill", "--plugin", "codex"])

    assert result.exit_code == 2
    assert "needs an API provider" in result.stderr
    assert "Native maintenance providers" not in (result.stderr + result.output)  # no raw traceback
