"""Read-only evidence for managed maintenance. No model-supplied argv is executed."""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import transcript
from .io import read_utf8_text_replace

if TYPE_CHECKING:
    from .maintenance import TaskContext

TOOL_HELP = (
    'Read evidence with memsearch expand <chunk_hash> or memsearch transcript "<anchor path>" '
    "[--turn <anchor turn>] [--session <anchor session>] [--context 0..3]. "
    "Use the exact transcript:, rollout: or db: value from a supplied journal. "
    "If unavailable, use only confirmed journal facts."
)
UNAVAILABLE = "Error: memory evidence unavailable in this scope. Continue with the journal only."


@dataclass(frozen=True)
class Anchor:
    session: str
    turn: str | None
    kind: str
    path: str


def journal_anchors(journals: str) -> frozenset[Anchor]:
    """Only consider the journal portion that actually fit in the model request."""
    return frozenset(
        Anchor(*m.groups())
        for m in re.finditer(
            r"^<!-- session:(\S+)(?: turn:(\S+))? (transcript|rollout|db):([^\r\n]+?) -->\r?$",
            journals,
            re.MULTILINE,
        )
    )


def journal_files(directory: Path) -> Iterator[Path]:
    """Use the same file boundary for the digest and the prompt."""
    for path in directory.rglob("*.md"):
        with contextlib.suppress(OSError, RuntimeError):
            target = path.resolve(strict=True)
            if target.is_relative_to(directory) and target.suffix.lower() == ".md" and target.is_file():
                yield target


@dataclass(frozen=True)
class Read:
    action: str
    target: str
    turn: str | None = None
    session: str | None = None
    context: int = 3
    json_output: bool = False


def parse_read(argv: list[str]) -> Read:
    """Accept only the two documented read operations and their typed arguments."""
    if len(argv) < 3 or argv[0] != "memsearch" or argv[1] not in {"expand", "transcript"}:
        raise ValueError("command not allowed")
    options = {"-j": "--json-output", "-t": "--turn", "-c": "--context"}
    values = {}
    target = None
    args = iter(argv[2:])
    for token in args:
        if not token.startswith("-"):
            if target is not None or not token:
                raise ValueError("expected one target")
            target = token
            continue
        name, sep, value = token.partition("=")
        name = options.get(name, name)
        if name in values:
            raise ValueError("duplicate option")
        if name == "--json-output" and not sep:
            values[name] = "true"
        elif argv[1] == "transcript" and name in {"--turn", "--session", "--context"}:
            value = value if sep else next(args, "")
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,255}", value):
                raise ValueError("invalid option value")
            values[name] = value
        else:
            raise ValueError("option not allowed")
    context = values.get("--context", "3")
    if not target or context not in {"0", "1", "2", "3"}:
        raise ValueError("invalid target or context")
    if argv[1] == "expand" and not re.fullmatch("[a-fA-F0-9]{8,64}", target):
        raise ValueError("invalid chunk hash")
    return Read(argv[1], target, values.get("--turn"), values.get("--session"), int(context), "--json-output" in values)


def _expand(req: Read, ctx: TaskContext) -> str:
    from .cli import _extract_section
    from .store import MilvusStore

    cfg = ctx.milvus
    if cfg is None:
        return UNAVAILABLE
    store = MilvusStore(uri=cfg.uri, token=cfg.token or None, collection=cfg.collection, dimension=None)
    try:
        rows = store.query(filter_expr=f'chunk_hash == "{req.target}"')
    finally:
        store.close()
    if len(rows) != 1:
        return UNAVAILABLE
    row = rows[0]
    source = Path(row["source"])
    if not _local_absolute(source):
        return UNAVAILABLE
    source = source.resolve(strict=True)
    if (
        not source.is_relative_to(ctx.input_dir)
        or source.suffix.lower() not in {".md", ".markdown"}
        or not source.is_file()
    ):
        return UNAVAILABLE
    lines = re.split(r"\r?\n", read_utf8_text_replace(source))
    if not lines[-1]:
        lines.pop()
    if not 1 <= row["start_line"] <= len(lines):
        return UNAVAILABLE
    content, start, end = _extract_section(lines, row["start_line"], row.get("heading_level", 0))
    if req.json_output:
        return json.dumps(
            {
                "chunk_hash": req.target,
                "source": str(source),
                "heading": row.get("heading", ""),
                "start_line": start,
                "end_line": end,
                "content": content,
            },
            ensure_ascii=False,
        )
    return f"Source: {source} (lines {start}-{end})\n\n{content}"


