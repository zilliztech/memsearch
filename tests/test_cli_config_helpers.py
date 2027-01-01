from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch.cli import cli
from memsearch.config import MemSearchConfig, load_config_file, save_config


def _install_wizard_responder(monkeypatch, *, confirm=None, prompt=None):
    """Answer wizard prompts without a TTY and record what was asked."""
    confirms: list[tuple[str, bool]] = []
    prompts: list[str] = []

    def fake_confirm(label, default=False, **_kwargs):
        confirms.append((label, default))
        return default if confirm is None else confirm(label, default)

    def fake_prompt(label, default="", **kwargs):
        prompts.append(label)
        return default if prompt is None else prompt(label, default, **kwargs)

    monkeypatch.setattr(cli_module.click, "confirm", fake_confirm)
    monkeypatch.setattr(cli_module.click, "prompt", fake_prompt)
    return confirms, prompts


def test_build_cli_overrides_maps_only_non_none_values() -> None:
    overrides = cli_module._build_cli_overrides(
        provider="google",
        model="gemini-embedding-001",
        batch_size=64,
        base_url=None,
        api_key="env:EMBED_KEY",
        collection="custom_chunks",
        milvus_uri="http://localhost:19530",
        milvus_token=None,
        bm25_analyzer="chinese",
        llm_provider="gemini",
        llm_model="gemini-3-flash-preview",
        prompt_file="prompts/compact.txt",
        llm_base_url="https://llm.example.com",
        llm_api_key="env:LLM_KEY",
        max_chunk_size=2048,
        overlap_lines=3,
        debounce_ms=250,
        reranker_model="cross-encoder/ms-marco-MiniLM-L-6-v2",
    )

    assert overrides == {
        "embedding": {
            "provider": "google",
            "model": "gemini-embedding-001",
            "batch_size": 64,
            "api_key": "env:EMBED_KEY",
        },
        "milvus": {
            "collection": "custom_chunks",
            "uri": "http://localhost:19530",
            "bm25_analyzer": "chinese",
        },
        "llm": {
            "provider": "gemini",
            "model": "gemini-3-flash-preview",
            "base_url": "https://llm.example.com",
            "api_key": "env:LLM_KEY",
        },
        "prompts": {
            "compact": "prompts/compact.txt",
        },
        "compact": {
            "llm_provider": "gemini",
            "llm_model": "gemini-3-flash-preview",
            "prompt_file": "prompts/compact.txt",
            "base_url": "https://llm.example.com",
            "api_key": "env:LLM_KEY",
        },
        "chunking": {
            "max_chunk_size": 2048,
            "overlap_lines": 3,
        },
        "watch": {
            "debounce_ms": 250,
        },
        "reranker": {
            "model": "cross-encoder/ms-marco-MiniLM-L-6-v2",
        },
    }


def test_cfg_to_memsearch_kwargs_translates_resolved_config() -> None:
    cfg = MemSearchConfig()
    cfg.embedding.provider = "local"
    cfg.embedding.model = "all-MiniLM-L6-v2"
    cfg.embedding.batch_size = 32
    cfg.embedding.base_url = "http://embeddings.local"
    cfg.embedding.api_key = "env:LOCAL_KEY"
    cfg.milvus.uri = "http://milvus.local:19530"
    cfg.milvus.token = "milvus-token"
    cfg.milvus.collection = "team_notes"
    cfg.milvus.bm25_analyzer = "chinese"
    cfg.chunking.max_chunk_size = 1800
    cfg.chunking.overlap_lines = 4
    cfg.indexing.ignore_files = [".gitignore"]
    cfg.indexing.exclude = ["generated/**"]
    cfg.reranker.model = ""

    kwargs = cli_module._cfg_to_memsearch_kwargs(
        cfg,
        extra_ignore_files=(".cursorignore", ".gitignore"),
        extra_exclude=("drafts/**",),
    )

    assert kwargs == {
        "embedding_provider": "local",
        "embedding_model": "all-MiniLM-L6-v2",
        "embedding_batch_size": 32,
        "embedding_base_url": "http://embeddings.local",
        "embedding_api_key": "env:LOCAL_KEY",
        "milvus_uri": "http://milvus.local:19530",
        "milvus_token": "milvus-token",
        "collection": "team_notes",
        "bm25_analyzer": "chinese",
        "max_chunk_size": 1800,
        "overlap_lines": 4,
        "ignore_files": [".gitignore", ".cursorignore"],
        "exclude": ["generated/**", "drafts/**"],
        "reranker_model": "",
    }


