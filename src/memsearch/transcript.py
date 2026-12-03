"""Cross-format transcript parsing for L3 drill-down.

The daily journals are lossy summaries — they drop the exact commands an agent
ran. To write an accurate skill you need the originals, which live in each
agent's raw session transcript. The formats differ per agent, so this module
parses them into a common shape that **includes tool calls (the exact commands)
and their output**, and exposes it as the ``memsearch transcript`` CLI command.

Both paths use that one command: the ``/memory-to-skill`` skill calls it
on-demand, and the background distillation tool calls it too — so the
format-specific parsing lives in one place instead of being re-derived by each
agent from raw JSONL.

Auto-detected formats: Claude Code, Codex rollout, OpenClaw, WorkBuddy,
Antigravity, and Pi (``pi-coding-agent``) JSONL.
Unknown formats raise :class:`UnknownTranscriptFormat` so the caller can fall
back to reading the file directly.
"""

from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

# Truncation strategy: commands are the point, so they are kept in full; tool
# output is secondary (kept short), and the whole rendering is capped. One budget,
# applied the same way on every path.
MAX_OUTPUT_CHARS = 200  # per tool-call output (keep just the key first lines)
MAX_RENDER_CHARS = 12_000  # total rendered transcript, head-truncated past this


class UnknownTranscriptFormat(Exception):
    """Raised when the transcript format cannot be recognized."""


@dataclass
class ToolCall:
    name: str
    command: str  # the full, untruncated invocation (e.g. the shell command)
    output: str = ""  # tool result, truncated to MAX_OUTPUT_CHARS


@dataclass
class Turn:
    role: str  # "user" | "assistant"
    uuid: str = ""
    text: str = ""
    tools: list[ToolCall] = field(default_factory=list)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def _looks_like_pi(entries: list[dict[str, Any]]) -> bool:
    """True for a Pi session file: a ``type: session`` header line first.

    The check has to run before the per-entry rules because a Pi ``message``
    entry is shaped exactly like an OpenClaw one (``type == "message"`` with a
    ``message`` dict carrying ``role``), so OpenClaw would claim the file.
    """
    if not entries:
        return False
    header = entries[0]
    return header.get("type") == "session" and header.get("version") in (1, 2, 3) and isinstance(header.get("id"), str)


def detect_format(entries: list[dict[str, Any]]) -> str:
    if _looks_like_pi(entries):
        return "pi"
    for obj in entries[:80]:
        t = obj.get("type")
        if t in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC") and "step_index" in obj:
            return "antigravity"
        if t in ("event_msg", "response_item"):
            return "codex"
        if t == "message" and isinstance(obj.get("message"), dict) and "role" in obj["message"]:
            return "openclaw"
        if t == "message" and obj.get("role") in ("user", "assistant") and "content" in obj:
            return "workbuddy"
        if t in ("user", "assistant") and "message" in obj:
            return "claude"
    raise UnknownTranscriptFormat("could not recognize transcript format")


def _clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + " …[truncated]"


