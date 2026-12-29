from __future__ import annotations

import builtins
import importlib.util
from pathlib import Path


def _load_summarize_module():
    path = Path(__file__).resolve().parents[1] / "plugins" / "dsh" / "scripts" / "summarize.py"
    spec = importlib.util.spec_from_file_location("dsh_summarize", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ensure_memsearch_importable_handles_env_shebang_and_empty_launcher(tmp_path: Path, monkeypatch) -> None:
    module = _load_summarize_module()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "memsearch"
    launcher.write_text("#!/usr/bin/env -S python3\n", encoding="utf-8")
    launcher.chmod(0o755)

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "memsearch":
            raise ModuleNotFoundError("memsearch")
        return real_import(name, *args, **kwargs)

    reexec_calls: list[list[str]] = []
    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(module.shutil, "which", lambda cmd: str(launcher) if cmd == "memsearch" else None)
    monkeypatch.setattr(module, "_reexec", lambda argv, env: reexec_calls.append(argv))
    monkeypatch.delenv("MEMSEARCH_DSH_UV_BOOTSTRAP", raising=False)

    module.ensure_memsearch_importable("hello")
    assert len(reexec_calls) == 1
    assert reexec_calls[0][0] == "python3"

    # Empty launcher file must not raise IndexError.
    launcher.write_text("", encoding="utf-8")
    reexec_calls.clear()
    module.ensure_memsearch_importable("hello")
    assert reexec_calls == []