def test_search_default_collection_respects_config_and_explicit_cli(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The integration fallback must stay below config and explicit CLI input."""
    from memsearch import config as config_module
    from memsearch import core as core_module

    global_cfg = tmp_path / "global.toml"
    project_cfg = tmp_path / ".memsearch.toml"
    save_config({"milvus": {"collection": "global_collection"}}, global_cfg)
    save_config({"milvus": {"collection": "project_collection"}}, project_cfg)
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_PATH", global_cfg)
    monkeypatch.setattr(config_module, "PROJECT_CONFIG_PATH", project_cfg)

    created_collections: list[str] = []

    class FakeMemSearch:
        def __init__(self, **kwargs) -> None:
            created_collections.append(kwargs["collection"])

        async def search(self, _query, *, top_k, source_prefix):
            return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(core_module, "MemSearch", FakeMemSearch)
    runner = CliRunner()

    configured = runner.invoke(cli, ["search", "query", "--default-collection", "derived_collection"])
    explicit = runner.invoke(
        cli,
        [
            "search",
            "query",
            "--default-collection",
            "derived_collection",
            "--collection",
            "explicit_collection",
        ],
    )

    assert configured.exit_code == 0, configured.output
    assert explicit.exit_code == 0, explicit.output
    assert created_collections == ["project_collection", "explicit_collection"]


def test_config_init_project_writes_only_allowlisted_keys(monkeypatch) -> None:
    cfg = MemSearchConfig()
    cfg.milvus.collection = "notes"
    cfg.embedding.batch_size = 16
    cfg.chunking.max_chunk_size = 2048
    cfg.chunking.overlap_lines = 4
    cfg.watch.debounce_ms = 300
    cfg.plugins.codex.project_review.enabled = True
    cfg.prompts.project_review = "/tmp/project-review.txt"

    monkeypatch.setattr(cli_module, "resolve_config", lambda: cfg)

    runner = CliRunner()
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["config", "init", "--project"], input="\n\n\n\n\n")

        assert result.exit_code == 0
        data = load_config_file(".memsearch.toml")

    assert data == {
        "milvus": {"collection": "notes"},
        "embedding": {"batch_size": 16},
        "chunking": {"max_chunk_size": 2048, "overlap_lines": 4},
        "indexing": {"ignore_files": [".gitignore"], "exclude": []},
        "watch": {"debounce_ms": 300},
    }


def test_global_config_init_keeps_workbuddy_provider(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    provider = {"type": "openai", "model": "summary-model", "api_key": "env:SUMMARY_API_KEY"}
    save_config(
        {"llm": {"providers": {"team": provider}}, "plugins": {"workbuddy": {"summarize": {"provider": "team"}}}},
        target,
    )
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)

    result = CliRunner().invoke(cli, ["config", "init"], input="\n" * 160)
    assert result.exit_code == 0, result.output
    data = load_config_file(target)
    assert data["llm"]["providers"]["team"] == provider
    assert data["plugins"]["workbuddy"]["summarize"]["provider"] == "team"


def test_global_config_init_suggests_current_anthropic_default_model(tmp_path: Path, monkeypatch) -> None:
    """The wizard's suggested Anthropic model tracks the code default for the provider."""
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)

    captured_defaults: dict[str, object] = {}

    def fake_prompt(text, default="", **_kwargs):
        captured_defaults[text] = default
        if text == "  Provider (empty/openai/anthropic/gemini)":
            return "anthropic"
        return default

    monkeypatch.setattr(cli_module.click, "prompt", fake_prompt)
    monkeypatch.setattr(cli_module.click, "confirm", lambda _text, default=False, **_kwargs: default)

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    assert captured_defaults["  Model"] == "claude-sonnet-5-5"