def _as_text(content: Any) -> str:
    """Render a content value (string or list of blocks) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text", ""))
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(p for p in parts if p)
    return ""


# -- per-format parsers ----------------------------------------------------------


def _parse_claude(entries: list[dict[str, Any]]) -> list[Turn]:
    turns: list[Turn] = []
    pending: dict[str, ToolCall] = {}  # tool_use_id -> ToolCall (awaiting result)
    for entry in entries:
        etype = entry.get("type")
        msg = entry.get("message", {}) if isinstance(entry.get("message"), dict) else {}
        content = msg.get("content", "")
        if etype == "user":
            # A user entry is either a real prompt or tool_result(s) for the prior turn.
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tc = pending.pop(b.get("tool_use_id", ""), None)
                        if tc is not None:
                            tc.output = _clip(_as_text(b.get("content", "")))
                continue
            text = _as_text(content).strip()
            if text:
                turns.append(Turn(role="user", uuid=entry.get("uuid", ""), text=text))
        elif etype == "assistant":
            blocks = content if isinstance(content, list) else []
            turn = Turn(role="assistant", uuid=entry.get("uuid", ""))
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    turn.text += (("\n" if turn.text else "") + b.get("text", "")).rstrip()
                elif b.get("type") == "tool_use":
                    tc = ToolCall(name=b.get("name", "tool"), command=_render_tool_input(b.get("input", {})))
                    turn.tools.append(tc)
                    if b.get("id"):
                        pending[b["id"]] = tc
            if turn.text or turn.tools:
                turns.append(turn)
    return turns


def _render_tool_input(tool_input: Any) -> str:
    """Full (untruncated) rendering of a tool input — prefer the shell command."""
    if isinstance(tool_input, dict):
        for key in ("command", "cmd", "query", "pattern", "file_path", "path"):
            val = tool_input.get(key)
            if val:
                return " ".join(val) if isinstance(val, list) else str(val)
        return json.dumps(tool_input, ensure_ascii=False)
    if isinstance(tool_input, list):
        return " ".join(str(x) for x in tool_input)
    return str(tool_input)


def _parse_codex(entries: list[dict[str, Any]]) -> list[Turn]:
    turns: list[Turn] = []
    pending: dict[str, ToolCall] = {}  # call_id -> ToolCall
    cur: Turn | None = None
    for obj in entries:
        ltype = obj.get("type")
        payload = obj.get("payload", {}) if isinstance(obj.get("payload"), dict) else {}
        if ltype == "event_msg":
            mtype = payload.get("type")
            if mtype == "user_message":
                text = str(payload.get("message", "")).strip()
                if text:
                    turns.append(Turn(role="user", text=text))
                    cur = None
            elif mtype == "agent_message":
                text = str(payload.get("message", "")).strip()
                if text:
                    if cur is None:
                        cur = Turn(role="assistant")
                        turns.append(cur)
                    cur.text += (("\n" if cur.text else "") + text).rstrip()
        elif ltype == "response_item":
            itype = payload.get("type")
            if itype == "function_call":
                args = payload.get("arguments", "")
                try:
                    parsed = json.loads(args) if isinstance(args, str) else args
                except json.JSONDecodeError:
                    parsed = args
                tc = ToolCall(name=payload.get("name", "tool"), command=_render_tool_input(parsed))
                if cur is None:
                    cur = Turn(role="assistant")
                    turns.append(cur)
                cur.tools.append(tc)
                if payload.get("call_id"):
                    pending[payload["call_id"]] = tc
            elif itype == "function_call_output":
                tc = pending.pop(payload.get("call_id", ""), None)
                if tc is not None:
                    out = payload.get("output", "")
                    tc.output = _clip(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))
    return turns


def _parse_openclaw(entries: list[dict[str, Any]]) -> list[Turn]:
    turns: list[Turn] = []
    for obj in entries:
        if obj.get("type") != "message":
            continue
        msg = obj.get("message", {})
        role = msg.get("role", "")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content", "")
        turn = Turn(role=role, uuid=obj.get("id", ""), text=_as_text(content).strip())
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "toolCall":
                    name = b.get("name", b.get("toolName", "tool"))
                    turn.tools.append(
                        ToolCall(name=name, command=_render_tool_input(b.get("input", b.get("parameters", {}))))
                    )
                elif b.get("type") == "toolResult" and turn.tools:
                    res = b.get("text", b.get("content", ""))
                    turn.tools[-1].output = _clip(_as_text(res) if not isinstance(res, str) else res)
        if turn.text or turn.tools:
            turns.append(turn)
    return turns


_HOST_TAGS = "system-reminder|user_context|additional_data|current_time|user_references|user_info|identity_context"
_HOST_CONTEXT = re.compile(rf"<({_HOST_TAGS})\b[^>]*?(?:/\s*>|>.*?(?:</\1\s*>|$))", re.DOTALL)


def _parse_workbuddy(entries: list[dict[str, Any]]) -> list[Turn]:
    turns: list[Turn] = []
    pending: dict[str, ToolCall] = {}
    for obj in entries:
        kind = obj.get("type")
        if kind == "message" and obj.get("role") in ("user", "assistant"):
            role, content = obj["role"], obj.get("content")
            text = content if isinstance(content, str) else ""
            if isinstance(content, list):
                text = "\n".join(
                    b["text"]
                    for b in content
                    if isinstance(b, dict)
                    and b.get("type") in ("input_text", "output_text", "text")
                    and isinstance(b.get("text"), str)
                )
            if role == "user":
                text = re.sub(r"</?user_query\s*>", "", _HOST_CONTEXT.sub("", text))
            if text.strip():
                if role == "user":
                    pending.clear()
                turns.append(Turn(role, str(obj.get("id") or obj.get("uuid") or ""), text.strip()))
        elif kind == "function_call":
            args = obj.get("arguments", "")
            if isinstance(args, str):
                with contextlib.suppress(ValueError):
                    args = json.loads(args)
            tc = ToolCall(str(obj.get("name") or "tool"), _render_tool_input(args))
            if not turns or turns[-1].role != "assistant":
                turns.append(Turn("assistant"))
            turns[-1].tools.append(tc)
            call_id = obj.get("callId") or obj.get("call_id")
            if isinstance(call_id, str):
                pending[call_id] = tc
        elif kind == "function_call_result":
            call_id = obj.get("callId") or obj.get("call_id")
            tc = pending.pop(call_id, None) if isinstance(call_id, str) else None
            if tc is not None:
                output = obj.get("output", "")
                if isinstance(output, dict) and "content" in output:
                    output = output["content"]
                tc.output = _clip(output if isinstance(output, str) else json.dumps(output, ensure_ascii=False))
    return turns


def last_exchange(turns: list[Turn]) -> dict[str, str]:
    """Return the last user anchor and spoken exchange; never send tool I/O to a summary provider."""
    start = next((i for i in range(len(turns) - 1, -1, -1) if turns[i].role == "user"), None)
    if start is None or not any(t.text for t in turns[start + 1 :]):
        return {}
    text = "\n".join(f"[{t.role.title()}]: {t.text}" for t in turns[start:] if t.text)
    return {"turn": turns[start].uuid, "text": text}


def _parse_antigravity(entries: list[dict[str, Any]]) -> list[Turn]:
    """Read public Antigravity step logs; exclude thinking and injected context.

    Confirmed against CLI 1.5.18: planner tool_calls contain name/args;
    subsequent MODEL/GENERIC steps carry the corresponding results in order.
    Preserve full argument dictionaries (including capitalized host keys).
    """
    turns: list[Turn] = []
    pending: list[ToolCall] = []
    for entry in entries:
        kind = entry.get("type")
        source = entry.get("source")
        step = str(entry.get("step_index", ""))
        text = _as_text(entry.get("content", "")).strip()
        if kind == "USER_INPUT" and source in (None, "USER_EXPLICIT"):
            match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
            if match:
                text = match.group(1)
            else:
                text = re.sub(
                    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</\1>", "", text, flags=re.DOTALL
                ).strip()
            pending.clear()
            if text:
                turns.append(Turn("user", step, text))
        elif kind == "PLANNER_RESPONSE" and source in (None, "MODEL"):
            # Thinking is a separate field/type in public logs, never part of
            # the spoken content or tool result rendering.
            turn = Turn("assistant", step, text)
            for call in entry.get("tool_calls", []):
                if not isinstance(call, dict):
                    continue
                args = call.get("args", {})
                command = json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args)
                tool = ToolCall(str(call.get("name", "tool")), command)
                turn.tools.append(tool)
                pending.append(tool)
            if turn.text or turn.tools:
                turns.append(turn)
        elif kind == "GENERIC" and source == "MODEL" and pending:
            # Host timing decorations are not the actual tool result.
            text = re.sub(r"^(?:Created At|Completed At):[^\n]*\n?", "", text, flags=re.MULTILINE)
            pending.pop(0).output = _clip(text)
    return turns


def _pi_turn_id(entry: dict[str, Any]) -> str:
    """8-char entry id — the same value a markdown anchor stores as ``turn:<id>``."""
    return str(entry.get("id", ""))[:8]


def _resolve_pi_branch(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the entries on the current branch, in document order.

    Pi sessions are trees: ``rewind``/``fork`` leave the abandoned entries in
    the same JSONL file, so reading the file linearly would mix them into the
    drill-down. The last entry in the file is the leaf; walking ``parentId``
    back to the root yields exactly the active branch (non-message entries on
    the chain — ``label``, ``custom``, … — are skipped later by ``_parse_pi``,
    not here). v1 sessions have no ``parentId`` and degrade to file order.
    """
    nodes = {e["id"]: e for e in entries if isinstance(e.get("id"), str) and e.get("type") != "session"}
    if not nodes or not any("parentId" in e for e in nodes.values()):
        return entries
    leaf_id = next(
        (e["id"] for e in reversed(entries) if isinstance(e.get("id"), str) and e.get("type") != "session"), None
    )
    if leaf_id is None:
        return entries
    branch: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: str | None = leaf_id
    while current and current in nodes and current not in seen:
        seen.add(current)
        branch.append(nodes[current])
        parent = nodes[current].get("parentId")
        current = parent if isinstance(parent, str) else None
    branch.reverse()
    return branch


