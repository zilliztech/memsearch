"""Tests for the Milvus store."""

import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from memsearch.store import (
    CONTENT_MAX_BYTES,
    HEADING_MAX_BYTES,
    SOURCE_MAX_BYTES,
    MilvusStore,
    _has_unordered_lite_iterator,
    _local_open_error_message,
)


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


def test_query_helpers_paginate_real_milvus_lite(store: MilvusStore, monkeypatch: pytest.MonkeyPatch):
    assert store.query() == []
    assert store.indexed_sources() == set()
    assert store.hashes_by_source("/tmp/missing.md") == set()

    # Deliberately insert non-monotonic primary keys so unordered iterator bugs surface.
    hashes = ["d_hash", "b_hash", "a_hash", "e_hash", "c_hash"]
    chunks = [
        {
            "embedding": [1.0, 0.0, 0.0, 0.0],
            "content": f"chunk {h}",
            "source": f"/tmp/doc{i % 3}.md",
            "heading": "",
            "chunk_hash": h,
            "heading_level": 0,
            "start_line": i,
            "end_line": i,
        }
        for i, h in enumerate(hashes)
    ]
    store.upsert(chunks)
    monkeypatch.setattr(MilvusStore, "_QUERY_BATCH_SIZE", 2)
    monkeypatch.setattr(MilvusStore, "_METADATA_QUERY_BATCH_SIZE", 2)

    rows = store.query()
    assert len(rows) == 5
    assert sorted(row["chunk_hash"] for row in rows) == sorted(hashes)
    assert store.indexed_sources() == {"/tmp/doc0.md", "/tmp/doc1.md", "/tmp/doc2.md"}
    assert store.hashes_by_source("/tmp/doc0.md") == {"d_hash", "e_hash"}
    assert store.hashes_by_source("/tmp/missing.md") == set()


def test_iter_query_forwards_args_and_closes_on_success_and_error(
    store: MilvusStore,
    monkeypatch: pytest.MonkeyPatch,
):
    assert MilvusStore._QUERY_BATCH_SIZE == 50
    assert MilvusStore._METADATA_QUERY_BATCH_SIZE == 1000
    monkeypatch.setattr("memsearch.store._has_unordered_lite_iterator", lambda: False)

    iterator_ok = Mock()
    iterator_ok.next.side_effect = [[{"source": "a.md"}], [{"source": "b.md"}], []]
    query_iterator = Mock(return_value=iterator_ok)
    monkeypatch.setattr(store._client, "query_iterator", query_iterator)

    assert store.indexed_sources() == {"a.md", "b.md"}
    query_iterator.assert_called_once_with(
        collection_name=store._collection,
        batch_size=MilvusStore._METADATA_QUERY_BATCH_SIZE,
        filter='chunk_hash != ""',
        output_fields=["source"],
        reduce_stop_for_best=False,
    )
    iterator_ok.close.assert_called_once_with()

    iterator_ok.reset_mock()
    iterator_ok.next.side_effect = [[{"chunk_hash": "h1"}], []]
    query_iterator.reset_mock()
    assert store.hashes_by_source('dir\\"a.md') == {"h1"}
    query_iterator.assert_called_once_with(
        collection_name=store._collection,
        batch_size=MilvusStore._METADATA_QUERY_BATCH_SIZE,
        filter='source == "dir\\\\\\"a.md"',
        output_fields=["chunk_hash"],
        reduce_stop_for_best=False,
    )
    iterator_ok.close.assert_called_once_with()

    iterator_err = Mock()
    iterator_err.next.side_effect = [[{"chunk_hash": "h1"}], RuntimeError("boom")]
    query_iterator.reset_mock()
    query_iterator.return_value = iterator_err
    with pytest.raises(RuntimeError, match="boom"):
        store.query()
    query_iterator.assert_called_once_with(
        collection_name=store._collection,
        batch_size=MilvusStore._QUERY_BATCH_SIZE,
        filter='chunk_hash != ""',
        output_fields=MilvusStore._QUERY_FIELDS,
        reduce_stop_for_best=False,
    )
    iterator_err.close.assert_called_once_with()


