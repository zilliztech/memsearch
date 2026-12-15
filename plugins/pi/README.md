# @zilliz/memsearch-pi

Persistent memory for [Pi](https://github.com/earendil-works/pi): every completed turn becomes a Markdown note, every note is searchable, and Pi can follow a note back to the original conversation.

```bash
pi install npm:@zilliz/memsearch-pi
```

## What it does

- **Captures** the last finished turn per session — user question, assistant answer, and a compact tool log — into `.memsearch/memory/YYYY-MM-DD.md`. If a turn is missed (crash, abrupt exit), the next `session_start` recovers the newest `recover_turns` turns that have no note yet.
- **Indexes** those notes into Milvus (embedded Lite by default, remote Milvus supported) with embedding defaults inherited from the memsearch CLI. Index and search pass `--default-collection`, so an explicit `[milvus] collection` in your config wins over the per-project derived name.
- **Recalls** through three native tools plus the `memory-recall` skill:

| Tool | Input | Returns |
|---|---|---|
| `memory_search` | `query`, `top_k?` | Ranked hits with `chunk_hash`, `score`, `source` |
| `memory_get` | `chunk_hash` | The full Markdown section and its anchor |
| `memory_transcript` | `file`, `turn_id?`, `context?` | The original dialogue around that turn |

- **Injects** one short section into the system prompt, once per session, so Pi knows memory exists without carrying stale content.

Commands: `/memsearch:status`, `/memsearch:index`, `/memsearch:search <query>`.

## Requirements

Pi 1.7+, Node.js 22.18+, and `memsearch >= 0.4.28` (the release that teaches `memsearch transcript` the Pi session dialect) on `PATH` (or `uvx` available; the plugin then uses `uvx --from "memsearch[onnx]" memsearch`). Python is only needed for the optional background maintenance pass.

## Configuration

Settings live under `[plugins.pi]` and are read once per session (restart Pi, or `/reload` the extension, after editing the file). Summarization also honours the shared `[prompts] summarize` template:

```toml
[plugins.pi]
memory_dir = ".memsearch/memory"   # or MEMSEARCH_PI_MEMORY_DIR
context_injection = true

[plugins.pi.capture]
enabled = true
recover_turns = 3

[plugins.pi.index]
debounce_ms = 500
min_interval_ms = 0

[plugins.pi.summarize]
enabled = true                     # false = write no note and spend no model call
provider = "native"                # or a name from [llm.providers.*]
model = ""                         # e.g. "anthropic/claude-haiku"
max_input_chars = 8000

[prompts]
summarize = "~/.memsearch/summarize.txt"   # template file; empty = bundled default
```

`native` means "use Pi's active model" and needs no API key. Any summarize failure degrades to a deterministic excerpt, so a turn is never lost.

## Design notes

- **Markdown is the source of truth.** `.memsearch/` holds a rebuildable index; deleting it costs an re-index, not memory.
- **Capture is idempotent.** The anchor `<!-- session:<id> turn:<8-char entry id> transcript:<abs path> -->` is checked before appending, and files are locked so concurrent projects cannot interleave writes.
- **Recall is scoped.** Transcript reads are limited to the project checkout and Pi's session store; symlinks are resolved before the check.
- **Maintenance is coalesced.** The runner is spawned detached after a note is written or a session starts, at most once per 5 seconds (`plugins.pi.index.min_interval_ms` can only lengthen that gap). Wakes that arrive during the cooldown or an active pass are coalesced into one trailing wake after the cooldown or pass completes, and the runner decides whether anything is actually due.
- **The plugin is self-contained.** Code copied from `plugins/opencode` carries a source comment instead of importing across plugin directories; `scripts/check-plugin-isolation.sh` enforces it.

## Development

```bash
npm install
npm test           # node --test test/*.test.ts
npm run typecheck
```

Skills and prompt templates are synced from `plugins/_shared/` with `bash scripts/sync-skills.sh`, `sync-prompts.sh`, and `sync-scripts.sh` at the repository root — edit those sources, not the copies.

## Known limitation

The runtime knobs above (`memory_dir`, `context_injection`, `capture.*`, `index.*`, `summarize.*`) are serialized by `memsearch config list` only on releases that ship the `[plugins.pi]` schema; older CLIs run the defaults shown and still honour `MEMSEARCH_PI_MEMORY_DIR`. `memsearch config get milvus.collection --default-collection <derived>` prints the collection actually in use.

## License

MIT
