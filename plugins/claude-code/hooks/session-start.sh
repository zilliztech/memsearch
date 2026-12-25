#!/usr/bin/env bash
# SessionStart hook: start watch singleton + inject recent memory context.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Claude Code can keep this pipe open during resume. WorkBuddy delivers the
# active workspace in the payload; common.sh bounds the read to two seconds.
if [ "${1:-}" != "workbuddy" ]; then exec < /dev/null; fi
source "$SCRIPT_DIR/common.sh"

# Report this before config/bootstrap work. A fixed JSON message also works
# without jq or Python, when dynamic status strings cannot be JSON-encoded.
if ! python_available; then
  echo '{"systemMessage": "[memsearch] ERROR: no working Python 3 found (tried python3, python, py -3) — memory capture disabled. Install Python 3 and restart the app."}'
  exit 0
fi

# WorkBuddy capture needs a CLI with the WorkBuddy provider and transcript parser.
if [ "$PLUGIN_PLATFORM" = workbuddy ] && ! { command -v memsearch >/dev/null && _memsearch config get plugins.workbuddy.summarize.provider >/dev/null 2>&1; }; then
  echo '{"systemMessage":"[memsearch] Install a MemSearch CLI with WorkBuddy support, then restart WorkBuddy. See the WorkBuddy installation guide."}'
  exit 0
fi

# Bootstrap: if memsearch not available, install uv and warm up uvx cache
if ! memsearch_available; then
  if ! command -v uvx &>/dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | sh 2>/dev/null
    export PATH="$HOME/.local/bin:$PATH"
  fi
  # Warm up uvx cache with --upgrade to pull latest version
  # First run downloads packages (~2s); subsequent runs use cache (<0.3s)
  uvx --upgrade --from 'memsearch[onnx]' memsearch --version &>/dev/null || true
  _detect_memsearch
fi

# First-time setup: if no config file exists, default to onnx provider.
# This avoids requiring an OPENAI_API_KEY for new plugin users.
# Existing users (who already have a config file) are not affected.
if memsearch_available; then
  if [ ! -f "$HOME/.memsearch/config.toml" ] && [ ! -f "$_PROJECT_DIR/.memsearch.toml" ]; then
    _memsearch config set embedding.provider onnx 2>/dev/null || true
  fi
fi

# Read resolved config in one CLI call. Older CLI versions do not support
# --json-output, so keep the existing per-key reads as a compatibility fallback.
PROVIDER="onnx"; MODEL=""; MILVUS_URI=""; CONFIG_API_KEY=""; VERSION=""
EFFECTIVE_COLLECTION="$COLLECTION_NAME"
CONFIG_SNAPSHOT_LOADED=false
CORE_COMPATIBLE=true
if memsearch_available; then
  if ! memsearch_supports_default_collection; then
    CORE_COMPATIBLE=false
  fi
  _config_list_args=(config list --resolved --json-output)
  if [ "$CORE_COMPATIBLE" = true ] && [ -n "$COLLECTION_NAME" ]; then
    _config_list_args+=(--default-collection "$COLLECTION_NAME")
  fi
  CONFIG_JSON=$(_memsearch "${_config_list_args[@]}" 2>/dev/null || true)
  SNAPSHOT_PROVIDER=$(_json_val "$CONFIG_JSON" "embedding.provider" "")
  if [ -n "$SNAPSHOT_PROVIDER" ]; then
    PROVIDER="$SNAPSHOT_PROVIDER"
    MODEL=$(_json_val "$CONFIG_JSON" "embedding.model" "")
    MILVUS_URI=$(_json_val "$CONFIG_JSON" "milvus.uri" "")
    EFFECTIVE_COLLECTION=$(_json_val "$CONFIG_JSON" "milvus.collection" "$COLLECTION_NAME")
    CONFIG_API_KEY=$(_json_val "$CONFIG_JSON" "embedding.api_key" "")
    CONFIG_SNAPSHOT_LOADED=true
  else
    PROVIDER=$(_memsearch config get embedding.provider 2>/dev/null || echo "onnx")
    MODEL=$(_memsearch config get embedding.model 2>/dev/null || echo "")
    MILVUS_URI=$(_memsearch config get milvus.uri 2>/dev/null || echo "")
  fi
  # "memsearch, version 0.1.10" → "0.1.10"
  VERSION=$(_installed_version_from_dist_info)
  [ -n "$VERSION" ] || VERSION=$(_memsearch --version 2>/dev/null | sed 's/.*version //' || echo "")
