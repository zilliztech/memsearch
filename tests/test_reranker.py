"""Local reranker fallback when optional backends are unavailable."""

from __future__ import annotations

import pytest

from memsearch.reranker import rerank


@pytest.mark.parametrize(("top_k", "expected_count"), [(2, 2), (0, 6)])
def test_skipped_reranking_preserves_search_order_and_limit(monkeypatch, top_k, expected_count):
    monkeypatch.setattr("memsearch.reranker._detect_backend", lambda: "none")
    candidates = [{"content": f"passage {i}", "score": 1 / (i + 1)} for i in range(6)]

    results = rerank("question", candidates, model_name="local-model", top_k=top_k)

    assert results == candidates[:expected_count]
    assert len(candidates) == 6
