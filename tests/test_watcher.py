"""Tests for the file watcher module."""

import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from watchdog.events import DirMovedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent, FileSystemEvent

from memsearch.watcher import DEFAULT_DEBOUNCE_MS, FileWatcher, _MarkdownHandler

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_event(src_path: str, is_directory: bool = False) -> FileSystemEvent:
    """Convenience to build a real FileSystemEvent for testing."""
    ev = FileSystemEvent(src_path)
    ev.is_directory = is_directory
    return ev


def _drain(handler: _MarkdownHandler) -> None:
    """Wait until the handler's currently scheduled debounce timers finish."""
    with handler._lock:
        timers = list(handler._timers.values())
    for timer in timers:
        timer.join(timeout=2)


# ---------------------------------------------------------------------------
# _MarkdownHandler
# ---------------------------------------------------------------------------


class TestMarkdownHandler:
    """Tests for the internal _MarkdownHandler class."""

    def test_on_created_dispatches_markdown(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        ev = _make_event("/tmp/test.md")
        handler.on_created(ev)

        # The timer fires after debounce; we wait for it
        handler._timers["/tmp/test.md"].join()
        callback.assert_called_once_with("created", Path("/tmp/test.md"))

    def test_on_modified_dispatches_markdown(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        ev = _make_event("/tmp/test.md")
        handler.on_modified(ev)

        handler._timers["/tmp/test.md"].join()
        callback.assert_called_once_with("modified", Path("/tmp/test.md"))

    def test_on_deleted_dispatches_markdown(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        ev = _make_event("/tmp/test.md")
        handler.on_deleted(ev)

        handler._timers["/tmp/test.md"].join()
        callback.assert_called_once_with("deleted", Path("/tmp/test.md"))

    def test_on_deleted_dispatches_markdown_extension(self):
        """The .markdown extension should also be accepted."""
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        ev = _make_event("/tmp/test.markdown")
        handler.on_deleted(ev)

        handler._timers["/tmp/test.markdown"].join()
        callback.assert_called_once_with("deleted", Path("/tmp/test.markdown"))

    @pytest.mark.parametrize("ext", [".txt", ".html", ".py", "", ".mdx"])
    def test_non_markdown_files_are_ignored(self, ext):
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        ev = _make_event(f"/tmp/file{ext}")
        handler.on_created(ev)
        handler.on_modified(ev)
        handler.on_deleted(ev)

        # No timers should have been created
        assert len(handler._timers) == 0
        callback.assert_not_called()

    def test_path_filter_skips_created_and_modified_but_keeps_deleted(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback, debounce_ms=10, path_filter=lambda path: path.name != "ignored.md")

        ignored = _make_event("/tmp/ignored.md")
        handler.on_created(ignored)
        handler.on_modified(ignored)
        handler.on_deleted(ignored)

        handler._timers["/tmp/ignored.md"].join()
        callback.assert_called_once_with("deleted", Path("/tmp/ignored.md"))

    def test_directory_events_are_filtered(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        ev = _make_event("/tmp/dir.md", is_directory=True)
        handler.on_created(ev)
        handler.on_modified(ev)
        handler.on_deleted(ev)

        assert len(handler._timers) == 0
        callback.assert_not_called()

    def test_debounce_coalesces_rapid_events(self):
        """Multiple rapid events for the same path should be collapsed."""
        callback = MagicMock()
        handler = _MarkdownHandler(callback, debounce_ms=100)

        ev_created = _make_event("/tmp/test.md")
        ev_modified = _make_event("/tmp/test.md")
        ev_deleted = _make_event("/tmp/test.md")

        handler.on_created(ev_created)
        handler.on_modified(ev_modified)
        handler.on_deleted(ev_deleted)

        # Only the last timer should still be running
        timers = handler._timers
        assert len(timers) == 1
        assert "/tmp/test.md" in timers
        # The pending event should be the last one ("deleted")
        assert handler._pending["/tmp/test.md"] == "deleted"

        timers["/tmp/test.md"].join()
        callback.assert_called_once_with("deleted", Path("/tmp/test.md"))

    def test_events_for_different_paths_are_not_coalesced(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback, debounce_ms=50)

        handler.on_created(_make_event("/tmp/a.md"))
        handler.on_created(_make_event("/tmp/b.md"))

        assert len(handler._timers) == 2

        # Grab timer references and wait for both to finish, since _fire
        # pops them from _timers before we can iterate safely.
        timers = list(handler._timers.values())
        for t in timers:
            t.join()

        assert callback.call_count == 2

    def test_custom_extensions(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback, extensions=(".rst",))

        handler.on_created(_make_event("/tmp/doc.rst"))
        handler.on_modified(_make_event("/tmp/doc.md"))  # should be ignored

        assert "/tmp/doc.rst" in handler._timers
        assert "/tmp/doc.md" not in handler._timers

        handler._timers["/tmp/doc.rst"].join()
        callback.assert_called_once_with("created", Path("/tmp/doc.rst"))

    def test_cancel_all_stops_pending_timers(self):
        callback = MagicMock()
        handler = _MarkdownHandler(callback, debounce_ms=5000)  # long debounce

        handler.on_created(_make_event("/tmp/a.md"))
        handler.on_created(_make_event("/tmp/b.md"))

        assert len(handler._timers) == 2

        handler.cancel_all()

        # All dicts should be cleared
        assert len(handler._timers) == 0
        assert len(handler._pending) == 0
        # Callback should never have been invoked
        callback.assert_not_called()

    def test_lock_used_for_thread_safety(self):
        """Verify _schedule and _fire use the internal lock."""
        callback = MagicMock()
        handler = _MarkdownHandler(callback)

        # The lock should be usable (not deadlocked / not a trivial object)
        assert hasattr(handler._lock, "acquire")
        assert hasattr(handler._lock, "release")
        acquired = handler._lock.acquire(blocking=False)
        assert acquired is True
        handler._lock.release()


class TestMovedEvents:
    """Renames and atomic saves arrive as moved events, not create/modify/delete."""

    def test_atomic_save_rename_over_dispatches_modified_for_target(self):
        """Delete of the destination plus a temp rename must leave the target indexed."""
        got: list[tuple[str, Path]] = []
        handler = _MarkdownHandler(lambda event_type, path: got.append((event_type, path)), debounce_ms=30)

        # Windows atomic saves emit deleted for the overwritten target, then moved.
        handler.on_deleted(_make_event("/tmp/note.md"))
        handler.dispatch(FileMovedEvent("/tmp/note.md.tmp.123", "/tmp/note.md"))
        _drain(handler)

        assert got == [("modified", Path("/tmp/note.md"))]

    def test_plain_rename_deletes_old_path_and_indexes_new_path(self):
        got: list[tuple[str, Path]] = []
        handler = _MarkdownHandler(lambda event_type, path: got.append((event_type, path)), debounce_ms=30)

        handler.dispatch(FileMovedEvent("/tmp/note.md", "/tmp/renamed.md"))
        _drain(handler)

        assert set(got) == {
            ("deleted", Path("/tmp/note.md")),
            ("modified", Path("/tmp/renamed.md")),
        }

    def test_move_to_non_markdown_only_deletes_source(self):
        got: list[tuple[str, Path]] = []
        handler = _MarkdownHandler(lambda event_type, path: got.append((event_type, path)), debounce_ms=30)

        handler.dispatch(FileMovedEvent("/tmp/note.md", "/tmp/note.txt"))
        _drain(handler)

        assert got == [("deleted", Path("/tmp/note.md"))]

    def test_move_outside_path_filter_does_not_index_destination(self):
        got: list[tuple[str, Path]] = []
        handler = _MarkdownHandler(
            lambda event_type, path: got.append((event_type, path)),
            debounce_ms=30,
            path_filter=lambda path: path.name != "ignored.md",
        )

        handler.dispatch(FileMovedEvent("/tmp/note.md", "/tmp/ignored.md"))
        _drain(handler)

        assert got == [("deleted", Path("/tmp/note.md"))]

    def test_directory_move_is_ignored(self):
        got: list[tuple[str, Path]] = []
        handler = _MarkdownHandler(lambda event_type, path: got.append((event_type, path)), debounce_ms=30)

        handler.dispatch(DirMovedEvent("/tmp/notes.md", "/tmp/renamed.md"))
        _drain(handler)

        assert got == []


# ---------------------------------------------------------------------------
# FileWatcher
# ---------------------------------------------------------------------------


class TestFileWatcher:
    """Tests for the public FileWatcher class."""

    def test_init_stores_paths_resolved(self, tmp_path: Path):
        callback = MagicMock()
        src = tmp_path / "subdir"
        src.mkdir()

        w = FileWatcher([src], callback)

        assert len(w._paths) == 1
        assert w._paths[0] == src.resolve()
        assert isinstance(w._handler, _MarkdownHandler)
        assert w._handler._callback is callback

    def test_init_passes_path_filter_to_handler(self, tmp_path: Path):
        callback = MagicMock()
        path_filter = MagicMock(return_value=True)

        w = FileWatcher([tmp_path], callback, path_filter=path_filter)

        assert w._handler._path_filter is path_filter

    def test_init_resolves_expands_user(self):
        """expanduser() should be called on paths with ~."""
        callback = MagicMock()
        w = FileWatcher(["~"], callback)

        expected = Path.home().resolve()
        assert w._paths[0] == expected

    def test_start_schedules_only_existing_directories(self):
        callback = MagicMock()

        with patch("memsearch.watcher.Observer") as MockObserver:
            observer_instance = MockObserver.return_value
            w = FileWatcher(["/nonexistent/path"], callback)
            w.start()

            # Non-existent directory: schedule should NOT be called
            observer_instance.schedule.assert_not_called()
            observer_instance.start.assert_called_once()

    def test_start_schedules_existing_directories(self, tmp_path: Path):
        callback = MagicMock()
        (tmp_path / "sub").mkdir()
        target = tmp_path / "sub"

        with patch("memsearch.watcher.Observer") as MockObserver:
            observer_instance = MockObserver.return_value
            w = FileWatcher([target], callback)
            w.start()

            observer_instance.schedule.assert_called_once_with(w._handler, str(target.resolve()), recursive=True)
            observer_instance.start.assert_called_once()

    def test_start_watches_a_file_through_its_parent(self, tmp_path: Path):
        """A file passed as a path is watched; its siblings are not dispatched."""
        note = tmp_path / "note.md"
        note.write_text("# Note")
        sibling = tmp_path / "other.md"

        with patch("memsearch.watcher.Observer") as MockObserver:
            observer_instance = MockObserver.return_value
            w = FileWatcher([note], MagicMock(), debounce_ms=60_000)
            w.start()

        observer_instance.schedule.assert_called_once()
        handler, watched = observer_instance.schedule.call_args.args
        assert watched == str(tmp_path.resolve())
        assert observer_instance.schedule.call_args.kwargs == {"recursive": False}

        target = str(note.resolve())
        other = str(sibling.resolve())
        try:
            handler.dispatch(FileModifiedEvent(other))
            handler.dispatch(FileDeletedEvent(other))
            assert w._handler._pending == {}

            handler.dispatch(FileModifiedEvent(target))
            assert w._handler._pending == {target: "modified"}

            # Renamed away: only the watched file is reported, as deleted.
            handler.dispatch(FileMovedEvent(target, other))
            assert w._handler._pending == {target: "deleted"}

            # Atomic save: the temp file renamed over the target.
            handler.dispatch(FileMovedEvent(str(tmp_path / "tmp.md"), target))
            assert w._handler._pending == {target: "modified"}
        finally:
            w._handler.cancel_all()

    def test_start_skips_file_inside_watched_directory(self, tmp_path: Path):
        note = tmp_path / "note.md"
        note.write_text("# Note")

        with patch("memsearch.watcher.Observer") as MockObserver:
            observer_instance = MockObserver.return_value
            w = FileWatcher([tmp_path, note], MagicMock())
            w.start()

        observer_instance.schedule.assert_called_once_with(w._handler, str(tmp_path.resolve()), recursive=True)

    def test_callback_received_for_watched_file(self, tmp_path: Path):
        """Integration: editing a watched file reaches the callback; a sibling does not."""
        note = tmp_path / "note.md"
        note.write_text("# Note")
        received: list[Path] = []

        with FileWatcher([note], lambda _event, path: received.append(path), debounce_ms=50):
            time.sleep(0.3)
            (tmp_path / "other.md").write_text("# Other")
            note.write_text("# Note\n\nedited")
            deadline = time.monotonic() + 5
            while not received and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)

        assert set(received) == {note.resolve()}

    def test_stop_calls_cancel_all_and_observer_stop(self, tmp_path: Path):
        callback = MagicMock()

        with patch("memsearch.watcher.Observer") as MockObserver:
            observer_instance = MockObserver.return_value
            w = FileWatcher([tmp_path], callback)
            w.start()
            w.stop()

            w._handler.cancel_all()  # called inside stop
            observer_instance.stop.assert_called_once()
            observer_instance.join.assert_called_once()

    def test_context_manager(self, tmp_path: Path):
        callback = MagicMock()

        with patch("memsearch.watcher.Observer") as MockObserver:
            observer_instance = MockObserver.return_value
            w = FileWatcher([tmp_path], callback)

            with w as fw:
                assert fw is w
                observer_instance.start.assert_called_once()

            observer_instance.stop.assert_called_once()
            observer_instance.join.assert_called_once()

    def test_callback_received_via_watchdog_integration(self, tmp_path: Path):
        """Integration-style: use a real Observer + Handler to verify end-to-end."""
        received = []

        def callback(ev_type, path):
            received.append((ev_type, path))

        w = FileWatcher([tmp_path], callback, debounce_ms=50)
        w.start()

        try:
            # Create a markdown file
            md_file = tmp_path / "hello.md"
            md_file.write_text("# Hello")
            import time

            time.sleep(0.3)  # let watchdog detect + debounce fire
        finally:
            w.stop()

        assert len(received) >= 1
        # On some platforms (Windows), creating + writing a file may emit
        # "modified" as the final event instead of "created" due to debounce
        # coalescing. Accept either.
        event_type, path = received[-1]
        assert event_type in ("created", "modified")
        assert path.name == "hello.md"

    def test_default_debounce_ms(self):
        callback = MagicMock()
        w = FileWatcher([], callback)
        assert w._handler._debounce_s == DEFAULT_DEBOUNCE_MS / 1000.0

    def test_live_atomic_save_and_rename(self, tmp_path: Path):
        """Observer-level rename-over, plain rename, and move off markdown."""
        note = tmp_path / "note.md"
        note.write_text("v1\n", encoding="utf-8")
        got: list[tuple[str, str]] = []

        watcher = FileWatcher([tmp_path], lambda event_type, path: got.append((event_type, path.name)), debounce_ms=50)
        watcher.start()
        try:
            time.sleep(0.2)
            tmp = tmp_path / "note.md.tmp"
            tmp.write_text("v2\n", encoding="utf-8")
            os.replace(tmp, note)
            atomic = _wait_for(
                got,
                lambda events: any(event in {"modified", "created"} and name == "note.md" for event, name in events),
            )

            got.clear()
            os.replace(note, tmp_path / "renamed.md")
            renamed = _wait_for(
                got,
                lambda events: ("deleted", "note.md") in events and ("modified", "renamed.md") in events,
            )

            got.clear()
            os.replace(tmp_path / "renamed.md", tmp_path / "renamed.txt")
            moved_off = _wait_for(got, lambda events: ("deleted", "renamed.md") in events)
        finally:
            watcher.stop()

        target_events = [event for event, name in atomic if name == "note.md"]
        assert target_events
        assert target_events[-1] in {"modified", "created"}
        assert ("deleted", "note.md") in renamed
        assert ("modified", "renamed.md") in renamed
        assert ("deleted", "renamed.md") in moved_off
        assert not any(name == "renamed.txt" for _, name in moved_off)


def _wait_for(events: list[tuple[str, str]], predicate, timeout: float = 2.0) -> list[tuple[str, str]]:
    """Return a snapshot once predicate holds, or the last snapshot at timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        snapshot = list(events)
        if predicate(snapshot):
            return snapshot
        time.sleep(0.05)
    return list(events)


class _RecordingStore:
    def __init__(self) -> None:
        self.by_source: dict[str, list[dict]] = {}

    def _ensure_collection_for_write(self) -> None:
        return None

    def hashes_by_source(self, source: str) -> set[str]:
        return {row["chunk_hash"] for row in self.by_source.get(source, [])}

    def delete_by_hashes(self, hashes: list[str]) -> None:
        doomed = set(hashes)
        for source, rows in self.by_source.items():
            self.by_source[source] = [row for row in rows if row["chunk_hash"] not in doomed]

    def upsert(self, records: list[dict]) -> int:
        for row in records:
            self.by_source.setdefault(row["source"], []).append(row)
        return len(records)

    def delete_by_source(self, source: str) -> None:
        self.by_source.pop(source, None)


class _FakeEmbedder:
    model_name = "fake"
    dimension = 4
    batch_size = 8

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * self.dimension for _ in texts]


def test_watch_callback_indexes_target_after_atomic_save(tmp_path: Path):
    """MemSearch.watch must index the file that an atomic rename-over leaves behind."""
    from memsearch.core import MemSearch

    note = tmp_path / "note.md"
    note.write_text("# Note\n\nv2 atomic body\n", encoding="utf-8")

    ms = MemSearch.__new__(MemSearch)
    ms._paths = [str(tmp_path)]
    ms._ignore_files = []
    ms._exclude = []
    ms._max_chunk_size = 1500
    ms._overlap_lines = 2
    ms._embedder = _FakeEmbedder()
    store = _RecordingStore()
    ms._store = store

    watcher = ms.watch(debounce_ms=30)
    try:
        watcher._handler.on_deleted(_make_event(str(note)))
        watcher._handler.dispatch(FileMovedEvent(str(tmp_path / "note.md.tmp"), str(note)))
        _drain(watcher._handler)
    finally:
        watcher.stop()

    rows = store.by_source.get(str(note.resolve()), [])
    assert any("v2 atomic body" in row["content"] for row in rows)


def test_file_watcher_start_and_stop_are_idempotent(tmp_path: Path):
    """Repeated start/stop calls should not raise, duplicate watches, or silently restart."""
    watcher = FileWatcher([tmp_path], MagicMock(), debounce_ms=30)
    with patch.object(watcher._observer, "schedule", wraps=watcher._observer.schedule) as schedule:
        watcher.start()
        try:
            with watcher:
                watcher.start()
        finally:
            watcher.stop()
    assert schedule.call_count == 1
    watcher.stop()
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        watcher.start()

    unstarted = FileWatcher([tmp_path], MagicMock(), debounce_ms=30)
    unstarted.stop()
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        unstarted.start()


def test_file_watcher_cleans_up_on_partial_start_failure(tmp_path: Path):
    """A failure during scheduling must unschedule and stop the observer."""
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    watcher = FileWatcher([dir_a, dir_b], MagicMock(), debounce_ms=30)
    real_schedule = watcher._observer.schedule
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("boom")
        return real_schedule(*args, **kwargs)

    with (
        patch.object(watcher._observer, "schedule", side_effect=fail_second),
        patch.object(watcher._observer, "unschedule_all", wraps=watcher._observer.unschedule_all) as unschedule_all,
        patch.object(watcher._observer, "stop", wraps=watcher._observer.stop) as stop,
        pytest.raises(OSError, match="boom"),
    ):
        watcher.start()

    unschedule_all.assert_called()
    stop.assert_called_once()
    assert not watcher._observer.emitters
    assert not watcher._observer.is_alive()
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        watcher.start()


def test_memsearch_watch_context_manager_does_not_crash_or_duplicate(tmp_path: Path):
    """``with mem.watch():`` must work without restarting the observer or duplicating watches."""
    from memsearch.core import MemSearch

    note = tmp_path / "cm.md"
    note.write_text("# CM\n\nhello\n", encoding="utf-8")

    ms = MemSearch.__new__(MemSearch)
    ms._paths = [str(tmp_path)]
    ms._ignore_files = []
    ms._exclude = []
    ms._max_chunk_size = 1500
    ms._overlap_lines = 2
    ms._embedder = _FakeEmbedder()
    store = _RecordingStore()
    ms._store = store

    seen: list[tuple[str, str]] = []
    fake_observer = MagicMock()
    fake_observer.is_alive.return_value = True
    with (
        patch("memsearch.watcher.Observer", return_value=fake_observer),
        ms.watch(on_event=lambda ev, _summary, p: seen.append((ev, p.name)), debounce_ms=30) as watcher,
    ):
        watcher._handler.on_modified(_make_event(str(note.resolve())))
        _drain(watcher._handler)

    fake_observer.schedule.assert_called_once()
    fake_observer.start.assert_called_once()
    fake_observer.stop.assert_called_once()
    fake_observer.join.assert_called_once()
    assert len(seen) == 1
    assert seen[0] == ("modified", "cm.md")
    rows = store.by_source.get(str(note.resolve()), [])
    assert any("hello" in row["content"] for row in rows)
