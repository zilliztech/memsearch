from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from memsearch.cli import cli
from memsearch.config import MemSearchConfig
from memsearch.core import MemSearch
from memsearch.store import MilvusStore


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


class InMemoryStore:
    def __init__(self) -> None:
        self._records_by_source: dict[str, list[dict[str, Any]]] = {}
        self.deleted_sources: list[str] = []

    def _ensure_collection_for_write(self) -> None:
        pass

    def hashes_by_source(self, source: str) -> set[str]:
        return {record["chunk_hash"] for record in self._records_by_source.get(source, [])}

    def delete_by_hashes(self, hashes: list[str]) -> None:
        stale = set(hashes)
        for source, records in list(self._records_by_source.items()):
            remaining = [record for record in records if record["chunk_hash"] not in stale]
            if remaining:
                self._records_by_source[source] = remaining
            else:
                self._records_by_source.pop(source, None)

    def upsert(self, records: list[dict[str, Any]]) -> int:
        for record in records:
            source = record["source"]
            existing = [
                old for old in self._records_by_source.get(source, []) if old["chunk_hash"] != record["chunk_hash"]
            ]
            existing.append(record)
            self._records_by_source[source] = existing
        return len(records)

    def indexed_sources(self, *, filter_expr: str = "") -> set[str]:
        # The filter is not applied, so use MilvusStore in tests that depend on it.
        return set(self._records_by_source)

    def delete_by_source(self, source: str) -> None:
        self.deleted_sources.append(source)
        self._records_by_source.pop(source, None)


def make_memsearch(
    paths: list[str | Path],
    *,
    ignore_files: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[MemSearch, InMemoryStore]:
    ms = MemSearch.__new__(MemSearch)
    ms._paths = [str(path) for path in paths]
    ms._max_chunk_size = 1500
    ms._overlap_lines = 2
    ms._ignore_files = list(ignore_files or [])
    ms._exclude = list(exclude or [])
    ms._embedder = FakeEmbedder()
    store = InMemoryStore()
    ms._store = store
    ms._reranker_model = ""
    return ms, store


def write_note(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["embed", "upsert"])
async def test_failed_reindex_keeps_previous_chunks_until_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    note = write_note(tmp_path / "note.md", "original")
    ms, store = make_memsearch([note])
    source = str(note.resolve())
    assert await ms.index_file(note) == 1
    original = store.hashes_by_source(source)
    write_note(note, "updated")

    def fail(*args):
        raise TimeoutError("index update timed out")

    with monkeypatch.context() as patch:
        patch.setattr(ms._embedder if failure == "embed" else store, failure, fail)
        with pytest.raises(TimeoutError, match="index update timed out"):
            await ms.index_file(note)
    assert store.hashes_by_source(source) == original

    assert await ms.index_file(note) == 1
    updated = store.hashes_by_source(source)
    assert len(updated) == 1
    assert updated.isdisjoint(original)
    assert await ms.index_file(note) == 0


@pytest.mark.asyncio
async def test_empty_file_still_removes_previous_chunks(tmp_path: Path) -> None:
    note = write_note(tmp_path / "note.md", "original")
    ms, store = make_memsearch([note])
    assert await ms.index_file(note) == 1
    write_note(note, "")
    assert await ms.index_file(note) == 0
    assert not store.hashes_by_source(str(note.resolve()))


@pytest.mark.asyncio
async def test_file_index_does_not_prune_other_indexed_sources(tmp_path: Path) -> None:
    a = write_note(tmp_path / "a.md", "# A\n\nalpha\n")
    b = write_note(tmp_path / "b.md", "# B\n\nbravo\n")

    ms, store = make_memsearch([a, b])
    await ms.index()

    ms._paths = [str(a)]
    await ms.index()

    assert str(a) in store.indexed_sources()
    assert str(b) in store.indexed_sources()
    assert store.deleted_sources == []


@pytest.mark.asyncio
async def test_directory_index_prunes_deleted_sources_inside_that_directory(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    keep = write_note(docs / "keep.md", "# Keep\n\nalpha\n")
    stale = write_note(docs / "stale.md", "# Stale\n\nbravo\n")

    ms, store = make_memsearch([docs])
    await ms.index()

    stale.unlink()
    await ms.index()

    assert str(keep) in store.indexed_sources()
    assert str(stale) not in store.indexed_sources()
    assert store.deleted_sources == [str(stale)]


def fail_directory_scan(monkeypatch: pytest.MonkeyPatch, directory: Path, code: int = errno.EACCES) -> None:
    scandir = os.scandir

    def deny_nested(path):
        if path == directory or path == str(directory):
            raise OSError(code, "cannot list directory", str(directory))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny_nested)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO])
