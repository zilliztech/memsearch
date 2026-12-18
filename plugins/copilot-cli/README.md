# GitHub Copilot CLI plugin

Save completed Copilot CLI turns as Markdown and search them alongside notes from other memsearch plugins.

With Node.js 20+ and a recent [GitHub Copilot CLI](https://docs.github.com/copilot/how-tos/copilot-cli) on `PATH`:

```shell
uv tool install "memsearch[onnx]"
copilot plugin marketplace add juliend2/memsearch
copilot plugin install memsearch@memsearch-copilot
```

Start a new Copilot session in your project. After a turn completes, look in
`.memsearch/memory/copilot/`. In a later session, ask “What did we decide about
the cache? Use the memory-recall skill.”

The hook saves excerpts, not generated summaries. They can contain sensitive
text: ignore `.memsearch/` in Git or point `MEMSEARCH_DIR` outside the checkout.
See the [installation, privacy and troubleshooting guide](https://github.com/juliend2/memsearch/blob/main/docs/platforms/copilot-cli.md).
