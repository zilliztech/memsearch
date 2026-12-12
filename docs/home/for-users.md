# For Agent Users

Pick your platform, install the plugin, and you're done. memsearch captures conversations, indexes them, and recalls relevant context — all automatically.

## What can you use it for?

- **Resume debugging threads** — ask how a similar Redis, Docker, database, or deployment issue was fixed last time.
- **Recover decision rationale** — find why the project chose one architecture, library, migration path, or API design over another.
- **Trace feature history** — understand how a feature evolved across sessions, including the files changed and tradeoffs discussed.
- **Do code archaeology** — ask when and why a module, config, or workflow was changed before touching it again.
- **Find the right session to resume** — ask which previous conversation covered a topic, recover the relevant context, and continue from there.
- **Carry context across agents** — keep your agents working from the same project memory.

## Choose Your Platform

| Platform | Install | Maturity |
|----------|---------|----------|
| [**Claude Code**](../platforms/claude-code/index.md) | Marketplace or `--plugin-dir` | Most mature |
| [**Codex**](../platforms/codex/index.md) | `bash install.sh` | Stable |
| [**Antigravity**](../platforms/antigravity/index.md) | PyPI + GitHub URL | New |
| [**DeepSeek Harness**](../platforms/dsh/index.md) | `dsh plugin --profile <name> add @zilliz/memsearch-dsh` · [Models page key setup](../platforms/dsh/installation.md#native-summary-credentials) | Stable |
| [**OpenClaw**](../platforms/openclaw/index.md) | `openclaw plugins install --force` + hook permissions | Stable |
| [**OpenCode**](../platforms/opencode/index.md) | `opencode plugin add @zilliz/memsearch-opencode` | Stable |
| [**WorkBuddy**](../platforms/workbuddy.md) | Desktop marketplace + named API provider | New |

## What Happens Automatically

Once installed, the plugin handles everything:

| When | What |
|------|------|
| **Session starts** | Recent memories injected as context |
| **Each turn ends** | Conversation summarized and saved to daily `.md` |
| **You ask about history** | Agent searches memory via built-in tools/skill |

## How Recall Works (3 Layers)

Plugins use **progressive disclosure** — the agent decides how deep to go:

1. **L1 (search)** — find relevant chunks via semantic + keyword hybrid search
2. **L2 (expand)** — get full markdown sections around a match
3. **L3 (transcript)** — drill into the original conversation for exact dialogue

Simple questions stop at L1. Complex questions go deeper.

## Platform Details

Each platform adapts the same architecture to its own plugin system:

- **Claude Code**: [Full guide →](../platforms/claude-code/index.md)
- **Codex**: [Full guide →](../platforms/codex/index.md)
- **Antigravity**: [Full guide →](../platforms/antigravity/index.md)
- **DeepSeek Harness**: [Full guide →](../platforms/dsh/index.md)
- **OpenClaw**: [Full guide →](../platforms/openclaw/index.md)
- **OpenCode**: [Full guide →](../platforms/opencode/index.md)
- **WorkBuddy**: [Full guide →](../platforms/workbuddy.md)

See the [Platform Comparison](../platforms/index.md) for a detailed feature matrix.

## Next Steps

- **Want the fastest shared setup path?** → [Getting Started](../getting-started.md)
- **Already picked Claude Code?** → [Claude Code Plugin](../platforms/claude-code/index.md)
- **Already picked OpenClaw?** → [OpenClaw Plugin](../platforms/openclaw/index.md)
- **Already picked OpenCode?** → [OpenCode Plugin](../platforms/opencode/index.md)
- **Already picked Codex CLI?** → [Codex CLI Plugin](../platforms/codex/index.md)
