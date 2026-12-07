# Pi Plugin

MemSearch gives Pi persistent memory across sessions. It writes each completed turn into a dated Markdown journal, indexes it with Milvus, and exposes three tools for retrieval. Pi's own system prompt stays in charge: memory is injected as one extra section and never as a second personality.

Install the package and start a conversation:

```bash
pi install npm:@zilliz/memsearch-pi
```

When an assistant turn finishes, the extension summarizes it in the background and appends the note to `.memsearch/memory/YYYY-MM-DD.md`. On the next session, the injected hint tells Pi that memory exists; Pi then calls `memory_search`, `memory_get`, and `memory_transcript` to answer questions about earlier work.

The plugin ships the `memory-recall`, `memory-config`, and `memory-to-skill` skills. Summaries use Pi's active model by default; `plugins.pi.summarize.*` selects a different model or a memsearch-managed provider, and `plugins.pi.summarize.enabled = false` turns note-writing off. The prompt comes from the shared `[prompts] summarize` template.

Continue with [installation](installation.md), [how capture works](how-it-works.md), or the [memory tools](memory-tools.md).

## Requirements

| Requirement | Detail |
|---|---|
| Pi | `@earendil-works/pi-coding-agent` 1.7 or newer |
| Node.js | 22.18 or newer (the extensions are loaded with type stripping) |
| memsearch CLI | 0.4.28 or newer (the release that teaches `memsearch transcript` the Pi session format) on `PATH`, or installable through `uvx`; the plugin never installs it for you |
| Python | Only for the optional background maintenance pass |

The plugin detects the CLI at session start. If it is missing, the hint says so instead of advertising tools that cannot run, and capture is skipped.
