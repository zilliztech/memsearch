# MemSearch Kimi Capture

A self-contained Kimi plugin that saves durable, Kimi-authored conversation summaries into the shared MemSearch Markdown store and indexes them through the existing MemSearch CLI.

The main Kimi agent decides what is worth remembering and writes the summary. The bundled Python program does not parse transcripts or call a language model; it only validates, deduplicates, appends, and indexes that summary.

```text
Kimi main agent ── summary JSON ──> kimi_capture.py ──> .memsearch/memory/YYYY-MM-DD.md
                                                            │
                                                            └──> memsearch index ──> existing collection
```

## Prerequisites

- A Kimi client that supports local `kimi.plugin.json` plugins, session-start skills, and `systemPromptPath`.
- Python 3.10+.
- The `memsearch` CLI on `PATH` or in `~/.local/bin`.
- macOS or Linux. The capture program uses POSIX `fcntl` locks; Windows is not supported by this version.

Install MemSearch with local ONNX embeddings if that is the desired existing configuration:

```bash
uv tool install "memsearch[onnx]"
```

The plugin does not select, download, or reconfigure an embedding model. Embedding and Milvus behavior remains whatever the existing MemSearch CLI configuration specifies. With local ONNX and local Milvus, embedding and indexing stay on the local machine; a remote Milvus configuration remains remote.

## Install

Install the `plugins/kimi` directory as a local plugin using the Kimi client's local-plugin installation flow, then start a new session. The exact registration and installation interface depends on the Kimi client version.

The plugin directory is self-contained. Do not copy its script into the project workspace or replace it with a hard-coded path. At session start, Kimi loads the bundled skill and resolves `../../scripts/kimi_capture.py` from the skill's actual directory.

## Capture behavior

Before finishing a turn, Kimi decides whether the conversation produced durable information. Examples include explicit preferences, project conventions, decisions and rationale, verified progress, technical configuration, and unresolved next steps. Trivial exchanges and transient tool output are skipped.

For a worthwhile turn, Kimi writes 2–6 bullet points and sends them as JSON to the capture script. No external summarization provider is used. If the user explicitly asks to remember something, Kimi captures the requested durable content.

Memory is appended to the current Git root's `.memsearch/memory/`, or to the supplied project directory when it is not in a Git worktree. The collection name follows the existing project-path derivation used by the other MemSearch plugins.

### Deduplication

Entries are identified by `session_id` and `turn_id`. Stable host identifiers can be supplied in the input JSON. Otherwise the script uses a daily Kimi session identifier and derives the turn identifier from the summary hash. Identical summaries in that default session are therefore stored once.

A duplicate result is successful and is not appended again. Concurrent writers are serialized with a POSIX file lock, and each journal entry is appended with one `O_APPEND` write.

### Index failures

Indexing uses a separate lock and retries only recognized lock conflicts, up to three attempts with backoff. It never kills a process or resets an index.

If the Markdown append succeeds but indexing fails, the command returns `index_pending:true`. The journal entry is retained; retrying the same capture returns a duplicate instead of appending another copy. A later successful MemSearch index run can index the retained file.

## Recall and other agents

Search the current project without installing another host plugin:

```bash
python3 plugins/kimi/scripts/kimi_capture.py --project-dir "$PWD" --search "project decision"
```

Search uses the same CLI configuration and project collection fallback as capture, restricted to the project memory directory. Existing Markdown must be indexed first. Keep one capture mechanism active per host. A second plugin with a working Stop hook may duplicate summaries. For diagnostics, inspect only non-sensitive fields such as `memsearch config get embedding.provider`. Never paste raw configuration or credentials into a conversation.

The package has no hooks or MCP server and does not read host transcript files. It does not modify the original MemSearch plugin, DSH, Codex, or any other agent. Existing plugins retain their own summary providers and behavior.

## Input and credential limits

The script accepts at most 20,000 input characters, 12,000 summary characters, and 10 bullet points. It rejects empty summaries and common credential-shaped content. These checks are a safeguard, not a guarantee that every possible secret format will be recognized; Kimi must omit sensitive values before capture.

Use `--no-index` to append without invoking the CLI, primarily for tests. `--collection` can override the derived collection for an isolated test or an explicitly managed deployment.

## Development

From the repository root:

```bash
uv run python -m pytest tests/test_kimi_capture.py -q
uv run ruff check plugins/kimi/ tests/test_kimi_capture.py
uv run ruff format --check plugins/kimi/ tests/test_kimi_capture.py
```

The tests use temporary directories and mocked indexing where appropriate. They do not require an embedding model, a language-model API key, or a running Kimi host. A final installation should still be checked in the intended Kimi client to verify session-start skill loading and end-to-end host integration.