async def test_incomplete_scan_indexes_readable_files_and_defers_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, code: int
) -> None:
    docs = tmp_path / "docs"
    other = tmp_path / "other"
    note = write_note(docs / "nested" / "keep.md", "# Keep\n\nalpha\n")
    visible = write_note(docs / "visible.md", "old content")
    deleted = write_note(other / "deleted.md", "remove me")
    ms, store = make_memsearch([docs, other])
    await ms.index()
    old = store.hashes_by_source(str(visible))
    write_note(visible, "new content")
    added = write_note(other / "new.md", "another note")
    deleted.unlink()

    with monkeypatch.context() as patch:
        fail_directory_scan(patch, note.parent, code)
        report = await ms.index_with_report()

    assert report.status == "degraded"
    assert report.indexed_files == report.total_files == 2
    assert report.indexed_chunks == 2
    assert [failure.path for failure in report.failed_files] == [str(note.parent)]
    assert "cannot list directory" in caplog.text
    assert store.indexed_sources() == {str(p) for p in (note, visible, deleted, added)}
    assert store.hashes_by_source(str(visible)).isdisjoint(old)
    assert store.deleted_sources == []
    note.unlink()
    assert (await ms.index_with_report()).status == "ok"
    assert store.indexed_sources() == {str(visible), str(added)}


def test_cli_watch_reuses_initial_index_loop_for_live_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docs = tmp_path / ".memsearch" / "memory"
    original = write_note(docs / "original.md", "initial content")
    ms, store = make_memsearch([docs])
    loops: list[asyncio.AbstractEventLoop] = []
    callbacks = []
    embed = ms._embedder.embed

    async def embed_on_first_loop(texts: list[str]) -> list[list[float]]:
        # A pooled HTTP connection belongs to the loop that opened it.
        loops.append(asyncio.get_running_loop())
        if loops[-1] is not loops[0]:
            raise RuntimeError("embedding client used on a different loop")
        return await embed(texts)

    def start(watcher) -> None:
        callback = watcher._handler._callback
        callbacks.append(callback)
        for name in ("first", "second"):
            path = write_note(docs / f"{name}.md", name)
            worker = threading.Thread(target=callback, args=("modified", path))
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive()
        raise KeyboardInterrupt

    monkeypatch.setenv("MEMSEARCH_DIR", str(docs.parent))
    monkeypatch.setattr("memsearch.cli.resolve_config", lambda *args, **kwargs: MemSearchConfig())
    monkeypatch.setattr("memsearch.core.MemSearch", lambda *args, **kwargs: ms)
    monkeypatch.setattr("memsearch.watcher.FileWatcher.start", start)
    monkeypatch.setattr(ms._embedder, "embed", embed_on_first_loop)
    monkeypatch.setattr(ms, "close", lambda: None)

    result = CliRunner().invoke(cli, ["watch", str(docs)])

    assert result.exit_code == 0, result.output
    # A timer already dispatched before shutdown must not touch the closed store.
    callbacks[0]("deleted", original)
    assert store.indexed_sources() == {str(original), str(docs / "first.md"), str(docs / "second.md")}
    assert len(loops) == 3
    assert loops[0].is_closed()


