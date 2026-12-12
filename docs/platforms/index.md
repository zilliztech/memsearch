# Platform Overview

The table compares the agent plugins maintained in the MemSearch repository. They capture conversations to Markdown, index them with Milvus, and recall them through semantic search.

---

## Comparison Table

| Feature | [Claude Code](claude-code/index.md) | [Codex](codex/index.md) | [Antigravity](antigravity/index.md) | [DeepSeek Harness](dsh/index.md) | [OpenClaw](openclaw/index.md) | [OpenCode](opencode/index.md) | [Pi](pi/index.md) | [WorkBuddy](workbuddy.md) |
|---------|:---:|:---:| :---: |:---:|:---:|:---:|:---:| :---: |
| **Plugin type** | Shell hooks | Shell hooks | Python hooks | Native ESM + web client | TS registerTool | TS npm plugin | Native TS extension | Shell hooks |
| **Capture method** | Stop hook (async) | Stop hook (async) | Stop hook + detached worker | `session/event` turn end | agent_end hook | Execution events + SQLite recovery | `agent_settled` event | Stop hook |
| **Summarization** | `claude -p --model haiku` | `codex exec` | `agy -p` (Hydrogen Low) | DSH headless agent | OpenClaw agent | Native `ctx.generate.text` | Pi model via `modelRegistry.complete` | Named API provider |
| **Recall mechanism** | SKILL.md (context: fork) | SKILL.md | SKILL.md | Native skill | memory_search tool | memory_search tool | Native tools + SKILL.md | SKILL.md |
| **L3 transcript format** | Claude Code JSONL | Codex rollout JSONL | Antigravity JSONL | DSH session database | OpenClaw JSONL | OpenCode SQLite | Pi session JSONL | WorkBuddy JSONL |
| **Isolation** | Per-project collection | Per-project collection | Per-project collection | Per-project collection | Per-workspace collection | Per-project collection | Per-project collection | Per-project collection |
| **Install method** | Plugin marketplace | `install.sh` | `agy plugin install` | `dsh plugin add` | `openclaw plugins install --force` + hook permissions | `opencode plugin add` | `pi install npm:@zilliz/memsearch-pi` | Desktop marketplace |
| **Embedding default** | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) | ONNX bge-m3 (CPU) |
| **API key required** | No (ONNX default) | No (ONNX default) | No (native login + ONNX) | No (ONNX default) | No (ONNX default) | No (ONNX default) | No (Pi model + ONNX) | Yes, for summaries |

WorkBuddy requires a named API provider for capture. The other plugins keep their native summarizer when the plugin-specific provider setting is empty. Claude Code, Codex, Antigravity, OpenClaw, OpenCode, and Pi
also accept `native`; DSH selects its headless-agent backend when the provider is
unset. To override one plugin's native model, set
`plugins.<platform>.summarize.model`, for example
`plugins.claude-code.summarize.model`, `plugins.codex.summarize.model`,
`plugins.antigravity.summarize.model`,
`plugins.dsh.summarize.model`, `plugins.openclaw.summarize.model`,
`plugins.opencode.summarize.model`, or `plugins.pi.summarize.model`.
To route summarization through a memsearch-managed API provider, define
`[llm.providers.<name>]` and set `plugins.<platform>.summarize.provider` to that
name. These plugin settings do not fall back to `llm.model`.

---

## Shared Architecture

All plugins follow the same **capture-index-recall** pattern:

```mermaid
graph TB
    subgraph "Capture"
        CONV[Agent conversation] --> SUM[LLM summarization]
        SUM --> MD["memory/YYYY-MM-DD.md"]
    end

    subgraph "Index"
        MD --> WATCH[memsearch watch/index]
        WATCH --> MIL[(Milvus)]
    end

    subgraph "Recall"
        Q[User question] --> SEARCH[memsearch search]
        SEARCH --> MIL
        MIL --> RES[Relevant memories]
        RES --> EXPAND[memsearch expand]
        EXPAND --> TRANSCRIPT[Transcript drill-down]
    end

    style MD fill:#2a3a5c,stroke:#e0976b,color:#a8b2c1
    style MIL fill:#2a3a5c,stroke:#6ba3d6,color:#a8b2c1
```

### Three-Layer Progressive Disclosure

Every plugin supports the same three-layer recall model:

| Layer | Command | What it returns |
|-------|---------|----------------|
| **L1: Search** | `memsearch search` | Top-K relevant chunk snippets |
| **L2: Expand** | `memsearch expand` | Full markdown section around a chunk |
| **L3: Transcript** | Platform-specific parser | Original conversation verbatim |

### Memory File Format

All plugins write to the same markdown format:

```markdown
# 2026-03-25

## Session 14:30

### 14:30
<!-- session:abc123 turn:def456 transcript:/path/to/session.jsonl -->
- User asked about Redis caching configuration
- Agent implemented cache middleware with 5-minute TTL
- Added Prometheus counters for cache hit/miss metrics
```

### Cross-Platform Memory Sharing

All plugins write standard markdown and derive collection names from the project directory using the same algorithm. Memories are automatically shared across platforms -- no manual configuration needed:

- Memories written in **Claude Code** are searchable from **Codex**, **Antigravity**, **DSH**, **OpenClaw**, **OpenCode**, or **WorkBuddy**
- Same project directory = same collection name = shared memories
- Different project directories, including linked worktrees, are naturally isolated
- Different directories share memory only when configured with the same explicit `[milvus].collection`

---

## When to Use Which

| Scenario | Recommended Platform |
|----------|---------------------|
| Primary Claude Code user | [Claude Code plugin](claude-code/index.md) -- most mature, marketplace install |
| Codex user | [Codex plugin](codex/index.md) -- shell hooks, similar to Claude Code |
| Antigravity user | [Antigravity plugin](antigravity/index.md) — native hooks and skills |
| DeepSeek Harness user | [DSH plugin](dsh/index.md) -- native lifecycle events, skill recall, and web memory browser |
| OpenClaw agent development | [OpenClaw plugin](openclaw/index.md) -- native TS integration, multi-agent isolation |
| OpenCode user | [OpenCode plugin](opencode/index.md) -- npm package, SQLite-native capture |
| WorkBuddy user | [WorkBuddy setup](workbuddy.md) |
| Using multiple platforms | Install plugins on each -- they share the same memory backend |

---

## Prerequisites (all platforms)

- **Python 3.10+**
- **memsearch** installed: `uv tool install "memsearch[onnx]"` (or `pip install "memsearch[onnx]"`)
- First-time ONNX model download: ~558 MB from HuggingFace Hub (cached after first run)

## Next Steps

- **Need shared backend/setup basics first?** → [Getting Started](../getting-started.md)
- **Installing for Claude Code?** → [Claude Code Plugin](claude-code/index.md)
- **Installing for OpenClaw?** → [OpenClaw Plugin](openclaw/index.md)
- **Installing for OpenCode?** → [OpenCode Plugin](opencode/index.md)
- **Installing for Codex CLI?** → [Codex CLI Plugin](codex/index.md)
