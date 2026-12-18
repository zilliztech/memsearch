"""CLI tests for `memsearch vacuum` and the extended `memsearch stats` output."""

from typing import ClassVar

import pytest
from click.testing import CliRunner

from memsearch import cli as cli_module
from memsearch.config import MemSearchConfig
from memsearch.store import StorageReclaimError, StoreStats


class FakeStore:
    instances: ClassVar[list["FakeStore"]] = []

    def __init__(self, **_kwargs):
        self.reclaim_result: dict = {"mode": "sqlite_vacuum", "size_before": 100, "size_after": 40}
        self.stats_result = StoreStats(live_rows=5, total_rows=5)
        self.db_path = None
        self.closed = False
        FakeStore.instances.append(self)

    def reclaim_storage(self, *, wait: bool = True, timeout: float = 120.0) -> dict:
        return self.reclaim_result

    def stats(self) -> StoreStats:
        return self.stats_result

    @property
    def local_db_path(self):
        return self.db_path

    def count(self) -> int:
        return self.stats_result.total_rows

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _patch_store(monkeypatch):
    FakeStore.instances = []
    import memsearch.store as store_module_real

    monkeypatch.setattr(store_module_real, "MilvusStore", FakeStore)
    monkeypatch.setattr(cli_module, "resolve_config", lambda _overrides=None: MemSearchConfig())


def test_vacuum_reports_reclaimed_bytes(tmp_path):
    FakeStore.instances = []
    real_init = FakeStore.__init__

    def init_with_db(self, **kwargs):
        real_init(self, **kwargs)
        self.db_path = tmp_path / "milvus.db"

    FakeStore.__init__ = init_with_db
    try:
        result = CliRunner().invoke(cli_module.cli, ["vacuum"])
        assert result.exit_code == 0, result.output
        assert "Rebuilt database file: 100 B -> 40 B (reclaimed 60 B)" in result.output
        assert "Live chunks: 5" in result.output
        assert FakeStore.instances and FakeStore.instances[-1].closed
    finally:
        FakeStore.__init__ = real_init


def test_vacuum_reports_pending_rows_for_remote_compaction(tmp_path):
    FakeStore.instances = []
    real_init = FakeStore.__init__

    def init_with_db(self, **kwargs):
        real_init(self, **kwargs)
        self.reclaim_result = {"mode": "milvus_compaction", "job_id": 4242, "state": "Completed"}
        self.stats_result = StoreStats(live_rows=87, total_rows=90)

    FakeStore.__init__ = init_with_db
    try:
        result = CliRunner().invoke(cli_module.cli, ["vacuum"])
        assert result.exit_code == 0, result.output
        assert "Compaction job 4242 state: Completed" in result.output
        assert "Live chunks: 87" in result.output
        assert "Deleted rows still pending server-side compaction: 3" in result.output
    finally:
        FakeStore.__init__ = real_init


def test_vacuum_reports_skipped_reclamation(tmp_path):
    FakeStore.instances = []
    real_init = FakeStore.__init__

    def init_with_db(self, **kwargs):
        real_init(self, **kwargs)
        self.reclaim_result = {"mode": "sqlite_vacuum", "skipped": "not a SQLite database file"}

    FakeStore.__init__ = init_with_db
    try:
        result = CliRunner().invoke(cli_module.cli, ["vacuum"])
        assert result.exit_code == 0, result.output
        assert "Skipped: not a SQLite database file" in result.output
    finally:
        FakeStore.__init__ = real_init


def test_vacuum_reports_busy_database(monkeypatch):
    def busy(self, **kwargs):
        raise StorageReclaimError("database is locked")

    monkeypatch.setattr(FakeStore, "reclaim_storage", busy)
    result = CliRunner().invoke(cli_module.cli, ["vacuum"])
    assert result.exit_code == 1
    assert "database is locked" in result.stderr


def test_stats_shows_db_file_and_pending_rows(tmp_path):
    FakeStore.instances = []
    real_init = FakeStore.__init__
    db = tmp_path / "milvus.db"
    db.write_bytes(b"\0" * 2048)

    def init_with_db(self, **kwargs):
        real_init(self, **kwargs)
        self.db_path = db
        self.stats_result = StoreStats(live_rows=142, total_rows=150)

    FakeStore.__init__ = init_with_db
    try:
        result = CliRunner().invoke(cli_module.cli, ["stats"])
        assert result.exit_code == 0, result.output
        assert "Total indexed chunks: 142" in result.output
        assert "Deleted rows pending compaction: 8" in result.output
        assert "run 'memsearch vacuum' to reclaim" in result.output
        assert f"Index database file: {db}" in result.output
    finally:
        FakeStore.__init__ = real_init


def test_stats_omits_pending_line_when_clean(tmp_path):
    FakeStore.instances = []
    real_init = FakeStore.__init__
    db = tmp_path / "milvus.db"
    db.write_bytes(b"\0" * 2048)

    def init_with_db(self, **kwargs):
        real_init(self, **kwargs)
        self.db_path = db

    FakeStore.__init__ = init_with_db
    try:
        result = CliRunner().invoke(cli_module.cli, ["stats"])
        assert result.exit_code == 0, result.output
        assert "Total indexed chunks: 5" in result.output
        assert "pending compaction" not in result.output
        assert "Index database file:" in result.output
    finally:
        FakeStore.__init__ = real_init
