# GitHub Copilot CLI

The plugin captures completed turns and gives Copilot a `memory-recall` skill to
search notes from the current project, including notes written by other memsearch
plugins. It does not change Copilot's built-in `/memory` settings.

## Install

You need Git, Node.js 20+, a Copilot CLI with plugin and `agentStop` hook support
(tested with 1.0.92), and the `memsearch` executable on `PATH`.

```shell
uv tool install "memsearch[onnx]"
copilot plugin marketplace add juliend2/memsearch
copilot plugin install memsearch@memsearch-copilot
copilot plugin list
```

Open a **new** Copilot CLI session in your project. For local development, run
`copilot --plugin-dir <absolute-path-to-plugins/copilot-cli>` instead of installing.

## Capture and recall

1. Complete a turn, for example: “We chose SQLite for the offline cache because it works without a service.”
2. Look for a Markdown note under `.memsearch/memory/copilot/YYYY-MM-DD/`.
3. In a new session in that project, ask “Why did we choose SQLite? Use the memory-recall skill.” Copilot can search notes, expand matches, and cite the source. It can read the original spoken exchange if the local Copilot transcript still exists.

Capture copies up to 1,000 characters of the user message and 3,000 of the
final assistant reply. It does not call another model, run embeddings, or copy
tool arguments, tool results, reasoning fields, or attachments. A turn is
published to its own file so concurrent sessions and duplicate hook deliveries
don't overwrite an existing note.

Copilot can deliver its Stop hook before it flushes the reply to its event log.
In that case a short-lived worker waits for that specific turn. If capture
fails, check `.memsearch/.copilot-capture.log`.

Search first indexes the Markdown memory directory, then queries the project's
Milvus collection. There is no background watcher. Local ONNX embeddings are
the default; the first search may download the model. If you've configured an
embedding provider or a Milvus server, recall uses those settings, which may
send note text to the configured backend. Capture still works if indexing is
unavailable.

## Scope and privacy

The default workspace is the Git checkout root (including a linked worktree),
or the session working directory outside Git. Set `MEMSEARCH_DIR` before starting
Copilot to use a different memory root; relative values resolve from the project
root. An explicit `milvus.collection` in memsearch configuration takes precedence
over the derived collection name.

Notes are **plain text**, not redacted, and include a local transcript path.
Ignore `.memsearch/` in Git if you don't intend to publish the notes. Set
`MEMSEARCH_DISABLE=1` before launching a sensitive session to disable capture
and recall. `copilot plugin uninstall memsearch` removes the plugin, not your
notes or the derived index.

If captures are missing, check `/env` for the plugin hooks and `memory-recall`
skill, confirm `node` is on `PATH`, and verify the memory directory is writable
and on a filesystem that supports hard links. If recall fails, check that
`memsearch --version` works in the shell that launched Copilot. The Markdown
remains readable without either Milvus or the original transcript.
