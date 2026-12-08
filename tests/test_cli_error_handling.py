from __future__ import annotations

from pathlib import Path

import pytest
import tomllib
from click.testing import CliRunner
from pymilvus.exceptions import MilvusException

from memsearch import cli as cli_module
from memsearch import config as config_module
from memsearch import store as store_module
from memsearch.cli import cli
from memsearch.config import ConfigEnvVarError, ConfigParseError, MemSearchConfig, load_config_file


def test_stats_shows_friendly_config_error(monkeypatch) -> None:
    def fake_resolve_config(_overrides=None):
        raise ConfigEnvVarError("Environment variable 'MISSING_KEY' referenced in config is not set")

    monkeypatch.setattr(cli_module, "resolve_config", fake_resolve_config)

    runner = CliRunner()
    result = runner.invoke(cli, ["stats"])

    assert result.exit_code == 1
    assert "Configuration error:" in result.stderr
    assert "MISSING_KEY" in result.stderr


def test_stats_shows_friendly_milvus_error(monkeypatch) -> None:
    class BrokenStore:
        def __init__(self, **_kwargs):
            raise MilvusException(code=2, message="server unavailable")

    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", BrokenStore)

    runner = CliRunner()
    result = runner.invoke(cli, ["stats"])

    assert result.exit_code == 1
    assert "Milvus error (code 2):" in result.stderr
    assert "server unavailable" in result.stderr


def test_unrelated_key_error_is_not_swallowed(monkeypatch) -> None:
    """A bare KeyError from config resolution (e.g. a programming bug) must
    surface as a traceback, not be misreported as a user config error."""

    def fake_resolve_config(_overrides=None):
        raise KeyError("internal_lookup_bug")

    monkeypatch.setattr(cli_module, "resolve_config", fake_resolve_config)

    runner = CliRunner()
    result = runner.invoke(cli, ["stats"])

    assert result.exit_code != 0
    assert "Configuration error:" not in (result.stderr or "")
    assert isinstance(result.exception, KeyError)
    assert not isinstance(result.exception, ConfigEnvVarError)


def test_missing_env_var_in_real_resolve(monkeypatch) -> None:
    """End-to-end: a real env:VAR config with an unset var produces a
    friendly error, exercising ConfigEnvVarError through resolve_config."""
    monkeypatch.delenv("DEFINITELY_NOT_SET_MEMSEARCH_API_KEY", raising=False)

    def fake_load(_path):
        return {"embedding": {"api_key": "env:DEFINITELY_NOT_SET_MEMSEARCH_API_KEY"}}

    monkeypatch.setattr(cli_module, "resolve_config", cli_module.resolve_config)
    # Patch the loader inside the real resolve_config pipeline.
    from memsearch import config as config_module

    monkeypatch.setattr(config_module, "load_config_file", fake_load)

    runner = CliRunner()
    result = runner.invoke(cli, ["stats"])

    assert result.exit_code == 1
    assert "Configuration error:" in result.stderr
    assert "DEFINITELY_NOT_SET_MEMSEARCH_API_KEY" in result.stderr


def test_expand_replaces_invalid_utf8_source_bytes(monkeypatch, tmp_path) -> None:
    source = tmp_path / "bad.md"
    source.write_bytes(b"# Bad\n\nbroken \xff byte\n")

    class FakeStore:
        def __init__(self, **_kwargs):
            pass

        def query(self, filter_expr: str):
            assert filter_expr == 'chunk_hash == "abc123"'
            return [
                {
                    "source": str(source),
                    "start_line": 1,
                    "end_line": 3,
                    "heading": "Bad",
                    "heading_level": 1,
                }
            ]

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())
    monkeypatch.setattr(store_module, "MilvusStore", FakeStore)

    runner = CliRunner()
    result = runner.invoke(cli, ["expand", "abc123"])

    assert result.exit_code == 0
    assert "broken \ufffd byte" in result.output


def test_load_config_file_reports_annotation_helpfully(tmp_path: Path) -> None:
    broken = tmp_path / "config.toml"
    broken.write_text('[plugins.pi.summarize]\nprovider = "native"\n[plugins.pi.summarize]\nprovider = "openai"\n')

    with pytest.raises(ConfigParseError) as excinfo:
        load_config_file(broken)

    message = str(excinfo.value)
    assert str(broken) in message
    assert "Cannot declare" in message
    assert "[plugins.pi.summarize] declared at lines 1 and 3" in message
    assert isinstance(excinfo.value.__cause__, tomllib.TOMLDecodeError)


def test_config_init_reports_broken_config_without_traceback(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    broken = '[llm]\nprovider = "omlx"\n[llm]\nprovider = "openai"\n'
    target.write_text(broken)
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)

    result = CliRunner().invoke(cli, ["config", "init"], input="\n" * 40)

    assert result.exit_code == 1
    assert "Configuration error:" in result.stderr
    assert "[llm] declared at lines 1 and 3" in result.stderr
    assert "Traceback" not in result.output
    assert "Traceback" not in (result.stderr or "")
    # Nothing is written over a config the wizard could not read.
    assert target.read_text() == broken


def test_config_set_reports_broken_config_without_traceback(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "config.toml"
    target.write_text("[milvus]\nuri = 'a'\n[milvus]\nuri = 'b'\n")
    monkeypatch.setattr(cli_module, "GLOBAL_CONFIG_PATH", target)
    # config.set_config_value() reads the constant from the config module itself.
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_PATH", target)

    result = CliRunner().invoke(cli, ["config", "set", "milvus.collection", "demo"])

    assert result.exit_code == 1
    assert "Configuration error:" in result.stderr
    assert "[milvus] declared at lines 1 and 3" in result.stderr
    assert "Traceback" not in result.output
    assert target.read_text().startswith("[milvus]\nuri = 'a'")
