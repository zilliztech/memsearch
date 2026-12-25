from __future__ import annotations

import os
from pathlib import Path

from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch.cli import cli
from memsearch.config import save_config


class DummyMemSearch:
    last_source = None
    last_prompt_template = None

    async def compact(self, **kwargs):
        DummyMemSearch.last_source = kwargs["source"]
        DummyMemSearch.last_prompt_template = kwargs["prompt_template"]
        return ""

    def close(self) -> None:
        pass


def test_normalize_compact_source_resolves_existing_relative_path(tmp_path: Path):
    note = tmp_path / "memory" / "old-notes.md"
    note.parent.mkdir()
    note.write_text("# note\n")

    cwd = Path.cwd()
    try:
        os.chdir(tmp_path)
        normalized = cli_module._normalize_compact_source("./memory/old-notes.md")
    finally:
        os.chdir(cwd)

    assert normalized == str(note.resolve())


def test_normalize_compact_source_expands_user_home(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    note = home / "memory" / "old-notes.md"
    note.parent.mkdir(parents=True)
    note.write_text("# note\n")

    monkeypatch.setenv("HOME", str(home))
    # Windows resolves '~' via USERPROFILE first; without this the expansion
    # lands in the real user profile and the test fails (or pollutes it).
    monkeypatch.setenv("USERPROFILE", str(home))

    normalized = cli_module._normalize_compact_source("~/memory/old-notes.md")

    assert normalized == str(note.resolve())


def test_normalize_compact_source_leaves_non_path_filters_unchanged() -> None:
    source = "session:abc123"

    assert cli_module._normalize_compact_source(source) == source


def test_compact_shows_matched_source_when_no_chunks(monkeypatch, tmp_path: Path):
    note = tmp_path / "memory" / "old-notes.md"
    note.parent.mkdir()
    note.write_text("# note\n")

    monkeypatch.setattr("memsearch.core.MemSearch", lambda **kwargs: DummyMemSearch())

    runner = CliRunner()
    result = runner.invoke(cli, ["compact", "--source", str(note)])

    assert result.exit_code == 0
    assert DummyMemSearch.last_source == str(note.resolve())
    assert f"No chunks matched source: {note.resolve()}" in result.output


def test_compact_reads_prompt_file_and_passes_template(monkeypatch, tmp_path: Path):
    note = tmp_path / "memory" / "old-notes.md"
    note.parent.mkdir()
    note.write_text("# note\n")
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Summarize carefully:\n{chunks}\n", encoding="utf-8")

    monkeypatch.setattr("memsearch.core.MemSearch", lambda **kwargs: DummyMemSearch())

    runner = CliRunner()
    result = runner.invoke(cli, ["compact", "--source", str(note), "--prompt-file", str(prompt_file)])

    assert result.exit_code == 0
    assert DummyMemSearch.last_prompt_template == "Summarize carefully:\n{chunks}\n"


def _run_compact(monkeypatch, tmp_path: Path, config: dict, args: list[str]) -> dict:
    """Run `memsearch compact` against a global config and return the kwargs it passes on."""
    cfg_path = tmp_path / "config.toml"
    save_config(config, cfg_path)
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", cfg_path)
    monkeypatch.setattr("memsearch.config.PROJECT_CONFIG_PATH", tmp_path / "nope.toml")

    captured: dict = {}

    class RecordingMemSearch:
        async def compact(self, **kwargs):
            captured.update(kwargs)
            return ""

        def close(self) -> None:
            pass

    monkeypatch.setattr("memsearch.core.MemSearch", lambda **kwargs: RecordingMemSearch())
    result = CliRunner().invoke(cli, ["compact", *args])
    assert result.exit_code == 0, result.output
    return captured


def test_compact_llm_flags_override_llm_config(monkeypatch, tmp_path: Path):
    config = {
        "llm": {
            "provider": "openai",
            "model": "config-model",
            "base_url": "https://config.example.com/v1",
            "api_key": "config-key",
        }
    }
    flags = {
        "--llm-provider": "anthropic",
        "--llm-model": "flag-model",
        "--llm-base-url": "https://flag.example.com/v1",
        "--llm-api-key": "flag-key",
    }

    captured = _run_compact(monkeypatch, tmp_path, config, [part for item in flags.items() for part in item])

    assert captured["llm_provider"] == "anthropic"
    assert captured["llm_model"] == "flag-model"
    assert captured["llm_base_url"] == "https://flag.example.com/v1"
    assert captured["llm_api_key"] == "flag-key"


def test_compact_key_flag_overrides_missing_legacy_env_ref(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("MEMSEARCH_TEST_LEGACY_KEY", raising=False)
    config = {"compact": {"api_key": "env:MEMSEARCH_TEST_LEGACY_KEY", "llm_model": "legacy-model"}}

    captured = _run_compact(monkeypatch, tmp_path, config, ["--llm-api-key", "flag-key"])

    assert captured["llm_api_key"] == "flag-key"
    assert captured["llm_model"] == "legacy-model"


def test_compact_url_flag_keeps_configured_key_and_model(monkeypatch, tmp_path: Path):
    config = {"llm": {"base_url": "https://config.example.com/v1", "api_key": "config-key", "model": "config-model"}}

    captured = _run_compact(monkeypatch, tmp_path, config, ["--llm-base-url", "https://flag.example.com/v1"])

    assert captured["llm_base_url"] == "https://flag.example.com/v1"
    assert captured["llm_api_key"] == "config-key"
    assert captured["llm_model"] == "config-model"


def test_compact_prompt_file_flag_overrides_prompts_config(monkeypatch, tmp_path: Path):
    config_prompt = tmp_path / "config-prompt.txt"
    config_prompt.write_text("From config:\n{chunks}\n", encoding="utf-8")
    flag_prompt = tmp_path / "flag-prompt.txt"
    flag_prompt.write_text("From flag:\n{chunks}\n", encoding="utf-8")

    captured = _run_compact(
        monkeypatch,
        tmp_path,
        {"prompts": {"compact": str(config_prompt)}},
        ["--prompt-file", str(flag_prompt)],
    )

    assert captured["prompt_template"] == "From flag:\n{chunks}\n"


def test_compact_flags_and_llm_config_override_deprecated_compact_config(monkeypatch, tmp_path: Path):
    config = {
        "llm": {"provider": "gemini"},
        "compact": {"llm_provider": "openai", "llm_model": "legacy-model", "base_url": "https://legacy.example.com/v1"},
    }

    captured = _run_compact(monkeypatch, tmp_path, config, ["--llm-model", "flag-model"])

    assert captured["llm_provider"] == "gemini"
    assert captured["llm_model"] == "flag-model"
    assert captured["llm_base_url"] == "https://legacy.example.com/v1"


def test_summarize_uses_named_provider(monkeypatch, tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    save_config(
        {
            "llm": {
                "providers": {
                    "openai": {
                        "type": "openai",
                        "model": "provider-model",
                        "api_key": "env:OPENAI_API_KEY",
                    }
                }
            },
            "plugins": {
                "codex": {
                    "summarize": {
                        "provider": "openai",
                        "model": "plugin-model",
                    }
                }
            },
        },
        cfg_path,
    )
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", cfg_path)
    monkeypatch.setattr("memsearch.config.PROJECT_CONFIG_PATH", tmp_path / "nope.toml")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    captured = {}

    async def fake_summarize_text(prompt, **kwargs):
        captured["prompt"] = prompt
        captured.update(kwargs)
        return "- summarized"

    monkeypatch.setattr("memsearch.compact.summarize_text", fake_summarize_text)

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["summarize", "--plugin", "codex", "--agent-name", "Codex"],
        input="[User]: hello\n[Codex]: hi",
    )

    assert result.exit_code == 0
    assert result.output.strip() == "- summarized"
    assert "between User and Codex" in captured["prompt"]
    assert "third-person note-taker" in captured["prompt"]
    assert "2-10 bullet points" in captured["prompt"]
    assert "Do NOT answer User's question" in captured["prompt"]
    assert "important files read or edited" in captured["prompt"]
    assert "Transcript:\n[User]: hello" in captured["prompt"]
    assert captured["llm_provider"] == "openai"
    assert captured["model"] == "plugin-model"
    assert captured["api_key"] == "env:OPENAI_API_KEY"


def test_summarize_rejects_native_provider(monkeypatch, tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    save_config(
        {"plugins": {"codex": {"summarize": {"provider": "native"}}}},
        cfg_path,
    )
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", cfg_path)
    monkeypatch.setattr("memsearch.config.PROJECT_CONFIG_PATH", tmp_path / "nope.toml")

    runner = CliRunner()
    result = runner.invoke(cli, ["summarize", "--plugin", "codex"], input="hello")

    assert result.exit_code == 2
    assert "native summarization" in result.output


def test_summarize_uses_configured_fallback(monkeypatch, tmp_path: Path):
    """End to end through config: a tier serves the summary, and a total failure exits cleanly."""
    cfg_path = tmp_path / "config.toml"
    save_config(
        {
            "llm": {"providers": {"main": {"type": "openai", "model": "primary", "api_key": "sk-primary-secret"}}},
            "plugins": {"codex": {"summarize": {"provider": "main"}}},
            "summarize": {"fallback": [{"type": "gemini", "model": "backup"}]},
        },
        cfg_path,
    )
    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", cfg_path)
    monkeypatch.setattr("memsearch.config.PROJECT_CONFIG_PATH", tmp_path / "nope.toml")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    async def fail(prompt, model, **kwargs):
        raise ConnectionError(f"refused for {kwargs.get('api_key')}")

    async def answer(prompt, model, **kwargs):
        return f"- summarized by {model}"

    monkeypatch.setattr("memsearch.compact._compact_openai", fail)
    monkeypatch.setattr("memsearch.compact._compact_gemini", answer)
    runner = CliRunner()

    result = runner.invoke(cli, ["summarize", "--plugin", "codex"], input="[User]: hello")
    assert result.exit_code == 0
    assert result.stdout.strip() == "- summarized by backup"

    monkeypatch.setattr("memsearch.compact._compact_gemini", fail)
    result = runner.invoke(cli, ["summarize", "--plugin", "codex"], input="[User]: hello")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error: Summarize failed: openai/primary: ConnectionError; gemini/backup: ConnectionError" in result.stderr
    assert "sk-primary-secret" not in result.output + result.stderr
