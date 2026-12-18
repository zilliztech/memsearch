"""Tests for the Milvus store."""

import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from memsearch.store import MilvusStore, StorageReclaimError, _local_open_error_message


@pytest.fixture
def store(tmp_path: Path):
    db = tmp_path / "test_milvus.db"
    s = MilvusStore(uri=str(db), dimension=4, _create_if_missing=True)
    yield s
    s.close()


def test_upsert_and_search(store: MilvusStore):
    chunks = [
        {
            "embedding": [1.0, 0.0, 0.0, 0.0],
            "content": "Hello world",
            "source": "test.md",
            "heading": "Intro",
            "chunk_hash": "h1",
            "heading_level": 1,
            "start_line": 1,
            "end_line": 5,
        },
        {
            "embedding": [0.0, 1.0, 0.0, 0.0],
            "content": "Goodbye world",
            "source": "test.md",
            "heading": "Outro",
            "chunk_hash": "h2",
            "heading_level": 1,
            "start_line": 6,
            "end_line": 10,
        },
    ]
    n = store.upsert(chunks)
    assert n == 2

    results = store.search([1.0, 0.0, 0.0, 0.0], top_k=1)
    assert len(results) >= 1
    assert results[0]["content"] == "Hello world"


def test_search_uses_metadata_fast_path_without_aggregate(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    stats = Mock(return_value={"row_count": 1})
    aggregate = Mock(side_effect=AssertionError("aggregate query must not run"))
    hybrid_search = Mock(return_value=[[]])
    monkeypatch.setattr(store._client, "get_collection_stats", stats)
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    assert store.search([1.0, 0.0, 0.0, 0.0], query_text="sealed") == []
    stats.assert_called_once_with(store._collection)
    aggregate.assert_not_called()
    hybrid_search.assert_called_once()


def test_search_empty_collection_uses_strong_count(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    aggregate = Mock(return_value=[{"count(*)": 0}])
    hybrid_search = Mock(side_effect=AssertionError("empty collection must not be searched"))
    monkeypatch.setattr(store._client, "get_collection_stats", Mock(return_value={"row_count": 0}))
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    assert store.search([1.0, 0.0, 0.0, 0.0], query_text="empty") == []
    aggregate.assert_called_once_with(
        collection_name=store._collection,
        filter="",
        output_fields=["count(*)"],
        consistency_level="Strong",
    )
    hybrid_search.assert_not_called()


def test_search_growing_rows_continue_after_strong_count(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    aggregate = Mock(return_value=[{"count(*)": 1}])
    hybrid_search = Mock(return_value=[[]])
    monkeypatch.setattr(store._client, "get_collection_stats", Mock(return_value={"row_count": 0}))
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    assert store.search([1.0, 0.0, 0.0, 0.0], query_text="growing") == []
    aggregate.assert_called_once_with(
        collection_name=store._collection,
        filter="",
        output_fields=["count(*)"],
        consistency_level="Strong",
    )
    hybrid_search.assert_called_once()


def test_search_propagates_strong_count_failure(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    failure = RuntimeError("strong count failed")
    aggregate = Mock(side_effect=failure)
    hybrid_search = Mock()
    monkeypatch.setattr(store._client, "get_collection_stats", Mock(return_value={"row_count": 0}))
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    with pytest.raises(RuntimeError, match="strong count failed") as exc_info:
        store.search([1.0, 0.0, 0.0, 0.0], query_text="failure")

    assert exc_info.value is failure
    hybrid_search.assert_not_called()


def test_search_propagates_metadata_failure(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    failure = RuntimeError("metadata failed")
    stats = Mock(side_effect=failure)
    aggregate = Mock()
    hybrid_search = Mock()
    monkeypatch.setattr(store._client, "get_collection_stats", stats)
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    with pytest.raises(RuntimeError, match="metadata failed") as exc_info:
        store.search([1.0, 0.0, 0.0, 0.0], query_text="failure")

    assert exc_info.value is failure
    aggregate.assert_not_called()
    hybrid_search.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        [],
        [
            {},
        ],
        [{"count(*)": "invalid"}],
        [{"count(*)": False}],
        [{"count(*)": 0.5}],
        [{"count(*)": -0.5}],
        [{"count(*)": -1}],
        [{"count(*)": 0}, {"count(*)": 9}],
    ],
)
def test_search_rejects_invalid_strong_count_response(
    store: MilvusStore,
    monkeypatch: pytest.MonkeyPatch,
    response: list[dict[str, object]],
):
    aggregate = Mock(return_value=response)
    hybrid_search = Mock()
    monkeypatch.setattr(store._client, "get_collection_stats", Mock(return_value={"row_count": 0}))
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    with pytest.raises(RuntimeError, match="Milvus returned") as exc_info:
        store.search([1.0, 0.0, 0.0, 0.0], query_text="invalid")

    assert store._collection in str(exc_info.value)
    aggregate.assert_called_once()
    hybrid_search.assert_not_called()


@pytest.mark.parametrize(
    "stats", [{}, {"row_count": False}, {"row_count": 0.5}, {"row_count": -0.5}, {"row_count": -1}]
)
def test_search_rejects_invalid_metadata_count(
    store: MilvusStore,
    monkeypatch: pytest.MonkeyPatch,
    stats: dict[str, object],
):
    aggregate = Mock()
    hybrid_search = Mock()
    monkeypatch.setattr(store._client, "get_collection_stats", Mock(return_value=stats))
    monkeypatch.setattr(store._client, "query", aggregate)
    monkeypatch.setattr(store._client, "hybrid_search", hybrid_search)

    with pytest.raises(RuntimeError, match="invalid metadata count") as exc_info:
        store.search([1.0, 0.0, 0.0, 0.0], query_text="invalid")

    assert store._collection in str(exc_info.value)
    aggregate.assert_not_called()
    hybrid_search.assert_not_called()


def test_search_empty_lite_collection_returns_empty(store: MilvusStore):
    assert store.search([1.0, 0.0, 0.0, 0.0], query_text="empty") == []


def test_count_keeps_metadata_semantics(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    stats = Mock(return_value={"row_count": 7})
    aggregate = Mock(side_effect=AssertionError("count must keep metadata semantics"))
    monkeypatch.setattr(store._client, "get_collection_stats", stats)
    monkeypatch.setattr(store._client, "query", aggregate)

    assert store.count() == 7
    stats.assert_called_once_with(store._collection)
    aggregate.assert_not_called()


def test_delete_by_source(store: MilvusStore):
    chunks = [
        {
            "embedding": [1.0, 0.0, 0.0, 0.0],
            "content": "A",
            "source": "a.md",
            "heading": "",
            "chunk_hash": "ha",
            "heading_level": 0,
            "start_line": 1,
            "end_line": 1,
        },
        {
            "embedding": [0.0, 1.0, 0.0, 0.0],
            "content": "B",
            "source": "b.md",
            "heading": "",
            "chunk_hash": "hb",
            "heading_level": 0,
            "start_line": 1,
            "end_line": 1,
        },
    ]
    store.upsert(chunks)
    store.delete_by_source("a.md")
    results = store.search([1.0, 0.0, 0.0, 0.0], top_k=10)
    sources = {r["source"] for r in results}
    assert "a.md" not in sources


def test_upsert_is_idempotent(store: MilvusStore):
    chunk = {
        "embedding": [1.0, 0.0, 0.0, 0.0],
        "content": "Same content",
        "source": "test.md",
        "heading": "",
        "chunk_hash": "same_hash",
        "heading_level": 0,
        "start_line": 1,
        "end_line": 1,
        "doc_type": "markdown",
    }
    store.upsert([chunk])
    store.upsert([chunk])
    results = store.search([1.0, 0.0, 0.0, 0.0], top_k=10)
    hashes = [r["chunk_hash"] for r in results]
    assert hashes.count("same_hash") == 1


def test_hybrid_search(store: MilvusStore):
    chunks = [
        {
            "embedding": [1.0, 0.0, 0.0, 0.0],
            "content": "Redis caching with TTL and LRU eviction policy",
            "source": "test.md",
            "heading": "Caching",
            "chunk_hash": "h_redis",
            "heading_level": 1,
            "start_line": 1,
            "end_line": 5,
        },
        {
            "embedding": [0.0, 1.0, 0.0, 0.0],
            "content": "PostgreSQL database migration and schema changes",
            "source": "test.md",
            "heading": "Database",
            "chunk_hash": "h_pg",
            "heading_level": 1,
            "start_line": 6,
            "end_line": 10,
        },
    ]
    store.upsert(chunks)

    # Hybrid search: BM25 should boost the Redis result for keyword "Redis"
    results = store.search(
        [0.5, 0.5, 0.0, 0.0],  # ambiguous dense vector
        query_text="Redis caching",
        top_k=2,
    )
    assert len(results) >= 1
    assert results[0]["content"].startswith("Redis")


def test_dimension_mismatch(tmp_path: Path):
    db = str(tmp_path / "dim_test.db")
    # Create collection with dim=4
    s1 = MilvusStore(uri=db, dimension=4, _create_if_missing=True)
    s1.close()
    # Re-open with dim=8 — should raise ValueError
    with pytest.raises(ValueError, match="Embedding dimension mismatch"):
        MilvusStore(uri=db, dimension=8)


def test_reopened_collection_is_loaded_for_query(tmp_path: Path):
    db = str(tmp_path / "reopen_test.db")
    chunk = {
        "embedding": [1.0, 0.0, 0.0, 0.0],
        "content": "Reopened collection",
        "source": "test.md",
        "heading": "",
        "chunk_hash": "reopen_hash",
        "heading_level": 0,
        "start_line": 1,
        "end_line": 1,
    }

    s1 = MilvusStore(uri=db, dimension=4)
    s1.upsert([chunk])
    s1.close()

    s2 = MilvusStore(uri=db, dimension=4)
    try:
        results = s2.query()
    finally:
        s2.close()

    assert [r["chunk_hash"] for r in results] == ["reopen_hash"]


def test_drop(store: MilvusStore):
    chunk = {
        "embedding": [1.0, 0.0, 0.0, 0.0],
        "content": "Will be dropped",
        "source": "test.md",
        "heading": "",
        "chunk_hash": "hd",
        "heading_level": 0,
        "start_line": 1,
        "end_line": 1,
        "doc_type": "markdown",
    }
    store.upsert([chunk])
    store.drop()
    # After drop, collection is gone — re-ensure should work
    store._ensure_collection()
    results = store.search([1.0, 0.0, 0.0, 0.0], top_k=10)
    assert len(results) == 0


def test_collection_description(tmp_path: Path):
    """Description is best-effort metadata and is not required for search."""
    db = str(tmp_path / "desc_test.db")
    desc = "myproject | openai/text-embedding-3-small"
    s = MilvusStore(uri=db, dimension=4, description=desc, _create_if_missing=True)
    info = s._client.describe_collection(s._collection)
    assert info.get("description", "") in ("", desc)
    s.upsert(
        [
            {
                "embedding": [1.0, 0.0, 0.0, 0.0],
                "content": "Search remains functional without description round-trip",
                "source": "description.md",
                "heading": "Metadata",
                "chunk_hash": "description_hash",
                "heading_level": 1,
                "start_line": 1,
                "end_line": 1,
            }
        ]
    )
    results = s.search([1.0, 0.0, 0.0, 0.0], query_text="description", top_k=1)
    assert [result["chunk_hash"] for result in results] == ["description_hash"]
    s.close()


def test_collection_description_empty_by_default(tmp_path: Path):
    """An empty description must not prevent collection creation."""
    db = str(tmp_path / "desc_default_test.db")
    s = MilvusStore(uri=db, dimension=4, _create_if_missing=True)
    info = s._client.describe_collection(s._collection)
    assert info.get("description") == ""
    s.close()


def test_windows_local_uri_reaches_milvus_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The Windows dependency floor replaces the obsolete runtime platform guard."""
    connected: dict[str, str] = {}

    class FakeMilvusClient:
        def __init__(self, *, uri: str):
            connected["uri"] = uri

        def has_collection(self, collection_name: str) -> bool:
            return True

        def load_collection(self, collection_name: str) -> None:
            pass

        def close(self) -> None:
            pass

    class FakePyMilvus:
        MilvusClient = FakeMilvusClient

    db = tmp_path / "windows-local.db"
    db.touch()
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "pymilvus", FakePyMilvus())
        patch.setattr(sys, "platform", "win32")
        s = MilvusStore(uri=str(db), dimension=None)

    assert connected["uri"] == str(db)
    s.close()


def test_unix_socket_uri_is_a_server_not_a_local_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A unix: socket URI is a Milvus server, so it reaches the client unchanged and is never a Lite file."""
    connected: dict[str, str] = {}

    class FakeMilvusClient:
        def __init__(self, *, uri: str):
            connected["uri"] = uri

        def has_collection(self, collection_name: str) -> bool:
            return True

        def load_collection(self, collection_name: str) -> None:
            pass

        def close(self) -> None:
            pass

    class FakePyMilvus:
        MilvusClient = FakeMilvusClient

    uri = "unix:/run/user/1000/memsearch/milvus.sock"
    monkeypatch.chdir(tmp_path)
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "pymilvus", FakePyMilvus())
        s = MilvusStore(uri=uri, dimension=None)

    assert not s._is_lite
    assert connected["uri"] == uri
    assert not (tmp_path / "unix:").exists()
    s.close()


def test_open_error_reports_file_where_directory_expected(tmp_path: Path):
    """Under a 3.x runtime a plain file is a real layout mismatch worth reporting."""
    db = tmp_path / "old.db"
    db.write_text("")
    message = _local_open_error_message(RuntimeError("open failed"), str(db), 3)
    assert "but this path is a file" in message
    assert "open failed" in message


def test_open_error_does_not_assert_the_file_is_a_2x_database(tmp_path: Path):
    """The path being a file does not prove Milvus Lite 2.x wrote it. A mistyped
    URI pointing at any unrelated file reaches this branch, so the legacy database
    must be offered as one possibility, never stated as fact."""
    unrelated = tmp_path / "notes.txt"
    unrelated.write_text("not a database")
    message = _local_open_error_message(RuntimeError("open failed"), str(unrelated), 3)
    assert "If it is a database from Milvus Lite 2.x" in message
    assert "was created by Milvus Lite 2.x" not in message
    assert "check the configured URI" in message


def test_open_error_keeps_2x_layout_generic(tmp_path: Path):
    """On a 2.x runtime a plain file is the normal layout, not a mismatch."""
    db = tmp_path / "current.db"
    db.write_text("")
    message = _local_open_error_message(RuntimeError("open failed"), str(db), 2)
    assert "but this path is a file" not in message
    assert "move it aside" not in message
    assert "open failed" in message


def test_open_error_keeps_3x_layout_generic(tmp_path: Path):
    """A directory is the expected 3.x layout, so nothing is diagnosable."""
    db = tmp_path / "current.db"
    db.mkdir()
    message = _local_open_error_message(RuntimeError("open failed"), str(db), 3)
    assert "but this path is a file" not in message
    assert "move it aside" not in message


def test_open_error_generic_when_version_unknown(tmp_path: Path):
    """An unreadable milvus-lite version proves nothing about the layout."""
    db = tmp_path / "old.db"
    db.write_text("")
    message = _local_open_error_message(RuntimeError("open failed"), str(db), None)
    assert "but this path is a file" not in message
    assert "move it aside" not in message


def test_open_error_is_actionable_without_visible_logs(tmp_path: Path):
    """Library and plugin callers may redirect or suppress dependency logs."""
    db = tmp_path / "current.db"
    message = _local_open_error_message(RuntimeError("open failed"), str(db), 3)
    assert "Close other processes" in message
    assert "verify that the path is writable" in message
    assert "preserve the database" in message
    assert "log output above" not in message


_HOLD_DATABASE = """
import pathlib
import sys
import time

from pymilvus import MilvusClient

MilvusClient(uri=sys.argv[1])
pathlib.Path(sys.argv[2]).write_text("ready")
time.sleep(30)
"""

_HOLD_TIMEOUT_S = 60


def _wait_until_held(holder: subprocess.Popen, ready: Path) -> None:
    """Block until the child has the database open, or fail with its stderr.

    A readiness read with no bound can hang the whole suite if the child stalls,
    so this polls a marker file against a deadline and surfaces the child's own
    output when it dies early or never gets there.
    """
    deadline = time.monotonic() + _HOLD_TIMEOUT_S
    while not ready.exists():
        if holder.poll() is not None:
            _, err = holder.communicate()
            raise AssertionError(f"holder exited with {holder.returncode} before opening the database: {err.strip()}")
        if time.monotonic() > deadline:
            holder.kill()
            _, err = holder.communicate()
            raise AssertionError(f"holder did not open the database within {_HOLD_TIMEOUT_S}s: {err.strip()}")
        time.sleep(0.05)


def test_concurrent_open_is_not_reported_as_incompatibility(tmp_path: Path):
    """A database held by another process must not be diagnosed as an
    incompatible old database, which would advise discarding a working index."""
    db = str(tmp_path / "busy.db")
    ready = tmp_path / "holder.ready"
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_DATABASE, db, str(ready)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until_held(holder, ready)
        with pytest.raises(RuntimeError) as excinfo:
            MilvusStore(uri=db, dimension=4)
        message = str(excinfo.value)
        assert "another process already has the database open" in message
        assert "but this path is a file" not in message
        assert "move it aside" not in message
    finally:
        holder.kill()
        holder.wait(timeout=30)


# -- stats / storage reclamation (issue #782) --


def _big_chunk(chunk_hash: str, source: str = "test.md", line: int = 1) -> dict:
    return {
        "embedding": [1.0, 0.0, 0.0, 0.0],
        "content": "Some content " + "x" * 2000,
        "source": source,
        "heading": "",
        "chunk_hash": chunk_hash,
        "heading_level": 0,
        "start_line": line,
        "end_line": line + 1,
    }


def test_stats_reports_live_rows_after_deletes(store: MilvusStore):
    store.upsert([_big_chunk("s1"), _big_chunk("s2"), _big_chunk("s3")])
    store.delete_by_hashes(["s1"])

    stats = store.stats()

    assert stats.live_rows == 2
    # Milvus Lite metadata already excludes deleted rows.
    assert stats.total_rows == 2
    assert stats.pending_reclaim_rows == 0


def test_delete_counter_tracks_deleted_rows(store: MilvusStore):
    assert store._deletes_since_compaction == 0
    store.delete_by_hashes([])
    assert store._deletes_since_compaction == 0
    store.delete_by_hashes(["d1", "d2"])
    assert store._deletes_since_compaction == 2

    store.upsert([_big_chunk("a1", source="a.md"), _big_chunk("a2", source="a.md")])
    store.delete_by_source("a.md")
    assert store._deletes_since_compaction == 4


def test_maybe_auto_compact_triggers_at_threshold(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    store._auto_compact_after = 3
    calls: list[dict] = []
    monkeypatch.setattr(store, "reclaim_storage", lambda **kwargs: calls.append(kwargs) or {"mode": "x"})

    store.delete_by_hashes(["a", "b"])
    assert store.maybe_auto_compact() is None
    assert calls == []

    store.delete_by_hashes(["c"])
    result = store.maybe_auto_compact()
    assert result == {"mode": "x"}
    assert len(calls) == 1
    assert store._deletes_since_compaction == 0

    assert store.maybe_auto_compact() is None
    assert len(calls) == 1


def test_maybe_auto_compact_disabled_when_zero(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    store._auto_compact_after = 0
    calls: list[dict] = []
    monkeypatch.setattr(store, "reclaim_storage", lambda **kwargs: calls.append(kwargs))
    store.delete_by_hashes(["a"] * 50)
    assert store.maybe_auto_compact() is None
    assert calls == []


def test_maybe_auto_compact_failure_is_contained(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    from memsearch.store import StorageReclaimError

    store._auto_compact_after = 1

    def boom(**_kwargs):
        raise StorageReclaimError("busy")

    monkeypatch.setattr(store, "reclaim_storage", boom)
    store.delete_by_hashes(["a"])
    store.maybe_auto_compact()  # must not raise
    # counter stays at the threshold so a later crossing retries
    assert store._deletes_since_compaction == 1

    calls: list[dict] = []
    monkeypatch.setattr(store, "reclaim_storage", lambda **kwargs: calls.append(kwargs))
    store.delete_by_hashes(["b"])
    store.maybe_auto_compact()
    assert len(calls) == 1
    assert store._deletes_since_compaction == 0


def test_reclaim_storage_vacuum_reclaims_and_keeps_data(tmp_path: Path):
    db = tmp_path / "vac.db"
    s = MilvusStore(uri=str(db), dimension=4, _create_if_missing=True)
    try:
        s.upsert([_big_chunk(f"r{i}") for i in range(400)])
        s._connected_client().flush(s._collection)
        s.delete_by_hashes([f"r{i}" for i in range(350)])
        s._connected_client().flush(s._collection)
        # Milvus Lite applies flushed deletes to its storage asynchronously.
        time.sleep(2.0)

        result = s.reclaim_storage()
        assert result["mode"] == "sqlite_vacuum"
        assert result["reclaimed_bytes"] > 0
        assert result["size_after"] < result["size_before"]

        # the store must be usable again after the embedded server restart
        stats = s.stats()
        assert stats.live_rows == 50
        s.upsert([_big_chunk("r400", line=900)])
        assert s.stats().live_rows == 51
        results = s.search([1.0, 0.0, 0.0, 0.0], top_k=3)
        assert len(results) >= 1
    finally:
        s.close()


def test_reclaim_storage_busy_database_raises_and_recovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):

    db = tmp_path / "busy.db"
    s = MilvusStore(uri=str(db), dimension=4, _create_if_missing=True)
    try:
        s.upsert([_big_chunk("k1")])

        real_connect = sqlite3.connect

        class FailingConn:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if "VACUUM" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, *args)

            def close(self):
                self._conn.close()

        def fake_connect(*args, **kwargs):
            return FailingConn(real_connect(*args, **kwargs))

        monkeypatch.setattr("memsearch.store.sqlite3.connect", fake_connect)
        with pytest.raises(StorageReclaimError, match="Could not rebuild the local database"):
            s.reclaim_storage()

        # recovery: the store reconnects and stays usable
        assert s.stats().live_rows == 1
    finally:
        s.close()
        monkeypatch.undo()


def test_reclaim_storage_skips_non_sqlite_file(store: MilvusStore, tmp_path: Path):
    garbage = tmp_path / "notadb"
    garbage.write_bytes(b"definitely not sqlite" * 10)
    store._resolved_uri = str(garbage)
    result = store.reclaim_storage()
    assert result["mode"] == "sqlite_vacuum"
    assert result["skipped"] == "not a SQLite database file"


def test_compact_remote_flushes_then_compacts(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import Mock

    client = Mock()
    client.compact.return_value = 42
    client.get_compaction_state.return_value = "Completed"
    monkeypatch.setattr("pymilvus.MilvusClient", lambda **_kwargs: client)
    s = MilvusStore(uri="http://milvus.invalid:19530", dimension=None)
    try:
        assert s._collection_exists  # mocked client reports the collection

        result = s.reclaim_storage(wait=True, timeout=5)

        assert result == {"mode": "milvus_compaction", "job_id": 42, "state": "Completed"}
        client.flush.assert_called_once_with(s._collection)
        client.compact.assert_called_once_with(s._collection)
        client.get_compaction_state.assert_called_with(42)
    finally:
        s._client = None


def test_compact_remote_without_wait_skips_polling(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import Mock

    client = Mock()
    client.compact.return_value = 7
    monkeypatch.setattr("pymilvus.MilvusClient", lambda **_kwargs: client)
    s = MilvusStore(uri="http://milvus.invalid:19530", dimension=None)
    try:
        result = s.reclaim_storage(wait=False)
        assert result == {"mode": "milvus_compaction", "job_id": 7, "state": None}
        client.get_compaction_state.assert_not_called()
    finally:
        s._client = None
