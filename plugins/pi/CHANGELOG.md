# Changelog

## 0.1.0 - 2026-12-03

First release of the Pi extension.

- Capture completed turns into `.memsearch/memory/YYYY-MM-DD.md` with lazily created day and session headings, per-turn anchors, and cross-process locking.
- Summarize with Pi's active model by default, falling back to a memsearch-managed provider, a `pi -p` subprocess, then a deterministic excerpt.
- Index with embedded Milvus Lite on write, or `memsearch watch` when the configured Milvus URI is remote.
- Register `memory_search`, `memory_get`, and `memory_transcript` with project-scoped transcript access.
- Inject a single, hash-stable memory section into the system prompt per session.
- Ship the `memory-recall`, `memory-config`, and `memory-to-skill` skills plus `/memsearch:status`, `/memsearch:index`, and `/memsearch:search`.
- Spawn the shared maintenance runner detached for `user_profile`, `project_review`, and skill mining.

- Give the index pass a 15-minute budget: the first run downloads the embedding model (bge-m3 ≈ 2.2 GB), which cannot finish inside the 2-minute budget used for search/config calls.
- Pin ONNX embeddings unless a config file actually names a provider, so a config that only sets `[milvus]`/`[plugins.*]` no longer falls back to OpenAI and fails without a key.
- Derive the project collection with `pwd -P`, so a checkout reached through a symlinked path (macOS `/tmp` → `/private/tmp`) hashes to one collection across the plugin, hooks and hand-run CLI commands.

Copied from `plugins/opencode` at memsearch v0.4.27 (`b20fc10`): `runtime.ts`, `scope.ts`, `derive-collection.ts`, `scripts/derive-collection.sh`. Divergences from the OpenCode versions are recorded here by design — Pi has no per-session SQLite store, no `ctx.generate.text`, and no tool-result subscription, so capture reads the session branch at `agent_settled` and summarization goes through `modelRegistry.complete`.
