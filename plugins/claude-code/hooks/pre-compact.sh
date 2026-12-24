#!/usr/bin/env bash
# Flush the current transcript before compaction can replace its visible context.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"
flush_session_summary flush "${1:-}"
echo '{}'
