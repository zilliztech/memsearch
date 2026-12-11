"""Tests for configurable ONNX Runtime session options (threads, memory arena).

The onnxruntime session is built through a stub module so no model download
or real onnxruntime install is needed.  Covers config precedence, env-var
fallbacks, and the factory plumbing for issue #777 (cap CPU usage on shared
servers).
"""

from __future__ import annotations

import sys
from types import ModuleType

import numpy as np
import pytest

from memsearch.config import set_config_value
from memsearch.embeddings import get_provider
from memsearch.embeddings.onnx import (
    ENV_CPU_MEM_ARENA,
    ENV_INTER_OP_THREADS,
    ENV_INTRA_OP_THREADS,
    OnnxEmbedding,
)

# -- ORT stubs --


class _StubTokenizer:
    @staticmethod
    def from_file(_path):
        return _StubTokenizer()

    def enable_padding(self, **_kwargs) -> None: ...

    def enable_truncation(self, **_kwargs) -> None: ...


def _make_ort():
    """Build a stub onnxruntime module whose SessionOptions records assignments."""

    class SessionOptions:
        def __init__(self) -> None:
            # Mirror onnxruntime defaults: 0 threads = ORT picks, arena enabled.
            self.intra_op_num_threads = 0
            self.inter_op_num_threads = 0
            self.enable_cpu_mem_arena = True

    class InferenceSession:
        def __init__(self, model_path, sess_options=None) -> None:
            self.model_path = model_path
            self.sess_options = sess_options

        def get_outputs(self):
            return []

        def get_inputs(self):
            return []

    return _stub_module("onnxruntime", SessionOptions=SessionOptions, InferenceSession=InferenceSession)


def _stub_module(name: str, **attrs):
    """Build a real module object so ``from X import Y`` works."""
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _make_embedding(monkeypatch: pytest.MonkeyPatch, ort, **kwargs) -> OnnxEmbedding:
    """Construct OnnxEmbedding against the stub ORT module, no downloads."""
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "tokenizers", _stub_module("tokenizers", Tokenizer=_StubTokenizer))
    monkeypatch.setitem(
        sys.modules,
        "huggingface_hub",
        _stub_module("huggingface_hub", hf_hub_download=None, list_repo_files=None),
    )
    monkeypatch.setattr(
        OnnxEmbedding,
        "_download_model_files",
        staticmethod(lambda model, hf_hub_download, list_repo_files: ("tok.json", "model.onnx")),
    )
    monkeypatch.setattr(OnnxEmbedding, "_encode", lambda self, texts: [np.ones(4, dtype=np.float32)])
    return OnnxEmbedding("gpahal/bge-m3-onnx-int8", **kwargs)


# -- SessionOptions construction --


def test_session_options_defaults_keep_ort_behavior() -> None:
    ort = _make_ort()
    opts = OnnxEmbedding._build_session_options(ort, intra_op_threads=0, inter_op_threads=0, cpu_mem_arena=None)
    assert opts.intra_op_num_threads == 0
    assert opts.inter_op_num_threads == 0
    assert opts.enable_cpu_mem_arena is True


def test_session_options_applies_explicit_values() -> None:
    ort = _make_ort()
    opts = OnnxEmbedding._build_session_options(ort, intra_op_threads=2, inter_op_threads=3, cpu_mem_arena=False)
    assert opts.intra_op_num_threads == 2
    assert opts.inter_op_num_threads == 3
    assert opts.enable_cpu_mem_arena is False


def test_session_options_arena_enabled_only_when_explicit() -> None:
    ort = _make_ort()
    opts = OnnxEmbedding._build_session_options(ort, intra_op_threads=1, inter_op_threads=0, cpu_mem_arena=True)
    assert opts.intra_op_num_threads == 1
    assert opts.enable_cpu_mem_arena is True


# -- Constructor: config value > env var > ORT default --


def test_constructor_defaults_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    e = _make_embedding(monkeypatch, ort)
    opts = e._session.sess_options
    assert opts.intra_op_num_threads == 0
    assert opts.inter_op_num_threads == 0
    assert opts.enable_cpu_mem_arena is True


