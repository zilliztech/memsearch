"""File watcher — monitors directories for markdown changes using watchdog."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from watchdog.events import (
    FileDeletedEvent,
    FileModifiedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

logger = logging.getLogger(__name__)

DEFAULT_DEBOUNCE_MS = 1500

_FOLDERS_TIMER = ""  # Key of the shared folder timer, never a real path.


class _WatchSession:
    """Keep pooled async clients on one loop from the initial scan through live edits."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.lock = threading.Lock()

    def close(self) -> None:
        # A debounce timer may already be indexing when the observer stops.
        # Let it finish before closing the loop and the store.
        with self.lock:
            try:
                self.loop.run_until_complete(self._shutdown())
            finally:
                self.loop.close()

    async def _shutdown(self) -> None:
        # Preserve asyncio.run's cleanup if Ctrl+C interrupted the initial scan.
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.loop.shutdown_asyncgens()
        await self.loop.shutdown_default_executor()


class _MarkdownHandler(FileSystemEventHandler):
    """Dispatch markdown file events to a callback with debounce."""

    def __init__(
        self,
        callback: Callable[[str, Path], None],
        extensions: tuple[str, ...] = (".md", ".markdown"),
        debounce_ms: int = DEFAULT_DEBOUNCE_MS,
        path_filter: Callable[[Path], bool] | None = None,
    ) -> None:
        self._callback = callback
        self._extensions = extensions
        self._debounce_s = debounce_ms / 1000.0
        self._path_filter = path_filter
        self._timers: dict[str, threading.Timer] = {}
        self._pending: dict[str, str] = {}  # path -> latest event_type
        self._deleted_folders: set[str] = set()
        self._lock = threading.Lock()

    def _is_markdown(self, path: str) -> bool:
        return Path(path).suffix.lower() in self._extensions

    def _should_process(self, path: str) -> bool:
        return self._path_filter is None or self._path_filter(Path(path))

    def _schedule(self, event_type: str, path: str) -> None:
        with self._lock:
            self._pending[path] = event_type
            if path in self._timers:
                self._timers[path].cancel()
            timer = threading.Timer(self._debounce_s, self._fire, args=(path,))
            self._timers[path] = timer
            timer.start()

    def _fire(self, path: str) -> None:
        with self._lock:
            event_type = self._pending.pop(path, None)
            self._timers.pop(path, None)
        if event_type:
            logger.debug("Debounced %s: %s", event_type, path)
            self._callback(event_type, Path(path))

    def _schedule_folder_delete(self, path: str) -> None:
        # Removing a tree reports every folder in it, so they share one timer.
        with self._lock:
            self._deleted_folders.add(path)
            if _FOLDERS_TIMER not in self._timers:
                timer = threading.Timer(self._debounce_s, self._fire_folder_deletes)
                self._timers[_FOLDERS_TIMER] = timer
                timer.start()

    def _fire_folder_deletes(self) -> None:
        with self._lock:
            folders, self._deleted_folders = self._deleted_folders, set()
            self._timers.pop(_FOLDERS_TIMER, None)
        for folder in map(Path, sorted(folders)):
            if not any(str(parent) in folders for parent in folder.parents):
                logger.debug("Debounced folder delete: %s", folder)
                self._callback("deleted", folder)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory and self._is_markdown(event.src_path) and self._should_process(event.src_path):
            self._schedule("created", event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory and self._is_markdown(event.src_path) and self._should_process(event.src_path):
            self._schedule("modified", event.src_path)

    def on_deleted(self, event: FileSystemEvent) -> None:
        """Report deleted markdown files and folders.

        A folder moved out of the tree arrives as one event for the folder,
        with none for the files in it. Windows reports it as a deleted file.
        """
        if not event.is_directory and self._is_markdown(event.src_path):
            self._schedule("deleted", event.src_path)
        elif event.is_directory or sys.platform == "win32":
            self._schedule_folder_delete(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        """Report a rename as a delete of the old path and a change to the new one.

        Atomic saves write a temp file and rename it over the target. The
        destination's ``modified`` event replaces a pending ``deleted`` for
        that same path, so the file that remains on disk is indexed.
        """
        if event.is_directory:
            # The files get their own events, unless the folder moved on before it was listed.
            self._schedule_folder_delete(event.src_path)
            return
        if self._is_markdown(event.src_path):
            self._schedule("deleted", event.src_path)
        dest = event.dest_path
        if dest and self._is_markdown(dest) and self._should_process(dest):
            self._schedule("modified", dest)

    def cancel_all(self) -> None:
        """Cancel all pending debounce timers."""
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
            self._pending.clear()
            self._deleted_folders.clear()


class _SelectedFilesHandler(FileSystemEventHandler):
    """Forward the events of selected files from a watched parent directory."""

    def __init__(self, handler: _MarkdownHandler, files: set[str]) -> None:
        self._handler = handler
        self._files = files

    def dispatch(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        if event.event_type == "moved":
            # Only the watched side of a rename matters; siblings are not ours.
            if event.src_path in self._files:
                self._handler.dispatch(FileDeletedEvent(event.src_path))
            if event.dest_path in self._files:
                self._handler.dispatch(FileModifiedEvent(event.dest_path))
        elif event.src_path in self._files:
            self._handler.dispatch(event)


class FileWatcher:
    """Watch directories for markdown file changes.

    Parameters
    ----------
    paths:
        Directories or individual files to watch.
    callback:
        Called with ``(event_type, file_path)`` on change.
        ``event_type`` is one of ``"created"``, ``"modified"``, ``"deleted"``.
        Moves are split into ``"deleted"`` for a markdown source and
        ``"modified"`` for a markdown destination that passes ``path_filter``.
        A ``"deleted"`` path can also be a folder, whatever its extension, or
        on Windows possibly another file.
    debounce_ms:
        Debounce delay in milliseconds.  Multiple events for the same
        file within this window are collapsed into one callback.
        Defaults to 1500 ms (matching OpenClaw).
    path_filter:
        Optional predicate for created and modified markdown paths. Deleted
        files are always dispatched so any previously indexed chunks can be
        removed safely.
    """

    def __init__(
        self,
        paths: list[str | Path],
        callback: Callable[[str, Path], None],
        debounce_ms: int = DEFAULT_DEBOUNCE_MS,
        path_filter: Callable[[Path], bool] | None = None,
    ) -> None:
        self._paths = [Path(p).expanduser().resolve() for p in paths]
        self._handler = _MarkdownHandler(callback, debounce_ms=debounce_ms, path_filter=path_filter)
        self._observer = Observer()

    def start(self) -> None:
        """Start watching in a background thread."""
        directories = [p for p in self._paths if p.is_dir()]
        for p in directories:
            self._observer.schedule(self._handler, str(p), recursive=True)
            logger.info("Watching %s", p)

        # Watchdog watches directories, so a file is watched through its parent.
        files_by_parent: dict[Path, set[str]] = {}
        for p in self._paths:
            if p.is_file() and not any(p.is_relative_to(d) for d in directories):
                files_by_parent.setdefault(p.parent, set()).add(str(p))
        for parent, files in files_by_parent.items():
            self._observer.schedule(_SelectedFilesHandler(self._handler, files), str(parent), recursive=False)
            logger.info("Watching %s", ", ".join(sorted(files)))
        self._observer.start()

    def stop(self) -> None:
        """Stop watching."""
        self._handler.cancel_all()
        self._observer.stop()
        self._observer.join()

    def __enter__(self) -> FileWatcher:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
