# Pi Plugin Troubleshooting

## The extension does not load

Check the package list first:

```bash
pi list
```

If `@zilliz/memsearch-pi` is missing, install it (`pi install npm:@zilliz/memsearch-pi`) and run `/reload`. If it is listed but silent, look for these environment variables in the shell that started Pi:

- `MEMSEARCH_DISABLE=1` — the extension returns before registering anything.
- `MEMSEARCH_NO_WATCH=1` — the same early return; used to keep nested Pi processes inert.

Unset both and restart. When the plugin runs from a checkout rather than an npm package, `resources_discover` points Pi at `plugins/pi/skills/`; from a package install, the `pi.skills` field does.

## `memsearch` CLI not found

The injected block says `[memsearch] Memory unavailable: the memsearch CLI was not found.` and the tools return the install hint.

```bash
uv tool install "memsearch[onnx]"
memsearch config list
```

The extension also tries `uvx --from "memsearch[onnx]" memsearch` when `uvx` is on `PATH`. If your CLI lives in a version-manager shim that Pi cannot see, add its directory to `PATH` before launching Pi. For the background maintenance pass only, `MEMSEARCH_PI_BIN` pins an absolute invocation. Use `/memsearch:status` in Pi to inspect the effective collection; use `/memsearch:index` to rebuild the index.

## Nothing is captured

Capture requires a finished turn: the assistant's last message must end with a normal stop. Aborted runs (`esc`), errored turns, and turns whose only user message was an injected memory block are skipped on purpose.

Check in order:

1. `/memsearch:status` — the collection in use, the memory directory, and the last capture time.
2. The journal file `.memsearch/memory/YYYY-MM-DD.md` — a new `### HH:MM` block appears after each captured turn.
3. `plugins.pi.capture.enabled` — set it to `false` only when you want capture off.
4. `plugins.pi.summarize.enabled` — `false` means no model call and no note; turn it back on to write summaries again.
5. Write permissions on `.memsearch/memory/`. The append takes a lock in `.memsearch/.pi-capture.lock`; a stale lock is broken automatically after 30 seconds.

Turns missed while Pi was killed are picked up on the next `session_start`: the plugin queues the newest `plugins.pi.capture.recover_turns` completed turns that have no note yet, without blocking the session. It writes one note per turn and skips anything whose anchor already exists.

## Summaries look like `- User asked: …`

That is the deterministic fallback, and it means every summarizer failed: no managed provider, `modelRegistry.complete()` errored or timed out (60 s), and the `pi -p` subprocess failed too. The turn is still saved, so nothing is lost.

Pin a working model to fix it:

```bash
memsearch config set plugins.pi.summarize.model anthropic/claude-haiku
```

The plugin logs capture problems to `~/.memsearch/logs/pi-YYYY-MM-DD.log` — including a `[prompts] summarize` template that is empty or unreadable, which is replaced by the bundled template rather than failing the capture.

## Search returns nothing right after a turn

Indexing is debounced by 500 ms and single-flight. If the collection was just created, the first embedding download (ONNX bge-m3) can take a minute. Run `/memsearch:index` to force a pass, then retry the search.

With Milvus Lite, the plugin indexes in-process and deliberately does not start `memsearch watch` — a second process would contend for the database lock. With a remote Milvus URI it does start the watcher; `/memsearch:status` shows whether it is running.

## `memory_transcript` says the request is outside the checkout

Transcript reads are restricted to the project root and Pi's session store (`~/.pi/agent/sessions` by default). An anchor that points elsewhere — for example a session file copied into another directory — is rejected rather than read:

> Memory request is outside this plugin's project checkout/workspace.

Move the session file into the project, or re-run the search from the checkout it belongs to.

## Two projects seem to share memories

Each project gets its own collection derived from the git root (`ms_<name>_<hash>`), so a shared collection means the two directories resolve to the same root. Confirm with `/memsearch:status` in both projects; if the collection names match, `git rev-parse --show-toplevel` matched too — usually because one checkout sits inside the other.

An explicit `[milvus] collection` in a config file also applies to every project it can see, because the plugin passes the derived name as `--default-collection` rather than forcing it. That is intentional: a deliberate collection wins, while `/memsearch:status` still prints the derived name so the override is visible. Remove the key to go back to per-project collections.

## Pi version incompatibility

The package declares `@earendil-works/pi-coding-agent >=1.7.0 <2`. On an older host the extension may fail to register tools or events. Update Pi, or pin the plugin version that matches your host.

## Windows

The plugin uses `bash` for collection derivation when available and falls back to a Node implementation (`ms_<slug>_<sha8>`) otherwise. If a collection name looks wrong on Windows, run the derivation script directly and compare:

```bash
bash plugins/pi/scripts/derive-collection.sh .
```

This repository-relative command is for plugin development from a source
checkout. It is not available after installing `npm:@zilliz/memsearch-pi`.
