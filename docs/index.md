# memsearch

**Cross-platform semantic memory for AI coding agents.**

> Install the plugin, get persistent memory. No commands to learn, no manual saving -- your agent remembers what you worked on across sessions, automatically.

[:octicons-arrow-right-24: Getting Started](getting-started.md){ .md-button .md-button--primary }
[:octicons-arrow-right-24: FAQ](faq.md){ .md-button }
[:octicons-arrow-right-24: Troubleshooting](troubleshooting.md){ .md-button }

---

## For Agent Users

Pick your platform, install the plugin, and you're done. memsearch captures conversations, indexes them with hybrid search, and recalls relevant context when your agent needs it.

### What can you use it for?

- **Resume debugging threads** — ask how a similar Redis, Docker, database, or deployment issue was fixed last time.
- **Recover decision rationale** — find why the project chose one architecture, library, migration path, or API design over another.
- **Trace feature history** — understand how a feature evolved across sessions, including the files changed and tradeoffs discussed.
- **Do code archaeology** — ask when and why a module, config, or workflow was changed before touching it again.
- **Find the right session to resume** — ask which previous conversation covered a topic, recover the relevant context, and continue from there.
- **Carry context across agents** — keep your agents working from the same project memory.

### Claude Code Plugin

The most mature plugin. Marketplace install, zero config.

```bash
# In Claude Code:
/plugin marketplace add zilliztech/memsearch
/plugin install memsearch
```

Shell hooks + SKILL.md with `context: fork` subagent. Conversations are auto-summarized by the native CLI by default, with optional API provider routing, and recalled via semantic search -- all without polluting your main context window.

[:octicons-arrow-right-24: Claude Code Plugin docs](platforms/claude-code/index.md){ .md-button .md-button--primary }
[:octicons-arrow-right-24: Troubleshooting](platforms/claude-code/troubleshooting.md){ .md-button }

### Codex Plugin

Shell hooks and a native memory-recall skill for terminal coding workflows.

```bash
bash memsearch/plugins/codex/scripts/install.sh
codex --yolo
```

[:octicons-arrow-right-24: Codex Plugin docs](platforms/codex/index.md){ .md-button }

### Antigravity Plugin

Automatic Markdown memory, Hydrogen Low summaries using your Antigravity login, and skill-based search across sessions.

Install the Python core from PyPI and the plugin from GitHub:

```bash
uv tool install --upgrade "memsearch[onnx]"
agy plugin install https://github.com/zilliztech/memsearch/tree/main/plugins/antigravity
```

[:octicons-arrow-right-24: Antigravity setup](platforms/antigravity/installation.md){ .md-button }

### DeepSeek Harness Plugin

MemSearch saves turn summaries and lets DSH recall them in later sessions.

```bash
uv tool install "memsearch[onnx]"
dsh plugin --profile web add @zilliz/memsearch-dsh
```

For default summaries with an API key saved on DSH's **Models** page, give
`headless` jobs access to saved keys. Add or update this top-level entry in
`~/.dsh/profiles/headless/cordis.patch.yml`, or ask `memory-config` to do it.

```yaml
- id: credentials
  name: '@deepseek-ai/dsh-credentials-local'
  disabled: false
```

Replace `web` with the profile you use. Restart it or start a new session,
complete a turn, and check today's file in `.memsearch/memory/` for its summary.

[:octicons-arrow-right-24: DeepSeek Harness Plugin docs](platforms/dsh/index.md){ .md-button .md-button--primary }

### OpenClaw Plugin

Native TypeScript plugin with `kind: memory`. Per-workspace memory isolation out of the box.

```bash
openclaw plugins install --force clawhub:memsearch
openclaw config set plugins.entries.memsearch.hooks.allowConversationAccess true
openclaw config set plugins.entries.memsearch.hooks.allowPromptInjection true
openclaw gateway restart
```

Three tools (`memory_search`, `memory_get`, `memory_transcript`) with per-workspace isolation. Point an agent's workspace at a project directory to share memories with other platforms automatically.

