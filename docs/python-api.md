# Python API

memsearch provides a high-level Python API through the `MemSearch` class. Import it, point it at your markdown files, and you get semantic memory for your agent in a few lines of code.

```python
from memsearch import MemSearch

mem = MemSearch(paths=["./memory"])

await mem.index()                                      # index markdown files
results = await mem.search("Redis config", top_k=3)    # semantic search
print(results[0]["content"], results[0]["score"])       # content + similarity
```

---

## `MemSearch`

The main entry point. Handles indexing, search, compaction, and file watching.

### Constructor

```python
MemSearch(
    paths=["./memory"],
    *,
    embedding_provider="openai",
    embedding_model=None,
    embedding_batch_size=0,
    embedding_base_url=None,
    embedding_api_key=None,
    milvus_uri="~/.memsearch/milvus.db",
    milvus_token=None,
    collection="memsearch_chunks",
    max_chunk_size=1500,
    overlap_lines=2,
    ignore_files=None,
    exclude=None,
    reranker_model="",
)
```

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `paths` | `list[str \| Path]` | `[]` | Directories or files to index |
| `embedding_provider` | `str` | `"openai"` | Embedding backend (`"openai"`, `"google"`, `"voyage"`, `"jina"`, `"mistral"`, `"ollama"`, `"local"`, `"onnx"`) |
| `embedding_model` | `str \| None` | `None` | Override the default model for the chosen provider |
| `embedding_batch_size` | `int` | `0` | Max texts per embedding API call (0 = provider default) |
| `embedding_base_url` | `str \| None` | `None` | OpenAI-compatible API base URL. Overrides `OPENAI_BASE_URL` env var |
| `embedding_api_key` | `str \| None` | `None` | API key for the embedding provider. Overrides `OPENAI_API_KEY` env var |
| `milvus_uri` | `str` | `"~/.memsearch/milvus.db"` | Milvus connection URI — local `.db` path for Milvus Lite (Linux/macOS only), `http://host:port` for Milvus Server, or `https://*.zillizcloud.com` for Zilliz Cloud |
| `milvus_token` | `str \| None` | `None` | Auth token for Milvus Server or Zilliz Cloud |
| `collection` | `str` | `"memsearch_chunks"` | Milvus collection name. Use different names to isolate agents sharing the same backend |
| `max_chunk_size` | `int` | `1500` | Maximum chunk size in characters (at least 1) |
| `overlap_lines` | `int` | `2` | Overlapping lines between adjacent chunks |
| `ignore_files` | `list[str] \| None` | `None` | Ignore filenames discovered within each directory index root, for example `[".gitignore"]` |
| `exclude` | `list[str] \| None` | `None` | Additional gitignore-style patterns relative to each directory index root |

`reranker_model` defaults to an empty string (disabled). Set a local
cross-encoder model ID or `jev:jev-latest` for remote Jev reranking.

### Optional Jev reranking

Set `TYPESAFE_API_KEY` in the environment, then select Jev explicitly:

```python
mem = MemSearch(paths=["./memory"], reranker_model="jev:jev-latest")
results = await mem.search("Why was the cache policy changed?", top_k=5)
```

Search fetches three times the requested `top_k`, reranks those candidates, and
returns `top_k`. Jev receives the query and full candidate contents over its
remote API, using one independent Noul question per candidate in one request.
It needs no local model weights or extra dependencies. Reranking is disabled
by default. API failures and invalid responses raise errors rather than
silently returning the original ranking. Oversized requests are not truncated;
reduce the candidate count or chunk size if the service rejects them.

For candidates obtained elsewhere, use the adapter directly:

```python
from memsearch.jev_reranker import JevReranker

ranked = JevReranker().rerank(
    "Why was the cache policy changed?",
    [{"content": "The policy changed to prevent stale answers.", "source": "notes.md"}],
    top_k=5,
)
```

