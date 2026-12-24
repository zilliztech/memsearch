from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "kimi"
SCRIPT = PLUGIN_ROOT / "scripts" / "kimi_capture.py"

if os.name != "posix":
    pytest.skip("Kimi capture requires POSIX fcntl locks", allow_module_level=True)

spec = importlib.util.spec_from_file_location("kimi_capture", SCRIPT)
assert spec and spec.loader
capture_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture_module)


def capture_args(project: Path, *, collection: str | None = None, no_index: bool = True) -> argparse.Namespace:
    return argparse.Namespace(project_dir=str(project), no_index=no_index, collection=collection)


def test_collection_derivation_uses_normalized_name_and_resolved_path(tmp_path):
    project = tmp_path / "My Project"
    digest = hashlib.sha256(str(project.resolve()).encode("utf-8")).hexdigest()[:8]
    assert capture_module.derive_collection(project) == f"ms_my_project_{digest}"


def test_write_and_exact_turn_duplicate(tmp_path):
    project = tmp_path / "项目"
    project.mkdir()
    payload = {"summary": "- 用户确认独立适配器方案。\n- Kimi 负责生成摘要。", "session_id": "s1", "turn_id": "t1"}

    first = capture_module.capture(capture_args(project), payload)
    second = capture_module.capture(capture_args(project), payload)

    assert first["written"] is True
    assert second["written"] is False
    assert second["duplicate"] is True
    text = Path(first["memory_file"]).read_text(encoding="utf-8")
    assert text.count("用户确认独立适配器方案") == 1
    assert text.count("session:s1 turn:t1") == 1
    assert "agent:kimi" in text


def test_same_summary_can_use_different_explicit_turn(tmp_path):
    summary = "- 同一条进展在两个明确轮次中分别记录。"
    first = capture_module.capture(capture_args(tmp_path), {"summary": summary, "session_id": "s1", "turn_id": "t1"})
    second = capture_module.capture(capture_args(tmp_path), {"summary": summary, "session_id": "s1", "turn_id": "t2"})

    assert first["written"] is True
    assert second["written"] is True
    text = Path(second["memory_file"]).read_text(encoding="utf-8")
    assert text.count(summary) == 2


