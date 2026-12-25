"""Record per-turn recall anchors and summarize pending turns at a session boundary."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from journal_append import append_entry_bytes


def real_turns(transcript):
    """Collect user turns and assistant replies, excluding tool payloads and local command traffic."""
    turns = {}
    current = None
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("isMeta"):
                continue
            role = entry.get("type")
            if role not in ("user", "assistant"):
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    block["text"]
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                )
            content = content.strip() if isinstance(content, str) else ""
            if role == "user" and (
                entry.get("isCompactSummary") is True
                or content.startswith(("<command-name>", "<local-command-stdout>"))
            ):
                # Claude Code can record these as user messages without setting isMeta.
                current = None
                continue
            if not content:
                continue
            if role == "user":
                current = entry.get("uuid")
                if not isinstance(current, str):
                    current = None
                if current:
                    turns[current] = ["[User]: " + content]
            elif current:
                turns[current].append("[Claude Code]: " + content)
    return turns


def append_entry(memory, session, transcript, uuids, marker, summary=""):
    now = datetime.now()
    journal = memory / (now.strftime("%Y-%m-%d") + ".md")
    memory.mkdir(parents=True, exist_ok=True)
    existing = journal.read_text(encoding="utf-8") if journal.exists() else ""
    if marker in existing:
        return
    block = []
    if f"<!-- session:{session} " not in existing:
        block.append(f"\n## Session {now:%H:%M}\n")
    block.extend([f"\n### {now:%H:%M}", marker])
    block.extend(f"<!-- session:{session} turn:{turn} transcript:{transcript} -->" for turn in uuids)
    if summary:
        block.append(summary)
    with journal.open("ab", buffering=0) as stream:
        append_entry_bytes(stream.fileno(), ("\n".join(block) + "\n").encode("utf-8"))


def capture(event, state, transcript):
    if not transcript.is_file():
        return
    turns = real_turns(transcript)
    if not turns:
        return
    session = transcript.stem
    key = hashlib.sha256(os.fsencode(transcript)).hexdigest()
    folder = state / ".session-summaries"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(folder / (key + ".sqlite3"), timeout=115, isolation_level="IMMEDIATE")
    try:
        db.execute("CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, summarized INTEGER NOT NULL DEFAULT 0)")
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Do not enroll historical turns that were captured with session mode off.
            # A boundary also accounts for its final turn if the async Stop arrives late.
            turn = next(reversed(turns))
            if not db.execute("SELECT 1 FROM turns WHERE id=?", (turn,)).fetchone():
                append_entry(state / "memory", session, transcript, [turn], f"<!-- memsearch-turn:{key}:{turn} -->")
                db.execute("INSERT INTO turns(id) VALUES (?)", (turn,))
        if event == "record":
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            pending = {row[0] for row in db.execute("SELECT id FROM turns WHERE summarized=0")}
            batch = [turn for turn in turns if turn in pending]
            if not batch:
                return
            payload = {
                "transcript_path": str(transcript),
                "memsearch_batch": "\n\n".join("\n".join(turns[turn]) for turn in batch),
            }
            hook = Path(__file__).with_name("stop.sh")
            result = subprocess.run(
                ["bash", str(hook), "--summarize-batch"],
                input=json.dumps(payload),
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                check=False,
            )
            summary = result.stdout.strip()
            if result.returncode or not summary or summary == "{}":
                return  # Keep the turn anchors and let a later boundary retry.
            batch_id = hashlib.sha256(json.dumps(batch).encode("utf-8")).hexdigest()
            append_entry(
                state / "memory", session, transcript, batch, f"<!-- memsearch-batch:{key}:{batch_id} -->", summary
            )
            db.executemany("UPDATE turns SET summarized=1 WHERE id=?", ((turn,) for turn in batch))
        return True
    finally:
        db.close()


if __name__ == "__main__":
    event, state, transcript = sys.argv[1:]
    if event == "detach":
        # The host may end the session before a model call returns. Give the worker
        # its own session and close the hook's streams, including its stdin.
        kwargs = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        worker = Path(__file__).with_name("pre-compact.sh")
        subprocess.Popen(
            ["bash", str(worker), transcript],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **kwargs,
        )
    elif capture(event, Path(state), Path(transcript)):
        sys.stdout.write("saved\n")
