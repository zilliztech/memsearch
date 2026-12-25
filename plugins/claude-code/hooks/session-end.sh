#!/usr/bin/env bash
# SessionEnd hook: stop the memsearch watch singleton.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

flush_session_summary detach

( run_maintenance ) </dev/null &>/dev/null &

stop_watch
kill_orphaned_index

exit 0