def _parse_pi(entries: list[dict[str, Any]]) -> list[Turn]:
    """Parse a Pi (``pi-coding-agent``) session JSONL into turns.

    Pi nests the actual message under ``message``; assistant ``content`` blocks
    are ``text`` / ``thinking`` / ``toolCall`` (arguments live in
    ``arguments``), and tool output arrives in a later ``toolResult`` message
    keyed by ``toolCallId``.
    """
    turns: list[Turn] = []
    pending: dict[str, ToolCall] = {}
    for entry in _resolve_pi_branch(entries):
        # Only ``message`` entries carry conversation. Everything else (system
        # section patches, custom/custom_message, label, model_change, usage,
        # compaction, branch_summary, context_edit) is host bookkeeping.
        if entry.get("type") != "message":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "user":
            pending.clear()
            text = _as_text(content).strip()
            if text:
                turns.append(Turn("user", _pi_turn_id(entry), text))
        elif role == "assistant":
            turn = Turn("assistant", _pi_turn_id(entry))
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    chunk = str(block.get("text", ""))
                    turn.text += (("\n" if turn.text else "") + chunk).rstrip()
                elif btype == "toolCall":
                    tool = ToolCall(str(block.get("name") or "tool"), _render_tool_input(block.get("arguments", {})))
                    turn.tools.append(tool)
                    if isinstance(block.get("id"), str):
                        pending[block["id"]] = tool
                # thinking / image blocks are never spoken content
            if turn.text or turn.tools:
                turns.append(turn)
        elif role == "toolResult":
            call_id = msg.get("toolCallId")
            tool = pending.pop(call_id, None) if isinstance(call_id, str) else None
            if tool is not None:
                tool.output = _clip(_as_text(content))
    return turns