fi

# Determine required API key for the configured provider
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
REQUIRED_KEY=$(_required_env_var "$PROVIDER")

KEY_MISSING=false
if [ -n "$REQUIRED_KEY" ] && [ -z "${!REQUIRED_KEY:-}" ]; then
  # Env var not set — check if API key is configured in memsearch config file
  if [ "$CONFIG_SNAPSHOT_LOADED" != true ] && memsearch_available; then
    CONFIG_API_KEY=$(_memsearch config get embedding.api_key 2>/dev/null || echo "")
  fi
  if [ -z "$CONFIG_API_KEY" ]; then
    KEY_MISSING=true
  fi
fi

# Check PyPI for a newer version. The lookup is cached, so a slow or
# unreachable index does not delay every session start.
UPDATE_HINT=""
if [ "$PLUGIN_PLATFORM" = claude-code ] && [ -n "$VERSION" ]; then
  LATEST=$(_pypi_latest_version)
  if [ -n "$LATEST" ] && _version_gt "$LATEST" "$VERSION"; then
    # Detect install method to suggest the right upgrade command.
    _MS_BIN=$(command -v memsearch 2>/dev/null || echo "")
    _MS_REAL=""
    if [ -n "$_MS_BIN" ]; then
      _MS_REAL=$(_resolve_symlinks "$_MS_BIN")
    fi
    if [ "${MEMSEARCH_CMD[0]:-}" = "uvx" ]; then
      UPGRADE_CMD="uvx --upgrade --from 'memsearch[onnx]' memsearch --version"
    elif [[ "$_MS_REAL" == *"uv/tools"* ]]; then
      UPGRADE_CMD="uv tool upgrade memsearch"
    elif [[ "$_MS_REAL" == *"/pipx/venvs/memsearch/"* ]] || { command -v pipx &>/dev/null && pipx list 2>/dev/null | grep -Eq "package memsearch([ ,]|$)"; }; then
      UPGRADE_CMD="pipx upgrade memsearch"
    elif command -v uv &>/dev/null && uv tool list 2>/dev/null | grep -Eq '^memsearch( |$)'; then
      # uv tool proxies are native executables, not symlinks into uv/tools,
      # and "uv tool list" prints "memsearch vX.Y.Z", so match the name row.
      UPGRADE_CMD="uv tool upgrade memsearch"
    elif [ -n "$_MS_BIN" ] && [ "$(head -c 2 "$_MS_BIN" 2>/dev/null)" = "#!" ] && head -n 1 "$_MS_BIN" 2>/dev/null | grep -q "python"; then
      UPGRADE_CMD="pip install --upgrade memsearch"
    else
      # Wrapped or locked installs (custom launchers, pinned environments) have
      # no reliable one-liner; do not guess pip.
      UPGRADE_CMD=""
    fi
    if [ -n "$UPGRADE_CMD" ]; then
      UPDATE_HINT=" | UPDATE: v${LATEST} available — run: ${UPGRADE_CMD}"
    else
      UPDATE_HINT=" | UPDATE: v${LATEST} available — upgrade with your memsearch install method"
    fi
  fi
fi

# Build status line: version | provider/model | milvus | optional update/error
VERSION_TAG="${VERSION:+ v${VERSION}}"
COLLECTION_HINT=""
if [ -n "$EFFECTIVE_COLLECTION" ]; then
  COLLECTION_HINT=" | collection: ${EFFECTIVE_COLLECTION}"
fi
status="[memsearch${VERSION_TAG}] embedding: ${PROVIDER}/${MODEL:-unknown} | milvus: ${MILVUS_URI:-unknown}${COLLECTION_HINT}${UPDATE_HINT}"
if [ "$CORE_COMPATIBLE" != true ]; then
  status+=" | ERROR: installed memsearch CLI is incompatible; --default-collection support is required"