def _local_absolute(path: Path) -> bool:
    return path.is_absolute() and not path.drive.startswith("\\\\")


def _home(env: str, default: str | Path) -> Path:
    value = Path(os.environ.get(env) or Path.home() / default).expanduser()
    if not _local_absolute(value):
        raise ValueError("expected absolute host directory")
    return value.resolve()


def _owned_log(path: Path, anchor: Anchor, project: Path) -> list[transcript.Turn]:
    """Bind journal references to independent host metadata before rendering any turns."""
    pi_sessions = _home("PI_CODING_AGENT_DIR", ".pi/agent") / "sessions"
    roots = {
        "claude": _home("CLAUDE_CONFIG_DIR", ".claude") / "projects",
        "codex": _home("CODEX_HOME", ".codex") / "sessions",
        # Pi shares the OpenClaw JSONL parser. Only the Pi store is authorized here.
        "openclaw": _home("PI_CODING_AGENT_SESSION_DIR", pi_sessions),
    }
    if path.suffix != ".jsonl" or not any(path.is_relative_to(root) for root in roots.values()):
        return []
    path = path.resolve(strict=True)
    if not path.is_file() or not any(path.is_relative_to(root) for root in roots.values()):
        return []
    entries = transcript._load_jsonl(path)
    kind = transcript.detect_format(entries)
    if kind not in roots or not path.is_relative_to(roots[kind]):
        return []
    if (kind == "codex") != (anchor.kind == "rollout"):
        return []
    if kind == "codex":
        if entries[0].get("type") != "session_meta":
            return []
        meta = entries[0]["payload"]
    elif kind == "claude":
        if path.stem != anchor.session:
            return []
        meta = next((e for e in entries if e.get("type") == "user" and e.get("uuid") == anchor.turn), {})
    else:
        if entries[0].get("type") != "session":
            return []
        meta = entries[0]
    session = meta.get("sessionId") if kind == "claude" else meta.get("id")
    cwd = Path(meta.get("cwd", ""))
    if session != anchor.session or not _local_absolute(cwd) or not cwd.resolve().is_relative_to(project):
        return []
    return transcript._PARSERS[kind](entries)


def read_evidence(req: Read, ctx: TaskContext) -> str:
    if req.action == "expand":
        return _expand(req, ctx)
    # Match strings before filesystem access. A journal is a reference, never an authorization.
    matches = [
        a
        for a in ctx.anchors
        if req.target == a.path
        and (req.session is None or req.session == a.session)
        and (req.turn is None or req.turn == a.turn)
    ]
    if len(matches) != 1:
        return UNAVAILABLE
    anchor = matches[0]
    path = Path(anchor.path).expanduser()
    if not _local_absolute(path):
        return UNAVAILABLE
    if anchor.kind == "db":
        if ctx.read_db_turn is None or not anchor.turn:
            return UNAVAILABLE
        return ctx.read_db_turn(path, anchor.session, anchor.turn, req.context)
    turns = _owned_log(path, anchor, ctx.project_dir)
    if not turns:
        return UNAVAILABLE
    if anchor.turn:
        if not any(t.uuid for t in turns):
            return UNAVAILABLE
        turns = transcript.select_turns(turns, anchor.turn, req.context)
    elif anchor.kind == "rollout":
        # Older Codex journals carry a session reference without a turn ID.
        turns = turns[-(2 * req.context + 1) :]  # bounded tail of the referenced session
    else:
        return UNAVAILABLE
    if req.json_output:
        return json.dumps([asdict(t) for t in turns], ensure_ascii=False)
    return transcript.format_turns(turns)