def test_constructor_applies_config_values(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    e = _make_embedding(monkeypatch, ort, intra_op_threads=2, inter_op_threads=3, cpu_mem_arena=False)
    opts = e._session.sess_options
    assert opts.intra_op_num_threads == 2
    assert opts.inter_op_num_threads == 3
    assert opts.enable_cpu_mem_arena is False


def test_env_fallback_applied_when_config_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    monkeypatch.setenv(ENV_INTRA_OP_THREADS, "4")
    monkeypatch.setenv(ENV_INTER_OP_THREADS, "2")
    monkeypatch.setenv(ENV_CPU_MEM_ARENA, "false")
    e = _make_embedding(monkeypatch, ort)
    opts = e._session.sess_options
    assert opts.intra_op_num_threads == 4
    assert opts.inter_op_num_threads == 2
    assert opts.enable_cpu_mem_arena is False


def test_config_value_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    monkeypatch.setenv(ENV_INTRA_OP_THREADS, "8")
    monkeypatch.setenv(ENV_INTER_OP_THREADS, "8")
    monkeypatch.setenv(ENV_CPU_MEM_ARENA, "true")
    e = _make_embedding(monkeypatch, ort, intra_op_threads=2, inter_op_threads=3, cpu_mem_arena=False)
    opts = e._session.sess_options
    assert opts.intra_op_num_threads == 2
    assert opts.inter_op_num_threads == 3
    assert opts.enable_cpu_mem_arena is False


def test_env_bool_accepts_common_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    for raw, expected in [("1", True), ("yes", True), ("ON", True), ("0", False), ("No", False), ("off", False)]:
        monkeypatch.setenv(ENV_CPU_MEM_ARENA, raw)
        e = _make_embedding(monkeypatch, ort)
        assert e._session.sess_options.enable_cpu_mem_arena is expected


def test_blank_env_values_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    monkeypatch.setenv(ENV_INTRA_OP_THREADS, "  ")
    monkeypatch.setenv(ENV_CPU_MEM_ARENA, "   ")
    e = _make_embedding(monkeypatch, ort)
    opts = e._session.sess_options
    assert opts.intra_op_num_threads == 0
    assert opts.enable_cpu_mem_arena is True


# -- Invalid env values fail loudly (a silently ignored cap is dangerous) --


def test_invalid_env_int_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    monkeypatch.setenv(ENV_INTRA_OP_THREADS, "four")
    with pytest.raises(ValueError, match=ENV_INTRA_OP_THREADS):
        _make_embedding(monkeypatch, ort)


def test_negative_env_int_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    monkeypatch.setenv(ENV_INTER_OP_THREADS, "-1")
    with pytest.raises(ValueError, match=">= 0"):
        _make_embedding(monkeypatch, ort)


def test_invalid_env_bool_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    ort = _make_ort()
    monkeypatch.setenv(ENV_CPU_MEM_ARENA, "maybe")
    with pytest.raises(ValueError, match=ENV_CPU_MEM_ARENA):
        _make_embedding(monkeypatch, ort)


# -- Factory plumbing: knobs reach the onnx provider only --


class _RecordingOnnx:
    def __init__(self, model="gpahal/bge-m3-onnx-int8", **kwargs) -> None:
        self.kwargs = kwargs


def test_get_provider_passes_session_options_to_onnx(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("memsearch.embeddings.onnx.OnnxEmbedding", _RecordingOnnx)
    provider = get_provider("onnx", intra_op_threads=4, inter_op_threads=2, cpu_mem_arena=False)
    assert provider.kwargs == {"intra_op_threads": 4, "inter_op_threads": 2, "cpu_mem_arena": False}


def test_get_provider_onnx_defaults_are_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("memsearch.embeddings.onnx.OnnxEmbedding", _RecordingOnnx)
    provider = get_provider("onnx")
    assert provider.kwargs == {"intra_op_threads": 0, "inter_op_threads": 0, "cpu_mem_arena": None}


def test_get_provider_does_not_pass_onnx_knobs_to_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _RecordingOpenAI:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("memsearch.embeddings.openai.OpenAIEmbedding", _RecordingOpenAI)
    get_provider("openai", intra_op_threads=4, inter_op_threads=2, cpu_mem_arena=False)
    assert "intra_op_threads" not in captured
    assert "cpu_mem_arena" not in captured


# -- Config layer: TOML keys parse, coerce, and flow through resolve --


def test_session_option_config_roundtrip(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from memsearch.config import get_config_value, resolve_config

    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr("memsearch.config.PROJECT_CONFIG_PATH", tmp_path / "nope.toml")

    set_config_value("embedding.intra_op_threads", "4")
    set_config_value("embedding.inter_op_threads", "2")
    set_config_value("embedding.cpu_mem_arena", "false")

    cfg = resolve_config()
    assert cfg.embedding.intra_op_threads == 4
    assert cfg.embedding.inter_op_threads == 2
    assert cfg.embedding.cpu_mem_arena is False
    assert get_config_value("embedding.cpu_mem_arena", cfg) is False


def test_session_options_are_project_config_allowed(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The new keys are low-risk local indexing knobs, so --project must accept them."""
    from memsearch.config import get_config_value, resolve_config

    monkeypatch.setattr("memsearch.config.GLOBAL_CONFIG_PATH", tmp_path / "nope.toml")
    monkeypatch.setattr("memsearch.config.PROJECT_CONFIG_PATH", tmp_path / "project.toml")

    set_config_value("embedding.intra_op_threads", "2", project=True)
    set_config_value("embedding.cpu_mem_arena", "true", project=True)

    cfg = resolve_config()
    assert get_config_value("embedding.intra_op_threads", cfg) == 2
    assert get_config_value("embedding.cpu_mem_arena", cfg) is True
