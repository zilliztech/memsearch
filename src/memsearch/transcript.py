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

Auto-detected formats: Claude Code, Codex rollout, OpenClaw (also the shape of
Pi ``pi-coding-agent`` logs), WorkBuddy, and Antigravity JSONL.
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


def detect_format(entries: list[dict[str, Any]]) -> str:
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
    previous_message: tuple[str, tuple[str, str, str, Any]] | None = None
    for obj in entries:
        ltype = obj.get("type")
        payload = obj.get("payload", {}) if isinstance(obj.get("payload"), dict) else {}
        role = None
        text = ""
        if ltype == "event_msg":
            role = {"user_message": "user", "agent_message": "assistant"}.get(payload.get("type"))
            if isinstance(payload.get("message"), str):
                text = payload["message"].strip()
        elif ltype == "response_item" and payload.get("type") == "message":
            role = payload.get("role")
            if role not in ("user", "assistant"):
                role = None
            content = payload.get("content", [])
            if isinstance(content, str):
                text = content.strip()
            elif isinstance(content, list):
                block_types = {"user": ("input_text", "text"), "assistant": ("output_text", "text")}
                text = "\n".join(
                    b["text"].strip()
                    for b in content
                    if isinstance(b, dict)
                    and b.get("type") in block_types.get(role, ())
                    and isinstance(b.get("text"), str)
                    and b["text"].strip()
                )

        if role in ("user", "assistant") and text:
            message_id = next(
                (
                    payload[k]
                    for k in ("id", "item_id", "message_id", "client_id")
                    if isinstance(payload.get(k), str) and payload[k]
                ),
                "",
            )
            identity = (role, message_id, text, payload.get("phase"))
            # Some rollouts serialize a message in both schemas. Match explicit
            # IDs so repeated conversational text remains intact.
            duplicate = (
                previous_message is not None
                and previous_message[0] != ltype
                and bool(message_id)
                and previous_message[1] == identity
            )
            previous_message = (ltype, identity)
            if duplicate:
                continue
            if role == "user":
                turns.append(Turn(role="user", uuid=message_id, text=text))
                cur = None
            else:
                if cur is None:
                    cur = Turn(role="assistant", uuid=message_id)
                    turns.append(cur)
                elif not cur.uuid:
                    cur.uuid = message_id
                cur.text += (("\n" if cur.text else "") + text).rstrip()
            continue

        previous_message = None
        if ltype == "response_item":
            itype = payload.get("type")
            if itype in ("function_call", "custom_tool_call"):
                if itype == "custom_tool_call":
                    parsed = payload.get("input", "")
                else:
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
            elif itype in ("function_call_output", "custom_tool_call_output"):
                tc = pending.pop(payload.get("call_id", ""), None)
                if tc is not None:
                    out = payload.get("output", "")
                    tc.output = _clip(
                        out if isinstance(out, str) else (_as_text(out) or json.dumps(out, ensure_ascii=False))
                    )
    return turns


def _parse_openclaw(entries: list[dict[str, Any]]) -> list[Turn]:
    """Parse OpenClaw session logs, whose shape Pi (``pi-coding-agent``) shares.

    Both agents write ``{"type": "message", "id": …, "message": {"role": …}}``
    entries and put assistant content in blocks. They differ only in how a tool
    call carries its arguments and where the output lands:

    * OpenClaw keeps the arguments in ``input`` (or ``parameters``) and puts an
      inline ``toolResult`` block right after the call.
    * Pi keeps them in ``arguments`` and delivers the output in a separate
      ``role: "toolResult"`` message keyed by ``toolCallId``.

    A Pi file starts with a ``type: "session"`` header, but OpenClaw logs can
    carry the same header, so the header is not used to tell them apart — the
    reader accepts both variants. Entry ids are kept verbatim, since they are
    what a markdown anchor stores as ``turn:<id>``.
    """
    turns: list[Turn] = []
    pending: dict[str, ToolCall] = {}
    for obj in entries:
        if obj.get("type") != "message":
            continue
        msg = obj.get("message", {})
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role == "toolResult":
            call_id = msg.get("toolCallId")
            tool = pending.pop(call_id, None) if isinstance(call_id, str) else None
            if tool is not None:
                tool.output = _clip(_as_text(content))
            continue
        if role not in ("user", "assistant"):
            continue
        if role == "user":
            # A Pi turn cannot carry over a pending call past the next user
            # message; dropping it keeps the map bounded on abandoned calls.
            pending.clear()
        turn = Turn(role=role, uuid=obj.get("id", ""), text=_as_text(content).strip())
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "toolCall":
                    name = b.get("name", b.get("toolName", "tool"))
                    args = b.get("arguments", b.get("input", b.get("parameters", {})))
                    tool = ToolCall(name=name, command=_render_tool_input(args))
                    turn.tools.append(tool)
                    if isinstance(b.get("id"), str):
                        pending[b["id"]] = tool
                elif btype == "toolResult" and turn.tools:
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


_PARSERS = {
    "claude": _parse_claude,
    "codex": _parse_codex,
    "openclaw": _parse_openclaw,
    "workbuddy": _parse_workbuddy,
    "antigravity": _parse_antigravity,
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


def _find_turn(turns: list[Turn], turn_id: str) -> int | None:
    """Return the index for an exact ID or unique prefix, or None for ID-less logs.

    Raise ValueError if the turn cannot be resolved in a log with IDs.
    """
    if not turn_id:
        raise ValueError("Turn ID cannot be empty.")
    for i, turn in enumerate(turns):
        if turn.uuid == turn_id:
            return i

    # Numeric steps (Antigravity) require an exact match. A UUID prefix (Pi)
    # may itself consist entirely of digits, so check the stored ID.
    match = None
    has_ids = False
    for i, turn in enumerate(turns):
        if not turn.uuid:
            continue
        has_ids = True
        if not turn.uuid.isdigit() and turn.uuid.startswith(turn_id):
            if match is not None:
                raise ValueError(f"Ambiguous turn prefix {turn_id!r}. Use a longer ID.")
            match = i
    if has_ids and match is None:
        raise ValueError(f"Turn not found: {turn_id}")
    return match


def select_turns(turns: list[Turn], turn_id: str | None, context: int) -> list[Turn]:
    """Return context for an exact ID or unique prefix, or all turns for ID-less logs.

    Raise ValueError if a requested turn cannot be resolved in a log with IDs.
    """
    if turn_id is None:
        return turns
    i = _find_turn(turns, turn_id)
    if i is None:
        return turns
    return turns[max(0, i - context) : i + context + 1]


def _render_turns(turns: list[Turn]) -> str:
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
    return "\n".join(lines).strip() + "\n"


def format_turns(turns: list[Turn], turn_id: str | None = None) -> str:
    """Render turns within MAX_RENDER_CHARS, cutting text before *turn_id* first.

    Without a requested turn, keep the start of the transcript.
    """
    rendered = _render_turns(turns)
    if len(rendered) <= MAX_RENDER_CHARS:
        return rendered
    target = _find_turn(turns, turn_id) if turn_id is not None else None
    earlier = ""
    if target:
        # Long commands in earlier turns must not push out the requested one.
        rendered = _render_turns(turns[target:])
        marker = "…[earlier turns truncated]\n"
        room = MAX_RENDER_CHARS - len(rendered) - len(marker) - 1
        earlier = marker + (_render_turns(turns[:target])[-room:] if room > 0 else "") + "\n"
    if len(rendered) > MAX_RENDER_CHARS:
        rendered = rendered[:MAX_RENDER_CHARS] + "\n…[transcript truncated]\n"
    return earlier + rendered