elif [ "$KEY_MISSING" = true ]; then
  status+=" | ERROR: ${REQUIRED_KEY} not set — memory search disabled"
  status+=" | Tip: switch to free local embedding: memsearch config set embedding.provider onnx && memsearch index --force"
else
  INDEX_WARNING=$(index_state_warning || true)
  if [ -n "$INDEX_WARNING" ]; then
    status+=" | ${INDEX_WARNING}"
  fi
fi
if [ "$PLUGIN_PLATFORM" = workbuddy ]; then
  _wb_provider=$(_memsearch config get plugins.workbuddy.summarize.provider 2>/dev/null || true)
  if [[ -z "$_wb_provider" || "$_wb_provider" == native ]] && [ "$(_memsearch config get plugins.workbuddy.summarize.enabled)" != false ]; then
    status+=" | To save WorkBuddy memories, select an API provider in plugins.workbuddy.summarize.provider (memory-config)."
  fi
fi
SKILL_HINT=$(skill_candidate_hint || true)
if [ -n "$SKILL_HINT" ]; then
  status+=" | ${SKILL_HINT}"
fi

# Build collection description: "<project_basename> | <provider>/<model>"
PROJECT_BASENAME=$(basename "$_PROJECT_DIR")
COLLECTION_DESC="${PROJECT_BASENAME} | ${PROVIDER}/${MODEL:-default}"

RECENT_MEMORY_MAX_LINES=40
# Claude Code head-truncates inline hook context at roughly 2 KB.
# Keep a safety margin below the observed threshold from #684.
RECENT_MEMORY_MAX_BYTES=1800

_byte_len() {
  LC_ALL=C printf '%s' "$1" | wc -c | tr -d '[:space:]'
}

_tail_lines_within_bytes() {
  local max_bytes="$1"
  LC_ALL=C awk -v budget="$max_bytes" '
    {
      lines[NR] = $0
      sizes[NR] = length($0) + 1
    }

    END {
      total = 0
      start = NR + 1

      for (i = NR; i >= 1; i--) {
        if (total + sizes[i] > budget) {
          break
        }
        total += sizes[i]
        start = i
      }

      for (i = start; i <= NR; i++) {
        print lines[i]
      }
    }
  '
}

_recent_memory_preview() {
  local file="$1" max_lines="${2:-40}" max_bytes="${3:-0}"
  local candidate trimmed

  if [ "$max_bytes" -le 0 ]; then
    return 0
  fi

  candidate=$(awk '
    function flush_section() {
      if (section_len > 0 && has_body) {
        for (i = 1; i <= section_len; i++) {
          print section[i]
        }
      }
      delete section
      section_len = 0
      has_body = 0
    }

    /^##[[:space:]]/ {
      flush_section()
      section[++section_len] = $0
      next
    }

    /^#{3,4}[[:space:]]/ {
      section[++section_len] = $0
      next
    }

    /^-[[:space:]]/ {
      section[++section_len] = $0
      has_body = 1
      next
    }

    END {
      flush_section()
    }
  ' "$file" 2>/dev/null | tail -n "$max_lines" || true)

  # No useful recent-memory content in this journal. The caller may try
  # an older journal.
  if [ -z "$candidate" ]; then
    return 0
  fi

  trimmed=$(printf '%s\n' "$candidate" | _tail_lines_within_bytes "$max_bytes")

  # Candidate content exists, but even its newest complete line does not fit.
  # Signal the caller not to fall back to an older journal.
  if [ -z "$trimmed" ]; then
    return 2
  fi

  printf '%s' "$trimmed"
}

# The session heading is written lazily by stop.sh on the first
# content-bearing Stop. Writing it eagerly here left header-only stub
# journals (bare "## Session HH:MM" files) for every session in which the
# Stop hook never appended a summary, and those stubs occupied one of the
# two recent-memory injection slots below.
ensure_memory_dir

