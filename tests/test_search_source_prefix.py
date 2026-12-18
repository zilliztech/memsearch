"""``MemSearch.search(source_prefix=...)`` scoping against a local Milvus Lite store."""

from pathlib import Path

import pytest

from memsearch.core import MemSearch
from memsearch.store import MilvusStore


class _FakeEmbedder:
    dimension = 4

    async def embed(self, texts):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


@pytest.fixture
def mem(tmp_path: Path):
    store = MilvusStore(uri=str(tmp_path / "test.db"), dimension=4, _create_if_missing=True)
    m = MemSearch.__new__(MemSearch)
    m._store, m._embedder, m._reranker_model = store, _FakeEmbedder(), ""
    yield m
    store.close()


def _add(mem: MemSearch, *sources: Path) -> None:
    for source in sources:
        source.parent.mkdir(parents=True, exist_ok=True)
    mem._store.upsert(
        [
            {
                "chunk_hash": f"h{i}",
                "embedding": [1.0, 0.0, 0.0, 0.0],
                "content": "pricing plan details",
                "source": str(source),
                "heading": "",
                "heading_level": 0,
                "start_line": 1,
                "end_line": 1,
            }
            for i, source in enumerate(sources)
        ]
    )


async def _sources(mem: MemSearch, prefix: str | Path) -> set[str]:
    return {hit["source"] for hit in await mem.search("pricing", top_k=10, source_prefix=prefix)}


async def test_directory_prefix_excludes_sibling_directories(mem, tmp_path: Path):
    inside = tmp_path / "notes" / "a.md"
    nested = tmp_path / "notes" / "sub" / "b.md"
    sibling = tmp_path / "notes-old" / "c.md"
    _add(mem, inside, nested, sibling)

    assert await _sources(mem, tmp_path / "notes") == {str(inside), str(nested)}


async def test_trailing_slash_scopes_directory_missing_locally(mem, tmp_path: Path):
    directory = tmp_path / "notes"
    inside = directory / "sub" / "a.md"
    sibling = tmp_path / "notes-old" / "b.md"
    _add(mem, inside, sibling)
    directory.rename(tmp_path / "moved")

    assert await _sources(mem, f"{directory}/") == {str(inside)}
    assert await _sources(mem, str(directory)) == {str(inside), str(sibling)}


async def test_underscore_and_percent_are_not_wildcards(mem, tmp_path: Path):
    underscore = tmp_path / "my_notes" / "a.md"
    lookalike = tmp_path / "myXnotes" / "b.md"
    percent = tmp_path / "100%" / "c.md"
    other = tmp_path / "100x" / "d.md"
    _add(mem, underscore, lookalike, percent, other)

    assert await _sources(mem, tmp_path / "my_notes") == {str(underscore)}
    assert await _sources(mem, tmp_path / "100%") == {str(percent)}


async def test_non_directory_prefix_still_matches_by_string(mem, tmp_path: Path):
    day1 = tmp_path / "memory" / "2026-12-01.md"
    day2 = tmp_path / "memory" / "2026-12-02.md"
    other = tmp_path / "memory" / "2026-11-30.md"
    _add(mem, day1, day2, other)

    assert await _sources(mem, tmp_path / "memory" / "2026-12") == {str(day1), str(day2)}


async def test_unicode_prefix_bounds(mem, tmp_path: Path):
    before_surrogates = tmp_path / "a\ud7ff.md"
    max_scalar = tmp_path / "a\U0010ffff.md"
    sibling = tmp_path / "b.md"
    _add(mem, before_surrogates, max_scalar, sibling)

    for source in (before_surrogates, max_scalar):
        assert await _sources(mem, source.with_suffix("")) == {str(source)}
