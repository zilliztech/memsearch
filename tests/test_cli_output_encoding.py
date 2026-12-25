from __future__ import annotations

import io
import json
import locale
import os
import subprocess
import sys
from contextlib import suppress
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch.config import LLMProviderConfig


@pytest.mark.parametrize(
    "args",
    [
        ["--help"],
        ["--version"],
        ["--invalid-option"],
    ],
)
def test_cli_reconfigures_streams_before_root_eager_exits(monkeypatch, args) -> None:
    stdout_buffer = io.BytesIO()
    stderr_buffer = io.BytesIO()

    stdout = io.TextIOWrapper(
        stdout_buffer,
        encoding="cp1252",
        errors="strict",
    )
    stderr = io.TextIOWrapper(
        stderr_buffer,
        encoding="cp1252",
        errors="strict",
    )

    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    with suppress(click.UsageError):
        cli_module.cli.main(args=args, prog_name="memsearch", standalone_mode=False)

    assert stdout.encoding.lower().replace("_", "-") == "utf-8"
    assert stderr.encoding.lower().replace("_", "-") == "utf-8"
    assert stdout.errors == "replace"
    assert stderr.errors == "replace"

    stdout.flush()
    stderr.flush()
    stdout_buffer.getvalue().decode("utf-8")
    stderr_buffer.getvalue().decode("utf-8")


def test_cli_streams_replace_surrogates(monkeypatch) -> None:
    stdout_buffer = io.BytesIO()
    stderr_buffer = io.BytesIO()

    stdout = io.TextIOWrapper(stdout_buffer, encoding="cp1252", errors="strict")
    stderr = io.TextIOWrapper(stderr_buffer, encoding="cp1252", errors="strict")

    monkeypatch.setattr(
        cli_module,
        "sys",
        SimpleNamespace(stdout=stdout, stderr=stderr),
    )

    cli_module._configure_cli_streams()

    stdout.write(f"Amyloid-β clearance {chr(0xDCFF)}\n")
    stderr.write(f"Heading: 非拉丁字符 {chr(0xDCFF)}\n")
    stdout.flush()
    stderr.flush()

    stdout_text = stdout_buffer.getvalue().decode("utf-8")
    stderr_text = stderr_buffer.getvalue().decode("utf-8")

    assert "Amyloid-β clearance" in stdout_text
    assert "Heading: 非拉丁字符" in stderr_text
    assert "?" in stdout_text
    assert "?" in stderr_text


def _add_skill(tmp_path, body_file: str, data: bytes) -> str:
    (tmp_path / "body.md").write_bytes(data)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "memsearch",
            "skills",
            "add",
            "--name",
            "demo",
            "--description",
            "Demo",
            "--body-file",
            body_file,
        ],
        input=data,
        # What a Windows pipe gives Python by default
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
        cwd=tmp_path,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return next(tmp_path.rglob("SKILL.md")).read_text(encoding="utf-8")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
@pytest.mark.parametrize("body_file", ["-", "body.md"])
def test_cli_reads_utf8_input_on_ansi_code_page(tmp_path, body_file, encoding) -> None:
    text = "- Café naïve Ł 非拉丁字符"

    skill = _add_skill(tmp_path, body_file, text.encode(encoding))

    assert text in skill
    assert "\ufeff" not in skill


@pytest.mark.parametrize("body_file", ["-", "body.md"])
def test_cli_still_reads_code_page_input(tmp_path, body_file) -> None:
    # stdin follows PYTHONIOENCODING, a file follows the locale
    if body_file != "-" and locale.getpreferredencoding(False).lower() != "cp1252":
        pytest.skip("needs a cp1252 locale")

    assert "- café" in _add_skill(tmp_path, body_file, "- café".encode("cp1252"))


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1252"])
def test_summarize_decodes_piped_transcript(monkeypatch, encoding) -> None:
    prompts = []

    async def fake_summarize(prompt, **_kwargs):
        prompts.append(prompt)
        return "- ok"

    cfg = cli_module.MemSearchConfig()
    cfg.plugins.pi.summarize.provider = "fake"
    cfg.llm.providers["fake"] = LLMProviderConfig(type="openai")
    monkeypatch.setattr(cli_module, "_safe_resolve_config", lambda: cfg)
    monkeypatch.setattr("memsearch.compact.summarize_text", fake_summarize)

    result = CliRunner(charset="cp1252").invoke(
        cli_module.cli, ["summarize", "--plugin", "pi"], input="café\r\nnaïve".encode(encoding)
    )

    assert result.exit_code == 0, result.output
    assert prompts[0].endswith("Transcript:\ncafé\nnaïve")


def test_read_input_accepts_text_only_stream() -> None:
    assert cli_module._read_input(io.StringIO("café")) == "café"


@pytest.mark.parametrize("exception_type", [AttributeError, OSError])
def test_configure_cli_streams_ignores_unsupported_streams(
    monkeypatch,
    exception_type,
) -> None:
    class UnsupportedStream:
        def reconfigure(self, **_kwargs) -> None:
            raise exception_type()

    monkeypatch.setattr(
        cli_module,
        "sys",
        SimpleNamespace(
            stdout=UnsupportedStream(),
            stderr=UnsupportedStream(),
        ),
    )

    cli_module._configure_cli_streams()


def test_click_runner_capture_remains_supported() -> None:
    result = CliRunner().invoke(cli_module.cli, ["--version"])

    assert result.exit_code == 0
    assert "version" in result.output


def test_import_does_not_reconfigure_streams() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            ("import sys; before = sys.stdout.encoding; import memsearch.cli; print(before, sys.stdout.encoding)"),
        ],
        env={
            **os.environ,
            "PYTHONIOENCODING": "cp1252:strict",
        },
        capture_output=True,
    )

    assert proc.returncode == 0, proc.stderr.decode("cp1252", "replace")
    assert proc.stdout.decode("cp1252").strip() == "cp1252 cp1252"


def test_redirected_output_survives_a_legacy_code_page(tmp_path) -> None:
    (tmp_path / ".memsearch.toml").write_text(
        '[index]\nnotes_dir = "/tmp/amyloid-β-notes"\n',
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "memsearch",
            "config",
            "list",
            "--project",
            "--json-output",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONIOENCODING": "cp1252",
        },
        capture_output=True,
    )

    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    output = proc.stdout.decode("utf-8")
    assert "amyloid-β-notes" in output
    assert isinstance(json.loads(output), dict)
