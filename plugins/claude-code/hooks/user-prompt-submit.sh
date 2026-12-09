#!/usr/bin/env bash
# UserPromptSubmit hook: capability hint reminding Claude about the memory-recall skill.
# The actual search + expand is handled by the memory-recall skill (pull-based, context: fork).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

# How often the recall hint appears: always (default), once per session, or off.
# An unknown value keeps the historical behaviour instead of failing the hook.
HINT_MODE="${MEMSEARCH_HINT:-always}"
case "$HINT_MODE" in
  always | once | off) ;;
  *) HINT_MODE=always ;;
esac
if [ "$HINT_MODE" = "off" ]; then
  echo '{}'
  exit 0
fi

# Skip short prompts (greetings, single words, etc.)
PROMPT=$(_json_val "$INPUT" "prompt" "")
if [ -z "$PROMPT" ] || [ "${#PROMPT}" -lt 10 ]; then
  echo '{}'
  exit 0
fi

# Need memsearch available
if ! memsearch_available; then
  echo '{}'
  exit 0
fi

# In `once` mode the first eligible prompt of a session claims a marker next to
# the other hook state. mkdir is atomic, so two prompts racing in one session
# still produce one hint. Without a session id, keep showing the hint.
if [ "$HINT_MODE" = "once" ]; then
  SESSION_ID=$(_json_val "$INPUT" "session_id" "")
  if [ -z "$SESSION_ID" ]; then
    TRANSCRIPT_PATH=$(_json_val "$INPUT" "transcript_path" "")
    [ -n "$TRANSCRIPT_PATH" ] && SESSION_ID=$(basename "$TRANSCRIPT_PATH" .jsonl)
  fi
  if [ -n "$SESSION_ID" ]; then
    SAFE_SESSION=$(printf '%s' "$SESSION_ID" | tr -c 'A-Za-z0-9._-' '_')
    HINT_STATE_DIR="$MEMSEARCH_DIR/.hint-sessions"
    if mkdir -p "$HINT_STATE_DIR" 2>/dev/null; then
      find "$HINT_STATE_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rm -rf {} + 2>/dev/null || true
      if ! mkdir "$HINT_STATE_DIR/$SAFE_SESSION" 2>/dev/null && [ -d "$HINT_STATE_DIR/$SAFE_SESSION" ]; then
        echo '{}'
        exit 0
      fi
    fi
  fi
fi

# systemMessage is shown to the user in the terminal only; on UserPromptSubmit the
# model sees hookSpecificOutput.additionalContext (or plain stdout), so the hint has
# to travel in both to keep the visible one-liner and actually reach Claude.
hint="[memsearch] Recall available if needed"
if [ -n "$COLLECTION_NAME" ]; then
  hint+=". For this project use --default-collection $COLLECTION_NAME for search and expand."
fi
printf '{"systemMessage":"[memsearch] Recall available if needed","hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":%s}}\n' "$(_json_encode_str "$hint")"
