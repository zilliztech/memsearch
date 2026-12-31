from __future__ import annotations

from codecs import BOM_UTF8
from pathlib import Path
from typing import Any

import pytest

from memsearch.core import MemSearch
from memsearch.store import HEADING_MAX_BYTES


class FakeEmbedder:
    @property
    def model_name(self) -> str:
        return "fake"

    @property
    def dimension(self) -> int:
        return 4

    @property
    def batch_size(self) -> int:
        return 32

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * self.dimension for _ in texts]


class RecordingStore:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def _ensure_collection_for_write(self) -> None:
        pass

    def hashes_by_source(self, source: str) -> set[str]:
        return set()

    def headings_by_source(self, source: str) -> dict[str, tuple[str, int]]:
        return {}

    def delete_by_hashes(self, hashes: list[str]) -> None:
        pass

    def upsert(self, records: list[dict[str, Any]]) -> int:
        self.records.extend(records)
        return len(records)


def make_memsearch() -> tuple[MemSearch, RecordingStore]:
    ms = MemSearch.__new__(MemSearch)
    ms._paths = []
    ms._max_chunk_size = 1500
    ms._overlap_lines = 2
    ms._embedder = FakeEmbedder()
    store = RecordingStore()
    ms._store = store
    ms._reranker_model = ""
    return ms, store


@pytest.mark.asyncio
@pytest.mark.parametrize("bom", [b"", BOM_UTF8], ids=["plain", "bom"])
async def test_index_file_replaces_invalid_utf8_bytes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bom: bytes
) -> None:
    note = tmp_path / "bad.md"
    text = "# Bad UTF-8\n\nCafé\ufeff has an invalid byte: "
    prefix = bom + text.encode("utf-8")
    note.write_bytes(prefix + b"\xff.\n")
    ms, store = make_memsearch()

    indexed = await ms.index_file(note)

    assert indexed == 1
    assert store.records[0]["heading"] == "Bad UTF-8"
    assert store.records[0]["content"] == text + "\ufffd."
    assert f"invalid UTF-8 at byte {len(prefix)};" in caplog.text


@pytest.mark.asyncio
async def test_index_file_fits_long_heading_into_the_heading_field(tmp_path: Path) -> None:
    title = "a" + "部署说明" * 100  # 1201 UTF-8 bytes; byte 1024 falls inside a character
    note = tmp_path / "long.md"
    note.write_text(f"# {title}\n\nbody\n", encoding="utf-8")
    ms, store = make_memsearch()

    assert await ms.index_file(note) == 1

    record = store.records[0]
    assert title.startswith(record["heading"])
    assert 1021 <= len(record["heading"].encode()) <= HEADING_MAX_BYTES
    assert title in record["content"]


@pytest.mark.asyncio
async def test_index_file_keeps_first_heading_after_utf8_bom(tmp_path: Path) -> None:
    note = tmp_path / "bom.md"
    note.write_bytes(BOM_UTF8 + b"# First\n\nalpha\n\n# Second\n\nbeta\n")
    ms, store = make_memsearch()

    assert await ms.index_file(note) == 2

    assert [r["heading"] for r in store.records] == ["First", "Second"]
    assert store.records[0]["content"].startswith("# First")
