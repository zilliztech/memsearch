#!/usr/bin/env bash
# Standalone: print the latest turn as role-labeled text.
# --for-stop: read the Stop event on stdin and return the text and anchor together.
set -euo pipefail

TRANSCRIPT_PATH="${1:-}"
if [ -z "$TRANSCRIPT_PATH" ] || [ ! -f "$TRANSCRIPT_PATH" ]; then
  echo "ERROR: transcript not found: $TRANSCRIPT_PATH" >&2
  exit 1
fi

# Stop sources this helper in a subshell with an already resolved interpreter.
if ! declare -F run_python >/dev/null; then
  source "$(dirname "${BASH_SOURCE[0]}")/python.sh"
fi

run_python -c '
import json, sys
from collections import namedtuple

Turn = namedtuple("Turn", "prompt_id uuid question replies")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def text_blocks(message):
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content.strip()] if content.strip() else []
    if not isinstance(content, list):
        return []
    return [
        b["text"].strip() for b in content
        if isinstance(b, dict) and b.get("type") == "text"
        and isinstance(b.get("text"), str) and b["text"].strip()
    ]


def turns(lines):
    turn = None
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("isMeta"):
            continue
        if row.get("type") == "user":
            question = text_blocks(row.get("message"))
            if not question:  # Tool results do not start a turn.
                continue
            if turn:
                yield turn
            if question[0].startswith("<task-notification>"):
                turn = None
            else:
                turn = Turn(row.get("promptId"), row.get("uuid", ""), question, [])
        elif row.get("type") == "assistant" and turn:
            turn.replies.extend(text_blocks(row.get("message")))
    if turn:
        yield turn


def select_turn(lines, prompt_id, final):
    previous = latest = None
    has_ids = False
    for turn in turns(lines):
        # promptId identifies the Stop event. The user message UUID is the L3 anchor.
        if prompt_id and turn.prompt_id == prompt_id:
            return turn
        if turn.prompt_id:
            has_ids = True
        previous, latest = latest, turn
    if prompt_id and has_ids:
        return None  # The requested prompt is not on disk. Never borrow another turn.
    # Older transcripts lack prompt IDs. A trailing queued question may have
    # arrived after the exact final answer delivered by this Stop.
    if previous and not latest.replies and final and previous.replies[-1:] == [final]:
        return previous
    return latest


for_stop = sys.argv[2] == "--for-stop"
event = json.load(sys.stdin.buffer) if for_stop else {}
final = event.get("last_assistant_message")
final = final.strip() if isinstance(final, str) else ""
with open(sys.argv[1], encoding="utf-8", errors="replace") as f:
    turn = select_turn(f, event.get("prompt_id"), final)

if not turn or (for_stop and not turn.replies and not final):
    if for_stop:
        print("[memsearch] Stop summary skipped: no usable turn in transcript.", file=sys.stderr)
        print("{}")
    else:
        print("(no user message found)")
    sys.exit(0)

if final and turn.replies[-1:] != [final]:
    turn.replies.append(final)
output = ["=== Transcript of a conversation between User and Claude Code ==="]
output.extend("[User]: " + text for text in turn.question)
output.extend("[Claude Code]: " + text for text in turn.replies)
text = "\n".join(output)
print(json.dumps({"text": text, "turn": turn.uuid}) if for_stop else text)
' "$TRANSCRIPT_PATH" "${2:-}"
