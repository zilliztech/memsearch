# How the Pi Plugin Works

The extension is a small set of event handlers around Pi's session lifecycle. Every piece is best-effort: a failure logs, never breaks the turn, and never blocks the prompt.

## Lifecycle

| Event | What the plugin does |
|---|---|
| `session_start` | Resolves the project root and collection, loads `plugins.pi` settings, starts the index scheduler, queues any turns that have no note yet (without blocking the session), and checks whether a background maintenance pass is due |
| `before_agent_start` | Adds one `memsearch` section to the system prompt when the session has a reusable memory hint (once per session, and only for user turns) |
| `agent_settled` | Captures the turn that just finished, unless the run was aborted |
| `session_before_switch` / `session_before_fork` | Flushes queued captures so a fork starts from a complete journal |
| `session_shutdown` | Flushes again, stops the index scheduler and the optional watcher |
| `resources_discover` | Points Pi at the packaged `skills/` directory when the plugin runs from a checkout |

The extension is inert inside a nested Pi process: `MEMSEARCH_DISABLE` and `MEMSEARCH_NO_WATCH` make it return early, which is what the summarizer subprocess sets.

## What gets captured

A turn is captured only when it ended in a normal stop:

- the last user message that was not itself an injected memory block,
- the assistant's final text,
- a compact log of the tool calls it made (`- $ [bash] {"command": "…"}` plus a truncated output line).

Aborted or errored turns are skipped, because their content is usually half-finished. A cursor stored as a custom `memsearch.capture` entry makes repeat captures cheap: the plugin jumps straight to the last captured entry instead of rescanning the branch.

The turn is snapshotted when it settles, not when its summary is written. Summarizing runs in the background, so a second turn can settle while the first is still summarizing; freezing the turn at settle time is what keeps that second turn from overwriting the first. At `session_start`, the plugin walks the branch and queues every completed turn that has no anchor in the journal yet, newest `plugins.pi.capture.recover_turns` last — one note per turn, never a duplicate, and never a wait for the summarizer.

`plugins.pi.summarize.enabled = false` turns both paths off: no model call is made and no note is written, so the journal only ever contains real summaries.

## Journal format

Notes are appended to `.memsearch/memory/YYYY-MM-DD.md`:

```markdown
# 2026-12-03

## Session 14:21

### 14:21
<!-- session:9f1c82a1 turn:4b7e2d19 transcript:/Users/me/.pi/agent/sessions/--repo--/2026-12-03T06-20-00_9f1c82a1.jsonl -->
- User asked whether the indexer could run on save.
- Pi traced the debounce path in runtime.ts and confirmed 500 ms batching.
- Follow-up: move the lock file under .memsearch/.
```

The day heading and the session heading are created lazily, so appending stays a pure `>>` from the plugin's side. The anchor carries the session id, the first eight characters of the Pi entry id, and the absolute transcript path; that is exactly what `memsearch expand` parses and what `memory_transcript` accepts.

Writes are serialized with two lock files: `.memsearch/.pi-capture.lock` in the project and `~/.memsearch/.pi-cli.lock` globally, because several projects may summarize at once. A lock older than 30 seconds is treated as stale. Before appending, the file is searched for the anchor, so a retry after a crash cannot duplicate a turn.

## Summarization

The order is deliberate, cheapest and most native first:

1. `memsearch summarize --plugin pi` when a memsearch-managed provider is configured.
2. Pi's model through `modelRegistry.complete()` with a 60-second timeout and an 800-token cap.
3. A plain `pi -p` subprocess, which works when the extension API cannot reach a model.
4. A deterministic excerpt (`- User asked: …` / `- Pi: …`) so the journal is never empty.

The prompt template ships in `prompts/summarize.txt` and is read at runtime; a built-in fallback keeps capture working if the file is missing. Point `[prompts] summarize` at your own template file and every level above uses it: the managed path reads it through the CLI, and the in-process and subprocess paths render the same file with `{{AGENT_NAME}}` replaced by `Pi`.

## Indexing

Milvus Lite cannot be opened by two processes, so the plugin indexes in-process:

- Embedded Milvus (the default): every capture schedules an index pass with a 500 ms debounce and single-flight semantics.
- Remote Milvus (`http(s)://`, `tcp://`, `unix:`): the plugin also starts `memsearch watch` in the background, with a pid file so a second session does not spawn a duplicate.

Indexing is idempotent because the chunk id includes the source path, the line range, and the content hash.

## System prompt injection

The injected section is short and states only where memory lives and how to reach it:

```
[memsearch] Memory available.
memory: /repo/.memsearch/memory (collection: ms_repo_1f2e3d4c)
Recall: memory_search("...") → memory_get(chunk_hash) → memory_transcript(file, turn_id, context).
Use the memory-recall skill when historical context may matter.
### 2026-12-03
## Session 14:21
- User asked whether the indexer could run on save.
```

Three rules keep it cheap:

- It is injected once per session, not per turn.
- The block is hashed; an identical hash skips the write, so the prompt prefix stays cache-friendly.
- If the CLI is missing, the marker becomes `[memsearch] Memory unavailable: the memsearch CLI was not found.` and the recall instructions are dropped rather than advertising dead tools.

## Collections

Each project gets its own collection derived from its git root (`ms_<slug>_<hash>`). Every CLI call the plugin makes — index, watch, search, expand, config — passes that name as `--default-collection`, not as `--collection`. This keeps writes and reads on the same collection: an explicit `[milvus] collection` in a config file still wins, while the derived name stays the fallback when nothing is configured. Because the derived name is only a default, `/memsearch:status` prints the collection actually in use and mentions the derived name when your config overrides it.

## Scope isolation

Recall must never read arbitrary files. The extension resolves the project root with `git rev-parse --show-toplevel`, derives a per-project collection name from it, and accepts transcript paths only inside that root or inside Pi's own session store. Symlinks are resolved before the check, so an anchor cannot point outside. Requests elsewhere fail with a single explicit error instead of silently reading a sibling checkout.

## Background maintenance

`maintenance-runner.py` is materialized into the plugin by `scripts/sync-scripts.sh`. The extension spawns it detached (so a long pass outlives the session) whenever a note is written or a session starts; the runner itself decides whether a pass is due, using the configured profile digest and `min_interval_hours`. `plugins.pi.index.min_interval_ms` only throttles how often the plugin may spawn it, and never below a five-second floor; a wake that arrives during that window or while a pass is running is deferred, not dropped, so the pass that ends last runs once more and the runner decides whether anything is actually due. It handles `user_profile`, `project_review`, and skill mining; skill candidates stay inert until you install one.
