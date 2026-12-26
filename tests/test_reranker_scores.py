"""Unit tests for reranker score extraction and input validation."""

from __future__ import annotations

import numpy as np
import pytest

from memsearch.reranker import _extract_scores, rerank


@pytest.mark.parametrize("shape", [(4, 1), (4,)])
def test_extract_scores_handles_extreme_logits_without_overflow(shape: tuple[int, ...]) -> None:
    logits = np.array([-1000.0, -800.0, 0.0, 1000.0]).reshape(shape)
    scores = _extract_scores(logits)
    assert scores[0] == 0.0
    assert scores[1] == 0.0
    assert scores[2] == pytest.approx(0.5)
    assert scores[3] == 1.0


def test_rerank_rejects_negative_top_k(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("memsearch.reranker._detect_backend", lambda: "none")
    with pytest.raises(ValueError, match="top_k must be non-negative"):
        rerank("query", [{"content": "doc"}], top_k=-1)