def test_global_wizard_routes_antigravity_and_all_maintenance_tasks(tmp_path, monkeypatch):
    target = tmp_path / "private.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    confirms, _prompts = _install_wizard_responder(
        monkeypatch,
        confirm=lambda label, default: "Antigravity" in label or "Configure advanced maintenance" in label,
        prompt=lambda label, default, **kw: 2 if "min occurrences" in label else default,
    )
    result = CliRunner().invoke(cli, ["config", "init"])
    assert result.exit_code == 0, result.output
    assert ("  Configure Antigravity summarize routing?", False) in confirms
    cfg = load_config_file(target)["plugins"]["antigravity"]
    for name in ("summarize", "project_review", "user_profile", "memory_to_skill"):
        assert cfg[name]["enabled"] and cfg[name]["provider"] == "native"
        assert cfg[name]["model"] == "gemini-4-hydrogen-low"
    assert cfg["memory_to_skill"]["min_occurrences"] == 2


def test_antigravity_wizard_keeps_named_provider_model_fallback(tmp_path, monkeypatch):
    target = tmp_path / "private.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    _install_wizard_responder(
        monkeypatch,
        confirm=lambda label, default: "Antigravity" in label or "Configure advanced maintenance" in label,
        prompt=lambda label, default, **kw: (
            "team" if "Antigravity" in label and label.endswith("provider") else default
        ),
    )
    result = CliRunner().invoke(cli, ["config", "init"])
    assert result.exit_code == 0, result.output
    for task in load_config_file(target)["plugins"]["antigravity"].values():
        assert task["provider"] == "team" and task["model"] == ""


