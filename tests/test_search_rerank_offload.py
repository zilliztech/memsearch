"""Local reranking must not block the event loop that MemSearch.search runs on."""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from memsearch.core import MemSearch


def _mem_with_local_reranker(candidates):
    store = Mock()
    store.search.return_value = candidates
    mem = MemSearch.__new__(MemSearch)
    mem._embedder = SimpleNamespace(embed=AsyncMock(return_value=[[0.1, 0.2]]))
    mem._store = store
    mem._reranker_model = "cross-encoder/ms-marco-MiniLM-L6-v2"
    return mem


async def test_local_rerank_runs_off_the_event_loop_thread(monkeypatch):
    candidates = [{"content": f"passage {i}", "chunk_id": str(i)} for i in range(4)]
    mem = _mem_with_local_reranker(candidates)
    monkeypatch.setattr("memsearch.reranker._detect_backend", lambda: "onnx")
    threads = []

    def local_rerank(query, results, model_name, top_k):
        threads.append(threading.current_thread())
        return results[:top_k]

    monkeypatch.setattr("memsearch.reranker._rerank_onnx", local_rerank)
    results = await mem.search("question", top_k=2)

    assert [r["chunk_id"] for r in results] == ["0", "1"]
    assert threads and threads[0] is not threading.main_thread()


async def test_event_loop_keeps_running_during_slow_local_rerank(monkeypatch):
    candidates = [{"content": f"passage {i}", "chunk_id": str(i)} for i in range(3)]
    mem = _mem_with_local_reranker(candidates)
    monkeypatch.setattr("memsearch.reranker._detect_backend", lambda: "torch")

    def slow_rerank(query, results, model_name, top_k):
        time.sleep(0.4)  # stands in for model loading plus cross-encoder inference
        return results[:top_k]

    monkeypatch.setattr("memsearch.reranker._rerank_torch", slow_rerank)

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        await mem.search("question", top_k=1)
    finally:
        beat.cancel()

    # A blocked loop would record at most one tick while the rerank ran.
    assert ticks >= 5