[:octicons-arrow-right-24: OpenClaw Plugin docs](platforms/openclaw/index.md){ .md-button .md-button--primary }
[:octicons-arrow-right-24: Browse on ClawHub](https://clawhub.ai/plugins/memsearch){ .md-button }

### OpenCode Plugin

Persistent memory for OpenCode. Completed turns are summarized into Markdown, ready to recall in future sessions.

```bash
opencode plugin add @zilliz/memsearch-opencode
```

[:octicons-arrow-right-24: OpenCode Plugin docs](platforms/opencode/index.md){ .md-button }

### Pi Plugin

Persistent memory for Pi. Completed turns are summarized by Pi's own model, indexed in Markdown, and recalled through native `memory_search`, `memory_get`, and `memory_transcript` tools.

```bash
pi install npm:@zilliz/memsearch-pi
```

[:octicons-arrow-right-24: Pi Plugin docs](platforms/pi/index.md){ .md-button }

??? info "WorkBuddy"
    Use a named API provider to save conversations to project memory. [Set up WorkBuddy](platforms/workbuddy.md).

### One Memory, All Platforms

All platforms share the same markdown memory format and derive collection names from the project directory using the same algorithm. A conversation in one agent becomes searchable context in all others -- no extra setup needed.

| | [Claude Code](platforms/claude-code/index.md) | [Codex](platforms/codex/index.md) | [Antigravity](platforms/antigravity/index.md) | [DeepSeek Harness](platforms/dsh/index.md) | [OpenClaw](platforms/openclaw/index.md) | [OpenCode](platforms/opencode/index.md) | [Pi](platforms/pi/index.md) | [WorkBuddy](platforms/workbuddy.md) |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **Plugin type** | Shell hooks | Shell hooks | Python hooks | Native ESM plugin | TS plugin | TS plugin | TS extension | Shell hooks |
| **Capture** | Stop hook + Haiku | Stop hook + Codex | Stop hook + Hydrogen Low | DSH turn events + headless agent | agent_end hook | Execution events + SQLite recovery | `agent_settled` + Pi model | Stop hook + API provider |
| **Recall** | SKILL.md (fork) | SKILL.md | SKILL.md | Native skill | memory_search tool | memory_search tool | Native tools + SKILL.md | SKILL.md |
| **Install** | Plugin marketplace | `install.sh` | `agy plugin install` | `dsh plugin add` | `openclaw plugins install --force` + hook permissions | `opencode plugin add` | `pi install` | Desktop marketplace |

[:octicons-arrow-right-24: Platform comparison](platforms/index.md){ .md-button }

---

## For Agent Developers

Build custom agent integrations with the memsearch CLI or Python API.

### Python API

```python
from memsearch import MemSearch

mem = MemSearch(paths=["./memory"])

await mem.index()                                      # index markdown files
results = await mem.search("Redis config", top_k=3)    # semantic search
print(results[0]["content"], results[0]["score"])       # content + similarity
```

[:octicons-arrow-right-24: Python API reference](python-api.md){ .md-button }

### CLI

```bash
memsearch search "how to configure Redis?" --top-k 5
memsearch expand <chunk_hash>              # full section context
memsearch index ./memory/                  # index markdown files
memsearch watch ./memory/                  # live sync
```

[:octicons-arrow-right-24: CLI reference](cli.md){ .md-button }

### Install

```bash
# Install the CLI (with ONNX embedding -- no API key needed)
uv tool install "memsearch[onnx]"

# Or with pip
pip install "memsearch[onnx]"
```

[:octicons-arrow-right-24: Getting Started](getting-started.md){ .md-button }
[:octicons-arrow-right-24: FAQ](faq.md){ .md-button }
[:octicons-arrow-right-24: Troubleshooting](troubleshooting.md){ .md-button }

---

## How It Works

```mermaid
graph LR
    subgraph "Source of Truth"
        MD["Markdown files<br/>.memsearch/memory/*.md"]
    end

    subgraph "Processing"
        SC[Scanner] --> CH[Chunker] --> EM[Embedder]
    end

    subgraph "Storage"
        MIL[(Milvus<br/>hybrid index)]
    end

    subgraph "Search"
        HS["Dense + BM25 + RRF"] --> RES[Top-K results]
    end

    MD --> SC
    EM --> MIL
    MIL --> HS

    style MD fill:#2a3a5c,stroke:#e0976b,color:#a8b2c1
    style MIL fill:#2a3a5c,stroke:#6ba3d6,color:#a8b2c1
```

**Markdown is the source of truth.** The vector store is just a derived index -- rebuildable anytime from the original `.md` files. Human-readable, `git`-friendly, zero vendor lock-in.

### Core Features

- **Hybrid search** -- dense vector + BM25 sparse + RRF reranking for best recall
- **Smart dedup** -- SHA-256 content hashing means unchanged content is never re-embedded
- **Live sync** -- file watcher auto-indexes on changes, deletes stale chunks
- **Memory compact** -- LLM-powered summarization compresses old memories
- **Three-layer progressive disclosure** -- search summaries, expand to full sections, drill into original transcripts
- **Cross-platform memory sharing** -- shared Milvus backend lets agents on different platforms access the same memories

[:octicons-arrow-right-24: Architecture](architecture.md){ .md-button } [:octicons-arrow-right-24: Design Philosophy](design-philosophy.md){ .md-button }

---

## Embedding Providers

| Provider | Install | Default Model |
|----------|---------|---------------|
| ONNX (plugin default) | `memsearch[onnx]` | `bge-m3-onnx-int8` (CPU, no API key) |
| OpenAI | `memsearch` (included) | `text-embedding-3-small` |
| Google | `memsearch[google]` | `gemini-embedding-001` |
| Voyage | `memsearch[voyage]` | `voyage-3-lite` |
| Jina | `memsearch[jina]` | `jina-embeddings-v4` |
| Mistral | `memsearch[mistral]` | `mistral-embed` |
| Ollama | `memsearch[ollama]` | `nomic-embed-text` |
| Local | `memsearch[local]` | `all-MiniLM-L6-v2` |

---

## Milvus Backend

| Mode | `milvus_uri` | Best for |
|------|-------------|----------|
| **Milvus Lite** (default) | `~/.memsearch/milvus.db` | Personal use, dev -- zero config |
| **Milvus Server** | `http://localhost:19530` | Multi-agent, team environments |
| **Zilliz Cloud** | `https://in03-xxx.zillizcloud.com` | Production, fully managed -- [free tier](https://cloud.zilliz.com/signup?utm_source=github&utm_medium=referral&utm_campaign=memsearch-docs) |

---

## License

MIT
