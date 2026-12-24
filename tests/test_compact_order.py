from __future__ import annotations

from pathlib import Path

import pytest

from memsearch import core as core_module


class FakeEmbedder:
    model_name = "fake"
    dimension = 4
    batch_size = 16

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, float(len(text)), 0.5, 0.0] for text in texts]


async def test_compact_sends_chunks_in_document_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Chunks come back from Milvus in hash order; the LLM must see them as written."""
    monkeypatch.setattr(core_module, "get_provider", lambda *_args, **_kwargs: FakeEmbedder())
    prompts: list[str] = []

    async def fake_openai(prompt: str, *_args, **_kwargs) -> str:
        prompts.append(prompt)
        return "- summary"

    monkeypatch.setattr("memsearch.compact._compact_openai", fake_openai)

    memory = tmp_path / "memory"
    memory.mkdir()
    written = []
    for day in ("2026-12-21", "2026-12-22"):
        sections = [f"## Session {hour:02d}:00\n\n- {day} note {hour}" for hour in range(1, 11)]
        (memory / f"{day}.md").write_text("\n\n".join(sections) + "\n", encoding="utf-8")
        written.extend(sections)

    ms = core_module.MemSearch([memory], milvus_uri=str(tmp_path / "index.db"))
    try:
        await ms.index()
        await ms.compact(prompt_template="{chunks}", output_dir=tmp_path / "out")
    finally:
        ms.close()

    assert prompts == ["\n\n---\n\n".join(written)]
