#!/usr/bin/env python3
"""Finite V2 capture/maintenance batch. Native inference is requested over stdio."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from opencode_turns import (
    CREATE_NO_WINDOW,
    Scope,
    build_turns,
    get_db_path,
    message_fingerprint,
    open_source,
    parse_session,
    project_root,
    session_ids,
    session_row,
)

MAX_SUMMARY = 16000
DEFAULT_SUMMARIZE_TIMEOUT = 30
# The host helper aborts the whole batch after 180s; a per-summary budget the
# helper cannot outlive would only turn configuration into repeated aborts.
MAX_SUMMARIZE_TIMEOUT = 120
# A persistently failing turn waits between retries while later turns proceed.
SUMMARIZE_RETRY_SECONDS = 30.0
SUMMARIZE_COOLDOWN_FAILURES = 3
SUMMARIZE_COOLDOWN_SECONDS = 300.0
DEFERRAL_LOG_MAX_BYTES = 262144
DEFERRAL_LOG_KEEP_LINES = 200


def acquire_lock(path: Path) -> BinaryIO:
    """Hold an OS lock until the handle closes, including on process exit."""
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import errno
            import msvcrt
            import time

            # Every process locks the same byte, even in an existing empty file.
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EACCES:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        return handle
    except BaseException:
        handle.close()
        raise


@contextlib.contextmanager
def cli_lock():
    """Serialize plugin index/search/expand across checkouts sharing HOME.

    Always acquire after the project capture lock. Inference and optional
    maintenance never hold this lock, even when they use the memsearch CLI.
    """
    state = Path.home() / ".memsearch"
    state.mkdir(parents=True, exist_ok=True)
    with acquire_lock(state / ".opencode-cli.lock"):
        yield


class Cancelled(BaseException):
    """Host shutdown replays from durable pending state on the next activation."""


class SummarizerUnavailable(Exception):
    """A summarizer failure is retryable, so the turn stays pending unstaged.

    Carries only a generic reason or the original exception class name; provider
    output, prompts, and credentials are never serialized."""


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def native_request(prompt: str, model: str = "", task: str = "summarize", timeout_ms: int | None = None) -> str:
    payload = {"type": "generate", "prompt": prompt, "model": model, "task": task}
    if timeout_ms is not None:
        payload["timeout_ms"] = timeout_ms
    emit(payload)
    line = sys.stdin.readline()
    if not line:
        raise Cancelled()
    response = json.loads(line)
    if response.get("cancelled"):
        raise Cancelled()
    if response.get("error"):
        raise RuntimeError("Native generation unavailable")
    return str(response.get("text", ""))


def maintenance_module():
    path = Path(__file__).with_name("maintenance-runner.py")
    spec = importlib.util.spec_from_file_location("opencode_maintenance", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def summarize(turn, cfg, command, root: str, native=native_request) -> str:
    """Retain shared routing and output validation; never return raw dialogue.

    Failures raise SummarizerUnavailable so the turn stays pending and a later
    batch retries it, instead of staging a permanent placeholder entry.
    """
    try:
        settings = cfg.plugins.opencode.summarize
        text = turn.render()
        configured = getattr(settings, "timeout_seconds", DEFAULT_SUMMARIZE_TIMEOUT)
        if isinstance(configured, bool) or not isinstance(configured, int) or configured <= 0:
            configured = DEFAULT_SUMMARIZE_TIMEOUT
        timeout = min(configured, MAX_SUMMARIZE_TIMEOUT)
        provider = (settings.provider or "native").strip()
        if provider and provider != "native":
            result = subprocess.run(
                [*command, "summarize", "--plugin", "opencode", "--agent-name", "OpenCode"],
                input=text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="strict",
                timeout=timeout,
                cwd=root,
                env={**os.environ, "MEMSEARCH_NO_WATCH": "1"},
                check=False,
                creationflags=CREATE_NO_WINDOW,
            )
            output = result.stdout.strip() if result.returncode == 0 else ""
            bullets = [line for line in output.splitlines() if line.strip().startswith("- ")]
            if bullets:
                output = "\n".join(bullets)
        else:
            from memsearch.cli import _load_plugin_summarize_prompt

            custom = Path(cfg.prompts.summarize).expanduser() if cfg.prompts.summarize else None
            builtin = Path(__file__).resolve().parent.parent / "prompts/summarize.txt"
            if custom and custom.is_file():
                prompt = custom.read_text(encoding="utf-8")
            elif builtin.is_file():
                prompt = builtin.read_text(encoding="utf-8")
            else:
                prompt = _load_plugin_summarize_prompt(cfg, "OpenCode")
            prompt = prompt.replace("{{AGENT_NAME}}", "OpenCode")
            output = native(f"{prompt}\n\nTranscript:\n{text}", settings.model.strip(), "summarize", timeout * 1000)
            output = "\n".join(line for line in output.splitlines() if line.strip().startswith("- "))
        output = output.strip()
        if not output or len(output) > MAX_SUMMARY:
            raise SummarizerUnavailable("no usable summary output")
        return output
    except SummarizerUnavailable:
        raise
    except Exception as exc:
        # Do not serialize provider errors, credentials, prompts, or subprocess output.
        raise SummarizerUnavailable(type(exc).__name__) from exc


class CaptureStore:
    """Derived progress only. Host rows and existing journals are never reset."""

    def __init__(self, root: str):
        self.root = Path(root)
        self.memory = self.root / ".memsearch/memory"
        state = self.root / ".memsearch"
        state.mkdir(parents=True, exist_ok=True)
        self.lock = acquire_lock(state / ".capture-v2.lock")
        self.db = sqlite3.connect(state / "opencode-turns.db", timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS v2_sources (source TEXT PRIMARY KEY, index_dirty INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS v2_sessions (
                source TEXT NOT NULL, session_id TEXT NOT NULL, cursor_seq INTEGER NOT NULL DEFAULT -1,
                PRIMARY KEY(source, session_id));
            CREATE TABLE IF NOT EXISTS v2_pending (
                source TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                end_seq INTEGER NOT NULL, fingerprint TEXT NOT NULL,
                journal TEXT, offset INTEGER, prefix_hash TEXT, entry BLOB,
                fail_count INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(source, session_id, turn_id));
        """)
        self._migrate_pending_columns()

    def close(self):
        self.db.close()
        self.lock.close()

    def _migrate_pending_columns(self):
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(v2_pending)")}
        for name, decl in (
            ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ("next_attempt", "REAL NOT NULL DEFAULT 0"),
        ):
            if name in columns:
                continue
            try:
                self.db.execute(f"ALTER TABLE v2_pending ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as exc:
                # A concurrent helper may have added the same column first.
                if "duplicate column" not in str(exc).lower():
                    raise
        self.db.commit()

    def summarize_due(self, row) -> bool:
        """Deferred turns retry on the next batch until their cooldown engages."""
        return time.time() >= (row["next_attempt"] or 0.0)

    def defer_summarization(self, source, turn, reason: str):
        """Keep a failed turn pending while later turns can advance the cursor."""
        row = self.pending(source, turn)
        failures = ((row["fail_count"] if row else 0) or 0) + 1
        cooldown = SUMMARIZE_COOLDOWN_SECONDS if failures >= SUMMARIZE_COOLDOWN_FAILURES else SUMMARIZE_RETRY_SECONDS
        self.db.execute(
            "UPDATE v2_pending SET fail_count=?,next_attempt=? WHERE source=? AND session_id=? AND turn_id=?",
            (failures, time.time() + cooldown, source, turn.session_id, turn.turn_id),
        )
        self.db.commit()
        self.log_deferral(turn, failures, reason)

    def log_deferral(self, turn, failures: int, reason: str):
        """One local line per failed attempt: counts and a reason class only.

        Provider output, prompts, and credentials are never logged.
        """
        log = self.root / ".memsearch/summarize-deferred.log"
        try:
            if log.exists() and log.stat().st_size > DEFERRAL_LOG_MAX_BYTES:
                lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-DEFERRAL_LOG_KEEP_LINES:]
                log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            with log.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"{stamp} deferred session={turn.session_id} turn={turn.turn_id} "
                    f"attempt={failures} reason={reason}\n"
                )
        except OSError:
            pass  # Visibility must never break capture.

    def cursor(self, source, session_id):
        row = self.db.execute(
            "SELECT cursor_seq FROM v2_sessions WHERE source=? AND session_id=?", (source, session_id)
        ).fetchone()
        return row[0] if row else -1

    def advance(self, source, session_id, seq):
        self.db.execute(
            """INSERT INTO v2_sessions VALUES(?,?,?)
            ON CONFLICT(source,session_id) DO UPDATE SET cursor_seq=MAX(v2_sessions.cursor_seq, excluded.cursor_seq)""",
            (source, session_id, seq),
        )
        self.db.commit()

    def anchored(self, session_id, turn_id):
        needle = f"<!-- session:{session_id} turn:{turn_id} "
        return any(needle in p.read_text(encoding="utf-8") for p in self.memory.glob("????-??-??.md"))

    def pending(self, source, turn):
        return self.db.execute(
            "SELECT * FROM v2_pending WHERE source=? AND session_id=? AND turn_id=?",
            (source, turn.session_id, turn.turn_id),
        ).fetchone()

    def prepare(self, source, turn):
        fingerprint = message_fingerprint(turn.messages)
        self.db.execute(
            "INSERT OR IGNORE INTO v2_pending(source,session_id,turn_id,end_seq,fingerprint) VALUES(?,?,?,?,?)",
            (source, turn.session_id, turn.turn_id, turn.end_seq, fingerprint),
        )
        self.db.commit()
        row = self.pending(source, turn)
        if (
            row["entry"] is None
            and row["end_seq"] == turn.end_seq
            and row["fingerprint"] != fingerprint
            and row["fingerprint"] == turn.legacy_fingerprint
        ):
            # Upgrade only an unstaged checkpoint of the exact inline projection.
            # Prepared journal bytes and real host-message changes stay protected.
            self.db.execute(
                "UPDATE v2_pending SET fingerprint=? WHERE source=? AND session_id=? AND turn_id=?",
                (fingerprint, source, turn.session_id, turn.turn_id),
            )
            self.db.commit()
            row = self.pending(source, turn)
        if row["fingerprint"] != fingerprint or row["end_seq"] != turn.end_seq:
            raise RuntimeError("Pending turn changed in OpenCode; capture stopped without modifying its journal.")
        return row

    def stage_entry(self, source, turn, summary, db_path):
        self.memory.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        journal = self.memory / f"{now:%Y-%m-%d}.md"
        previous = journal.read_bytes() if journal.exists() else b""
        header = f"# {now:%Y-%m-%d}\n\n## Session {now:%H:%M}\n\n" if not previous else ""
        anchor = f"<!-- session:{turn.session_id} turn:{turn.turn_id} db:{db_path} -->"
        entry = (header + f"### {now:%H:%M}\n{anchor}\n{summary}\n\n").encode()
        self.db.execute(
            """UPDATE v2_pending SET journal=?,offset=?,prefix_hash=?,entry=?
            WHERE source=? AND session_id=? AND turn_id=?""",
            (
                str(journal),
                len(previous),
                hashlib.sha256(previous).hexdigest(),
                entry,
                source,
                turn.session_id,
                turn.turn_id,
            ),
        )
        self.db.commit()

    def append_prepared(self, row):
        """Recover only our own exact append, including a partial write."""
        journal = Path(row["journal"])
        data = journal.read_bytes() if journal.exists() else b""
        offset, entry = row["offset"], bytes(row["entry"])
        if len(data) < offset or hashlib.sha256(data[:offset]).hexdigest() != row["prefix_hash"]:
            raise RuntimeError("Journal changed before the pending append; automatic repair stopped.")
        tail = data[offset:]
        if tail.startswith(entry):
            return
        if not entry.startswith(tail):
            raise RuntimeError("Journal changed during the pending append; automatic repair stopped.")
        with journal.open("ab") as handle:
            handle.write(entry[len(tail) :])
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "nt":
            # Windows supports flushing the file above, but not opening its parent with os.open.
            return
        # Ensure the new journal's directory entry survives an abrupt process exit.
        fd = os.open(journal.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def commit(self, source, turn):
        with self.db:
            self.db.execute(
                """INSERT INTO v2_sessions VALUES(?,?,?) ON CONFLICT(source,session_id)
                DO UPDATE SET cursor_seq=MAX(v2_sessions.cursor_seq, excluded.cursor_seq)""",
                (source, turn.session_id, turn.end_seq),
            )
            self.db.execute(
                "DELETE FROM v2_pending WHERE source=? AND session_id=? AND turn_id=?",
                (source, turn.session_id, turn.turn_id),
            )
            self.db.execute("UPDATE v2_sources SET index_dirty=1 WHERE source=?", (source,))


def source_key(db_path, scope):
    return json.dumps([db_path, str(Path(scope.root).resolve()), scope.workspace_id])


def capture_batch(conn, store, scope, db_path, summarizer, *, enabled=True, initialize=False):
    # Reuse directory lookups within this finite scan, not across batches.
    project_root.cache_clear()
    source = source_key(db_path, scope)
    fresh = store.db.execute("SELECT 1 FROM v2_sources WHERE source=?", (source,)).fetchone() is None
    if fresh and initialize:
        # Commit the baseline and source marker together. An interrupted startup
        # cannot turn a partially baselined history into a bulk replay.
        with store.db:
            for session_id in session_ids(conn, scope):
                session_row(conn, session_id, scope)
                cursor = -1
                for turn in build_turns(conn, session_id):
                    if turn.status == "pending":
                        break
                    cursor = turn.end_seq
                store.db.execute("INSERT OR REPLACE INTO v2_sessions VALUES(?,?,?)", (source, session_id, cursor))
            store.db.execute("INSERT INTO v2_sources(source) VALUES(?)", (source,))
        return source, 0
    if initialize:
        # Startup re-indexes existing Markdown too, including user edits.
        with store.db:
            store.db.execute("UPDATE v2_sources SET index_dirty=1 WHERE source=?", (source,))
        return source, 0
    store.db.execute("INSERT OR IGNORE INTO v2_sources(source) VALUES(?)", (source,))
    store.db.commit()
    captured = 0
    deferred = 0
    jobs = []
    for session_id in session_ids(conn, scope):
        row = session_row(conn, session_id, scope)
        cursor = store.cursor(source, session_id)
        cutoff = -1
        # Forked projections copy settled history at its original sequence numbers.
        if row["fork_session_id"] and row["fork_boundary"]:
            boundary = json.loads(row["fork_boundary"])
            original = conn.execute(
                "SELECT seq FROM session_message WHERE session_id=? AND id=?",
                (row["fork_session_id"], boundary.get("messageID")),
            ).fetchone()
            if original is not None:
                if boundary.get("type") == "before":
                    copied = conn.execute(
                        "SELECT max(seq) FROM session_message WHERE session_id=? AND seq<?",
                        (row["fork_session_id"], original[0]),
                    ).fetchone()[0]
                    cutoff = copied if copied is not None else -1
                else:
                    cutoff = original[0]
            else:
                # v2.0.32 copies fork projections with IDs <fork-event-message>_<seq>.
                # This remains inspectable even after the parent is deleted.
                copied = [
                    r["seq"]
                    for r in conn.execute("SELECT id,seq FROM session_message WHERE session_id=?", (session_id,))
                    if r["id"].endswith(f"_{r['seq']}")
                ]
                cutoff = max(copied, default=-1)
            cursor = max(cursor, cutoff)
        # A failed summary can remain behind the cursor after later turns finish.
        # Rewind only to pending user messages still in this session projection.
        scan_cursor = cursor
        for pending in store.db.execute(
            "SELECT turn_id FROM v2_pending WHERE source=? AND session_id=? AND end_seq<=?",
            (source, session_id, cursor),
        ):
            message = conn.execute(
                "SELECT seq FROM session_message WHERE session_id=? AND id=? AND type='user'",
                (session_id, pending["turn_id"]),
            ).fetchone()
            if message is not None:
                scan_cursor = min(scan_cursor, max(cutoff, message[0] - 1))
        for turn in build_turns(conn, session_id, scan_cursor):
            pending = store.pending(source, turn)
            if turn.end_seq <= cursor and pending is None:
                continue
            if turn.status == "pending":
                break
            # Finish saved appends across all sessions before changing the journal.
            # New turns run before retries, so slow failures cannot starve new work.
            priority = 0 if pending and pending["entry"] is not None else 2 if pending and pending["fail_count"] else 1
            retry_at = pending["next_attempt"] if priority == 2 else 0
            jobs.append((priority, retry_at, scan_cursor, turn))
    retried = False
    for priority, _, scan_cursor, turn in sorted(jobs, key=lambda job: job[:2]):
        # Reach indexing after new writes; old retries get a later batch.
        # One due retry per otherwise idle batch bounds backlog inference.
        if priority == 2 and (captured or retried):
            continue
        if turn.status == "discarded":
            store.advance(source, turn.session_id, turn.end_seq)
            continue
        pending = store.pending(source, turn)
        if pending is None and store.anchored(turn.session_id, turn.turn_id):
            store.commit(source, turn)
            continue
        if not enabled:
            continue
        pending = store.prepare(source, turn)
        if pending["entry"] is None:
            if not store.summarize_due(pending):
                continue
            if priority == 2:
                retried = True
            try:
                summary = summarizer(turn)
            except SummarizerUnavailable as exc:
                store.defer_summarization(source, turn, str(exc))
                deferred += 1
                continue
            store.stage_entry(source, turn, summary, db_path)
            pending = store.pending(source, turn)
        # Inference can outlive a session move or a projection update.
        project_root.cache_clear()
        session_row(conn, turn.session_id, scope)
        latest = next((t for t in build_turns(conn, turn.session_id, scan_cursor) if t.turn_id == turn.turn_id), None)
        if latest is None or latest.status != "complete":
            raise RuntimeError("Turn changed while summarizing; capture remains pending.")
        store.prepare(source, latest)
        store.append_prepared(pending)
        store.commit(source, turn)
        captured += 1
    if deferred:
        emit({"type": "summarize_deferred", "turns": deferred})
    return source, captured


def maintenance_reader(scope: Scope, db_path: str):
    """Use the active host database and checkout, independent of the model request."""

    def read(path: Path, session: str, turn: str, context: int) -> str:
        if path.resolve(strict=True) != Path(db_path):
            raise ValueError("Not the active OpenCode database")
        return parse_session(session, scope, db_path, turn_id=turn, context=context)

    return read


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--workspace-id")
    parser.add_argument("--db", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--command", required=True, help="JSON argv for the memsearch executable")
    parser.add_argument("--initialize", action="store_true")
    parser.add_argument("--default-onnx", action="store_true")
    parser.add_argument("--maintenance", action="store_true")
    parser.add_argument("--query", help="JSON search/expand argv, serialized with capture/index")
    parser.add_argument("--session-id", help="Requesting session for a serialized recall query")
    args = parser.parse_args()

    def cancel(*_):
        raise Cancelled()

    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGINT, cancel)
    try:
        os.chdir(args.project_dir)
        command = json.loads(args.command)
        scope = Scope(args.project_dir, args.project_id, args.workspace_id)
        db_path = get_db_path(args.db)
        if args.query:
            query = json.loads(args.query)
            if not args.session_id or not query or query[0] not in {"search", "expand"}:
                raise ValueError("A recall query requires its requesting session and search/expand argv.")
            # Recheck scope after waiting for capture, before any CLI access.
            with contextlib.closing(CaptureStore(args.project_dir)):
                with contextlib.closing(open_source(db_path)) as conn:
                    session_row(conn, args.session_id, scope)
                with cli_lock():
                    return subprocess.run(
                        [*command, *query],
                        timeout=110,
                        check=False,
                        creationflags=CREATE_NO_WINDOW,
                        # Explicit handles survive CREATE_NO_WINDOW, including
                        # the Windows virtual-environment Python launcher.
                        stdin=subprocess.DEVNULL,
                        stdout=sys.stdout,
                        stderr=sys.stderr,
                    ).returncode
        runner = maintenance_module()
        try:
            runner.ensure_memsearch_importable(Path(__file__).resolve())
        except runner.MemSearchPythonError:
            emit({"type": "error", "code": "python_unavailable"})
            return 1
        from memsearch.config import resolve_config

        cfg = resolve_config()
        if args.maintenance:
            # Optional inference never holds the capture lock or the recall
            # barrier. Shared per-task locks/due-state serialize maintenance.
            runner.run_maintenance(
                "opencode",
                Path(scope.root),
                str(Path(scope.root) / ".memsearch"),
                cfg,
                db_reader=maintenance_reader(scope, db_path),
                native_runner=lambda ctx, prompt: native_request(prompt, ctx.task_config.model, ctx.task),
            )
            emit({"type": "done", "captured": 0})
            return 0
        if not Path(db_path).exists() and args.initialize:
            emit({"type": "done", "captured": 0})
            return 0
        with contextlib.closing(CaptureStore(args.project_dir)) as store:
            with contextlib.closing(open_source(db_path)) as conn:
                source, count = capture_batch(
                    conn,
                    store,
                    scope,
                    db_path,
                    lambda turn: summarize(turn, cfg, command, scope.root),
                    enabled=cfg.plugins.opencode.summarize.enabled,
                    initialize=args.initialize,
                )
            if args.initialize:
                # Baseline before enabling prompt hooks; recovery/index/maintenance
                # run in the next finite batch and cannot undo this boundary.
                emit(
                    {
                        "type": "done",
                        "captured": 0,
                        "pending": bool(
                            store.db.execute("SELECT 1 FROM v2_pending WHERE source=? LIMIT 1", (source,)).fetchone()
                        ),
                    }
                )
                return 0
            dirty = store.db.execute("SELECT index_dirty FROM v2_sources WHERE source=?", (source,)).fetchone()[0]
            if dirty and store.memory.exists():
                with cli_lock():
                    result = subprocess.run(
                        [
                            *command,
                            "index",
                            str(store.memory),
                            "--default-collection",
                            args.collection,
                            *(["--provider", "onnx"] if args.default_onnx else []),
                        ],
                        capture_output=True,
                        timeout=120,
                        check=False,
                        creationflags=CREATE_NO_WINDOW,
                    )
                if result.returncode != 0:
                    raise RuntimeError("Memory indexing failed; the journal is saved and indexing will retry.")
                with store.db:
                    store.db.execute("UPDATE v2_sources SET index_dirty=0 WHERE source=?", (source,))
            pending = bool(store.db.execute("SELECT 1 FROM v2_pending WHERE source=? LIMIT 1", (source,)).fetchone())
        emit({"type": "done", "captured": count, "pending": pending})
        return 0
    except Cancelled:
        return 75
    except Exception as exc:
        # Do not serialize provider errors, credentials, prompts, or subprocess output.
        emit(
            {
                "type": "error",
                "message": f"Capture pending ({type(exc).__name__}); verify database/scope, CLI and index configuration.",
            }
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
