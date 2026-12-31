from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from memsearch import core
from memsearch.core import MemSearch


class FakeEmbedder:
    model_name = "fake"
    dimension = 4
    batch_size = 32

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


@pytest.fixture
def mem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MemSearch]:
    monkeypatch.setattr(core, "get_provider", lambda *args, **kwargs: FakeEmbedder())
    m = MemSearch(paths=[str(tmp_path / "notes.md")], milvus_uri=str(tmp_path / "test.db"))
    yield m
    m.close()


def _body() -> str:
    return "\n\n".join(
        f"Paragraph {i}: " + "The deployment uses a staging database and a production database. " * 5 for i in range(10)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("# Draft migration", "# Final migration"),
        ("# Draft migration", "## Draft migration"),
        ("# " + "部" * 900, "# " + "署" * 900),
    ],
)
async def test_reindex_updates_heading_of_every_chunk(mem: MemSearch, tmp_path: Path, before: str, after: str) -> None:
    note = tmp_path / "notes.md"
    note.write_text(before + "\n\n" + _body(), encoding="utf-8")
    assert await mem.index() > 1

    note.write_text(after + "\n\n" + _body(), encoding="utf-8")
    assert await mem.index() > 0

    marker, title = after.split(" ", 1)
    expected = title.encode()[: core.HEADING_MAX_BYTES].decode(errors="ignore")
    results: list[dict[str, Any]] = await mem.search("database")
    assert len(results) > 1
    assert {(r["heading"], r["heading_level"]) for r in results} == {(expected, len(marker))}
    assert await mem.index() == 0