_PARSERS = {
    "claude": _parse_claude,
    "codex": _parse_codex,
    "openclaw": _parse_openclaw,
    "workbuddy": _parse_workbuddy,
    "antigravity": _parse_antigravity,
    "pi": _parse_pi,
}


def parse_transcript(path: str | Path) -> list[Turn]:
    """Parse a transcript file into turns with tool calls. Raises
    :class:`UnknownTranscriptFormat` if the format is not recognized."""
    p = Path(path).expanduser()
    if not p.is_file() and "%" in str(p):
        p = Path(unquote(str(p)))
    if not p.is_file():
        raise FileNotFoundError(f"transcript not found: {p}")
    entries = _load_jsonl(p)
    if not entries:
        return []
    kind = detect_format(entries)
    if kind == "antigravity" and p.name == "transcript.jsonl":
        companion = p.with_name("transcript_full.jsonl")
        if companion.is_file():
            # Use the same public step stream with untruncated content. Merge
            # by anchor because an actively written full log can lag behind.
            full = {e.get("step_index"): e for e in _load_jsonl(companion)}
            entries = [full.get(e.get("step_index"), e) for e in entries]
    return _PARSERS[kind](entries)


def select_turns(turns: list[Turn], turn_id: str | None, context: int) -> list[Turn]:
    if not turn_id:
        return turns
    for i, t in enumerate(turns):
        if t.uuid == turn_id:
            return turns[max(0, i - context) : i + context + 1]
    for i, t in enumerate(turns):
        if t.uuid and (t.uuid.startswith(turn_id) or turn_id.startswith(t.uuid[:8])):
            return turns[max(0, i - context) : i + context + 1]
    return turns  # turn not found (e.g. format has no per-turn ids) → return all


def format_turns(turns: list[Turn]) -> str:
    lines: list[str] = []
    for t in turns:
        who = "User" if t.role == "user" else "Assistant"
        lines.append(f"### {who}")
        if t.text:
            lines.append(t.text)
        for tc in t.tools:
            lines.append(f"- $ [{tc.name}] {tc.command}")
            if tc.output:
                lines.append(f"  → {tc.output}")
        lines.append("")
    rendered = "\n".join(lines).strip() + "\n"
    if len(rendered) > MAX_RENDER_CHARS:
        rendered = rendered[:MAX_RENDER_CHARS] + "\n…[transcript truncated]\n"
    return rendered