def test_cli_watch_interrupt_during_initial_scan_cancels_embedding_before_store_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = tmp_path / ".memsearch" / "memory"
    write_note(docs / "note.md", "initial content")
    ms, _ = make_memsearch([docs])
    released = []

    def interrupt() -> None:
        raise KeyboardInterrupt

    async def blocked_embed(texts: list[str]) -> list[list[float]]:
        loop = asyncio.get_running_loop()
        loop.call_soon(interrupt)
        try:
            await loop.create_future()
        finally:
            released.append("embedding")

    monkeypatch.setenv("MEMSEARCH_DIR", str(docs.parent))
    monkeypatch.setattr("memsearch.cli.resolve_config", lambda *args, **kwargs: MemSearchConfig())
    monkeypatch.setattr("memsearch.core.MemSearch", lambda *args, **kwargs: ms)
    monkeypatch.setattr(ms._embedder, "embed", blocked_embed)
    monkeypatch.setattr(ms, "close", lambda: released.append("store"))

    result = CliRunner().invoke(cli, ["watch", str(docs)])

    assert result.exit_code == 0, result.output
    assert released == ["embedding", "store"]


def test_watch_starts_after_incomplete_initial_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docs = tmp_path / ".memsearch" / "memory"
    note = write_note(docs / "nested" / "keep.md", "keep this note")
    visible = write_note(docs / "visible.md", "readable note")
    ms, store = make_memsearch([docs])
    fail_directory_scan(monkeypatch, note.parent)
    monkeypatch.setenv("MEMSEARCH_DIR", str(docs.parent))
    monkeypatch.setattr("memsearch.cli.resolve_config", lambda *args, **kwargs: MemSearchConfig())
    monkeypatch.setattr("memsearch.core.MemSearch", lambda *args, **kwargs: ms)
    monkeypatch.setattr(ms, "close", lambda: None)
    started = []

    def start_watch(**kwargs):
        started.append(True)
        raise KeyboardInterrupt

    monkeypatch.setattr(ms, "watch", start_watch)
    result = CliRunner().invoke(cli, ["watch", str(docs)])

    assert result.exit_code == 0, result.output
    assert started
    assert store.indexed_sources() == {str(visible)}
    state = json.loads((docs.parent / ".index-state.json").read_text(encoding="utf-8"))
    assert state["status"] == "degraded"
    assert state["operation"] == "watch"
    assert state["indexed_files"] == 1
    assert state["failed_files"][0]["path"] == str(note.parent)


