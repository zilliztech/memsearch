# Development

## Install from source

For plugin development, install the Python core and plugin from the same checkout:

```bash
git clone https://github.com/zilliztech/memsearch.git
cd memsearch
uv tool install --force ".[onnx]"
agy plugin install ./plugins/antigravity
```

To test a feature branch, switch to that branch before running the two install
commands. Antigravity copies the plugin into its installation directory.
Re-run `agy plugin install` after changing plugin files and start a new
conversation. Reinstall the Python core after changing core code.

For project-local testing, copy the plugin directory into
`.agents/plugins/memsearch/` in an isolated project. Keep a single active copy
of the plugin in that project and use the matching source core.

## Validate changes

```bash
agy plugin validate --strict ./plugins/antigravity
```

The [manual acceptance procedure](https://github.com/zilliztech/memsearch/blob/main/tests/manual/antigravity.md)
covers native TUI writing, cross-session recall, transcript recovery, backend
failures, and background maintenance using isolated projects and configuration.

For regular installation, use the [PyPI and GitHub commands](installation.md#install).
