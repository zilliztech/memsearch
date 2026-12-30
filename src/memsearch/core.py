"""MemSearch — main orchestrator class."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .watcher import FileWatcher, _WatchSession

from .chunker import Chunk, chunk_markdown, clean_content_for_embedding, compute_chunk_id, validate_max_chunk_size
from .compact import compact_chunks
from .embeddings import EmbeddingProvider, get_provider
from .index_report import IndexFailure, IndexReport, format_error
from .io import read_utf8_text_replace
from .scanner import ScannedFile, scan_paths, should_index_path
from .store import HEADING_MAX_BYTES, MilvusStore

logger = logging.getLogger(__name__)


def _milvus_string(value: str) -> str:
    """Quote *value* as a Milvus filter string literal."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _source_prefix_filter(source_prefix: str | Path) -> str:
    """Match literal path prefixes, keeping directory searches below the directory."""
    # Path strips trailing separators. The indexed directory may only exist on another host.
    explicit_directory = os.fspath(source_prefix).endswith(("/", os.sep))
    path = Path(source_prefix).expanduser().resolve()
    prefix = str(path)
    if explicit_directory or path.is_dir():
        prefix = prefix.rstrip(os.sep) + os.sep

    # A string range treats '%' and '_' literally, including in directory names.
    # Carry past the largest Unicode scalar and skip the surrogate range.
    # The absolute path always leaves at least its root separator.
    upper_base = prefix.rstrip("\U0010ffff")
    last = ord(upper_base[-1])
    upper = upper_base[:-1] + chr(0xE000 if last == 0xD7FF else last + 1)
    return f"(source >= {_milvus_string(prefix)} and source < {_milvus_string(upper)})"


