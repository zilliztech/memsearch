"""Tests for the module-level embedding provider cache and the ``embedder=`` parameter."""

from __future__ import annotations

import pytest

from memsearch import embeddings as embeddings_module
from memsearch.core import MemSearch
from memsearch.embeddings import get_provider


@pytest.fixture(autouse=True)
def _fresh_provider_cache():
    embeddings_module._provider_cache.clear()
    yield
    embeddings_module._provider_cache.clear()


class FakeEmbeddingProvider:
    dimension = 8
    model_name = "fake-model"
    batch_size = 4

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * 8 for _ in texts]


# openai constructs offline for known models (dimension table lookup); the
# client object itself needs an API key to exist at construction time.
_KNOWN_MODEL = "text-embedding-3-small"


@pytest.fixture(autouse=True)
def _openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def test_get_provider_reuses_instance_for_same_config() -> None:
    a = get_provider("openai", model=_KNOWN_MODEL, batch_size=32)
    b = get_provider("openai", model=_KNOWN_MODEL, batch_size=32)
    assert a is b


def test_get_provider_distinguishes_batch_size() -> None:
    a = get_provider("openai", model=_KNOWN_MODEL, batch_size=32)
    b = get_provider("openai", model=_KNOWN_MODEL, batch_size=64)
    assert a is not b


def test_get_provider_distinguishes_api_key() -> None:
    a = get_provider("openai", model=_KNOWN_MODEL, api_key="key-1")
    b = get_provider("openai", model=_KNOWN_MODEL, api_key="key-2")
    assert a is not b


def test_get_provider_distinguishes_base_url() -> None:
    a = get_provider("openai", model=_KNOWN_MODEL, base_url="http://a.invalid")
    b = get_provider("openai", model=_KNOWN_MODEL, base_url="http://b.invalid")
    assert a is not b


def test_memsearch_accepts_embedder_instance(tmp_path) -> None:
    fake = FakeEmbeddingProvider()
    ms = MemSearch(milvus_uri=str(tmp_path / "embedder.db"), embedder=fake)
    try:
        assert ms._embedder is fake
        assert ms._store is not None
    finally:
        ms.close()


def test_two_memsearch_instances_share_cached_provider(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    ms1 = MemSearch(milvus_uri=str(tmp_path / "a.db"), embedding_provider="openai", embedding_model=_KNOWN_MODEL)
    ms2 = MemSearch(milvus_uri=str(tmp_path / "b.db"), embedding_provider="openai", embedding_model=_KNOWN_MODEL)
    try:
        assert ms1._embedder is ms2._embedder
    finally:
        ms1.close()
        ms2.close()
