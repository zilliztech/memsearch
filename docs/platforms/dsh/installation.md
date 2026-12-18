# Install the DeepSeek Harness Plugin

## Prerequisites

- Python 3.10+
- Node.js 22.19 or newer, as required by DSH
- A DSH profile such as `web`, `tui`, or `headless`
- The `dsh` command available on `PATH`

## 1. Install MemSearch

The default ONNX embedding provider runs locally and does not require an API key:

```bash
uv tool install "memsearch[onnx]"
```

The embedding model downloads from Hugging Face the first time it is used and is cached afterward.

## 2. Add the Plugin to a DSH Profile

Install the published npm package into the profile you use:

```bash
dsh plugin --profile web add @zilliz/memsearch-dsh
```

Replace `web` with the profile you use, then restart it or start a new session.

### Native summary credentials

For default summaries with an API key saved on DSH's **Models** page, give
`headless` jobs access to saved keys. Add or update this top-level entry in
`~/.dsh/profiles/headless/cordis.patch.yml`, or ask `memory-config` to do it.

```yaml
- id: credentials
  name: '@deepseek-ai/dsh-credentials-local'
  disabled: false
```

If you set `DSH_HOME`, use `profiles/headless/cordis.patch.yml` under that
directory. Keys exported in DSH's launch environment are already available to
native summaries.

### Install from Source

Use a local checkout when developing the plugin:

```bash
git clone https://github.com/zilliztech/memsearch.git
cd memsearch/plugins/dsh
npm install --omit=peer
dsh plugin --profile web add /absolute/path/to/memsearch/plugins/dsh
```

The plugin is plain ESM with no build step. Restart the profile after changing the plugin source.

## 3. Verify the Installation

Complete a turn, then open today's file in the project's `.memsearch/memory/`
directory and check for a summary of what you discussed. If the entry reports
`MISSING_CREDENTIAL`, check the [native summary credentials](#native-summary-credentials).

You can also ask DSH to use the registered skill:

```text
Use memory-recall to search for our earlier database migration decision.
```

In a web profile, look for the compact **MemSearch** capsule above the composer. Expanding it shows skill candidates and the read-only `.memsearch` browser. To hide the dock, turn on **Settings → MemSearch → Hide the skill candidate dock** (or set `hideSkillDock: true` in the plugin config).

## Plugin Settings

The DSH profile settings control capture, recall hints, and summarization.

| Setting | Default | Purpose |
|---------|---------|---------|
| `hideSkillDock` | `false` | Hide the web skill-candidate dock above the composer (also available in Settings → MemSearch) |
| `captureEnabled` | `true` | Capture completed turns into the daily memory journal |
| `injectEnabled` | `true` | Remind the agent to use memory-recall before the first model step when memory exists |
| `summarizeEnabled` | `true` | Summarize turns before writing them |
| `summarizeMode` | `auto` | Use a configured API provider when present; otherwise use a one-shot DSH headless agent |

To override these settings, patch the `memsearch` row in the profile's `cordis.patch.yml`:

```yaml
- id: memsearch
  config:
    captureEnabled: true
    injectEnabled: true
    summarizeMode: auto
```

Embedding, Milvus, and provider settings continue to live in the shared MemSearch configuration. For example, to route DSH capture summarization through a configured provider:

```bash
memsearch config set llm.providers.openai.type openai
memsearch config set llm.providers.openai.model gpt-6-luna
memsearch config set llm.providers.openai.api_key env:OPENAI_API_KEY
memsearch config set plugins.dsh.summarize.provider openai
```

Leave `plugins.dsh.summarize.provider` unset to use the DSH headless-agent default. Setting a provider selects the direct `custom-llm` route. See [How It Works](how-it-works.md#summarization) for the backend behavior.

## Optional Maintenance

These background tasks are disabled by default:

```bash
memsearch config set plugins.dsh.project_review.enabled true
memsearch config set plugins.dsh.user_profile.enabled true
memsearch config set plugins.dsh.memory_to_skill.enabled true
```

They maintain `.memsearch/PROJECT.md`, `.memsearch/USER.md`, and `.memsearch/skill-candidates/`. Skill candidates remain inert until you choose to install one.

## Update

Update the package in the selected profile, then restart that profile:

```bash
dsh plugin --profile web update @zilliz/memsearch-dsh
```

## Uninstall

```bash
dsh plugin --profile web remove @zilliz/memsearch-dsh
```

Removing the plugin does not delete `.memsearch` markdown files or the Milvus index.

## Troubleshooting

- **No memory file appears:** confirm the plugin mounted in the DSH session log and that `captureEnabled` is still `true`.
- **The recall skill is missing:** restart the profile after installation and confirm `@zilliz/memsearch-dsh` is present in that profile.
- **A required command is missing:** make MemSearch and Python 3 available on the profile's `PATH`. `MEMSEARCH_CMD` and `MEMSEARCH_PYTHON` can select explicit executable paths. For native summaries, Desktop users can enable **Manage dsh Command… → Install**, or set `DSH_CLI` to the CLI entry. The bundled Windows `dsh.cmd` is supported. Quote paths containing spaces, then restart DSH so it inherits the updated environment.
- **Summarization reports an unavailable note:** inspect the reported dependency or execution error. Once the command starts, check the headless profile's model configuration or the configured `[plugins.dsh.summarize]` provider.
- **The web dock is absent:** the dock requires a web profile; capture, injection, and recall still work in TUI and headless profiles.
- **A Windows command stays running after printing its answer:** DSH waits for background indexing, enabled maintenance, and skill installation to finish or time out before normal process exit. Chat processing stays asynchronous.
- **First search cannot download the model:** pre-cache the ONNX model from an environment with access to Hugging Face, or configure another [embedding provider](../../home/configuration.md).
