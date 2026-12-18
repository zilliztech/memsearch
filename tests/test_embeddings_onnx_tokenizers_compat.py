"""Tests that OnnxEmbedding works with both tokenizers 0.x and 1.x APIs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("onnxruntime")
pytest.importorskip("tokenizers")
pytest.importorskip("huggingface_hub")


class _StubNode:
    def __init__(self, name: str) -> None:
        self.name = name


class _StubSession:
    def __init__(self, _model_path: str) -> None:
        self.last_feed: dict[str, np.ndarray] | None = None

    def get_outputs(self) -> list[_StubNode]:
        return [_StubNode("dense_vecs")]

    def get_inputs(self) -> list[_StubNode]:
        return [_StubNode("input_ids"), _StubNode("attention_mask")]

    def run(self, _output_names: list[str], feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.last_feed = feed
        batch = len(feed["input_ids"])
        return [np.ones((batch, 4), dtype=np.float32)]


def _write_minimal_tokenizer(path: Path) -> str:
    tok_json = {
        "version": "1.0",
        "truncation": None,
        "padding": None,
        "added_tokens": [
            {
                "id": 0,
                "content": "<unk>",
                "single_word": False,
                "lstrip": False,
                "rstrip": False,
                "normalized": False,
                "special": True,
            },
            {
                "id": 1,
                "content": "<pad>",
                "single_word": False,
                "lstrip": False,
                "rstrip": False,
                "normalized": False,
                "special": True,
            },
        ],
        "normalizer": None,
        "pre_tokenizer": {"type": "Whitespace"},
        "post_processor": None,
        "decoder": None,
        "model": {
            "type": "WordLevel",
            "vocab": {
                "<unk>": 0,
                "<pad>": 1,
                "hello": 2,
                "world": 3,
                "a": 4,
                "longer": 5,
                "text": 6,
                "here": 7,
            },
            "unk_token": "<unk>",
        },
    }
    tok_file = path / "tokenizer.json"
    tok_file.write_text(json.dumps(tok_json), encoding="utf-8")
    return str(tok_file)


def test_onnx_embedding_works_with_installed_tokenizers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import onnxruntime as ort

    from memsearch.embeddings.onnx import OnnxEmbedding

    tok_path = _write_minimal_tokenizer(tmp_path)
    monkeypatch.setattr(
        OnnxEmbedding,
        "_download_model_files",
        staticmethod(lambda _model, _dl, _ls: (tok_path, "stub.onnx")),
    )
    monkeypatch.setattr(ort, "InferenceSession", _StubSession)

    emb = OnnxEmbedding()
    vecs = asyncio.run(emb.embed(["hello", "hello world a longer text"]))
    assert len(vecs) == 2
    assert len(vecs[0]) == len(vecs[1]) == 4
    assert emb._session.last_feed is not None
    assert emb._session.last_feed["input_ids"].shape == (2, 5)
    assert emb._session.last_feed["input_ids"][0].tolist() == [2, 1, 1, 1, 1]
    assert emb._session.last_feed["attention_mask"][0].tolist() == [1, 0, 0, 0, 0]
