"""Exercise the wizard's real prompts, config resolution, and TOML writes."""

from copy import deepcopy

import pytest
from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch import config as config_module
from memsearch.config import load_config_file, save_config


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    target = tmp_path / "config.toml"
    for module in (cli_module, config_module):
        monkeypatch.setattr(module, "GLOBAL_CONFIG_PATH", target)
        monkeypatch.setattr(module, "PROJECT_CONFIG_PATH", tmp_path / ".memsearch.toml")
    monkeypatch.chdir(tmp_path)
    return target, CliRunner()


def _run(runner, answers):
    # Accept the 14 common Milvus/embedding/chunking/watch/LLM prompts first.
    return runner.invoke(cli_module.cli, ["config", "init"], input="\n" * 14 + "\n".join(answers) + "\n")


def test_real_prompts_configure_only_pi(wizard):
    target, runner = wizard
    result = _run(runner, ["n"] * 5 + ["y", "y", "native", "summary-small", "n"] + [""] * 6)

    assert result.exit_code == 0, result.output
    assert load_config_file(target)["plugins"] == {
        "pi": {"summarize": {"enabled": True, "provider": "native", "model": "summary-small"}}
    }
    assert "Codex summarize provider" not in result.output
    assert "project review enabled" not in result.output


def test_real_prompts_edit_pi_maintenance_preserves_skipped_plugins(wizard):
    target, runner = wizard
    skipped = {
        "summarize": {"enabled": True, "provider": "team", "model": "summary-small"},
        "project_review": {
            "enabled": True,
            "provider": "team",
            "model": "review-small",
            "min_interval_hours": 7,
            "input_dir": "custom/memory",
            "output_file": "custom/project.md",
        },
        "memory_to_skill": {"enabled": True, "provider": "team", "min_occurrences": 4},
    }
    provider = {"type": "openai", "base_url": "https://example.test/v1", "api_key": "env:TEAM_TEST_KEY"}
    save_config({"plugins": {"codex": skipped, "workbuddy": skipped}, "llm": {"providers": {"team": provider}}}, target)
    # Skip all summary sections; configure only Pi maintenance and enable project review.
    result = _run(runner, ["n"] * 6 + ["y"] + ["n"] * 5 + ["y", "y"] + [""] * 5 + ["n", "n", "n"] + [""] * 6)

    assert result.exit_code == 0, result.output
    saved = load_config_file(target)
    assert saved["plugins"]["codex"] == skipped
    assert saved["plugins"]["workbuddy"] == skipped
    assert saved["llm"]["providers"]["team"] == provider
    assert saved["plugins"]["pi"]["project_review"]["enabled"] is True
    assert "Codex project review enabled" not in result.output
    assert "Claude Code project review enabled" not in result.output


def test_real_prompts_keep_disabled_summary_on_default_answers(wizard):
    target, runner = wizard
    settings = {"enabled": False, "provider": "team", "model": "summary-small"}
    save_config({"plugins": {"pi": {"summarize": settings}}}, target)
    # Pi's configuration gate defaults to yes, but its enabled flag stays false.
    result = _run(runner, [""] * 14)

    assert result.exit_code == 0, result.output
    assert load_config_file(target)["plugins"]["pi"]["summarize"] == settings
    assert "Pi automatic summaries enabled [y/N]" in result.output
    assert "Pi summarize provider" not in result.output


@pytest.mark.parametrize("task", ["summarize", "project_review", "user_profile", "lessons", "memory_to_skill"])
def test_real_prompts_disable_task_preserves_its_settings(wizard, task):
    target, runner = wizard
    settings = {"enabled": True, "provider": "team", "model": "small"}
    if task != "summarize":
        settings.update(min_interval_hours=8, input_dir="custom/memory")
        if task == "memory_to_skill":
            settings["min_occurrences"] = 5
        else:
            settings["output_file"] = "custom/notes.md"
    save_config({"plugins": {"pi": {task: settings}}}, target)
    if task == "summarize":
        answers = ["n"] * 5 + ["y", "n", "n"]
    else:
        answers = ["n"] * 6 + ["y"] + ["n"] * 5 + ["y", "n", "n", "n", "n"]
    result = _run(runner, answers + [""] * 6)

    assert result.exit_code == 0, result.output
    expected = deepcopy(settings)
    expected["enabled"] = False
    assert load_config_file(target)["plugins"]["pi"][task] == expected
    assert f"Pi {task.replace('_', ' ')} provider" not in result.output


def test_real_prompts_skip_all_preserves_existing_plugin_settings(wizard):
    target, runner = wizard
    plugins = {"pi": {"summarize": {"enabled": True, "provider": "team", "model": "small"}}}
    save_config({"plugins": plugins}, target)
    result = _run(runner, ["n"] * 7 + [""] * 6)

    assert result.exit_code == 0, result.output
    assert load_config_file(target)["plugins"] == plugins


def test_real_prompts_abort_preserves_file_bytes(wizard):
    target, runner = wizard
    original = '# Keep my comments\n[plugins.pi.summarize]\nmodel = "small"\n'
    target.write_text(original)
    result = _run(runner, ["n"])

    assert result.exit_code == 1, result.output
    assert "Aborted!" in result.output
    assert target.read_text() == original


def test_config_dataclass_positional_arguments_keep_model_second():
    embedding = config_module.EmbeddingConfig("onnx", "embedding-model", 16, "https://example.test", "key")
    llm = config_module.LLMConfig("openai", "summary-model", "https://example.test", "key")
    provider = config_module.LLMProviderConfig("openai", "summary-model", "https://example.test", "key")
    assert (embedding.model, embedding.batch_size, embedding.base_url) == (
        "embedding-model",
        16,
        "https://example.test",
    )
    assert llm.model == provider.model == "summary-model"
    assert llm.base_url == provider.base_url == "https://example.test"


@pytest.mark.parametrize(("project", "prompts"), [(True, 2), (False, 7)])
def test_chunk_size_reprompts_for_zero(wizard, project, prompts):
    target, runner = wizard
    args = ["config", "init"]
    if project:
        args.append("--project")
        target = config_module.PROJECT_CONFIG_PATH
    result = runner.invoke(cli_module.cli, args, input="\n" * prompts + "0\n1\n" + "\n" * 30)
    assert result.exit_code == 0, result.output
    assert load_config_file(target)["chunking"]["max_chunk_size"] == 1
