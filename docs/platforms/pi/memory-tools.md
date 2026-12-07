# Memory Tools in Pi

Three native tools are registered at load time. All of them shell out to the memsearch CLI, run against the project's collection (the derived `ms_<slug>_<hash>` name, unless `[milvus] collection` overrides it), and return JSON in `details` so a programmatic caller does not have to parse prose.

## `memory_search`

```json
{ "query": "why did we drop the sqlite cache", "top_k": 5 }
```

Hybrid search (dense + BM25, fused with RRF) over the chunk index. Use it first and with a specific question; the hit content alone is often enough.

`details`:

```json
{ "count": 2, "hits": [ { "chunkHash": "…", "score": 0.83, "source": ".memsearch/memory/2026-12-03.md", "lines": "12-31" } ] }
```

## `memory_get`

```json
{ "chunk_hash": "a3f1…" }
```

Expands one chunk to its full Markdown section, including the anchor comment. This is where the `session:` / `turn:` / `transcript:` values for the next step come from.

`details`: `{ "source": "…", "heading": "…", "anchor": "…" }`.

## `memory_transcript`

```json
{ "file": "/Users/me/.pi/agent/sessions/--repo--/2026-12-03T06-20-00_9f1c82a1.jsonl", "turn_id": "4b7e2d19", "context": 3 }
```

Reads the original conversation around one turn: the user message, the assistant reply, and the tool calls in between. `turn_id` is the first eight characters of the Pi entry id, and prefix matching is intentional — anchors are written that way on purpose.

`details`: `{ "transcript": "…" }`.

Transcript reads are restricted to the project root and Pi's session store. A path outside them returns a single error (`Memory request is outside this plugin's project checkout/workspace.`) instead of reading the file. Pi session files are read-only for the plugin: nothing rewrites JSONL or anchors.

## Commands

| Command | Effect |
|---|---|
| `/memsearch:status` | Collection, memory directory, CLI availability, watcher state, last capture time |
| `/memsearch:index` | Runs an index pass now |
| `/memsearch:search <query>` | Prints the top five hits with scores and chunk hashes |

## Skills

`memory-recall` (invoked by the model) documents the search → expand → transcript ladder. `memory-config` explains the `[plugins.pi]` settings, and `memory-to-skill` distills a recurring workflow into a reusable skill. All three are plain Markdown under `skills/`, so they can be read before installing.
