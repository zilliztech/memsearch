# Installing the Pi Plugin

The plugin is distributed as an npm package that Pi loads as a package: one extension, one skill directory, and one prompt directory.

## Install from npm

```bash
pi install npm:@zilliz/memsearch-pi
```

`pi list` shows the package; `pi remove npm:@zilliz/memsearch-pi` removes it. Personal installs land in `~/.pi/agent/settings.json`; add `--local` to write `.pi/settings.json` for one project instead.

To try it for a single run without changing settings:

```bash
pi -e npm:@zilliz/memsearch-pi
```

## Install from a checkout

Useful while developing the plugin itself:

```bash
git clone https://github.com/zilliztech/memsearch
pi install ./memsearch/plugins/pi
```

A local path is loaded in place, so edits under `plugins/pi/` take effect on the next `/reload`.

!!! warning "Project-local installs need an approved project"
    `pi install ./memsearch/plugins/pi --local` writes `.pi/settings.json`, and Pi only loads project-local packages from a **trusted** project. In an untrusted checkout the extension is skipped silently — no capture, no tools. Either accept the trust prompt in the TUI, start with `pi --approve`, or install without `--local` (global, always loaded).

## Install the CLI

The plugin shells out to `memsearch`; it does not bundle the Python CLI.

```bash
uv tool install "memsearch[onnx]"
# or, without a global install:
#   the plugin falls back to `uvx --from "memsearch[onnx]" memsearch` when uv is present
```

`uv tool install memsearch` (without the `onnx` extra) works too, as long as the embedding provider implied by your configuration is installed.

Verify the CLI and the resolved settings:

```bash
memsearch --version   # needs 0.4.28 or newer (the release that teaches `memsearch transcript` the Pi session dialect)
memsearch config list
```

Use `/memsearch:status` inside Pi to see the plugin's effective collection and whether it differs from the derived per-project name. The plugin passes that derived name as a default on every CLI call; an explicit `[milvus] collection` in your config file still wins.

The first session creates `.memsearch/` in the project (SQLite Milvus Lite database, index state) and `.memsearch/memory/` for the journals.

## Configure the summarizer

By default the plugin summarizes with Pi's active model, so no API key is needed. Override per project or globally:

```bash
# Use a smaller, cheaper model for summaries
memsearch config set plugins.pi.summarize.model anthropic/claude-haiku

# Or route summaries through a memsearch-managed provider
memsearch config set plugins.pi.summarize.provider my-provider

# Stop writing notes entirely (no model call, no journal entry)
memsearch config set plugins.pi.summarize.enabled false
```

`native` (the default) means "ask Pi". A provider name must exist under `[llm.providers.<name>]`. Failure at any step degrades to a deterministic summary rather than losing the turn.

To change the summarization instructions, point the shared template key at a file — the same setting every other agent plugin uses:

```toml
[prompts]
summarize = "~/.memsearch/summarize.txt"
```

The plugin renders `{{AGENT_NAME}}` as `Pi` and falls back to the bundled template when the path is unset, empty, or unreadable.

`plugins.pi` settings are read once per session. After editing a config file, restart Pi or `/reload` the extension; a running session keeps the settings it started with.

`summarize.*` and `[prompts] summarize` are understood by older CLI builds too. `memory_dir`, `capture.*` and `index.*` are newer: a memsearch release that predates them drops the keys when it serializes the config, so the extension falls back to the defaults above (`MEMSEARCH_PI_MEMORY_DIR` still works). `memsearch config list --default-collection <derived>` shows what the CLI actually resolved.

## Choose the embedding model

The plugin passes `--provider onnx` unless one of your config files names an embedding provider (`[embedding] provider = ...`, `embedding.provider = ...`, or an inline `embedding = { provider = ... }`). A config file that only sets `[milvus]`, `[plugins.*]` or similar is **not** treated as a provider choice, so those users still get local ONNX bge-m3 instead of silently falling back to OpenAI. The moment you do name a provider, your choice wins.

## Storage and privacy

Journals are plain Markdown in the project checkout, so they can be reviewed, committed, or deleted with normal tooling. The index lives in `.memsearch/` next to them and is rebuildable:

```bash
/memsearch:index
```

When developing from a source checkout, the collection helper is also available
as `bash plugins/pi/scripts/derive-collection.sh "$PWD"`; npm installations do
not include that repository-relative path.

Set `plugins.pi.memory_dir` (or `MEMSEARCH_PI_MEMORY_DIR`) to move the journals somewhere else, for example a directory you keep out of git.

## Managed memory (`~/.memsearch/`)

If `~/.memsearch/` exists, memsearch already manages memory for this machine. The Pi plugin follows the same layout and stays a plugin: it adds skills, hooks, and tools without taking over configuration. Maintenance passes (`user_profile`, `project_review`, skill mining) remain opt-in through `plugins.pi.*`, exactly like the other integrations.