# If API key is missing, show status and exit early (watch/search would fail)
if [ "$CORE_COMPATIBLE" != true ] || [ "$KEY_MISSING" = true ]; then
  json_status=$(_json_encode_str "$status")
  echo "{\"systemMessage\": $json_status}"
  exit 0
fi

if [ "$PLUGIN_PLATFORM" = workbuddy ]; then
  # Let an existing Claude Code or Codex scan of this directory finish.
  if ! index_worker_running; then
    ( index_workbuddy_memory ) </dev/null >/dev/null 2>&1 &
  fi
else
  start_watch
  # Claude Code uses a one-shot index for Lite, where a watch would hold the database lock.
  if [[ "$MILVUS_URI" != http* ]] && [[ "$MILVUS_URI" != tcp* ]] && [[ "$MILVUS_URI" != unix:* ]]; then
    kill_orphaned_index
    (
      _index_args=("$MEMORY_DIR")
      [ -n "$COLLECTION_NAME" ] && _index_args+=(--default-collection "$COLLECTION_NAME")
      [ -n "$COLLECTION_DESC" ] && _index_args+=(--description "$COLLECTION_DESC")
      INDEX_OUTPUT=$(_memsearch index "${_index_args[@]}" 2>&1) || true
      if echo "$INDEX_OUTPUT" | grep -q "dimension mismatch"; then
        _reset_args=(--yes)
        [ -n "$COLLECTION_NAME" ] && _reset_args+=(--default-collection "$COLLECTION_NAME")
        _memsearch reset "${_reset_args[@]}" 2>/dev/null || true
        _memsearch index "${_index_args[@]}" 2>/dev/null || true
      fi
    ) >/dev/null 2>&1 &
    echo $! > "$INDEX_PIDFILE"
  fi
fi

# Always include status in systemMessage
json_status=$(_json_encode_str "$status")

# If memory dir has no .md files, nothing to inject
if [ ! -d "$MEMORY_DIR" ] || ! ls "$MEMORY_DIR"/*.md &>/dev/null; then
  echo "{\"systemMessage\": $json_status}"
  exit 0
fi

context=""

# Find the 2 most recent daily log files (sorted by filename descending).
DAILY_JOURNAL_PATTERN='[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].md'
recent_files=$(find -H "$MEMORY_DIR" -maxdepth 1 -type f -name "$DAILY_JOURNAL_PATTERN" -print 2>/dev/null | sort -r | head -2 || true)

if [ -n "$recent_files" ]; then
  context="# Recent Memory\n\n"
  has_recent_memory=false
  while IFS= read -r f; do
    [ -z "$f" ] && continue
    basename_f=$(basename "$f")
    file_header="## $basename_f\n"
    used_bytes=$(_byte_len "$context$file_header\n\n")
    content_budget=$((RECENT_MEMORY_MAX_BYTES - used_bytes))
    if [ "$content_budget" -le 0 ]; then
      break
    fi
    # Extract recent non-empty session sections. Legacy journals may contain
    # empty headings, but they do not carry useful context.
    content=""
    if content=$(_recent_memory_preview "$f" "$RECENT_MEMORY_MAX_LINES" "$content_budget"); then
      if [ -n "$content" ]; then
        context+="$file_header$content\n\n"
        has_recent_memory=true
      fi
    else
      preview_status=$?
      if [ "$preview_status" -eq 2 ]; then
        break
      fi
    fi
    if [ "$(_byte_len "$context")" -ge "$RECENT_MEMORY_MAX_BYTES" ]; then
      break
    fi
  done <<< "$recent_files"

  if [ "$has_recent_memory" != true ]; then
    context=""
  fi
fi

# Note: Detailed memory search is handled by the memory-recall skill (pull-based).
# The cold-start context above gives Claude enough awareness of recent sessions
# to decide when to invoke the skill for deeper recall.

if [ -n "$context" ]; then
  json_context=$(_json_encode_str "$context")
  echo "{\"systemMessage\": $json_status, \"hookSpecificOutput\": {\"hookEventName\": \"SessionStart\", \"additionalContext\": $json_context}}"
else
  echo "{\"systemMessage\": $json_status}"
fi