def test_global_wizard_pi_only_skips_unused_platforms(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    confirms, prompts = _install_wizard_responder(
        monkeypatch,
        confirm=lambda label, default: "Pi" in label,
    )

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    # Every platform gets a cheap opt-in gate that defaults to "no" for a fresh config...
    assert ("  Configure Pi summarize routing?", False) in confirms
    assert ("  Configure Claude Code summarize routing?", False) in confirms
    # ...but only the opted-in platform asks for routing details.
    detail_asked = [label for label, _default in confirms if "routing?" not in label] + prompts
    unused = ("Claude Code", "Codex", "OpenCode", "OpenClaw", "Antigravity")
    assert not [label for label in detail_asked if any(name in label for name in unused)]
    plugin_data = load_config_file(target)["plugins"]
    assert set(plugin_data) == {"pi"}
    assert plugin_data["pi"]["summarize"] == {"enabled": True, "provider": "native", "model": ""}


def test_global_wizard_disabled_summarize_skips_provider_and_model(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    _confirms, prompts = _install_wizard_responder(
        monkeypatch,
        # Opt into Pi, then answer "no" to automatic summaries.
        confirm=lambda label, default: "Pi summarize routing" in label,
    )

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    assert not [label for label in prompts if label.startswith("  Pi summarize ")]
    assert load_config_file(target)["plugins"]["pi"]["summarize"] == {"enabled": False}


def test_global_wizard_maintenance_gate_skips_entire_section(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    confirms, prompts = _install_wizard_responder(monkeypatch)

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    assert ("  Configure advanced maintenance?", False) in confirms
    asked = [label for label, _default in confirms] + prompts
    maintenance = ("project review", "user profile", "memory to skill")
    assert not [label for label in asked if any(name in label for name in maintenance)]
    assert load_config_file(target).get("plugins", {}) == {}


def test_global_wizard_disabled_maintenance_task_skips_details(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    _confirms, prompts = _install_wizard_responder(
        monkeypatch,
        confirm=lambda label, default: (
            "Configure advanced maintenance" in label
            or "Configure Pi maintenance" in label
            or "Pi project review enabled" in label
        ),
    )

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    plugin_data = load_config_file(target)["plugins"]
    assert plugin_data["pi"]["project_review"]["enabled"] is True
    assert plugin_data["pi"]["project_review"]["output_file"] == ".memsearch/PROJECT.md"
    # Disabled tasks that were never enabled are not written as no-op tables.
    assert "user_profile" not in plugin_data["pi"]
    assert "memory_to_skill" not in plugin_data["pi"]
    assert set(plugin_data) == {"pi"}
    assert "  Pi project review provider" in prompts
    assert "  Pi user profile provider" not in prompts
    assert "  Codex project review provider" not in prompts
    assert "summarize" not in plugin_data["pi"]


def test_global_wizard_preserves_skipped_settings(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    codex_summarize = {"enabled": True, "provider": "team", "model": "notes-mini"}
    pi_review = {
        "enabled": True,
        "provider": "openai",
        "model": "mini",
        "min_interval_hours": 6,
        "input_dir": "in",
        "output_file": ".memsearch/PROJECT.md",
    }
    save_config(
        {"plugins": {"codex": {"summarize": codex_summarize}, "pi": {"project_review": pi_review}}},
        target,
    )
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    # Answer "no" to every gate, leaving the configured sections untouched.
    confirms, _prompts = _install_wizard_responder(monkeypatch, confirm=lambda _label, _default: False)

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    # Configured sections make their gate default to "yes" without forcing a rewrite.
    assert ("  Configure Codex summarize routing?", True) in confirms
    assert ("  Configure Pi summarize routing?", False) in confirms
    assert ("  Configure advanced maintenance?", True) in confirms
    data = load_config_file(target)["plugins"]
    assert data["codex"]["summarize"] == codex_summarize
    assert data["pi"]["project_review"] == pi_review


def test_global_wizard_disabling_enabled_task_keeps_other_values(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    save_config(
        {"plugins": {"pi": {"project_review": {"enabled": True, "provider": "openai", "model": "mini"}}}},
        target,
    )
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    _install_wizard_responder(
        monkeypatch,
        confirm=lambda label, default: (
            False
            if "Pi project review enabled" in label
            else True
            if "Configure advanced maintenance" in label
            else default
        ),
    )

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    task = load_config_file(target)["plugins"]["pi"]["project_review"]
    assert task == {"enabled": False, "provider": "openai", "model": "mini"}


def test_config_init_preserves_explicitly_disabled_ignore_files(monkeypatch) -> None:
    cfg = MemSearchConfig()
    monkeypatch.setattr(cli_module, "resolve_config", lambda: cfg)

    runner = CliRunner()
    with runner.isolated_filesystem():
        save_config({"indexing": {"ignore_files": [], "exclude": []}}, ".memsearch.toml")
        result = runner.invoke(cli, ["config", "init", "--project"], input="\n\n\n\n\n")

        assert result.exit_code == 0
        data = load_config_file(".memsearch.toml")

    assert data["indexing"] == {"ignore_files": [], "exclude": []}


def test_config_get_prints_lowercase_booleans(monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "get_config_value", lambda _key: False)

    runner = CliRunner()
    result = runner.invoke(cli, ["config", "get", "plugins.claude-code.summarize.enabled"])

    assert result.exit_code == 0
    assert result.output.strip() == "false"


def test_session_start_config_reads_do_not_load_pymilvus(tmp_path: Path) -> None:
    # The hook starts a fresh CLI for each read. The pytest process already
    # imports pymilvus during collection, so check in those fresh interpreters.
    script = """
import sys
from memsearch.cli import cli

cli(standalone_mode=False)
assert "pymilvus" not in sys.modules, f"{sys.argv[1:]} imported pymilvus"
"""
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    for args in (["get", "milvus.collection"], ["list", "--resolved", "--json-output"]):
        result = subprocess.run(
            [sys.executable, "-c", script, "config", *args, "--default-collection", "hook_collection"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        if args[0] == "get":
            assert result.stdout.strip() == "hook_collection"
        else:
            assert json.loads(result.stdout)["milvus"]["collection"] == "hook_collection"


def test_config_get_default_collection_respects_explicit_config(tmp_path: Path, monkeypatch) -> None:
    from memsearch import config as config_module

    global_cfg = tmp_path / "global.toml"
    project_cfg = tmp_path / ".memsearch.toml"
    save_config({"milvus": {"collection": "global_collection"}}, global_cfg)
    save_config({"milvus": {"collection": "project_collection"}}, project_cfg)
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_PATH", global_cfg)
    monkeypatch.setattr(config_module, "PROJECT_CONFIG_PATH", project_cfg)

    result = CliRunner().invoke(
        cli,
        ["config", "get", "milvus.collection", "--default-collection", "derived_collection"],
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "project_collection"


def test_config_list_json_output_preserves_config_types(monkeypatch) -> None:
    cfg = MemSearchConfig()
    cfg.embedding.provider = "onnx"
    cfg.embedding.batch_size = 32
    cfg.indexing.ignore_files = [".gitignore"]
    cfg.plugins.claude_code.summarize.enabled = False
    monkeypatch.setattr(cli_module, "resolve_config", lambda: cfg)

    result = CliRunner().invoke(cli, ["config", "list", "--resolved", "--json-output"])

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["embedding"]["provider"] == "onnx"
    assert data["embedding"]["batch_size"] == 32
    assert data["indexing"]["ignore_files"] == [".gitignore"]
    assert data["plugins"]["claude-code"]["summarize"]["enabled"] is False


def test_config_list_default_collection_uses_resolved_priority(tmp_path: Path, monkeypatch) -> None:
    from memsearch import config as config_module

    global_cfg = tmp_path / "global.toml"
    project_cfg = tmp_path / ".memsearch.toml"
    save_config({}, global_cfg)
    save_config({}, project_cfg)
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_PATH", global_cfg)
    monkeypatch.setattr(config_module, "PROJECT_CONFIG_PATH", project_cfg)

    result = CliRunner().invoke(
        cli,
        ["config", "list", "--resolved", "--json-output", "--default-collection", "derived_collection"],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["milvus"]["collection"] == "derived_collection"


def test_wizard_asks_base_url_before_model(tmp_path: Path, monkeypatch) -> None:
    """Endpoint first, then model: an OpenAI-compatible URL decides which models exist."""
    target = tmp_path / "config.toml"
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    monkeypatch.setattr(cli_module, "resolve_config", MemSearchConfig)
    _confirms, prompts = _install_wizard_responder(monkeypatch)

    result = CliRunner().invoke(cli, ["config", "init"])

    assert result.exit_code == 0, result.output
    embedding_provider = "  Provider (openai/google/voyage/jina/mistral/ollama/local/onnx)"
    llm_provider = "  Provider (empty/openai/anthropic/gemini)"
    detail_order = ["  Base URL (empty for default, or env:VAR_NAME)", "  Model"]
    assert prompts[prompts.index(embedding_provider) + 1 : prompts.index(embedding_provider) + 3] == detail_order
    assert prompts[prompts.index(llm_provider) + 1 : prompts.index(llm_provider) + 3] == detail_order

    saved = target.read_text()
    embedding_block = saved.split("[embedding]", 1)[1].split("[", 1)[0]
    llm_block = saved.split("[llm]", 1)[1].split("[", 1)[0]
    assert embedding_block.index("base_url") < embedding_block.index("model")
    assert llm_block.index("base_url") < llm_block.index("model")
