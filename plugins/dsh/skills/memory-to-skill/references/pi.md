# Pi platform reference (memory-to-skill)

## Config key prefix

`plugins.pi.memory_to_skill.*`

## Install paths

Pi discovers skills from the Agent Skills locations `~/.agents/skills/` and
`.agents/skills/` (project skills are discovered from the working directory up to
the repository root), plus anything listed in the `skills` resource array of Pi
settings and the `skills/` directory of an installed Pi package. Claude Code's
`.claude/skills/` is **not** read by Pi; OpenClaw's `.openclaw/skills/` is not
read either.

Recommended targets:

- `.agents/skills` — **project-local (recommended)**: a skill from this project's memory is usually most relevant here.
- `~/.agents/skills` — global: available across all your projects.
- a custom path, or several (one skill can be installed to multiple dirs).

Install to multiple paths to cover several agents. Pi's `pi install` packages
carry their own `skills/`; that directory belongs to the package and is not an
installation target for distilled candidates.

## Native distillation and L3 evidence

Native distillation runs as a one-shot child process
(`pi -p --no-session --no-tools --no-skills --no-context-files` with
`MEMSEARCH_DISABLE=1`), so it has no tools to verify exact commands itself. It
uses `plugins.pi.memory_to_skill.model` when set, otherwise Pi's configured
default model.

L3 verification instead happens in the agent: `memsearch transcript
<pi-session.jsonl> --turn <id>` reads Pi sessions directly (Pi JSONL support is
in core, not plugin-local). The shared prompt allows general candidates when
original evidence is unavailable; never fabricate exact commands or claim L3
verification from a journal summary.
