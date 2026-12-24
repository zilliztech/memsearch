#!/usr/bin/env python3
"""Append a Kimi-authored summary to project MemSearch memory and index it.

This adapter deliberately does not parse transcripts or call an LLM. The current
Kimi agent writes the summary; this program only validates, deduplicates,
appends, and invokes the existing MemSearch CLI for indexing.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_INPUT_CHARS = 20_000
MAX_SUMMARY_CHARS = 12_000
MAX_BULLETS = 10
ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
COLLECTION_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|ark)-[A-Za-z0-9_-]{15,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}"),
    re.compile(r"(?i)\b(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|password|secret)\s*[:=]\s*[^\s,;]+"),
]
LOCK_ERROR_RE = re.compile(
    r"(?i)\b(?:locked|lock timeout|database is busy|resource busy|in use by another|another process)\b"
)
MISSING_COLLECTION_RE = re.compile(r"(?i)Collection ['\"].+?['\"] does not exist at")


class CaptureError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def safe_id(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    text = ID_RE.sub("-", text).strip("-.")[:128]
    return text or fallback


def normalize_summary(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CaptureError("empty_summary", "summary must be a non-empty string")
    if len(value) > MAX_SUMMARY_CHARS:
        raise CaptureError("summary_too_long", f"summary exceeds {MAX_SUMMARY_CHARS} characters")
    if any(pattern.search(value) for pattern in SECRET_PATTERNS):
        raise CaptureError("sensitive_content", "summary appears to contain a credential; omit it and retry")

    bullets: list[str] = []
    for raw_line in value.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("- "):
            line = line[2:].strip()
        if line:
            bullets.append(f"- {line}")
    if not bullets:
        raise CaptureError("empty_summary", "summary contains no bullet points")
    if len(bullets) > MAX_BULLETS:
        raise CaptureError("too_many_bullets", f"summary exceeds {MAX_BULLETS} bullet points")
    return "\n".join(bullets)


def resolve_project(project_dir: str) -> Path:
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise CaptureError("invalid_project", f"project directory does not exist: {project}")
    try:
        result = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode == 0 and result.stdout.strip():
            git_root = Path(result.stdout.strip()).resolve()
            if git_root.is_dir():
                return git_root
    except (OSError, subprocess.TimeoutExpired):
        pass
    return project


def derive_collection(project: Path) -> str:
    resolved = str(project.resolve())
    sanitized = re.sub(r"_+", "_", re.sub(r"[^a-z0-9]", "_", project.name.lower())).strip("_")[:40]
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]
    return f"ms_{sanitized}_{digest}"


def append_entry(
    project: Path,
    summary: str,
    session_id: str,
    turn_id: str,
) -> tuple[Path, bool, str]:
    memory_dir = project / ".memsearch" / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone()
    date_text = now.strftime("%Y-%m-%d")
    time_text = now.strftime("%H:%M")
    memory_file = memory_dir / f"{date_text}.md"
    marker = f"session:{session_id} turn:{turn_id}"
    session_marker = f"<!-- session:{session_id} "
    entry_marker = f"<!-- {marker} "
    lock_path = project / ".memsearch" / ".kimi-capture.lock"

    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        existing = memory_file.read_text(encoding="utf-8") if memory_file.exists() else ""
        if entry_marker in existing:
            return memory_file, False, marker

        block = ""
        if not existing:
            block += f"# {date_text}\n"
        if session_marker not in existing:
            block += f"\n## Session {time_text}\n\n"
        block += f"### {time_text}\n"
        block += f"<!-- {marker} agent:kimi -->\n"
        block += f"{summary}\n\n"

        payload = block.encode("utf-8")
        fd = os.open(str(memory_file), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            written = os.write(fd, payload)
        finally:
            os.close(fd)
        if written != len(payload):
            raise CaptureError("incomplete_write", "memory append was incomplete")
    return memory_file, True, marker


def memsearch_binary() -> str:
    local_bin = Path.home() / ".local" / "bin"
    path = os.environ.get("PATH", "")
    if str(local_bin) not in path.split(os.pathsep):
        os.environ["PATH"] = f"{local_bin}{os.pathsep}{path}"
    binary = shutil.which("memsearch")
    if not binary:
        raise CaptureError("memsearch_unavailable", "memsearch CLI was not found")
    return binary


def index_memory(project: Path, memory_file: Path, collection: str) -> tuple[bool, str]:
    index_lock_path = project / ".memsearch" / ".kimi-index.lock"
    with index_lock_path.open("a+", encoding="utf-8") as index_lock:
        fcntl.flock(index_lock.fileno(), fcntl.LOCK_EX)
        command = [
            memsearch_binary(),
            "index",
            "--default-collection",
            collection,
            "--description",
            "MemSearch project memory",
            "--",
            str(memory_file.parent),
        ]
        env = os.environ.copy()
        env["MEMSEARCH_NO_WATCH"] = "1"
        env["MEMSEARCH_DISABLE"] = "1"
        last_error = ""
        for attempt in range(3):
            try:
                result = subprocess.run(
                    command,
                    cwd=str(project),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                last_error = "index timed out"
                break
            except OSError as exc:
                last_error = str(exc)
                break
            if result.returncode == 0:
                return True, ""
            last_error = (result.stderr or result.stdout or f"index exited {result.returncode}").strip()[-800:]
            if not LOCK_ERROR_RE.search(last_error):
                break
            if attempt < 2:
                time.sleep(1 + attempt)
        return False, last_error


def capture(args: argparse.Namespace, payload: dict[str, Any]) -> dict[str, Any]:
    project = resolve_project(args.project_dir)
    summary = normalize_summary(payload.get("summary"))
    now = datetime.now().astimezone()
    default_session = f"kimi-{now.strftime('%Y-%m-%d')}"
    session_id = safe_id(payload.get("session_id") or os.environ.get("KIMI_SESSION_ID"), default_session)
    summary_hash = hashlib.sha256(summary.encode("utf-8")).hexdigest()[:16]
    turn_id = safe_id(payload.get("turn_id"), f"kimi-{summary_hash}")
    collection = args.collection or derive_collection(project)
    if not COLLECTION_RE.fullmatch(collection):
        raise CaptureError("invalid_collection", "collection contains unsupported characters")

    memory_file, written, marker = append_entry(project, summary, session_id, turn_id)
    result: dict[str, Any] = {
        "ok": True,
        "written": written,
        "duplicate": not written,
        "indexed": None,
        "memory_file": str(memory_file),
        "collection": collection,
        "marker": marker,
    }
    if not written:
        result["reason"] = "same session and turn already captured"
        return result
    if args.no_index:
        return result

    try:
        indexed, error = index_memory(project, memory_file, collection)
    except (CaptureError, OSError):
        indexed, error = False, "index unavailable"
    result["indexed"] = indexed
    if error:
        # CLI diagnostics may include credentials or provider responses.
        result["index_error"] = "index busy" if LOCK_ERROR_RE.search(error) else "index unavailable"
    if not indexed:
        result["index_pending"] = True
    return result


def search_project(project: Path, query: str) -> int:
    if not query.strip():
        raise CaptureError("empty_query", "provide a search query")
    command = [
        memsearch_binary(),
        "search",
        "--default-collection",
        derive_collection(project),
        "--source-prefix",
        str(project / ".memsearch" / "memory") + os.sep,
        "--",
        query,
    ]
    result = subprocess.run(
        command,
        cwd=str(project),
        env={**os.environ, "MEMSEARCH_NO_WATCH": "1"},
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if result.returncode:
        if MISSING_COLLECTION_RE.search(result.stderr or ""):
            sys.stdout.write("No indexed memories found for this project yet.\n")
            return 0
        raise CaptureError("search_failed", "check the local index and embedding configuration")
    sys.stdout.write(result.stdout)
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True, help="workspace directory containing .memsearch")
    parser.add_argument("--collection", help="override the derived project collection (primarily for isolated tests)")
    parser.add_argument("--no-index", action="store_true", help="append only; do not invoke memsearch index")
    parser.add_argument("--search", metavar="QUERY", help="search project memory without capturing a turn")
    args = parser.parse_args()
    if args.search is not None and (args.collection or args.no_index):
        parser.error("--search cannot be used with capture options")
    return args


def main() -> int:
    args = parse_args()
    try:
        if args.search is not None:
            return search_project(resolve_project(args.project_dir), args.search)
        raw = sys.stdin.read(MAX_INPUT_CHARS + 1)
        if len(raw) > MAX_INPUT_CHARS:
            raise CaptureError("input_too_long", f"input exceeds {MAX_INPUT_CHARS} characters")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CaptureError("invalid_json", f"stdin must be a JSON object: {exc.msg}") from exc
        if not isinstance(payload, dict):
            raise CaptureError("invalid_json", "stdin must be a JSON object")
        result = capture(args, payload)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    except CaptureError as exc:
        sys.stdout.write(
            json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False) + "\n"
        )
        return 1
    except Exception as exc:  # Keep failures machine-readable without hiding the class.
        result = {"ok": False, "error": "unexpected_error", "message": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
