---
name: memory-recall
description: "Search and recall relevant memories from past sessions via MemSearch. Use for past decisions, debugging notes, previous conversations, and project knowledge, especially when the context includes a MemSearch memory hint. Skip purely current-code questions or when the user asks to ignore memory."
---

Search memories relevant to the user's current question. The extension's tools already resolve this project's checkout and collection, so pass the query, not paths.

## Steps

1. Call `memory_search` with a concrete query and `top_k: 5`. It returns a JSON array of hits with `chunk_hash`, `content`, `source` and `score`. Judge relevance before expanding anything.
2. Call `memory_get` with the most promising `chunk_hash` values (usually one or two) to read the full Markdown section, including its `session:` / `turn:` / `transcript:` anchor.
3. Only when a claim needs the original dialogue, call `memory_transcript` with `file`, `turn_id` and `context: 3` taken from that anchor.
   - `turn_id` is the first 8 characters of the Pi entry id; prefix matching is intentional.
   - If the transcript lookup fails, report L3 as unavailable and keep the search/expand findings. Never scan unrelated session files, rewrite Pi session JSONL, or edit anchors.
   - A journal summary is not verified dialogue: say which statements come from summaries and which you confirmed in the transcript.
4. Return a concise account of the relevant facts with dates and source files. If nothing relevant turns up, say so instead of padding.

## Guardrails

- Search before expanding, expand before reading transcripts. Do not read whole daily journals or the memory directory.
- Prefer the smallest `top_k` that answers the question; memory hits are large.
- Memories can be stale: if the current code contradicts a memory, trust the code and mention the difference so the journal can be corrected later.
- If `memory_search` reports the CLI is missing or the index is unavailable, say that memory is temporarily unavailable rather than guessing from this session.
