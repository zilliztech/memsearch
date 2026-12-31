"""Tests for reusable lesson extraction maintenance and thresholded lesson recall."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch import config as config_module
from memsearch import maintenance
from memsearch.config import MemSearchConfig, get_config_value, resolve_config, set_config_value
from memsearch.core import MemSearch
from memsearch.store import MilvusStore


class _FakeEmbedder:
    dimension = 4

    async def embed(self, texts):
        vectors = []
        for text in texts:
            lower = text.lower()
            if "atomic" in lower or "rename" in lower or "watcher" in lower:
                vectors.append([1.0, 0.0, 0.0, 0.0])
            elif "regex" in lower or "200 ms" in lower:
                vectors.append([0.0, 1.0, 0.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0, 0.0])
        return vectors


@pytest.fixture
def mem(tmp_path: Path):
    store = MilvusStore(uri=str(tmp_path / "test.db"), dimension=4, _create_if_missing=True)
    m = MemSearch.__new__(MemSearch)
    m._store, m._embedder, m._reranker_model = store, _FakeEmbedder(), ""
    yield m
    store.close()


def test_lessons_config_defaults_and_set_get(tmp_path: Path, monkeypatch) -> None:
    global_cfg = tmp_path / "global.toml"
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_PATH", global_cfg)
    monkeypatch.setattr(config_module, "PROJECT_CONFIG_PATH", tmp_path / ".memsearch.toml")

    cfg = MemSearchConfig()
    assert cfg.prompts.lessons == ""
    assert cfg.plugins.claude_code.lessons.enabled is False
    assert cfg.plugins.claude_code.lessons.provider == "native"
    assert cfg.plugins.claude_code.lessons.min_interval_hours == 24
    assert cfg.plugins.claude_code.lessons.input_dir == ".memsearch/memory"
    assert cfg.plugins.claude_code.lessons.output_file == ".memsearch/LESSONS.md"

    set_config_value("plugins.claude-code.lessons.enabled", "true")
    set_config_value("plugins.claude-code.lessons.output_file", ".memsearch/custom-lessons.md")
    set_config_value("prompts.lessons", "/tmp/custom-lessons.txt")

    resolved = resolve_config()
    assert resolved.plugins.claude_code.lessons.enabled is True
    assert resolved.plugins.claude_code.lessons.output_file == ".memsearch/custom-lessons.md"
    assert resolved.prompts.lessons == "/tmp/custom-lessons.txt"
    assert get_config_value("plugins.claude-code.lessons.enabled", resolved) is True


def test_lessons_prompt_template_loads_and_covers_structure() -> None:
    cfg = MemSearchConfig()
    template = maintenance._load_prompt_template("lessons", cfg)
    assert "{{AGENT_NAME}}" in template
    assert "{{OUTPUT_FILE}}" in template
    assert "When:" in template
    assert "Rule:" in template
    assert "Why:" in template
    assert "Tried:" in template
    assert "Superseded" in template
    assert '"action":"replace"' in template or '"action": "replace"' in template


def test_lessons_maintenance_disabled_by_default(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    memory = project / ".memsearch" / "memory"
    memory.mkdir(parents=True)
    (memory / "2026-12-30.md").write_text("- Fixed flaky watcher test with atomic rename.\n", encoding="utf-8")

    cfg = MemSearchConfig()
    calls: list[str] = []
    results = maintenance.run_due_tasks(
        platform="claude-code",
        project_dir=project,
        cfg=cfg,
        llm_runner=lambda ctx, prompt: calls.append(ctx.task) or '{"action":"none"}',
    )

    lessons_result = next(r for r in results if r.task == "lessons")
    assert lessons_result.action == "disabled"
    assert lessons_result.skipped is True
    assert calls == []
    assert not (project / ".memsearch" / "LESSONS.md").exists()


def test_lessons_maintenance_extracts_and_preserves_superseded(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    memory = project / ".memsearch" / "memory"
    memory.mkdir(parents=True)
    (memory / "2026-12-30.md").write_text(
        "- Flaky file-watcher CI test fixed by writing to a temp file and renaming over the original.\n",
        encoding="utf-8",
    )

    cfg = MemSearchConfig()
    cfg.plugins.claude_code.lessons.enabled = True
    cfg.plugins.claude_code.lessons.min_interval_hours = 0

    first_doc = (
        "# Lessons\n\n"
        "## Active Lessons\n\n"
        "### Atomic writes in file-watcher tests\n"
        "- **When:** a file-watcher reload test passes locally but fails on CI with extra reloads\n"
        "- **Rule:** Write to a temporary file and rename it over the watched file.\n"
        "- **Why:** Rewriting in place lets the watcher read a half-written file on slow runners.\n"
    )
    second_doc = (
        "# Lessons\n\n"
        "## Active Lessons\n\n"
        "### Atomic writes in file-watcher tests (same-filesystem temp dir)\n"
        "- **When:** a file-watcher reload test passes locally but fails on CI with extra reloads\n"
        "- **Rule:** Create the temporary file in the watched directory before renaming.\n"
        "- **Why:** Cross-device renames from /tmp fail with EXDEV on container runners.\n\n"
        "## Superseded Lessons\n\n"
        "### Atomic writes in file-watcher tests\n"
        "- **Replaced by:** Atomic writes in file-watcher tests (same-filesystem temp dir)\n"
        "- **Rule:** Write to a temporary file and rename it over the watched file.\n"
    )

    prompts_seen: list[str] = []
    responses = iter(
        [
            json.dumps({"action": "replace", "reason": "Added watcher lesson", "content": first_doc}),
            json.dumps({"action": "replace", "reason": "Updated watcher lesson", "content": second_doc}),
        ]
    )

    def fake_runner(ctx, prompt: str) -> str:
        assert ctx.task == "lessons"
        prompts_seen.append(prompt)
        return next(responses)

    first_results = maintenance.run_due_tasks(
        platform="claude-code", project_dir=project, cfg=cfg, llm_runner=fake_runner
    )
    lessons_file = project / ".memsearch" / "LESSONS.md"
    assert next(r for r in first_results if r.task == "lessons").action == "replace"
    assert lessons_file.read_text(encoding="utf-8") == first_doc

    # Second run with unchanged journals skips.
    skipped_results = maintenance.run_due_tasks(
        platform="claude-code", project_dir=project, cfg=cfg, llm_runner=fake_runner
    )
    assert next(r for r in skipped_results if r.task == "lessons").action == "skip"
    assert len(prompts_seen) == 1

    # New journal entry triggers an update that sees the existing LESSONS.md and preserves superseded entries.
    (memory / "2026-12-31.md").write_text(
        "- Temp file in /tmp failed with EXDEV on container CI; create temp file in the watched directory.\n",
        encoding="utf-8",
    )
    second_results = maintenance.run_due_tasks(
        platform="claude-code", project_dir=project, cfg=cfg, llm_runner=fake_runner
    )
    assert next(r for r in second_results if r.task == "lessons").action == "replace"
    assert "Atomic writes in file-watcher tests" in prompts_seen[1]
    updated = lessons_file.read_text(encoding="utf-8")
    assert "## Superseded Lessons" in updated
    assert "Replaced by:" in updated


async def test_search_lessons_only_with_min_score_threshold(mem: MemSearch, tmp_path: Path) -> None:
    lessons = tmp_path / ".memsearch" / "LESSONS.md"
    journal = tmp_path / ".memsearch" / "memory" / "2026-12-30.md"
    lessons.parent.mkdir(parents=True, exist_ok=True)
    journal.parent.mkdir(parents=True, exist_ok=True)
    lessons.write_text("# Lessons\n", encoding="utf-8")
    journal.write_text("# Journal\n", encoding="utf-8")

    mem._store.upsert(
        [
            {
                "chunk_hash": "lesson_watcher",
                "embedding": [1.0, 0.0, 0.0, 0.0],
                "content": "When a file-watcher test is flaky on CI, use atomic temp-file rename.",
                "source": str(lessons),
                "heading": "Atomic writes in file-watcher tests",
                "heading_level": 3,
                "start_line": 1,
                "end_line": 4,
            },
            {
                "chunk_hash": "lesson_regex",
                "embedding": [0.0, 1.0, 0.0, 0.0],
                "content": "When running regex speed tests, avoid a hard 200 ms CI threshold.",
                "source": str(lessons),
                "heading": "Regex speed test threshold",
                "heading_level": 3,
                "start_line": 6,
                "end_line": 9,
            },
            {
                "chunk_hash": "journal_watcher",
                "embedding": [1.0, 0.0, 0.0, 0.0],
                "content": "Today we debugged the file-watcher atomic rename test.",
                "source": str(journal),
                "heading": "Session 10:00",
                "heading_level": 2,
                "start_line": 1,
                "end_line": 3,
            },
        ]
    )

    # Scoped to LESSONS.md: never returns journal chunks.
    hits = await mem.search("file-watcher atomic rename", top_k=3, source_prefix=lessons)
    assert hits
    assert all(hit["source"] == str(lessons) for hit in hits)
    top_score = hits[0]["score"]

    # Threshold at or below top_score keeps matching lesson(s).
    filtered = await mem.search(
        "file-watcher atomic rename",
        top_k=3,
        source_prefix=lessons,
        min_score=top_score,
    )
    assert filtered
    assert all(hit["score"] >= top_score for hit in filtered)

    # Threshold above all scores returns nothing.
    none_hits = await mem.search(
        "file-watcher atomic rename",
        top_k=3,
        source_prefix=lessons,
        min_score=top_score + 0.01,
    )
    assert none_hits == []

    with pytest.raises(ValueError, match="min_score"):
        await mem.search("file-watcher", min_score=float("nan"))


def test_cli_search_passes_min_score(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeMemSearch:
        def __init__(self, **kwargs):
            pass

        async def search(self, query, *, top_k=10, source_prefix=None, min_score=None):
            captured["query"] = query
            captured["top_k"] = top_k
            captured["source_prefix"] = source_prefix
            captured["min_score"] = min_score
            return []

        def close(self):
            pass

    monkeypatch.setattr("memsearch.core.MemSearch", FakeMemSearch)
    runner = CliRunner()
    result = runner.invoke(
        cli_module.cli,
        [
            "search",
            "watcher flaky",
            "--source-prefix",
            ".memsearch/LESSONS.md",
            "--top-k",
            "3",
            "--min-score",
            "0.75",
            "--json-output",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []
    assert captured == {
        "query": "watcher flaky",
        "top_k": 3,
        "source_prefix": ".memsearch/LESSONS.md",
        "min_score": 0.75,
    }
