# Pi platform reference

## Plugin version & update

The Pi extension is the npm package `@zilliz/memsearch-pi`; latest published
version comes from `npm view @zilliz/memsearch-pi version dist-tags --json`, the
source version is `plugins/pi/package.json`. Check the installed version with
`pi list`, update with `pi update --extensions` (the package's `CHANGELOG.md`
entry for the new version is shown after the update), and remove with
`pi remove @zilliz/memsearch-pi`.

The extension declares `peerDependencies` on `@earendil-works/pi-coding-agent`
(`>=1.7.0 <2`). A host outside that range is a supported-range mismatch: check
`pi --version` before diagnosing capture/injection problems, and upgrade Pi
instead of editing the extension.

Captured memory lives as markdown under `.memsearch/memory/` (override with
`plugins.pi.memory_dir`), the same layout as the other plugins.

Docs: https://zilliztech.github.io/memsearch/platforms/pi/installation/

## Transcript recall (L3)

Pi sessions are JSONL trees under `~/.pi/agent/sessions/--<path>--/`. MemSearch
captures the `<!-- session:<id> turn:<entry id> ... -->` anchor, and
`memsearch transcript <session.jsonl> --turn <id>` reads it directly. Pi logs
share the OpenClaw message shape, so the same reader handles both — including
Pi's `arguments` field on tool calls and its separate `toolResult` messages. The
file is read in order, so an anchor written before a rewind still resolves to
its own turn rather than to the live branch. `turn:` anchors use the first 8
characters of the Pi entry id, so prefix matching works.

If L3 fails, check that the session file still exists under the Pi session
directory and that the anchor's `turn:` id appears in it. Do not edit
Pi session JSONL or rewrite anchors as a fallback; report L3 as unavailable and
keep search/expand.

## Plugin keys

```toml
[plugins.pi.summarize]
enabled = true
provider = "native"   # native = in-process, uses the current Pi session model
model = ""            # empty = current session model; set a cheaper model to cut cost
max_input_chars = 8000

[plugins.pi.project_review]
enabled = false
provider = "native"
model = ""
min_interval_hours = 24
input_dir = ".memsearch/memory"
output_file = ".memsearch/PROJECT.md"

[plugins.pi.user_profile]
enabled = false
provider = "native"
model = ""
min_interval_hours = 24
input_dir = ".memsearch/memory"
output_file = ".memsearch/USER.md"

[plugins.pi.memory_to_skill]
enabled = false
min_occurrences = 3
paths = []

[plugins.pi]
memory_dir = ".memsearch/memory"
context_injection = true
capture.enabled = true
capture.recover_turns = 3
index.debounce_ms = 500
index.min_interval_ms = 0
```

## Native model defaults

- Native summarize runs in-process via `ctx.modelRegistry.complete`, i.e. it
  spends the user's **current session model** quota — unlike Claude Code
  (dedicated `haiku`) or OpenCode (falls back to its title agent). Set
  `plugins.pi.summarize.model` to a cheaper model when cost matters.
- With `provider` set to a real provider name, summarization instead goes through
  `memsearch summarize --plugin pi`, billed through `[llm.providers.*]` and fully
  decoupled from the session model.
- Native maintenance has the runner spawn its own one-shot
  `pi -p --no-session --no-tools --no-skills --no-context-files` child. There is
  no bridge back to the running extension, so maintenance cannot borrow the
  session, and `plugins.pi.<task>.model` (or Pi's own default) decides the model.
- Other providers retain the shared API-provider configuration, endpoints,
  environment-key references, model overrides, and prompts.

## Restart guidance

Extensions are loaded per Pi process: start a new session (or `/reload`) after
changing extension code or installing/updating the package. TOML changes such as
`[plugins.pi.summarize]` and `[prompts] summarize` are read when the extension
loads, so restart Pi or run `/reload` after changing them. Capture is triggered
on `agent_settled`, and indexing runs after each write, so a brand-new memory is
searchable within the same session. Check `.memsearch/memory/` for the journal
and `memsearch stats` for the index when capture looks silent.
