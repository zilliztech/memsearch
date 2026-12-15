#!/usr/bin/env bash
# Enforce plugin self-containment.
#
# Every plugin directory must be publishable on its own — npm tarball, ClawHub
# package, or plain directory copy. That only holds if no plugin reaches into a
# sibling plugin's files at runtime, so any relative import or dynamic require
# that climbs out of the current plugin directory is an error.
#
# Usage: bash scripts/check-plugin-isolation.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

# Match `from "../`, `import("../`, `require("../` and the same patterns after
# whitespace, in .ts/.tsx/.mts/.js/.mjs/.cjs files.
PATTERN='(from|import|require)[[:space:]]*\(?[[:space:]]*["'"'"']\.\./'

status=0
while IFS= read -r file; do
    if matches="$(grep -nE "$PATTERN" "$file")"; then
        echo "✖ $file escapes its plugin directory:" >&2
        printf '%s\n' "$matches" | sed 's/^/    /' >&2
        status=1
    fi
# Tests and fixtures are not shipped and legitimately reach for ../index.ts,
# so only shipped source is checked.
done < <(find plugins -mindepth 2 \( -name node_modules -o -name dist -o -name .git \
              -o -name test -o -name tests -o -name __tests__ -o -name fixtures -o -name __pycache__ \) -prune -o \
            -type f \( -name '*.ts' -o -name '*.tsx' -o -name '*.mts' -o -name '*.js' -o -name '*.mjs' -o -name '*.cjs' \) -print)

if [ "$status" -ne 0 ]; then
    echo >&2
    echo "Plugins must be self-contained: copy shared code in with a source" \
         "comment instead of importing from ../<sibling>/ (see CLAUDE.md)." >&2
    exit 1
fi

echo "✔ plugin isolation check passed"