def test_iter_query_falls_back_when_client_lacks_query_iterator():
    class MinimalClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def query(self, **kwargs: object) -> list[dict[str, str]]:
            self.calls.append(kwargs)
            return [{"chunk_hash": "h1", "source": "a.md"}]

    store = MilvusStore.__new__(MilvusStore)
    store._collection = "test_col"
    store._collection_exists = True
    store._is_lite = False
    stub = MinimalClient()
    store._client = stub

    assert store.query(filter_expr='source == "a.md"') == [{"chunk_hash": "h1", "source": "a.md"}]
    assert stub.calls == [
        {
            "collection_name": "test_col",
            "filter": 'source == "a.md"',
            "output_fields": MilvusStore._QUERY_FIELDS,
        }
    ]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (None, False),
        ("2.5.1", False),
        ("3.0.0", True),
        ("3.1.1", True),
        ("3.2.0", True),
        ("3.2.1rc1", True),
        ("3.2.1", False),
        ("3.2.2", False),
        ("3.3.0", False),
        ("4.0.0", False),
    ],
)
def test_has_unordered_lite_iterator_versions(
    monkeypatch: pytest.MonkeyPatch,
    version: str | None,
    expected: bool,
):
    import importlib.metadata

    def fake_version(name: str) -> str:
        assert name == "milvus-lite"
        if version is None:
            raise importlib.metadata.PackageNotFoundError(name)
        return version

    monkeypatch.setattr(importlib.metadata, "version", fake_version)
    assert _has_unordered_lite_iterator() is expected


def test_iter_query_falls_back_only_on_affected_lite_versions(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("memsearch.store._has_unordered_lite_iterator", lambda: True)

    iterator = Mock()
    iterator.next.side_effect = [[{"chunk_hash": "h1"}], []]
    query_iterator = Mock(return_value=iterator)
    query = Mock(return_value=[{"chunk_hash": "h_fallback"}])

    store = MilvusStore.__new__(MilvusStore)
    store._collection = "test_col"
    store._collection_exists = True
    store._client = Mock(query_iterator=query_iterator, query=query)

    store._is_lite = True
    assert store.hashes_by_source("a.md") == {"h_fallback"}
    query.assert_called_once_with(
        collection_name="test_col",
        filter='source == "a.md"',
        output_fields=["chunk_hash"],
    )
    query_iterator.assert_not_called()

    query.reset_mock()
    store._is_lite = False
    assert store.hashes_by_source("a.md") == {"h1"}
    query_iterator.assert_called_once()
    query.assert_not_called()


def test_query_large_content_stays_within_grpc_batch_budget(store: MilvusStore):
    # Worst-case single batch of full rows must stay under the 4 MiB default gRPC limit.
    max_row_bytes = CONTENT_MAX_BYTES + SOURCE_MAX_BYTES + HEADING_MAX_BYTES + 64
    assert MilvusStore._QUERY_BATCH_SIZE * max_row_bytes < 4 * 1024 * 1024

    expected = {}
    chunks = []
    for i in range(60):
        h = f"{(i * 37) % 60:02d}_chunk_{i:02d}"
        content = f"row-{i:02d}-" + ("x" * 12_000)
        expected[h] = content
        chunks.append(
            {
                "embedding": [1.0, 0.0, 0.0, 0.0],
                "content": content,
                "source": f"/tmp/large_{i % 5}.md",
                "heading": "h",
                "chunk_hash": h,
                "heading_level": 1,
                "start_line": i,
                "end_line": i,
            }
        )
    store.upsert(chunks)

    rows = store.query()
    assert len(rows) == 60
    assert {r["chunk_hash"]: r["content"] for r in rows} == expected
