#!/usr/bin/env bash
# Stop hook: extract last turn context, summarize with codex exec LLM, save to memory.
# Uses the normal CODEX_HOME auth context with hooks disabled to prevent recursion.
# Async: outputs {} immediately, then hands work to a detached worker.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_required_env_var() {
  case "$1" in
    openai) echo "OPENAI_API_KEY" ;;
    google) echo "GOOGLE_API_KEY" ;;
    voyage) echo "VOYAGE_API_KEY" ;;
    jina) echo "JINA_API_KEY" ;;
    mistral) echo "MISTRAL_API_KEY" ;;
    *) echo "" ;;  # onnx, ollama, local — no API key needed
  esac
}

_latest_user_prompt_from_history() {
  local session_id="$1"
  local history_file="${CODEX_HOME:-$HOME/.codex}/history.jsonl"
  if [ -z "$session_id" ] || [ ! -f "$history_file" ]; then
    return 0
  fi

  python3 -c "
import json, sys
session_id = sys.argv[1]
history_file = sys.argv[2]
latest = ''
with open(history_file) as f:
    for line in f:
        try:
            obj = json.loads(line)
            if obj.get('session_id') == session_id:
                text = (obj.get('text') or '').strip()
                if text:
                    latest = text
        except Exception:
            pass
print(latest)
" "$session_id" "$history_file" 2>/dev/null || true
}

_load_worker_field() {
  local work_input="$1"
  local key="$2"
  _json_val "$work_input" "$key" ""
}

_truncate_chars() {
  local limit="$1"
  python3 -c "
import sys
limit = int(sys.argv[1])
text = sys.stdin.read()
sys.stdout.write(text[:limit])
" "$limit" 2>/dev/null || true
}

_valid_utf8() {
  iconv -f UTF-8 -t UTF-8 -c 2>/dev/null || cat
}