@pytest.mark.asyncio
async def test_directory_index_does_not_prune_sources_outside_that_directory(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    other = tmp_path / "other"
    doc = write_note(docs / "a.md", "# A\n\nalpha\n")
    other_doc = write_note(other / "b.md", "# B\n\nbravo\n")

    ms, store = make_memsearch([docs, other_doc])
    await ms.index()

    ms._paths = [str(docs)]
    await ms.index()

    assert str(doc) in store.indexed_sources()
    assert str(other_doc) in store.indexed_sources()
    assert store.deleted_sources == []


@pytest.mark.asyncio
async def test_directory_cleanup_uses_path_boundaries_not_string_prefixes(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs2 = tmp_path / "docs2"
    doc = write_note(docs / "a.md", "# A\n\nalpha\n")
    similar_prefix_doc = write_note(docs2 / "b.md", "# B\n\nbravo\n")

    ms, store = make_memsearch([docs, docs2])
    await ms.index()

    ms._paths = [str(docs)]
    await ms.index()

    assert str(doc) in store.indexed_sources()
    assert str(similar_prefix_doc) in store.indexed_sources()
    assert store.deleted_sources == []


@pytest.mark.asyncio
async def test_enabling_ignore_rules_removes_previously_indexed_sources(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    keep = write_note(docs / "keep.md", "# Keep\n\nalpha\n")
    ignored = write_note(docs / "ignored.md", "# Ignored\n\nbravo\n")

    ms, store = make_memsearch([docs])
    await ms.index()

    write_note(docs / ".gitignore", "ignored.md\n")
    ms._ignore_files = [".gitignore"]
    await ms.index()

    assert str(keep) in store.indexed_sources()
    assert str(ignored) not in store.indexed_sources()
    assert store.deleted_sources == [str(ignored)]


@pytest.mark.asyncio
async def test_initial_index_and_live_watch_share_ignore_policy(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    write_note(docs / ".gitignore", "ignored*.md\n")
    existing_included = write_note(docs / "included.md", "# Included\n\nalpha\n")
    existing_ignored = write_note(docs / "ignored-old.md", "# Ignored\n\nbravo\n")

    ms, store = make_memsearch([docs], ignore_files=[".gitignore"])
    await ms.index()

    assert str(existing_included) in store.indexed_sources()
    assert str(existing_ignored) not in store.indexed_sources()

    watcher = ms.watch(debounce_ms=50)
    try:
        live_included = write_note(docs / "live.md", "# Live\n\ncharlie\n")
        live_ignored = write_note(docs / "ignored-live.md", "# Ignored Live\n\ndelta\n")
        await asyncio.sleep(0.5)
    finally:
        watcher.stop()

    assert str(live_included) in store.indexed_sources()
    assert str(live_ignored) not in store.indexed_sources()


@pytest.mark.asyncio
async def test_watch_indexes_every_file_changed_in_the_same_window(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    ms, store = make_memsearch([docs])
    original_index_file = ms.index_file

    async def slow_index_file(path: Path) -> int:
        await asyncio.sleep(0.3)
        return await original_index_file(path)

    ms.index_file = slow_index_file
    errors: list[BaseException] = []

    watcher = ms.watch(debounce_ms=50, on_error=lambda event_type, exc, path: errors.append(exc))
    try:
        notes = [write_note(docs / f"{name}.md", f"# {name}\n\ntext {name}\n") for name in "abc"]
        deadline = asyncio.get_running_loop().time() + 5
        while store.indexed_sources() != {str(note) for note in notes} and not errors:
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.02)
    finally:
        watcher.stop()

    assert errors == []
    assert store.indexed_sources() == {str(note) for note in notes}


@pytest.mark.asyncio
async def test_watch_delete_waits_for_in_flight_index(tmp_path: Path) -> None:
    ms, store = make_memsearch([tmp_path])
    embedding_started = threading.Event()
    release_embedding = threading.Event()
    delete_started = threading.Event()
    deleted = threading.Event()
    indexed = threading.Event()
    errors: list[BaseException] = []

    async def slow_embed(texts: list[str]) -> list[list[float]]:
        embedding_started.set()
        assert await asyncio.to_thread(release_embedding.wait, 5)
        return [[0.0] * 4 for _ in texts]

    ms._embedder.embed = slow_embed

    def on_event(event_type: str, summary: str, path: Path) -> None:
        (deleted if event_type == "deleted" else indexed).set()

    watcher = ms.watch(debounce_ms=30, on_event=on_event, on_error=lambda kind, exc, path: errors.append(exc))
    original_callback = watcher._handler._callback

    def callback(event_type: str, path: Path) -> None:
        if event_type == "deleted":
            delete_started.set()
        original_callback(event_type, path)

    watcher._handler._callback = callback
    try:
        note = write_note(tmp_path / "note.md", "# Note\n\nRemoved during embedding.\n")
        assert await asyncio.to_thread(embedding_started.wait, 5)
        note.unlink()
        assert await asyncio.to_thread(delete_started.wait, 5)
        release_embedding.set()
        assert await asyncio.to_thread(indexed.wait, 5)
        assert await asyncio.to_thread(deleted.wait, 5)
    finally:
        release_embedding.set()
        watcher.stop()

    assert errors == []
    assert store.indexed_sources() == set()


@pytest.mark.asyncio
async def test_index_with_report_captures_file_failures(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    good = write_note(docs / "good.md", "# Good\n\nalpha\n")
    bad = write_note(docs / "bad.md", "# Bad\n\nbravo\n")

    ms, store = make_memsearch([docs])
    original_index_file = ms._index_file

    async def fail_bad_file(f, *, force=False):
        if f.path == bad:
            raise RuntimeError("embedding provider failed")
        return await original_index_file(f, force=force)

    ms._index_file = fail_bad_file

    report = await ms.index_with_report()

    assert report.status == "degraded"
    assert report.total_files == 2
    assert report.indexed_files == 1
    assert len(report.failed_files) == 1
    assert report.failed_files[0].path == str(bad)
    assert "RuntimeError: embedding provider failed" in report.failed_files[0].error
    assert str(good) in store.indexed_sources()


@pytest.fixture
def watched_folder(tmp_path: Path) -> Iterator[tuple[MemSearch, Path]]:
    """Index a folder, a nested folder and a sibling with the same prefix in Milvus Lite."""
    docs = tmp_path / "docs"
    for name in ("old/a.md", "old/sub/b.md", "older/keep.md"):
        write_note(docs / name, f"# {name}\n\nalpha\n")
    ms, _ = make_memsearch([docs])
    ms._store = MilvusStore(uri=str(tmp_path / "test.db"), dimension=4, _create_if_missing=True)
    asyncio.run(ms.index())
    yield ms, docs
    ms.close()


def wait_for_sources(ms: MemSearch, expected: set[Path]) -> None:
    deadline = time.monotonic() + 10
    while ms.store.indexed_sources() != {str(path) for path in expected} and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ms.store.indexed_sources() == {str(path) for path in expected}


def test_watch_removes_chunks_when_folder_moves_out(watched_folder: tuple[MemSearch, Path], tmp_path: Path) -> None:
    ms, docs = watched_folder
    events: list[tuple[str, str, Path]] = []
    watcher = ms.watch(debounce_ms=50, on_event=lambda *event: events.append(event))
    try:
        (docs / "old").rename(tmp_path / "archive")
        wait_for_sources(ms, {docs / "older" / "keep.md"})
    finally:
        watcher.stop()

    assert {(kind, path) for kind, _, path in events} == {
        ("deleted", docs / "old" / "a.md"),
        ("deleted", docs / "old" / "sub" / "b.md"),
    }


def test_watch_follows_a_folder_renamed_twice(watched_folder: tuple[MemSearch, Path]) -> None:
    ms, docs = watched_folder
    watcher = ms.watch(debounce_ms=50)
    try:
        (docs / "old").rename(docs / "mid")
        (docs / "mid").rename(docs / "new")
        wait_for_sources(ms, {docs / "new" / "a.md", docs / "new" / "sub" / "b.md", docs / "older" / "keep.md"})
    finally:
        watcher.stop()


def test_folder_delete_keeps_files_that_are_on_disk(watched_folder: tuple[MemSearch, Path]) -> None:
    ms, docs = watched_folder
    (docs / "old" / "a.md").unlink()

    assert ms._deleted_sources(docs / "old") == [docs / "old" / "a.md"]


def test_folder_delete_keeps_chunks_when_the_watched_folder_is_gone(
    watched_folder: tuple[MemSearch, Path], tmp_path: Path
) -> None:
    ms, docs = watched_folder
    docs.rename(tmp_path / "unmounted")

    assert ms._deleted_sources(docs) == []


@pytest.mark.parametrize("name", ["archive.md", "archive.markdown"])
@pytest.mark.parametrize("target", ["../archive.md", "renamed.md", "plain", "sub/archive.md", None])
def test_watch_follows_a_folder_named_like_a_note(
    watched_folder: tuple[MemSearch, Path], name: str, target: str | None
) -> None:
    ms, docs = watched_folder
    folder = (docs / "old").rename(docs / name)
    (folder / "sub").rename(folder / "sub.md")
    (docs / "sub").mkdir()
    # A note whose name starts with the folder's name is not in the folder.
    others = {docs / "older" / "keep.md", write_note(docs / f"{name}.md", "# sibling\n\nalpha\n")}
    asyncio.run(ms.index())
    notes = ("a.md", "sub.md/b.md")
    wait_for_sources(ms, {*others, *(folder / note for note in notes)})

    watcher = ms.watch(debounce_ms=50)
    try:
        if target is None:
            shutil.rmtree(folder)
        else:
            folder.rename(docs / target)
        stays_in_tree = target is not None and not target.startswith("..")
        wait_for_sources(ms, others | ({docs / target / note for note in notes} if stays_in_tree else set()))
    finally:
        watcher.stop()


@pytest.mark.parametrize("suffix", [".md", ".markdown"])
def test_deleted_path_with_a_markdown_suffix_can_be_a_note_or_a_folder(
    watched_folder: tuple[MemSearch, Path], tmp_path: Path, suffix: str
) -> None:
    ms, docs = watched_folder
    folder = (docs / "old").rename(docs / f"old{suffix}")
    note = write_note(docs / f"note{suffix}", "# note\n\nalpha\n")
    asyncio.run(ms.index())

    note.unlink()
    folder.rename(tmp_path / "archive")

    assert ms._deleted_sources(note) == [note]
    assert ms._deleted_sources(folder) == [folder / "a.md", folder / "sub" / "b.md"]