`JevReranker()` defaults to the official `jev-latest` alias. For a fixed version, use `JevReranker(model="jev-1.13.0")` (or `reranker_model="jev:jev-1.13.0"` through `MemSearch`). The API resolves the alias; `evaluate()` returns the actual version in its `model` field. See [official model aliases](https://docs.typesafe.ai/models#aliases).

Other candidate fields are preserved, and `score` becomes the returned Noul
probability. Ties retain the original order. This probability is used for
ranking; no accept/reject threshold has been calibrated for this dataset.

See the [reranking evaluation](https://github.com/zilliztech/memsearch/blob/main/evaluation/reranking-evaluation.md) for the frozen
candidate comparison with Voyage and its limitations.

### Optional remote rerank service

`remote:` selects a `/v1/rerank`-compatible HTTP endpoint — one you run
yourself (vLLM and compatible services) or a hosted rerank API that
authenticates with a bearer token via `MEMSEARCH_REMOTE_RERANKER_API_KEY`.
When a key is set, plain `http` is only accepted for loopback hosts
(`localhost`, `127.0.0.1`, `::1`) — SSH tunnels and local gateways; a
non-loopback endpoint has to serve `https` so the key never travels in
cleartext. The URL comes from `MEMSEARCH_REMOTE_RERANKER_URL`, or from the constructor
when you build the adapter directly:

```python
mem = MemSearch(paths=["./memory"], reranker_model="remote:Qwen3-Reranker-8B")
results = await mem.search("Why was the cache policy changed?", top_k=5)
```

Like Jev, search fetches three times the requested `top_k`, reranks those
candidates, and returns at most `top_k` results. Through `reranker_model` the
request timeout is the adapter default, 60 s. For candidates obtained
elsewhere, or to bound the wait differently, use the adapter directly:

```python
from memsearch.remote_reranker import RemoteReranker

ranked = RemoteReranker(
    "Qwen3-Reranker-8B",
    url="http://127.0.0.1:8081/v1/rerank",
    timeout=120.0,
).rerank(
    "Why was the cache policy changed?",
    [{"content": "The policy changed to prevent stale answers.", "source": "notes.md"}],
    top_k=5,
)
```

The service scores every candidate in one request and returns
`{"results": [{"index", "relevance_score"}]}`. Candidates the service leaves
out are dropped, so the caller sees exactly what the reranker ranked highest.
Errors are surfaced to the caller; an unsuccessful request never silently
becomes an unreranked result. HTTP redirects (301, 302, 303, 307, 308) raise
`RuntimeError` with the HTTP status, including redirects within the same origin.
Configure the final endpoint URL directly; credentials and request contents
are never forwarded to a redirect destination.

### Context Manager

`MemSearch` implements the context manager protocol. Use `with` to ensure resources are released:

```python
with MemSearch(paths=["./memory"]) as mem:
    await mem.index()
    results = await mem.search("Redis config")
# Milvus connection is closed automatically
```

Or call `mem.close()` manually when done.

---

## Methods

### `index`

```python
await mem.index(*, force=False) -> int
```

Scan all configured paths and index every markdown file (`.md`, `.markdown`) into the vector store. Returns the number of chunks indexed.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `force` | `bool` | `False` | Re-embed all chunks even if unchanged. Use this after switching embedding providers |

**Behavior:**

- **Incremental by default.** Only new or changed chunks are embedded. Unchanged chunks are skipped via content-hash dedup.
- **Stale cleanup.** Chunks from deleted files under configured directory paths are automatically removed. Explicit file paths are partial updates and do not prune other indexed sources.
- **Incomplete scans.** If a permission or I/O error prevents listing a directory, MemSearch logs a warning, indexes readable files, and defers stale source cleanup until the next complete scan. `index_with_report()` reports `degraded` and lists the affected paths in `failed_files`. An unreadable subdirectory still allows `watch` to start.
- **Deleted content.** If a section is removed from a file, its old chunks are cleaned up on the next `index()` call.
- **Optional exclusions.** Ignore discovery is disabled unless `ignore_files` or `exclude` is provided. Rules never come from a parent of an explicit directory root, and `watch()` uses the same matcher.

```python
mem = MemSearch(paths=["./memory", "./notes"])
n = await mem.index()
print(f"Indexed {n} chunks")

# After switching to a different embedding provider, force re-index
n = await mem.index(force=True)
```

---

### `index_file`

```python
await mem.index_file(path) -> int
```

Index a single file. Returns the number of chunks indexed.

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | `str \| Path` | Path to a markdown file |

```python
n = await mem.index_file("./memory/2026-02-12.md")
```

---

### `search`

```python
await mem.search(query, *, top_k=10, source_prefix=None) -> list[dict]
```

Semantic search across indexed chunks. Returns a list of result dicts, sorted by relevance.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `query` | `str` | *(required)* | Natural-language search query |
| `top_k` | `int` | `10` | Maximum number of results |
| `source_prefix` | `str` or `Path` | `None` | Match a literal path prefix. To search a directory that is missing locally, pass a string ending in `/`, such as `"/data/notes/"`. |

**Return value:** Each dict contains:

| Key | Type | Description |
|-----|------|-------------|
| `content` | `str` | The chunk text |
| `source` | `str` | Path to the source markdown file |
| `heading` | `str` | The heading this chunk belongs to |
| `heading_level` | `int` | Heading level (1–6, or 0 for no heading) |
| `chunk_hash` | `str` | Unique chunk identifier |
| `start_line` | `int` | Start line in the source file |
| `end_line` | `int` | End line in the source file |
| `score` | `float` | Relevance score (higher is better) |

```python
results = await mem.search("who is the frontend lead?", top_k=5)
for r in results:
    print(f"[{r['score']:.4f}] {r['heading']}: {r['content'][:100]}")
```

---

### `compact`

```python
await mem.compact(
    *,
    source=None,
    llm_provider="openai",
    llm_model=None,
    prompt_template=None,
    output_dir=None,
) -> str
```

Use an LLM to compress indexed chunks into a summary. The summary is appended to `memory/YYYY-MM-DD.md` and automatically indexed.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `source` | `str \| None` | `None` | Only compact chunks from this source file. `None` = all chunks |
| `llm_provider` | `str` | `"openai"` | LLM backend (`"openai"`, `"anthropic"`, `"gemini"`) |
| `llm_model` | `str \| None` | `None` | Override the default LLM model |
| `prompt_template` | `str \| None` | `None` | Custom prompt (must contain `{chunks}` placeholder) |
| `output_dir` | `str \| Path \| None` | `None` | Where to write the summary. Defaults to the first configured path |

**Default LLM models:**

| Provider | Default Model |
|----------|--------------|
| `openai` | `gpt-6-luna` |
| `anthropic` | `claude-sonnet-5-5` |
| `gemini` | `gemini-3-flash-preview` |

```python
# Compact all memories
summary = await mem.compact()
print(summary)

# Compact only one file, using Claude
summary = await mem.compact(
    source="./memory/old-notes.md",
    llm_provider="anthropic",
)

# Relative paths are resolved to the absolute form used at index time.
```

---

### `watch`

```python
mem.watch(*, on_event=None, debounce_ms=None) -> FileWatcher
```

Start a background file watcher that auto-indexes markdown changes. This is a **synchronous** method that returns a `FileWatcher` object running in a background thread.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `on_event` | `Callable` | `None` | Callback invoked after each event: `(event_type, summary, file_path)`. `event_type` is `"created"`, `"modified"`, or `"deleted"` |
| `debounce_ms` | `int \| None` | `None` | Debounce delay in milliseconds. Defaults to 1500 if not set |

**Returns:** a `FileWatcher` instance. Call `watcher.stop()` to stop watching, or use it as a context manager.

```python
mem = MemSearch(paths=["./memory"])
await mem.index()  # initial index

# Start watching for changes in the background
watcher = mem.watch(on_event=lambda t, s, p: print(f"[{t}] {s}"))

# ... your agent runs here ...

watcher.stop()
```

---

### `close`

```python
mem.close() -> None
```

Release the Milvus connection and other resources. Called automatically when using `MemSearch` as a context manager.

---

## Full Example

A complete agent loop: seed knowledge, index it, then recall it during conversation.

=== "OpenAI"

    ```python
    import asyncio
    from datetime import date
    from pathlib import Path
    from openai import OpenAI
    from memsearch import MemSearch

    MEMORY_DIR = "./memory"
    llm = OpenAI()
    mem = MemSearch(paths=[MEMORY_DIR])

    def save_memory(content: str):
        """Append a note to today's memory log."""
        p = Path(MEMORY_DIR) / f"{date.today()}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(f"\n{content}\n")

    async def agent_chat(user_input: str) -> str:
        # 1. Recall — search past memories
        memories = await mem.search(user_input, top_k=3)
        context = "\n".join(f"- {m['content'][:200]}" for m in memories)

        # 2. Think — call LLM with memory context
        resp = llm.chat.completions.create(
            model="gpt-6-luna",
            reasoning_effort="none",
            messages=[
                {"role": "system", "content": f"You have these memories:\n{context}"},
                {"role": "user", "content": user_input},
            ],
        )
        answer = resp.choices[0].message.content

        # 3. Remember — save and index
        save_memory(f"## {user_input}\n{answer}")
        await mem.index()
        return answer

    async def main():
        save_memory("## Team\n- Alice: frontend lead\n- Bob: backend lead")
        save_memory("## Decision\nWe chose Redis for caching over Memcached.")
        await mem.index()  # or mem.watch() to auto-index in the background

        print(await agent_chat("Who is our frontend lead?"))
        print(await agent_chat("What caching solution did we pick?"))

    asyncio.run(main())
    ```

=== "Anthropic Claude"

    ```python
    import asyncio
    from datetime import date
    from pathlib import Path
    from anthropic import Anthropic
    from memsearch import MemSearch

    MEMORY_DIR = "./memory"
    llm = Anthropic()
    mem = MemSearch(paths=[MEMORY_DIR])

    def save_memory(content: str):
        p = Path(MEMORY_DIR) / f"{date.today()}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(f"\n{content}\n")

    async def agent_chat(user_input: str) -> str:
        memories = await mem.search(user_input, top_k=3)
        context = "\n".join(f"- {m['content'][:200]}" for m in memories)

        resp = llm.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=1024,
            extra_body={"thinking": {"type": "between_tools"}},
            system=f"You have these memories:\n{context}",
            messages=[{"role": "user", "content": user_input}],
        )
        answer = "\n".join(block.text for block in resp.content if block.type == "text")

        save_memory(f"## {user_input}\n{answer}")
        await mem.index()
        return answer

    async def main():
        save_memory("## Team\n- Alice: frontend lead\n- Bob: backend lead")
        await mem.index()
        print(await agent_chat("Who is our frontend lead?"))

    asyncio.run(main())
    ```

=== "Ollama (fully local)"

    ```python
    import asyncio
    from datetime import date
    from pathlib import Path
    from ollama import chat
    from memsearch import MemSearch

    MEMORY_DIR = "./memory"
    mem = MemSearch(paths=[MEMORY_DIR], embedding_provider="ollama")

    def save_memory(content: str):
        p = Path(MEMORY_DIR) / f"{date.today()}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(f"\n{content}\n")

    async def agent_chat(user_input: str) -> str:
        memories = await mem.search(user_input, top_k=3)
        context = "\n".join(f"- {m['content'][:200]}" for m in memories)

        resp = chat(
            model="llama3.2",
            messages=[
                {"role": "system", "content": f"You have these memories:\n{context}"},
                {"role": "user", "content": user_input},
            ],
        )
        answer = resp.message.content

        save_memory(f"## {user_input}\n{answer}")
        await mem.index()
        return answer

    async def main():
        save_memory("## Team\n- Alice: frontend lead\n- Bob: backend lead")
        await mem.index()
        print(await agent_chat("Who is our frontend lead?"))

    asyncio.run(main())
    ```

---

## Per-User Memory Isolation

memsearch is not locked to a "per-project" or "per-agent" model. The `paths`, `collection`, and `milvus_uri` parameters can all be set dynamically per user, giving you full per-user isolation.

**Option 1 -- Directory + collection isolation (recommended):**

```python
from memsearch import MemSearch

def get_user_memory(user_id: str) -> MemSearch:
    return MemSearch(
        paths=[f"./memory/{user_id}"],
        collection=f"mem_{user_id}",
    )

# Fully isolated -- different markdown directories, different Milvus collections
mem_alice = get_user_memory("alice")
mem_bob = get_user_memory("bob")
```

Each user's memories live in their own directory and their own collection. They never see each other's data.

**Option 2 -- Separate Milvus Lite databases (strongest isolation):**

```python
def get_user_memory(user_id: str) -> MemSearch:
    return MemSearch(
        paths=[f"./memory/{user_id}"],
        milvus_uri=f"./data/{user_id}.db",
    )
```

Each user gets a physically separate database file. This is the simplest model when you don't need cross-user search.

The [Claude Code plugin](platforms/claude-code/index.md) uses per-project isolation -- each project automatically gets its own Milvus collection (e.g. `ms_my_app_a1b2c3d4`) derived from the project path, so searches never leak across projects. But the underlying memsearch library has no such constraint -- a consumer chat app can instantiate one `MemSearch` per user and get clean isolation.