def test_nested_project_uses_git_root(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    nested = tmp_path / "nested" / "project"
    nested.mkdir(parents=True)

    result = capture_module.capture(
        capture_args(nested),
        {"summary": "- Store this entry at the Git root.", "turn_id": "git-root"},
    )

    assert Path(result["memory_file"]).parent == tmp_path / ".memsearch" / "memory"
    assert not (nested / ".memsearch").exists()


def test_empty_and_sensitive_summaries_are_rejected(tmp_path):
    with pytest.raises(capture_module.CaptureError) as empty:
        capture_module.capture(capture_args(tmp_path), {"summary": "  "})
    assert empty.value.code == "empty_summary"

    with pytest.raises(capture_module.CaptureError) as secret:
        capture_module.capture(capture_args(tmp_path), {"summary": "- api_key = abcdefghijklmnop"})
    assert secret.value.code == "sensitive_content"
    assert not (tmp_path / ".memsearch" / "memory").exists()


def test_plain_lines_are_normalized_to_bullets(tmp_path):
    result = capture_module.capture(
        capture_args(tmp_path),
        {"summary": "用户确定不修改原插件。\nKimi 只追加共享记忆。", "turn_id": "plain"},
    )

    text = Path(result["memory_file"]).read_text(encoding="utf-8")
    assert "- 用户确定不修改原插件。\n- Kimi 只追加共享记忆。" in text


def test_concurrent_processes_preserve_every_entry(tmp_path):
    def write_one(index):
        payload = {
            "summary": f"- 并发测试条目 {index}, 内容必须完整。",
            "session_id": "concurrent",
            "turn_id": f"turn-{index}",
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--project-dir", str(tmp_path), "--no-index"],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(write_one, range(12)))

    assert all(result.returncode == 0 for result in results), [
        result.stderr + result.stdout for result in results if result.returncode
    ]
    memory_files = list((tmp_path / ".memsearch" / "memory").glob("*.md"))
    assert len(memory_files) == 1
    text = memory_files[0].read_text(encoding="utf-8")
    for index in range(12):
        assert text.count(f"turn:turn-{index} ") == 1
        assert text.count(f"- 并发测试条目 {index}, 内容必须完整。") == 1
    assert text.count("## Session") == 1


def test_lock_error_retries_without_killing_processes(tmp_path):
    (tmp_path / ".memsearch").mkdir()
    memory_file = tmp_path / ".memsearch" / "memory" / "today.md"
    responses = [
        types.SimpleNamespace(returncode=1, stderr="database is locked by another process", stdout=""),
        types.SimpleNamespace(returncode=0, stderr="", stdout="indexed"),
    ]

    with (
        mock.patch.object(capture_module, "memsearch_binary", return_value="/mock/memsearch"),
        mock.patch.object(capture_module.subprocess, "run", side_effect=responses) as run,
        mock.patch.object(capture_module.time, "sleep") as sleep,
    ):
        indexed, error = capture_module.index_memory(tmp_path, memory_file, "ms_test_collection")

    assert indexed is True
    assert error == ""
    assert run.call_count == 2
    sleep.assert_called_once_with(1)
    command = run.call_args_list[0].args[0]
    assert "reset" not in command
    assert "kill" not in command


def test_index_failure_preserves_entry_and_duplicate_does_not_reindex(tmp_path):
    payload = {"summary": "- Preserve this journal entry.", "session_id": "s1", "turn_id": "index-failure"}

    with mock.patch.object(capture_module, "index_memory", return_value=(False, "database is locked")) as index:
        first = capture_module.capture(capture_args(tmp_path, no_index=False), payload)
    with mock.patch.object(capture_module, "index_memory") as index_again:
        second = capture_module.capture(capture_args(tmp_path, no_index=False), payload)

    assert first["written"] is True
    assert first["indexed"] is False
    assert first["index_pending"] is True
    assert Path(first["memory_file"]).is_file()
    assert second["duplicate"] is True
    index.assert_called_once()
    index_again.assert_not_called()


def test_cli_limits_stdin_before_json_parsing(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--project-dir", str(tmp_path), "--no-index"],
        input=json.dumps({"summary": "x" * (capture_module.MAX_INPUT_CHARS + 1)}),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )

    assert result.returncode == 1
    assert json.loads(result.stdout)["error"] == "input_too_long"


def test_manifest_is_self_contained_and_has_no_hooks():
    manifest_path = PLUGIN_ROOT / "kimi.plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert "hooks" not in manifest
    assert "mcp" not in manifest
    assert manifest["sessionStart"] == {"skill": "memsearch-kimi-capture"}
    for relative_path in (manifest["skills"], manifest["systemPromptPath"]):
        assert not Path(relative_path).is_absolute()
        assert (PLUGIN_ROOT / relative_path).resolve().is_relative_to(PLUGIN_ROOT)
        assert (PLUGIN_ROOT / relative_path).exists()
    skill_path = PLUGIN_ROOT / "skills" / manifest["sessionStart"]["skill"] / "SKILL.md"
    assert skill_path.is_file()
    assert (PLUGIN_ROOT / manifest["systemPromptPath"]).is_file()
    assert "hooks" not in json.loads((PLUGIN_ROOT / "locales" / "zh-CN.json").read_text(encoding="utf-8"))
    default_locale = manifest["interface"]["defaultLocale"]
    assert (PLUGIN_ROOT / "locales" / f"{default_locale}.json").is_file()
    for locale in ("en-US", "zh-CN"):
        locale_data = json.loads((PLUGIN_ROOT / "locales" / f"{locale}.json").read_text(encoding="utf-8"))
        assert locale_data["displayName"]


def test_search_is_project_scoped_and_does_not_append(tmp_path, capsys):
    query = "--literal query"
    with (
        mock.patch.object(capture_module, "memsearch_binary", return_value="memsearch"),
        mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "match", "")) as run,
    ):
        assert capture_module.search_project(tmp_path, query) == 0
    command = run.call_args.args[0]
    assert command[1:4] == ["search", "--default-collection", capture_module.derive_collection(tmp_path)]
    assert command[4:] == ["--source-prefix", str(tmp_path / ".memsearch/memory") + os.sep, "--", query]
    assert capsys.readouterr().out == "match"
    assert not (tmp_path / ".memsearch").exists()


def test_search_without_collection_reports_no_indexed_memories(tmp_path, capsys):
    missing = subprocess.CompletedProcess([], 1, "", "Error: Collection 'ms_new' does not exist at '/tmp/milvus.db'.")
    with (
        mock.patch.object(capture_module, "memsearch_binary", return_value="memsearch"),
        mock.patch.object(subprocess, "run", return_value=missing),
    ):
        assert capture_module.search_project(tmp_path, "anything") == 0
    captured = capsys.readouterr()
    assert captured.out == "No indexed memories found for this project yet.\n"
    assert "/tmp/milvus.db" not in captured.err


def test_index_failure_does_not_echo_diagnostics(tmp_path):
    with mock.patch.object(capture_module, "index_memory", return_value=(False, "private diagnostic")):
        result = capture_module.capture(capture_args(tmp_path, no_index=False), {"summary": "safe entry"})
    assert result["index_pending"]
    assert "private diagnostic" not in json.dumps(result)


def test_missing_cli_preserves_pending_entry(tmp_path):
    with mock.patch.object(capture_module.shutil, "which", return_value=None):
        result = capture_module.capture(capture_args(tmp_path, no_index=False), {"summary": "offline entry"})
    assert result["index_pending"] and result["written"]