run_worker() {
  local work_file="${1:-}"
  if [ -z "$work_file" ] || [ ! -f "$work_file" ]; then
    exit 0
  fi

  export MEMSEARCH_SKIP_HOOK_STDIN=1
  source "$SCRIPT_DIR/common.sh"

  if memsearch_available && ! require_default_collection_support; then
    exit 0
  fi

  local work_input
  work_input=$(cat "$work_file" 2>/dev/null || echo "")
  rm -f "$work_file"
  if [ -z "$work_input" ]; then
    exit 0
  fi

  local NOW MEMORY_FILE SESSION_ID TRANSCRIPT_PATH CONTENT USER_QUESTION LAST_MSG
  NOW=$(_load_worker_field "$work_input" "now")
  MEMORY_FILE=$(_load_worker_field "$work_input" "memory_file")
  SESSION_ID=$(_load_worker_field "$work_input" "session_id")
  TRANSCRIPT_PATH=$(_load_worker_field "$work_input" "transcript_path")
  CONTENT=$(_load_worker_field "$work_input" "content")
  USER_QUESTION=$(_load_worker_field "$work_input" "user_question")
  LAST_MSG=$(_load_worker_field "$work_input" "last_msg")

  if [ -z "$MEMORY_FILE" ] || [ -z "$CONTENT" ]; then
    exit 0
  fi

  ensure_memory_dir

  local SUMMARIZE_ENABLED="true"
  if memsearch_available; then
    SUMMARIZE_ENABLED=$(_memsearch config get plugins.codex.summarize.enabled 2>/dev/null || echo "true")
  fi
  if [ "$SUMMARIZE_ENABLED" = "false" ]; then
    return 0
  fi

  # Load summarization prompt: user custom (via config) > plugin built-in template
  local AGENT_NAME="Codex"
  local PROMPT_FILE=""
  if memsearch_available; then
    PROMPT_FILE=$(_memsearch config get prompts.summarize 2>/dev/null || true)
    [ -n "$PROMPT_FILE" ] && PROMPT_FILE=$(project_path "$PROMPT_FILE")
  fi
  local SYSTEM_PROMPT=""
  if [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ]; then
    SYSTEM_PROMPT=$(sed "s/{{AGENT_NAME}}/$AGENT_NAME/g" "$PROMPT_FILE")
  elif [ -f "$SCRIPT_DIR/../prompts/summarize.txt" ]; then
    SYSTEM_PROMPT=$(sed "s/{{AGENT_NAME}}/$AGENT_NAME/g" "$SCRIPT_DIR/../prompts/summarize.txt")
  else
    SYSTEM_PROMPT="You are a third-person note-taker. Summarize the transcript as 2-10 bullet points. Write in third person. Mandatory language rule: write every bullet in the same primary language as the [User] text. If User mixes languages, use the dominant user-facing language. Do NOT answer User's question. Output ONLY bullet points."
  fi

  local SUMMARY=""
  local SUMMARY_STATUS=0
  local SUMMARIZE_PROVIDER=""
  if memsearch_available; then
    SUMMARIZE_PROVIDER=$(_memsearch config get plugins.codex.summarize.provider 2>/dev/null || true)
  fi

  if [ -n "$SUMMARIZE_PROVIDER" ] && [ "$SUMMARIZE_PROVIDER" != "native" ] && memsearch_available; then
    SUMMARY=$(printf '%s' "$CONTENT" | MEMSEARCH_NO_WATCH=1 MEMSEARCH_IN_STOP_WORKER=1 _memsearch summarize \
      --plugin codex \
      --agent-name "$AGENT_NAME" \
      2>/dev/null) || SUMMARY_STATUS=$?
  elif command -v codex &>/dev/null; then
    local LLM_PROMPT
    LLM_PROMPT="${SYSTEM_PROMPT}

Here is the transcript:

${CONTENT}"
    local SUMMARIZE_MODEL="gpt-6-sol"
    if memsearch_available; then
      local CONFIG_MODEL
      CONFIG_MODEL=$(_memsearch config get plugins.codex.summarize.model 2>/dev/null || true)
      if [ -n "$CONFIG_MODEL" ]; then
        SUMMARIZE_MODEL="$CONFIG_MODEL"
      fi
    fi

    local SUMMARIZE_EFFORT="low"
    if [ "$SUMMARIZE_MODEL" = "gpt-6-sol" ]; then
      SUMMARIZE_EFFORT="none"
    fi

    if command -v timeout &>/dev/null; then
      SUMMARY=$(MEMSEARCH_NO_WATCH=1 MEMSEARCH_IN_STOP_WORKER=1 _run_in_project timeout 30 codex exec \
        --ephemeral \
        --skip-git-repo-check \
        -s read-only \
        -c features.hooks=false \
        -c "model_reasoning_effort=\"$SUMMARIZE_EFFORT\"" \
        -m "$SUMMARIZE_MODEL" \
        "$LLM_PROMPT" 2>/dev/null) || SUMMARY_STATUS=$?
    else
      SUMMARY=$(MEMSEARCH_NO_WATCH=1 MEMSEARCH_IN_STOP_WORKER=1 _run_in_project codex exec \
        --ephemeral \
        --skip-git-repo-check \
        -s read-only \
        -c features.hooks=false \
        -c "model_reasoning_effort=\"$SUMMARIZE_EFFORT\"" \
        -m "$SUMMARIZE_MODEL" \
        "$LLM_PROMPT" 2>/dev/null) || SUMMARY_STATUS=$?
    fi
  fi

  # A failed summarizer call must not look like a summary: keep the fallback
  # excerpt, but mark it so the failure is visible in the memory file.
  # This intentionally differs from plugins/claude-code/hooks/stop.sh, which omits the
  # transcript on failure; keep the "Memory summary unavailable:" prefix identical so
  # both journals stay greppable together.
  local SUMMARY_FAILURE=""
  if [ "$SUMMARY_STATUS" -eq 124 ]; then
    SUMMARY_FAILURE="- Memory summary unavailable: summarizer timed out; showing the last message instead."
  elif [ "$SUMMARY_STATUS" -ne 0 ]; then
    SUMMARY_FAILURE="- Memory summary unavailable: summarizer exited with status ${SUMMARY_STATUS}; showing the last message instead."
  fi
  if [ -n "$SUMMARY_FAILURE" ]; then
    SUMMARY=""
  fi

  if [ -z "$SUMMARY" ]; then
    if [ -n "$LAST_MSG" ] && [ -n "$USER_QUESTION" ]; then
      local TRUNCATED_MSG
      TRUNCATED_MSG=$(printf '%s' "$LAST_MSG" | _truncate_chars 800)
      if [ ${#LAST_MSG} -gt 800 ]; then
        TRUNCATED_MSG="${TRUNCATED_MSG}..."
      fi
      SUMMARY="- User asked: ${USER_QUESTION}
- Codex: ${TRUNCATED_MSG}"
    elif [ -n "$LAST_MSG" ]; then
      local TRUNCATED_MSG
      TRUNCATED_MSG=$(printf '%s' "$LAST_MSG" | _truncate_chars 800)
      if [ ${#LAST_MSG} -gt 800 ]; then
        TRUNCATED_MSG="${TRUNCATED_MSG}..."
      fi
      SUMMARY="- Codex: ${TRUNCATED_MSG}"
    else
      SUMMARY="$CONTENT"
    fi
    if [ -n "$SUMMARY_FAILURE" ]; then
      SUMMARY="${SUMMARY_FAILURE}
${SUMMARY}"
    fi
  fi

  # Assemble the entry before appending to the shared daily file.
  local SUMMARY_SAFE BLOCK
  SUMMARY_SAFE=$(printf '%s' "$SUMMARY" | _valid_utf8)
  BLOCK="### $NOW"$'\n'
  if [ -n "$SESSION_ID" ]; then
    BLOCK="${BLOCK}<!-- session:${SESSION_ID} rollout:${TRANSCRIPT_PATH} -->"$'\n'
  fi
  # Buffer stdin before one write to the shell's append-only descriptor.
  python3 -c '
import os, sys
if os.name == "nt":
    import msvcrt
    msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
    msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
entry = sys.stdin.buffer.read()
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                    ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
                    ("event", wintypes.HANDLE)]

    # Native children inherit a position, not the MSYS append flag. Request
    # EOF in the write itself so concurrent processes cannot overwrite entries.
    position = Overlapped(0, 0, 0xFFFFFFFF, 0xFFFFFFFF, None)
    count = wintypes.DWORD()
    write = ctypes.WinDLL("kernel32", use_last_error=True).WriteFile
    write.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(Overlapped)]
    write.restype = wintypes.BOOL
    if not write(msvcrt.get_osfhandle(sys.stdout.fileno()), entry, len(entry),
                 ctypes.byref(count), ctypes.byref(position)):
        raise ctypes.WinError(ctypes.get_last_error())
    written = count.value
else:
    written = os.write(sys.stdout.fileno(), entry)
if written != len(entry):
    raise OSError("Incomplete memory entry append")
' <<<"${BLOCK}${SUMMARY_SAFE}"$'\n' >> "$MEMORY_FILE"

  local _uri
  _uri="${MILVUS_URI:-$(_memsearch config get milvus.uri 2>/dev/null || echo "")}"
  if [[ "$_uri" == http* ]] || [[ "$_uri" == tcp* ]] || [[ "$_uri" == unix:* ]]; then
    kill_orphaned_index
    run_memsearch index "$MEMORY_DIR" >/dev/null
  fi

  run_maintenance
}

if [ "${1:-}" = "--worker" ]; then
  run_worker "${2:-}"
  exit 0
fi

source "$SCRIPT_DIR/common.sh"

# Defense-in-depth against recursion: the worker's `codex exec` passes
# `features.hooks=false`, but if a future build ignores that flag the
# nested Stop hook would spawn another worker. MEMSEARCH_IN_STOP_WORKER is
# exported across the exec boundary so the nested invocation no-ops here.
if [ -n "${MEMSEARCH_IN_STOP_WORKER:-}" ]; then
  echo '{}'
  exit 0
fi

# Prevent infinite loop: if this Stop was triggered by a previous Stop hook, bail out
STOP_HOOK_ACTIVE=$(_json_val "$INPUT" "stop_hook_active" "false")
if [ "$STOP_HOOK_ACTIVE" = "true" ]; then
  echo '{}'
  exit 0
fi

if memsearch_available && ! require_default_collection_support; then
  echo '{}'
  exit 0
fi

# Skip summarization when the required API key is missing
_PROVIDER=$(_memsearch config get embedding.provider 2>/dev/null || echo "onnx")
_REQ_KEY=$(_required_env_var "$_PROVIDER")
if [ -n "$_REQ_KEY" ] && [ -z "${!_REQ_KEY:-}" ]; then
  _CONFIG_API_KEY=""
  if memsearch_available; then
    _CONFIG_API_KEY=$(_memsearch config get embedding.api_key 2>/dev/null || echo "")
  fi
  if [ -z "$_CONFIG_API_KEY" ]; then
    echo '{}'
    exit 0
  fi
fi

# Extract transcript path from hook input
TRANSCRIPT_PATH=$(_json_val "$INPUT" "transcript_path" "")

ensure_memory_dir

# Determine today's date and current time
TODAY=$(date +%Y-%m-%d)
NOW=$(date +%H:%M)
MEMORY_FILE="$MEMORY_DIR/$TODAY.md"

# Extract session ID for progressive disclosure anchors
SESSION_ID=$(_json_val "$INPUT" "session_id" "")
if [ -z "$SESSION_ID" ] && [ -n "$TRANSCRIPT_PATH" ]; then
  SESSION_ID=$(basename "$TRANSCRIPT_PATH" .jsonl | sed 's/^rollout-//')
fi

# Extract user question and last assistant message before going async
LAST_MSG=$(_json_val "$INPUT" "last_assistant_message" "")
# Cap before it flows into sys.argv of the work-file Python payload.
# Unbounded transcripts risk ARG_MAX overflow on execve; the worker only
# ever uses the first 800 chars of LAST_MSG as a fallback summary anyway.
if [ ${#LAST_MSG} -gt 4000 ]; then
  LAST_MSG="$(printf '%s' "$LAST_MSG" | _truncate_chars 4000)...(truncated)"
fi
USER_QUESTION=""
PARSED=""

if [ -n "$TRANSCRIPT_PATH" ] && [ -f "$TRANSCRIPT_PATH" ]; then
  LINE_COUNT=$(wc -l < "$TRANSCRIPT_PATH" 2>/dev/null || echo "0")
  if [ "$LINE_COUNT" -lt 3 ]; then
    echo '{}'
    exit 0
  fi

  USER_QUESTION=$(python3 -c "
import json, sys
last_q = ''
with open(sys.argv[1]) as f:
    for line in f:
        try:
            obj = json.loads(line)
            if obj.get('type') == 'event_msg':
                p = obj.get('payload', {})
                if p.get('type') == 'user_message':
                    msg = p.get('message', '').strip()
                    if msg:
                        last_q = msg
        except:
            pass
# Truncate to first line, max 200 chars
first_line = last_q.split('\n')[0][:200] if last_q else ''
print(first_line)
" "$TRANSCRIPT_PATH" 2>/dev/null || true)

  # Parse the last turn before returning. Codex may clean up transient rollout
  # files as soon as the hook completes, so the detached worker should work
  # from cached content instead of reopening the transcript path later.
  PARSED=$("$SCRIPT_DIR/../scripts/parse-rollout.sh" "$TRANSCRIPT_PATH" 2>/dev/null || true)
fi

if [ -z "$USER_QUESTION" ]; then
  USER_QUESTION=$(_latest_user_prompt_from_history "$SESSION_ID")
fi

CONTENT=""
if [ -n "$LAST_MSG" ] && [ -n "$USER_QUESTION" ]; then
  CONTENT="=== Final exchange, authoritative for outcome ===
[User]: ${USER_QUESTION}
[Codex final]: ${LAST_MSG}"
  if [ -n "$PARSED" ] && [ "$PARSED" != "(empty rollout)" ] && [ "$PARSED" != "(no user message found)" ] && [ "$PARSED" != "(empty turn)" ]; then
    CONTENT="${CONTENT}

=== Additional conversation context ===
${PARSED}"
  fi
elif [ -n "$LAST_MSG" ]; then
  CONTENT="=== Final exchange, authoritative for outcome ===
[Codex final]: ${LAST_MSG}"
  if [ -n "$PARSED" ] && [ "$PARSED" != "(empty rollout)" ] && [ "$PARSED" != "(no user message found)" ] && [ "$PARSED" != "(empty turn)" ]; then
    CONTENT="${CONTENT}

=== Additional conversation context ===
${PARSED}"
  fi
elif [ -n "$PARSED" ] && [ "$PARSED" != "(empty rollout)" ] && [ "$PARSED" != "(no user message found)" ] && [ "$PARSED" != "(empty turn)" ]; then
  CONTENT="$PARSED"
elif [ -n "$USER_QUESTION" ]; then
  CONTENT="[User]: ${USER_QUESTION}"
else
  echo '{}'
  exit 0
fi

MAX_CONTENT_CHARS="${MEMSEARCH_SUMMARY_MAX_CHARS:-8000}"
if [ ${#CONTENT} -gt "$MAX_CONTENT_CHARS" ]; then
  CONTENT="$(printf '%s' "$CONTENT" | _truncate_chars "$MAX_CONTENT_CHARS")...(truncated)"
fi

WORK_FILE="$(mktemp "${TMPDIR:-/tmp}/memsearch-stop.XXXXXX")"
python3 - "$WORK_FILE" "$NOW" "$MEMORY_FILE" "$SESSION_ID" "$TRANSCRIPT_PATH" "$CONTENT" "$USER_QUESTION" "$LAST_MSG" <<'PY'
from pathlib import Path
import json
import sys

payload = {
    "now": sys.argv[2],
    "memory_file": sys.argv[3],
    "session_id": sys.argv[4],
    "transcript_path": sys.argv[5],
    "content": sys.argv[6],
    "user_question": sys.argv[7],
    "last_msg": sys.argv[8],
}
Path(sys.argv[1]).write_text(json.dumps(payload))
PY

echo '{}'

if command -v setsid &>/dev/null; then
  MEMSEARCH_PROJECT_DIR="$PROJECT_DIR" MEMSEARCH_SKIP_HOOK_STDIN=1 setsid bash "$0" --worker "$WORK_FILE" </dev/null &>/dev/null &
else
  MEMSEARCH_PROJECT_DIR="$PROJECT_DIR" MEMSEARCH_SKIP_HOOK_STDIN=1 nohup bash "$0" --worker "$WORK_FILE" </dev/null &>/dev/null &
fi