class MemSearch:
    """High-level API for semantic memory search.

    Parameters
    ----------
    paths:
        Directories / files to index.
    embedding_provider:
        Name of the embedding backend (``"openai"``, ``"google"``, etc.).
    embedding_model:
        Override the default model for the chosen provider.
    milvus_uri:
        Milvus connection URI.  A local ``*.db`` path uses Milvus Lite,
        ``http://host:port`` connects to a Milvus server, and a
        ``https://*.zillizcloud.com`` URL connects to Zilliz Cloud.
    milvus_token:
        Authentication token for Milvus server or Zilliz Cloud.
        Not needed for Milvus Lite (local).
    collection:
        Milvus collection name.  Use different names to isolate
        agents sharing the same Milvus server.
    description:
        Best-effort collection metadata written during creation. Some backends
        may not return it; indexing and search do not depend on it.
    max_chunk_size:
        Maximum number of characters per chunk. Must be a positive integer.
    ignore_files:
        Ignore filenames to discover within each directory index root, such
        as ``[".gitignore"]``. Empty by default for backward compatibility.
    exclude:
        Additional gitignore-style patterns applied relative to each index
        root after discovered ignore-file rules.
    """

    def __init__(
        self,
        paths: list[str | Path] | None = None,
        *,
        embedding_provider: str = "openai",
        embedding_model: str | None = None,
        embedding_batch_size: int = 0,
        embedding_base_url: str | None = None,
        embedding_api_key: str | None = None,
        milvus_uri: str = "~/.memsearch/milvus.db",
        milvus_token: str | None = None,
        collection: str = "memsearch_chunks",
        description: str = "",
        max_chunk_size: int = 1500,
        overlap_lines: int = 2,
        ignore_files: list[str] | None = None,
        exclude: list[str] | None = None,
        reranker_model: str = "",
    ) -> None:
        validate_max_chunk_size(max_chunk_size)
        self._paths = [str(p) for p in (paths or [])]
        self._max_chunk_size = max_chunk_size
        self._overlap_lines = overlap_lines
        self._ignore_files = list(ignore_files or [])
        self._exclude = list(exclude or [])
        self._embedder: EmbeddingProvider = get_provider(
            embedding_provider,
            model=embedding_model,
            batch_size=embedding_batch_size,
            base_url=embedding_base_url,
            api_key=embedding_api_key,
        )
        self._store = MilvusStore(
            uri=milvus_uri,
            token=milvus_token,
            collection=collection,
            dimension=self._embedder.dimension,
            description=description,
            _create_if_missing=False,
        )
        self._reranker_model = reranker_model

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    async def index(self, *, force: bool = False) -> int:
        """Scan paths and index all markdown files.

        Returns the number of chunks indexed.  Also removes chunks for
        files that no longer exist on disk (deleted-file cleanup).
        """
        report = await self.index_with_report(force=force)
        return report.indexed_chunks

    async def index_with_report(self, *, force: bool = False) -> IndexReport:
        """Scan paths and index all markdown files with structured status."""
        self._store._ensure_collection_for_write()
        scan_errors: list[OSError] = []
        files = scan_paths(
            self._paths,
            ignore_files=self._ignore_files,
            exclude=self._exclude,
            on_error=scan_errors.append,
        )
        total = 0
        failed_files: list[IndexFailure] = []
        active_sources: set[str] = set()
        for f in files:
            active_sources.add(str(f.path))
            try:
                n = await self._index_file(f, force=force)
                total += n
            except Exception as exc:
                failed_files.append(IndexFailure(path=str(f.path), error=format_error(exc)))
                logger.exception("Failed to index %s, skipping", f.path)

        # A partial listing cannot distinguish deleted files from unreadable ones.
        cleanup_roots = [] if scan_errors else _cleanup_roots_for_paths(self._paths)
        if cleanup_roots:
            indexed_sources = self._store.indexed_sources()
            for source in indexed_sources:
                if source not in active_sources and _source_under_any_root(source, cleanup_roots):
                    self._store.delete_by_source(source)
                    logger.info("Removed stale chunks for deleted file: %s", source)

        # Directory errors affect scan health, not the number of files processed.
        indexed_files = len(files) - len(failed_files)
        if scan_errors:
            logger.warning("Incomplete directory scan, skipping stale source cleanup")
            failed_files.extend(IndexFailure(path=str(e.filename or ""), error=format_error(e)) for e in scan_errors)
        if failed_files:
            logger.warning(
                "Indexed %d chunks from %d files (failed paths: %d)",
                total,
                indexed_files,
                len(failed_files),
            )
        else:
            logger.info("Indexed %d chunks from %d files", total, len(files))
        return IndexReport(
            indexed_chunks=total,
            total_files=len(files),
            indexed_files=indexed_files,
            failed_files=tuple(failed_files),
        )

    async def index_file(self, path: str | Path) -> int:
        """Index a single file.  Returns number of chunks."""
        self._store._ensure_collection_for_write()
        p = Path(path).expanduser().resolve()
        _st = p.stat()
        sf = ScannedFile(path=p, mtime=_st.st_mtime, size=_st.st_size)
        return await self._index_file(sf)

    async def _index_file(self, f: ScannedFile, *, force: bool = False) -> int:
        source = str(f.path)
        text = read_utf8_text_replace(f.path)
        chunks = chunk_markdown(
            text,
            source=source,
            max_chunk_size=self._max_chunk_size,
            overlap_lines=self._overlap_lines,
        )
        model = self._embedder.model_name

        # Compute composite chunk IDs (matching OpenClaw format)
        chunk_ids = {compute_chunk_id(c.source, c.start_line, c.end_line, c.content_hash, model) for c in chunks}
        old_ids = self._store.hashes_by_source(source)

        if not force:
            # Only embed chunks whose ID doesn't already exist
            chunks = [
                c
                for c in chunks
                if compute_chunk_id(c.source, c.start_line, c.end_line, c.content_hash, model) not in old_ids
            ]

        # Keep the previous index if embedding or storing replacements fails.
        indexed = await self._embed_and_store(chunks)
        stale = old_ids - chunk_ids
        if stale:
            self._store.delete_by_hashes(list(stale))
        return indexed

    async def _embed_and_store(self, chunks: list[Chunk]) -> int:
        if not chunks:
            return 0

        model = self._embedder.model_name
        total = 0
        for batch in _chunk_batches(chunks, self._embedder.batch_size):
            # Clean content for embedding: strip HTML comments and metadata noise
            # so the embedding vector captures semantics, not UUIDs/paths.
            # The original content is preserved in the Milvus record below.
            contents = [clean_content_for_embedding(c.content) for c in batch]
            embeddings = await self._embedder.embed(contents)
            total += self._store.upsert(_records_for_chunks(batch, embeddings, model))

        return total

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        source_prefix: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        """Semantic search across indexed chunks.

        Parameters
        ----------
        query:
            Natural-language query.
        top_k:
            Maximum results to return.
        source_prefix:
            Literal path prefix. Existing directories include their descendants.
            Use a string ending in ``/`` for a directory that is missing locally.

        Returns
        -------
        list[dict]
            Each dict contains ``content``, ``source``, ``heading``,
            ``score``, and other metadata.
        """
        self._store._require_collection()
        filter_expr = ""
        if source_prefix is not None:
            filter_expr = _source_prefix_filter(source_prefix)

        embeddings = await self._embedder.embed([query])
        fetch_k = top_k * 3 if self._reranker_model else top_k
        results = self._store.search(embeddings[0], query_text=query, top_k=fetch_k, filter_expr=filter_expr)
        if self._reranker_model and results:
            from .reranker import rerank

            if self._reranker_model.startswith("jev:"):
                results = await asyncio.to_thread(rerank, query, results, model_name=self._reranker_model, top_k=top_k)
            else:
                results = rerank(query, results, model_name=self._reranker_model, top_k=top_k)
        return results

    # ------------------------------------------------------------------
    # Compact (compress memories)
    # ------------------------------------------------------------------

    async def compact(
        self,
        *,
        source: str | None = None,
        llm_provider: str = "openai",
        llm_model: str | None = None,
        prompt_template: str | None = None,
        output_dir: str | Path | None = None,
        llm_base_url: str | None = None,
        llm_api_key: str | None = None,
    ) -> str:
        """Compress indexed chunks into a summary and append to a daily log.

        The summary is appended to ``memory/YYYY-MM-DD.md`` inside the
        output directory (defaults to the first configured path).  The
        next ``index()`` or ``watch`` cycle will pick it up as a normal
        markdown file — keeping markdown as the single source of truth.

        Parameters
        ----------
        source:
            If given, only compact chunks from this source file.
        llm_provider:
            LLM backend for summarization.
        llm_model:
            Override the default model.
        prompt_template:
            Custom prompt template for the LLM.  Must contain a
            ``{chunks}`` placeholder.  Defaults to the built-in prompt.
        output_dir:
            Directory to write the compact file into.  Defaults to the
            first entry in *paths*.
        llm_base_url:
            Custom base URL for OpenAI-compatible API endpoints.  Only
            used when *llm_provider* is ``"openai"``.
        llm_api_key:
            API key for the LLM provider.  Only used when *llm_provider*
            is ``"openai"``.

        Returns
        -------
        str
            The generated summary markdown.
        """
        from .store import _escape_filter_value

        filter_expr = f'source == "{_escape_filter_value(source)}"' if source else ""
        all_chunks = self._store.query(filter_expr=filter_expr)
        if not all_chunks:
            return ""
        # The primary key is a hash, so Milvus returns chunks in no useful order.
        # Give the LLM each file from top to bottom, and dated journals in turn.
        all_chunks.sort(key=lambda c: (c.get("source", ""), c.get("start_line", 0), c.get("end_line", 0)))

        summary = await compact_chunks(
            all_chunks,
            llm_provider=llm_provider,
            model=llm_model,
            prompt_template=prompt_template,
            base_url=llm_base_url,
            api_key=llm_api_key,
        )

        # Write summary to memory/YYYY-MM-DD.md (append)
        base = Path(output_dir) if output_dir else Path(self._paths[0]) if self._paths else Path.cwd()
        memory_dir = base / "memory"
        memory_dir.mkdir(parents=True, exist_ok=True)
        # Time-stamp the heading (like the plugins' ``## Session HH:MM``) so two
        # compactions on the same day stay distinguishable in the daily file.
        now = datetime.now()
        compact_file = memory_dir / f"{now.date()}.md"
        compact_heading = f"\n\n## Memory Compact {now:%H:%M}\n\n"
        with open(compact_file, "a", encoding="utf-8") as f:
            if compact_file.stat().st_size == 0:
                f.write(f"# {now.date()}\n")
            f.write(compact_heading)
            f.write(summary)
            f.write("\n")

        # Index the updated file immediately
        n = await self.index_file(compact_file)
        logger.info("Compacted %d chunks into %s (%d new chunks indexed)", len(all_chunks), compact_file, n)
        return summary

    # ------------------------------------------------------------------
    # Watch
    # ------------------------------------------------------------------

    def watch(
        self,
        *,
        on_event: Callable[[str, str, Path], None] | None = None,
        on_error: Callable[[str, BaseException, Path], None] | None = None,
        debounce_ms: int | None = None,
        _session: _WatchSession | None = None,
    ) -> FileWatcher:
        """Watch configured paths for markdown changes and auto-index.

        Starts a background thread that monitors the filesystem.  When a
        markdown file is created or modified it is re-indexed automatically;
        when deleted its chunks are removed from the store.

        Parameters
        ----------
        on_event:
            Optional callback invoked *after* each event is processed.
            Signature: ``(event_type, action_summary, file_path)``.
            ``event_type`` is ``"created"``, ``"modified"``, or ``"deleted"``.
        on_error:
            Optional callback invoked after an event fails. The watcher keeps
            running after the callback.

        Returns
        -------
        FileWatcher
            The running watcher.  Call ``watcher.stop()`` when done, or
            use it as a context manager.

        Example
        -------
        ::

            mem = MemSearch(paths=["./docs/"])
            watcher = mem.watch()
            # ... watcher auto-indexes in background ...
            watcher.stop()
        """
        from .watcher import FileWatcher, _WatchSession

        # The CLI's initial index may already have opened HTTP connections
        # on this loop. Library callers that only watch get a fresh one.
        session = _session or _WatchSession()

        def _on_change(event_type: str, file_path: Path) -> None:
            try:
                # Serialize timers, including deletes, so an in-flight index
                # cannot restore chunks after their source has been deleted.
                with session.lock:
                    if session.loop.is_closed():
                        return
                    if event_type == "deleted":
                        results = []
                        for source in self._deleted_sources(file_path):
                            self._store.delete_by_source(str(source))
                            results.append((f"Removed chunks for {source}", source))
                    else:
                        n = session.loop.run_until_complete(self.index_file(file_path))
                        results = [(f"Indexed {n} chunks from {file_path}", file_path)]
                for summary, source in results:
                    logger.info(summary)
                    if on_event is not None:
                        on_event(event_type, summary, source)
            except Exception as exc:
                # Watch is a long-running daemon callback — swallow any failure
                # (network blips, provider 500s, malformed embeddings, disk
                # errors, etc.) so a single bad file cannot crash the watcher.
                logger.exception("Failed to process %s event for %s", event_type, file_path)
                if on_error is not None:
                    on_error(event_type, exc, file_path)

        fw_kwargs: dict[str, Any] = {}
        if debounce_ms is not None:
            fw_kwargs["debounce_ms"] = debounce_ms
        watcher = FileWatcher(
            self._paths,
            _on_change,
            path_filter=lambda path: should_index_path(
                path,
                self._paths,
                ignore_files=self._ignore_files,
                exclude=self._exclude,
            ),
            **fw_kwargs,
        )
        watcher.start()
        return watcher

    def _deleted_sources(self, path: Path) -> list[Path]:
        """Return the sources to remove after a delete event for *path*."""
        # A folder may be named like a note, so the suffix alone does not make *path* a file.
        file_sources = [path] if path.suffix.lower() in (".md", ".markdown") else []
        # Like index(), keep the chunks when the watched folder itself is gone.
        if not _source_under_any_root(str(path), _cleanup_roots_for_paths(self._paths)):
            return file_sources
        # Files that are back on disk may already have been indexed again.
        sources = self._store.indexed_sources(filter_expr=_source_prefix_filter(f"{path}{os.sep}"))
        return [source for source in map(Path, sorted(sources)) if not source.exists()] or file_sources

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    @property
    def store(self) -> MilvusStore:
        return self._store

    def close(self) -> None:
        """Release resources."""
        self._store.close()

    def __enter__(self) -> MemSearch:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _chunk_batches(chunks: list[Chunk], batch_size: int) -> Iterator[list[Chunk]]:
    if batch_size <= 0:
        raise ValueError(f"batch_size must be >= 1, got {batch_size}")
    for i in range(0, len(chunks), batch_size):
        yield chunks[i : i + batch_size]


def _cleanup_roots_for_paths(paths: list[str | Path]) -> list[Path]:
    roots: list[Path] = []
    for raw_path in paths:
        path = Path(raw_path).expanduser().resolve()
        if path.is_dir():
            roots.append(path)
    return roots


def _source_under_any_root(source: str, roots: list[Path]) -> bool:
    source_path = Path(source).expanduser().resolve()
    for root in roots:
        try:
            source_path.relative_to(root)
        except ValueError:
            continue
        return True
    return False


def _records_for_chunks(chunks: list[Chunk], embeddings: list[list[float]], model: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for chunk, embedding in zip(chunks, embeddings, strict=True):
        chunk_id = compute_chunk_id(
            chunk.source,
            chunk.start_line,
            chunk.end_line,
            chunk.content_hash,
            model,
        )
        records.append(
            {
                "chunk_hash": chunk_id,
                "embedding": embedding,
                "content": chunk.content,
                "source": chunk.source,
                # The full heading line stays in content; an oversized value would reject the whole batch.
                "heading": chunk.heading.encode()[:HEADING_MAX_BYTES].decode(errors="ignore"),
                "heading_level": chunk.heading_level,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
            }
        )
    return records
