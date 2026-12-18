import test from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { detectDshCmd, summarizeTurn, apply, resolveSummarizeMode, renderTurn, captureExists, writeCapture, memsearchDirFor, listSkillCandidates, resolveSkillInstallTarget, sanitizeSurrogates, registerSkillReviewRoutes, backupMemoryFile } from '../index.js'

async function withInjectionFixture(searchResults, assertion, oldCore = false, searchError = '', configs = {}, scenario = {}) {
  const root = fs.mkdtempSync(`${os.tmpdir()}/memsearch-inject-`)
  const projectDir = `${root}/project`
  const memoryDir = `${root}/state/memory`
  const fakeBin = `${root}/bin`
  const resultFile = `${root}/search-result.json`
  const callLog = `${root}/memsearch-calls.txt`
  fs.mkdirSync(projectDir, { recursive: true })
  fs.mkdirSync(memoryDir, { recursive: true })
  fs.mkdirSync(fakeBin, { recursive: true })
  const home = `${root}/home`
  fs.mkdirSync(home, { recursive: true })
  if (configs.global !== undefined) {
    fs.mkdirSync(`${home}/.memsearch`, { recursive: true })
    fs.writeFileSync(`${home}/.memsearch/config.toml`, configs.global)
  }
  if (configs.project !== undefined) fs.writeFileSync(`${projectDir}/.memsearch.toml`, configs.project)
  if (scenario.hasMemory !== false) fs.writeFileSync(`${memoryDir}/2026-09-07.md`, '# Test memory\n', 'utf-8')
  fs.writeFileSync(resultFile, JSON.stringify(searchResults), 'utf-8')
  fs.writeFileSync(
    `${fakeBin}/memsearch`,
    '#!/bin/sh\n' +
      'printf "%s\\n" "$*" >> "$MEMSEARCH_TEST_CALL_LOG"\n' +
      'if [ "$MEMSEARCH_TEST_OLD_CORE" = "1" ] && echo " $* " | grep -q " --default-collection "; then\n' +
      '  echo "Error: No such option: --default-collection" >&2\n' +
      '  exit 2\n' +
      'fi\n' +
      'if [ "$1" = "config" ]; then exit 0; fi\n' +
      'if [ "$1" = "search" ]; then\n' +
      '  if [ -n "$MEMSEARCH_TEST_SEARCH_ERROR" ]; then echo "$MEMSEARCH_TEST_SEARCH_ERROR" >&2; exit 1; fi\n' +
      '  cat "$MEMSEARCH_TEST_RESULT"\n' +
      '  exit 0\n' +
      'fi\n' +
      'exit 0\n',
    'utf-8',
  )
  fs.chmodSync(`${fakeBin}/memsearch`, 0o755)
  fs.writeFileSync(
    `${fakeBin}/bash`,
    '#!/bin/sh\n' +
      'PATH="$MEMSEARCH_TEST_PATH"\n' +
      'export PATH\n' +
      'BASH_ENV=/dev/null\n' +
      'export BASH_ENV\n' +
      'exec /usr/bin/bash --noprofile --norc "$@"\n',
    'utf-8',
  )
  fs.chmodSync(`${fakeBin}/bash`, 0o755)

  try {
    const childSource = `
      const { apply } = await import(process.env.MEMSEARCH_PLUGIN_URL)
      const listeners = {}
      const registeredSkills = []
      const providers = []
      const warnings = []
      const ctx = {
        logger: { warn: (message) => warnings.push(message), debug: () => {} },
        skills: { register: (skill) => registeredSkills.push(skill), registerProvider: create => providers.push(create()) },
        on: (name, listener) => { listeners[name] = listener },
      }
      const scenario = JSON.parse(process.env.MEMSEARCH_TEST_SCENARIO)
      apply(ctx, { captureEnabled: false, ...scenario.config })
      for (const provider of providers) {
        for (const candidate of await provider.list({ cwd: process.env.MEMSEARCH_TEST_PROJECT })) {
          registeredSkills.push(await provider.get(candidate, { cwd: process.env.MEMSEARCH_TEST_PROJECT }))
        }
      }
      const decision = {
        kind: scenario.kind || 'enter',
        metadata: { preserved: true },
        messages: [{ role: 'user', content: [{ type: 'text', text: scenario.question || 'What did we decide about the release?' }] }],
      }
      let result = null
      let error = ''
      try {
        result = await listeners['agent/pre-step'](
          { agent: { session: { header: { cwd: process.env.MEMSEARCH_TEST_PROJECT } } }, turn: 1, step: scenario.step || 1, signal: { aborted: !!scenario.aborted } },
          async () => decision,
        )
      } catch (caught) {
        error = caught.message
      }
      process.stdout.write(JSON.stringify({
        unchanged: result === decision,
        result,
        error,
        warnings,
        registeredSkillNames: registeredSkills.map((skill) => skill.name),
        recallSkill: registeredSkills.find((skill) => skill.name === 'memory-recall')?.content,
      }))
    `
    const stdout = execFileSync(process.execPath, ['--input-type=module', '--eval', childSource], {
      encoding: 'utf-8',
      cwd: projectDir,
      env: {
        ...process.env,
        HOME: home,
        PATH: `${fakeBin}:${process.env.PATH}`,
        BASH_ENV: '/dev/null',
        MEMSEARCH_DIR: `${root}/state`,
        MEMSEARCH_PLUGIN_URL: new URL('../index.js', import.meta.url).href,
        MEMSEARCH_TEST_CALL_LOG: callLog,
        MEMSEARCH_TEST_PATH: `${fakeBin}:/usr/bin:/bin`,
        MEMSEARCH_TEST_PROJECT: projectDir,
        MEMSEARCH_TEST_RESULT: resultFile,
        MEMSEARCH_TEST_OLD_CORE: oldCore ? '1' : '0',
        MEMSEARCH_TEST_SEARCH_ERROR: searchError,
        MEMSEARCH_TEST_SCENARIO: JSON.stringify(scenario),
      },
    })
    await assertion({ ...JSON.parse(stdout), callLog, home, projectDir, fakeBin, resultFile })
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
}

for (const [name, configs, useOnnx] of [
  ['no configuration', {}, true],
  ['existing global provider', { global: '[embedding]\nprovider = "ollama"\nmodel = "nomic-embed-text"\n' }, false],
  ['existing empty global configuration', { global: '' }, false],
  ['existing project configuration', { project: '[milvus]\ncollection = "existing_index"\n' }, false],
]) {
  test(`embedding defaults: ${name} applies consistently without changing configuration`, async () => {
    await withInjectionFixture([], async ({ callLog, home, projectDir }) => {
      const calls = fs.readFileSync(callLog, 'utf-8').trim().split('\n')
      const embeddingCalls = calls.filter((call) => /^(search|index) /.test(call))
      assert.equal(embeddingCalls.filter((call) => call.startsWith('search ')).length, 0)
      assert.ok(embeddingCalls.some((call) => call.startsWith('index ')), 'startup index must run')
      for (const call of embeddingCalls) {
        assert.equal(/ --provider onnx(?: |$)/.test(call), useOnnx, call)
        assert.ok(!call.includes('--force'), call)
      }
      assert.ok(!calls.some((call) => call.startsWith('config set ')))
      for (const [file, expected] of [
        [`${home}/.memsearch/config.toml`, configs.global],
        [`${projectDir}/.memsearch.toml`, configs.project],
      ]) {
        if (expected === undefined) assert.equal(fs.existsSync(file), false)
        else assert.equal(fs.readFileSync(file, 'utf-8'), expected)
      }
    }, false, '', configs)
  })
}

test('detectDshCmd: prefers dsh on PATH as a plain argv', () => {
  // Exercise PATH lookup without an explicit override.
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  try {
    delete process.env.DSH_CLI
    process.env.PATH = '/usr/bin:/bin'
    const cmd = detectDshCmd()
    assert.ok(cmd === null || (Array.isArray(cmd) && cmd.length >= 1), `expected null or argv, got ${JSON.stringify(cmd)}`)
  } finally {
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('detectDshCmd: DSH_CLI interpreter invocation returns argv array', () => {
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  try {
    delete process.env.PATH
    process.env.DSH_CLI = 'node /opt/dsh/bin.js'
    const cmd = detectDshCmd()
    assert.deepEqual(cmd, ['node', '/opt/dsh/bin.js'])
  } finally {
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('detectDshCmd: DSH_CLI with trailing spaces is trimmed', () => {
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  try {
    delete process.env.PATH
    process.env.DSH_CLI = 'dsh   '
    const cmd = detectDshCmd()
    assert.deepEqual(cmd, ['dsh'])
  } finally {
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('summarizeTurn: explicit custom-llm mode reports its missing dependency', async () => {
  const previous = process.env.MEMSEARCH_PYTHON
  try {
    process.env.MEMSEARCH_PYTHON = '/definitely/not/a/python'
    await assert.rejects(summarizeTurn({}, { summarizeMode: 'custom-llm' }, 'hello', process.cwd()), /Python 3 not found/)
  } finally {
    if (previous === undefined) delete process.env.MEMSEARCH_PYTHON
    else process.env.MEMSEARCH_PYTHON = previous
  }
})

test('resolveSummarizeMode: explicit custom-llm pins the backend', () => {
  const r = resolveSummarizeMode('unused-cmd', { summarizeMode: 'custom-llm', summarizeProvider: 'p', summarizeModel: 'm' }, {})
  assert.deepEqual(r, { mode: 'custom-llm', provider: 'p', model: 'm' })
})

test('resolveSummarizeMode: explicit dsh-headless pins the backend', () => {
  const r = resolveSummarizeMode('unused-cmd', { summarizeMode: 'dsh-headless', summarizeProvider: '', summarizeModel: '' }, {})
  assert.equal(r.mode, 'dsh-headless')
})

test('resolveSummarizeMode: auto with unreachable memsearch falls back to dsh-headless', () => {
  // A missing/broken memsearch must not throw: treat as "no [plugins.dsh.summarize]"
  // and fall back to the zero-config dsh-headless backend.
  const r = resolveSummarizeMode('definitely-not-a-real-cmd-xyz', { summarizeMode: undefined, summarizeProvider: '', summarizeModel: '' }, {})
  assert.equal(r.mode, 'dsh-headless')
})

test('resolveSummarizeMode: read failure logs a warning (not silent)', () => {
  // M3: a config-read failure must be surfaced, not silently treated as
  // "not configured" — otherwise a slow/absent memsearch flips auto to the
  // wrong backend with no signal.
  const warnings = []
  const logger = { warn: (m) => warnings.push(m) }
  const r = resolveSummarizeMode('definitely-not-a-real-cmd-xyz', { summarizeMode: undefined, summarizeProvider: '', summarizeModel: '' }, {}, logger)
  assert.equal(r.mode, 'dsh-headless')
  assert.ok(warnings.length >= 1, 'a warning was logged')
  assert.ok(warnings[0].includes('could not read'), `warning mentions the read failure: ${warnings[0]}`)
})

test('resolveSummarizeMode: unknown explicit mode logs a warning and treats as auto', () => {
  const warnings = []
  const logger = { warn: (m) => warnings.push(m) }
  const r = resolveSummarizeMode('unused-cmd', { summarizeMode: 'custom-lm', summarizeProvider: '', summarizeModel: '' }, {}, logger)
  assert.equal(r.mode, 'dsh-headless') // treated as auto with no provider configured
  assert.ok(warnings.some((w) => w.includes('unknown summarizeMode')), `unknown-mode warning logged: ${warnings}`)
})

test('resolveSummarizeMode: auto with configured provider selects custom-llm', () => {
  // Simulate `[plugins.dsh.summarize] provider = "x"` by pointing memsearchCmd
  // at a shim that echoes the requested key.
  const prevPath = process.env.PATH
  const tmp = os.tmpdir()
  const shimBin = `${tmp}/memsearch-config-shim-${process.pid}`
  fs.mkdirSync(shimBin, { recursive: true })
  const shim = `${shimBin}/memsearch`
  fs.writeFileSync(
    shim,
    `#!/bin/sh\ncase "$3" in\n  plugins.dsh.summarize.provider) echo "deepseek-zilliz" ;;\n  plugins.dsh.summarize.model) echo "deepseek-v4-flash" ;;\n  plugins.dsh.summarize.enabled) echo "true" ;;\nesac\n`,
    'utf-8',
  )
  fs.chmodSync(shim, 0o755)
  try {
    process.env.PATH = `${shimBin}:${prevPath}`
    const r = resolveSummarizeMode('memsearch', { summarizeMode: undefined, summarizeProvider: '', summarizeModel: '' }, {})
    assert.equal(r.mode, 'custom-llm')
    assert.equal(r.provider, 'deepseek-zilliz')
    assert.equal(r.model, 'deepseek-v4-flash')
  } finally {
    fs.rmSync(shimBin, { recursive: true, force: true })
    process.env.PATH = prevPath
  }
})

test('summarizeTurn: default (no mode configured) dispatches to dsh-headless', async () => {
  // The default is dsh-headless: an omitted summarizeMode must boot the dsh
  // agent, so without a CLI it errors with "dsh CLI not found".
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  const prevHome = process.env.HOME
  try {
    delete process.env.DSH_CLI
    process.env.PATH = '/nonexistent'
    process.env.HOME = '/nonexistent-home' // mask pnpm-global dsh fallback
    const opts = { agentName: 'X', summarizeProvider: '', summarizeModel: '' } // no summarizeMode
    const ctx = { logger: { warn: () => {} } }
    const render = '=== Turn 1 ===\n\n[User]: hi\n\n[Assistant]: hello'
    await assert.rejects(
      summarizeTurn(ctx, opts, render, process.cwd()),
      /dsh CLI not found/,
    )
  } finally {
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
    if (prevHome === undefined) delete process.env.HOME
    else process.env.HOME = prevHome
  }
})

test('summarizeTurn: dsh-headless mode without CLI errors visibly', async () => {
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  const prevHome = process.env.HOME
  try {
    delete process.env.DSH_CLI
    process.env.PATH = '/nonexistent'
    process.env.HOME = '/nonexistent-home' // mask pnpm-global dsh fallback
    const opts = { summarizeMode: 'dsh-headless', agentName: 'X', summarizeProvider: '', summarizeModel: '' }
    const ctx = { logger: { warn: () => {} } }
    const render = '=== Turn 1 ===\n\n[User]: hi\n\n[Assistant]: hello'
    await assert.rejects(
      summarizeTurn(ctx, opts, render, process.cwd()),
      /dsh CLI not found/,
    )
  } finally {
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
    if (prevHome === undefined) delete process.env.HOME
    else process.env.HOME = prevHome
  }
})

test('summarizeTurn: custom-llm forwards --provider/--model to summarize.py', async () => {
  // Point a fake `python3` (argv recorder) at the front of PATH so the spawn
  // inside summarizeCustomLlm hits it; assert the provider/model options from
  // plugin config reach summarize.py as CLI args.
  const prevPath = process.env.PATH
  const tmp = await import('node:os').then((os) => os.tmpdir())
  const fs = await import('node:fs')
  const fakeBin = `${tmp}/memsearch-py3bin-${process.pid}`
  const argvFile = `${tmp}/memsearch-py3argv-${process.pid}.txt`
  fs.mkdirSync(fakeBin, { recursive: true })
  fs.writeFileSync(
    `${fakeBin}/python3`,
    `#!/bin/sh\nprintf "%s\\n" "$@" > "${argvFile}"\ncat > /dev/null\nexit 0\n`,
    'utf-8',
  )
  fs.chmodSync(`${fakeBin}/python3`, 0o755)
  try {
    process.env.PATH = `${fakeBin}:${prevPath}`
    const opts = {
      summarizeMode: 'custom-llm',
      agentName: 'AgentX',
      summarizeProvider: 'deepseek-zilliz',
      summarizeModel: 'deepseek-v4-pro',
    }
    const ctx = { logger: { warn: () => {} } }
    const render = '=== Turn 1 ===\n\n[User]: hi\n\n[Assistant]: hello'
    const summary = await summarizeTurn(ctx, opts, render, process.cwd())
    assert.equal(summary, null, 'recorder exits 0 with no stdout -> null summary')
    const recorded = fs.readFileSync(argvFile, 'utf-8').trim().split('\n')
    assert.ok(recorded[0].endsWith('scripts/summarize.py'), `first arg = summarize.py, got: ${recorded[0]}`)
    const joined = recorded.join(' ')
    assert.ok(joined.includes('--provider deepseek-zilliz'), `--provider forwarded: ${joined}`)
    assert.ok(joined.includes('--model deepseek-v4-pro'), `--model forwarded: ${joined}`)
    assert.ok(joined.includes('--agent-name AgentX'), `--agent-name forwarded: ${joined}`)
  } finally {
    try { fs.rmSync(fakeBin, { recursive: true, force: true }) } catch { /* cleanup */ }
    try { fs.unlinkSync(argvFile) } catch { /* cleanup */ }
    process.env.PATH = prevPath
  }
})

test('summarizeTurn: custom-llm surfaces summarize.py stderr as a visible error', async () => {
  // A failing summarize.py must reject with its stderr message (visible), not
  // silently resolve null/empty — so the caller writes the unavailable note
  // with the real reason.
  const prevPath = process.env.PATH
  const tmp = await import('node:os').then((os) => os.tmpdir())
  const fs = await import('node:fs')
  const fakeBin = `${tmp}/memsearch-py3fail-${process.pid}`
  fs.mkdirSync(fakeBin, { recursive: true })
  fs.writeFileSync(
    `${fakeBin}/python3`,
    '#!/bin/sh\nif [ "$1" = "-c" ]; then exit 0; fi\necho "provider deepseek-zilliz not found in config" >&2\ncat > /dev/null\nexit 3\n',
    'utf-8',
  )
  fs.chmodSync(`${fakeBin}/python3`, 0o755)
  try {
    process.env.PATH = `${fakeBin}:${prevPath}`
    const opts = {
      summarizeMode: 'custom-llm',
      agentName: 'X',
      summarizeProvider: 'deepseek-zilliz',
      summarizeModel: '',
    }
    const ctx = { logger: { warn: () => {} } }
    const render = '=== Turn 1 ===\n\n[User]: hi\n\n[Assistant]: hello'
    await assert.rejects(
      summarizeTurn(ctx, opts, render, process.cwd()),
      /provider deepseek-zilliz not found in config/,
    )
  } finally {
    try { fs.rmSync(fakeBin, { recursive: true, force: true }) } catch { /* cleanup */ }
    process.env.PATH = prevPath
  }
})

test('summarizeTurn: custom-llm normalizes stdin and preserves split UTF-8 stdout', async () => {
  const root = fs.mkdtempSync(`${os.tmpdir()}/memsearch-custom-unicode-`)
  const fakeBin = `${root}/bin`
  const recorder = `${root}/recorder.mjs`
  const stdinFile = `${root}/stdin.txt`
  const prevPath = process.env.PATH
  fs.mkdirSync(fakeBin)
  fs.writeFileSync(
    recorder,
    'import { writeFileSync } from "node:fs";\n' +
      'let input = "";\n' +
      'process.stdin.setEncoding("utf8");\n' +
      'process.stdin.on("data", (chunk) => { input += chunk; });\n' +
      `process.stdin.on("end", () => { writeFileSync(${JSON.stringify(stdinFile)}, input, "utf8"); const bytes = Buffer.from("总结 × 😀", "utf8"); process.stdout.write(bytes.subarray(0, 2)); setImmediate(() => { process.stdout.write(bytes.subarray(2)); process.exit(0); }); });\n`,
    'utf-8',
  )
  fs.writeFileSync(
    `${fakeBin}/python3`,
    `#!/bin/sh\nexec ${JSON.stringify(process.execPath)} ${JSON.stringify(recorder)}\n`,
    'utf-8',
  )
  fs.chmodSync(`${fakeBin}/python3`, 0o755)
  try {
    process.env.PATH = `${fakeBin}:/usr/bin:/bin`
    const opts = { summarizeMode: 'custom-llm', agentName: 'X' }
    const ctx = { logger: { warn: () => {} } }
    const summary = await summarizeTurn(ctx, opts, `low:\udc98 pair:😀`, process.cwd())
    assert.equal(summary, '总结 × 😀')
    assert.equal(fs.readFileSync(stdinFile, 'utf-8'), 'low:� pair:😀')
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
    process.env.PATH = prevPath
  }
})

test('summarizeTurn: custom-llm rejects an early stdin close', async () => {
  const root = fs.mkdtempSync(`${os.tmpdir()}/memsearch-custom-epipe-`)
  const fakeBin = `${root}/bin`
  const prevPath = process.env.PATH
  fs.mkdirSync(fakeBin)
  fs.writeFileSync(`${fakeBin}/python3`, '#!/bin/sh\nexit 0\n', 'utf-8')
  fs.chmodSync(`${fakeBin}/python3`, 0o755)
  try {
    process.env.PATH = `${fakeBin}:/usr/bin:/bin`
    const opts = { summarizeMode: 'custom-llm', agentName: 'X', summarizeTimeoutMs: 1000 }
    const ctx = { logger: { warn: () => {} } }
    await assert.rejects(
      summarizeTurn(ctx, opts, 'x'.repeat(8 * 1024 * 1024), process.cwd()),
      /EPIPE|write/i,
    )
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
    process.env.PATH = prevPath
  }
})

test('detectDshCmd: falls back to the pnpm global bin directory', async () => {
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  const prevHome = process.env.HOME
  const tmp = await import('node:os').then((os) => os.tmpdir())
  const fs = await import('node:fs')
  const fakeHome = `${tmp}/memsearch-home-${process.pid}`
  fs.mkdirSync(`${fakeHome}/.local/share/pnpm`, { recursive: true })
  fs.writeFileSync(`${fakeHome}/.local/share/pnpm/dsh`, '#!/bin/sh\nexit 0\n', 'utf-8')
  fs.chmodSync(`${fakeHome}/.local/share/pnpm/dsh`, 0o755)
  try {
    delete process.env.DSH_CLI
    delete process.env.PATH
    process.env.HOME = fakeHome
    const cmd = detectDshCmd()
    assert.deepEqual(cmd, [`${fakeHome}/.local/share/pnpm/dsh`])
  } finally {
    try { fs.rmSync(fakeHome, { recursive: true, force: true }) } catch { /* cleanup */ }
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    if (prevPath === undefined) delete process.env.PATH
    else process.env.PATH = prevPath
    if (prevHome === undefined) delete process.env.HOME
    else process.env.HOME = prevHome
  }
})

test('apply: captureEnabled:false skips session/event capture listener', () => {
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  apply(ctx, { captureEnabled: false })
  assert.ok(!listeners['session/event'], 'must not register capture when disabled')
})

test('apply: summarizeEnabled:false writes the raw transcript (no summarizer)', async () => {
  const tmp = os.tmpdir()
  const projDir = `${tmp}/memsearch-raw-${process.pid}`
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  apply(ctx, { summarizeEnabled: false })
  const session = {
    id: 'session-raw-test',
    header: { cwd: projDir },
    events: [
      { type: 'turn/start', data: { turn: 1 } },
      { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'remember raw-marker-001' }] } },
      { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'ok' }] } } },
      { type: 'turn/end', data: { turn: 1 } },
    ],
  }
  try {
    // session/event fires with (session, event); capture drains asynchronously.
    await listeners['session/event'](session, { type: 'turn/end', data: { turn: 1 } })
    // captureChain runs async; wait a beat for the write to land.
    await new Promise((r) => setTimeout(r, 300))
    const memoryDir = `${projDir}/.memsearch/memory`
    const files = fs.readdirSync(memoryDir)
    assert.equal(files.length, 1, 'one daily file written')
    const content = fs.readFileSync(`${memoryDir}/${files[0]}`, 'utf-8')
    assert.ok(content.includes('raw-marker-001'), 'raw transcript written when summarize disabled')
    assert.ok(content.includes('<!-- session:session-raw-test turn:1 '), 'anchor present')
  } finally {
    fs.rmSync(projDir, { recursive: true, force: true })
  }
})

test('apply: summarize failure writes unavailable note (not raw)', async () => {
  const tmp = os.tmpdir()
  const projDir = `${tmp}/memsearch-fail-${process.pid}`
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  // Default summarizeEnabled:true + auto resolves headless with no CLI → error
  // path in processTurn → unavailable note.
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  const prevHome = process.env.HOME
  try {
    delete process.env.DSH_CLI
    process.env.PATH = '/nonexistent'
    process.env.HOME = '/nonexistent-home' // mask pnpm-global dsh fallback (would boot a real agent)
    apply(ctx, {})
    const session = {
      id: 'session-fail-test',
      header: { cwd: projDir },
      events: [
        { type: 'turn/start', data: { turn: 1 } },
        { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'secret raw content that must not leak' }] } },
        { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'ok' }] } } },
        { type: 'turn/end', data: { turn: 1 } },
      ],
    }
    await listeners['session/event'](session, { type: 'turn/end', data: { turn: 1 } })
    await new Promise((r) => setTimeout(r, 500))
    const memoryDir = `${projDir}/.memsearch/memory`
    const files = fs.readdirSync(memoryDir)
    const content = fs.readFileSync(`${memoryDir}/${files[0]}`, 'utf-8')
    assert.ok(content.includes('Memory summary unavailable'), 'unavailable note written on failure')
    assert.ok(!content.includes('secret raw content'), 'raw content must NOT be written')
    assert.ok(content.includes('<!-- session:session-fail-test turn:1 '), 'anchor preserved')
  } finally {
    fs.rmSync(projDir, { recursive: true, force: true })
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
    if (prevHome === undefined) delete process.env.HOME
    else process.env.HOME = prevHome
  }
})

test('apply: multi-project capture writes to each project memory dir', async () => {
  const tmp = os.tmpdir()
  const projA = `${tmp}/memsearch-projA-${process.pid}`
  const projB = `${tmp}/memsearch-projB-${process.pid}`
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  try {
    delete process.env.DSH_CLI
    process.env.PATH = '/nonexistent'
    apply(ctx, { summarizeEnabled: false }) // raw writes, no CLI needed
    const mkSession = (id, cwd, marker) => ({
      id,
      header: { cwd },
      events: [
        { type: 'turn/start', data: { turn: 1 } },
        { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: marker }] } },
        { type: 'turn/end', data: { turn: 1 } },
      ],
    })
    await listeners['session/event'](mkSession('session-a', projA, 'marker-proj-a'), { type: 'turn/end', data: { turn: 1 } })
    await listeners['session/event'](mkSession('session-b', projB, 'marker-proj-b'), { type: 'turn/end', data: { turn: 1 } })
    await new Promise((r) => setTimeout(r, 400))
    const filesA = fs.readdirSync(`${projA}/.memsearch/memory`)
    const filesB = fs.readdirSync(`${projB}/.memsearch/memory`)
    assert.equal(filesA.length, 1, 'project A memory written')
    assert.equal(filesB.length, 1, 'project B memory written')
    const contentA = fs.readFileSync(`${projA}/.memsearch/memory/${filesA[0]}`, 'utf-8')
    const contentB = fs.readFileSync(`${projB}/.memsearch/memory/${filesB[0]}`, 'utf-8')
    assert.ok(contentA.includes('marker-proj-a'), 'A contains its own marker')
    assert.ok(contentB.includes('marker-proj-b'), 'B contains its own marker')
    assert.ok(!contentA.includes('marker-proj-b'), 'A does not leak B')
  } finally {
    fs.rmSync(projA, { recursive: true, force: true })
    fs.rmSync(projB, { recursive: true, force: true })
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('apply: MEMSEARCH_DSH_SUMMARIZE=1 makes the plugin inert', () => {
  const prev = process.env.MEMSEARCH_DSH_SUMMARIZE
  const listeners = {}
  try {
    process.env.MEMSEARCH_DSH_SUMMARIZE = '1'
    const ctx = {
      logger: { warn: () => {}, debug: () => {} },
      skills: { register: () => {}, registerProvider: () => {} },
      on: (name, fn) => { listeners[name] = fn },
    }
    apply(ctx, {})
    assert.deepEqual(listeners, {}, 'summarize sub-agent must register nothing')
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DSH_SUMMARIZE
    else process.env.MEMSEARCH_DSH_SUMMARIZE = prev
  }
})

test('apply: custom-llm config is honored in summarizeMode', async () => {
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  apply(ctx, { summarizeMode: 'custom-llm', summarizeProvider: 'p', summarizeModel: 'm' })
  assert.ok(listeners['session/event'], 'capture listener registered by default')
  assert.ok(listeners['agent/pre-step'], 'injection listener registered by default')
})

test('summarizeHeadless: does not build a --patch overlay for the model', async () => {
  // The DSH settings user layer (`agent-default-model` in ~/.dsh/settings.yaml)
  // outranks any `--patch` overlay, so headless summarize must NOT emit one:
  // a real dsh boot here should not carry a memsearch-generated overlay file.
  // We point DSH_CLI at a recorder script that writes its argv to a file, then
  // assert the recorded args contain no `--patch` (and no temp overlay path).
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  const prevDshSummarize = process.env.MEMSEARCH_DSH_SUMMARIZE
  const tmp = await import('node:os').then((os) => os.tmpdir())
  const fs = await import('node:fs')
  const recorder = `${tmp}/memsearch-dsh-argv-recorder-${process.pid}.sh`
  fs.writeFileSync(
    recorder,
    '#!/bin/sh\nprintf "%s\\n" "$@" > "${MEMSEARCH_ARGV_FILE}"\nexit 0\n',
    'utf-8',
  )
  fs.chmodSync(recorder, 0o755)
  const argvFile = `${tmp}/memsearch-dsh-argv-${process.pid}.txt`
  try {
    process.env.DSH_CLI = `sh ${recorder}`
    process.env.PATH = '/usr/bin:/bin'
    process.env.MEMSEARCH_ARGV_FILE = argvFile
    const opts = {
      summarizeMode: 'dsh-headless',
      agentName: 'X',
      summarizeProvider: 'deepseek-zilliz',
      summarizeModel: 'deepseek-v4-pro',
    }
    const ctx = { logger: { warn: () => {} } }
    const render = '=== Turn 1 ===\n\n[User]: hi\n\n[Assistant]: hello'
    const summary = await summarizeTurn(ctx, opts, render, process.cwd())
    assert.equal(summary, null, 'recorder exits 0 with no stdout -> null summary')
    const recorded = fs.readFileSync(argvFile, 'utf-8').trim().split('\n')
    assert.ok(
      !recorded.includes('--patch'),
      `headless summarize must not pass --patch; got argv: ${JSON.stringify(recorded)}`,
    )
    assert.ok(
      !recorded.some((arg) => arg.includes('memsearch-dsh-summarize-')),
      `headless summarize must not reference an overlay file; got argv: ${JSON.stringify(recorded)}`,
    )
  } finally {
    try { fs.unlinkSync(recorder) } catch { /* cleanup */ }
    try { fs.unlinkSync(argvFile) } catch { /* cleanup */ }
    delete process.env.MEMSEARCH_ARGV_FILE
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
    if (prevDshSummarize === undefined) delete process.env.MEMSEARCH_DSH_SUMMARIZE
    else process.env.MEMSEARCH_DSH_SUMMARIZE = prevDshSummarize
  }
})

test('summarizeHeadless: child receives EOF on stdin and does not hang', async () => {
  // The spawned dsh child must not be left waiting on an open stdin pipe:
  // a child (or wrapper script) that reads stdin to EOF would otherwise hang
  // until the summarize timeout kills it. Point DSH_CLI at a Node recorder
  // that exits only after stdin ends, then assert it completed promptly.
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  const prevDshSummarize = process.env.MEMSEARCH_DSH_SUMMARIZE
  const tmp = os.tmpdir()
  const recorder = `${tmp}/memsearch-dsh-stdin-eof-${process.pid}.mjs`
  const markerFile = `${tmp}/memsearch-dsh-stdin-eof-${process.pid}.txt`
  fs.writeFileSync(
    recorder,
    'import { writeFileSync } from "node:fs";\n' +
      'process.stdin.resume();\n' +
      `process.stdin.once("end", () => { writeFileSync(${JSON.stringify(markerFile)}, "eof"); process.exit(0); });\n` +
      'setTimeout(() => process.exit(4), 25000).unref();\n',
    'utf-8',
  )
  try {
    // detectDshCmd splits DSH_CLI on whitespace; quote the interpreter path is
    // not needed because process.execPath and tmpdir contain no spaces here.
    process.env.DSH_CLI = `${process.execPath} ${recorder}`
    process.env.PATH = '/usr/bin:/bin'
    const opts = { summarizeMode: 'dsh-headless', agentName: 'X' }
    const ctx = { logger: { warn: () => {} } }
    const render = '=== Turn 1 ===\n\n[User]: hi\n\n[Assistant]: hello'
    const started = Date.now()
    const summary = await summarizeTurn(ctx, opts, render, process.cwd())
    const elapsed = Date.now() - started
    assert.equal(summary, null, 'recorder exits 0 with no stdout -> null summary')
    assert.ok(elapsed < 20000, `recorder should exit on stdin EOF, took ${elapsed}ms`)
    assert.equal(fs.readFileSync(markerFile, 'utf-8'), 'eof', 'stdin EOF reached the child')
  } finally {
    try { fs.unlinkSync(recorder) } catch { /* cleanup */ }
    try { fs.unlinkSync(markerFile) } catch { /* cleanup */ }
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
    if (prevDshSummarize === undefined) delete process.env.MEMSEARCH_DSH_SUMMARIZE
    else process.env.MEMSEARCH_DSH_SUMMARIZE = prevDshSummarize
  }
})

test('summarizeHeadless: preserves split UTF-8 stdout and Unicode stderr', async () => {
  const root = fs.mkdtempSync(`${os.tmpdir()}/memsearch-child-unicode-`)
  const recorder = `${root}/recorder.mjs`
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  fs.writeFileSync(
    recorder,
    'const mode = process.env.MEMSEARCH_TEST_CHILD_MODE;\n' +
      'const bytes = Buffer.from(mode === "ok" ? "摘要 × 😀" : "ошибка 中文", "utf8");\n' +
      'const stream = mode === "ok" ? process.stdout : process.stderr;\n' +
      'stream.write(bytes.subarray(0, 2));\n' +
      'setImmediate(() => { stream.write(bytes.subarray(2)); process.exit(mode === "ok" ? 0 : 7); });\n',
    'utf-8',
  )
  try {
    process.env.DSH_CLI = `${process.execPath} ${recorder}`
    process.env.PATH = '/usr/bin:/bin'
    const opts = { summarizeMode: 'dsh-headless', agentName: 'X' }
    const ctx = { logger: { warn: () => {} } }
    process.env.MEMSEARCH_TEST_CHILD_MODE = 'ok'
    assert.equal(await summarizeTurn(ctx, opts, 'render', process.cwd()), '摘要 × 😀')
    process.env.MEMSEARCH_TEST_CHILD_MODE = 'fail'
    await assert.rejects(summarizeTurn(ctx, opts, 'render', process.cwd()), /ошибка 中文/)
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
    delete process.env.MEMSEARCH_TEST_CHILD_MODE
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('summarizeHeadless: timeout reaps the child process group before rejecting', async () => {
  const root = fs.mkdtempSync(`${os.tmpdir()}/memsearch-child-timeout-`)
  const recorder = `${root}/recorder.mjs`
  const pidFile = `${root}/pids.json`
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  fs.writeFileSync(
    recorder,
    'import { spawn } from "node:child_process";\n' +
      'import { writeFileSync } from "node:fs";\n' +
      'const descendant = spawn(process.execPath, ["--eval", "setInterval(() => {}, 1000)"], { stdio: "ignore" });\n' +
      `writeFileSync(${JSON.stringify(pidFile)}, JSON.stringify([process.pid, descendant.pid]));\n` +
      'setInterval(() => {}, 1000);\n',
    'utf-8',
  )
  const isAlive = (pid) => {
    try { process.kill(pid, 0); return true } catch { return false }
  }
  try {
    process.env.DSH_CLI = `${process.execPath} ${recorder}`
    process.env.PATH = '/usr/bin:/bin'
    const opts = { summarizeMode: 'dsh-headless', agentName: 'X', summarizeTimeoutMs: 200 }
    const ctx = { logger: { warn: () => {} } }
    await assert.rejects(summarizeTurn(ctx, opts, 'render', process.cwd()), /timed out/)
    const pids = JSON.parse(fs.readFileSync(pidFile, 'utf-8'))
    for (let attempt = 0; attempt < 40 && pids.some(isAlive); attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 25))
    }
    assert.ok(pids.every((pid) => !isAlive(pid)), `no residual processes: ${JSON.stringify(pids)}`)
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('summarizeHeadless: spawn errors reject without a timeout race', async () => {
  const prevCli = process.env.DSH_CLI
  const prevPath = process.env.PATH
  try {
    process.env.DSH_CLI = '/definitely/not/a/dsh-command'
    process.env.PATH = '/usr/bin:/bin'
    const opts = { summarizeMode: 'dsh-headless', agentName: 'X', summarizeTimeoutMs: 1000 }
    const ctx = { logger: { warn: () => {} } }
    await assert.rejects(summarizeTurn(ctx, opts, 'render', process.cwd()), /ENOENT/)
  } finally {
    if (prevCli === undefined) delete process.env.DSH_CLI
    else process.env.DSH_CLI = prevCli
    process.env.PATH = prevPath
  }
})

test('renderTurn: renders user/assistant/tool events into the shared format', () => {
  const session = {
    events: [
      { type: 'turn/start', data: { turn: 7 } },
      { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'hello there' }] } },
      { type: 'tool/call', data: { name: 'bash' } },
      { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'hi back' }] } } },
      { type: 'turn/end', data: { turn: 7 } },
    ],
  }
  const render = renderTurn(session, { data: { turn: 7 } })
  assert.ok(render.includes('=== Turn 7 ==='), 'turn header')
  assert.ok(render.includes('[User]: hello there'), 'user line')
  assert.ok(render.includes('[Assistant]: hi back'), 'assistant line')
  assert.ok(render.includes('[Tool call]: bash'), 'tool line')
})

test('renderTurn: returns null when no user message', () => {
  const session = {
    events: [
      { type: 'turn/start', data: { turn: 1 } },
      { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'only assistant' }] } } },
      { type: 'turn/end', data: { turn: 1 } },
    ],
  }
  assert.equal(renderTurn(session, { data: { turn: 1 } }), null)
})

test('renderTurn: snapshot and legacy event projections produce identical capture text', () => {
  const events = [
    { seq: 20, type: 'turn/start', data: { turn: 6 } },
    {
      seq: 21,
      type: 'user/message',
      data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'equivalence 中文 😀' }] },
    },
    {
      seq: 22,
      type: 'assistant/message',
      data: {
        message: {
          role: 'assistant',
          content: [{ type: 'text', text: 'same output' }],
        },
      },
    },
    { seq: 23, type: 'turn/end', data: { turn: 6 } },
  ]
  const snapshotEvents = structuredClone(events)
  const legacyEvents = structuredClone(events)
  assert.equal(
    renderTurn({ snapshotEvents: () => snapshotEvents }, snapshotEvents.at(-1)),
    renderTurn({ events: legacyEvents }, legacyEvents.at(-1)),
  )
})

test('renderTurn: prefers session.snapshotEvents() over the legacy events array', () => {
  // Newer DSH Session replaced the public `events` array with an immutable
  // snapshotEvents() projection; when both are present the snapshot wins.
  const session = {
    events: [
      { type: 'turn/start', data: { turn: 2 } },
      { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'stale legacy events' }] } },
      { type: 'turn/end', data: { turn: 2 } },
    ],
    snapshotEvents: () => [
      { type: 'turn/start', data: { turn: 2 } },
      { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'snapshot capture marker' }] } },
      { type: 'turn/end', data: { turn: 2 } },
    ],
  }
  const render = renderTurn(session, { data: { turn: 2 } })
  assert.ok(render.includes('snapshot capture marker'), 'uses snapshotEvents instead of the removed events array')
  assert.ok(!render.includes('stale legacy events'), 'legacy array is not read when snapshotEvents exists')
})

test('renderTurn: returns null when neither snapshotEvents nor events is available', () => {
  assert.equal(renderTurn({}, { data: { turn: 1 } }), null)
  assert.equal(renderTurn({ snapshotEvents: () => null }, { data: { turn: 1 } }), null)
})

test('renderTurn: falls back when snapshotEvents is unusable or lacks the completed turn', () => {
  const events = [
    { type: 'turn/start', data: { turn: 3 } },
    { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'legacy fallback' }] } },
    { type: 'turn/end', data: { turn: 3 } },
  ]
  const snapshots = [
    () => { throw new Error('synthetic snapshot failure') },
    () => null,
    () => [],
    () => [
      { type: 'turn/start', data: { turn: 2 } },
      { type: 'turn/end', data: { turn: 2 } },
    ],
  ]
  for (const snapshotEvents of snapshots) {
    assert.match(renderTurn({ snapshotEvents, events }, { data: { turn: 3 } }), /legacy fallback/)
  }
})

test('renderTurn: anchors duplicate turn numbers to the emitted end event', () => {
  const end = { seq: 5, type: 'turn/end', data: { turn: 4 } }
  const session = {
    snapshotEvents: () => [
      { seq: 0, type: 'turn/start', data: { turn: 4 } },
      { seq: 1, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'stale duplicate' }] } },
      { seq: 2, type: 'turn/end', data: { turn: 4 } },
      { seq: 3, type: 'turn/start', data: { turn: 4 } },
      { seq: 4, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'current duplicate' }] } },
      end,
    ],
  }
  const render = renderTurn(session, end)
  assert.match(render, /current duplicate/)
  assert.doesNotMatch(render, /stale duplicate/)
})

test('renderTurn: ignores malformed entries and an out-of-order earlier end', () => {
  const session = {
    snapshotEvents: () => [
      null,
      { type: 'turn/end', data: { turn: 8 } },
      { type: 'turn/start', data: { turn: 8 } },
      { type: 'user/message' },
      { type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'safe marker' }] } },
      { type: 'turn/end', data: { turn: 8 } },
    ],
  }
  assert.match(renderTurn(session, { data: { turn: 8 } }), /safe marker/)
})

test('sanitizeSurrogates: lone surrogates become U+FFFD, valid pairs survive', () => {
  const lone = '\udc98' // unpaired low surrogate from console-captured text
  const pair = '\uD83D\uDE00' // 😀 (valid surrogate pair)
  const out = sanitizeSurrogates(`a${lone}b${pair}c`)
  assert.ok(!out.includes(lone), 'lone surrogate removed')
  assert.ok(out.includes(pair), 'valid surrogate pair preserved')
  // The result must be encodable to UTF-8 (the property child stdin requires).
  assert.doesNotThrow(() => Buffer.from(out, 'utf-8'))
})

test('writeCapture + captureExists: writes shared format and dedups', () => {
  const tmp = os.tmpdir()
  const dir = `${tmp}/memsearch-capture-${process.pid}`
  const memoryDir = `${dir}/memory`
  try {
    writeCapture(memoryDir, '- a note', 'session-abc', 3, '/path/db.jsonl')
    const files = fs.readdirSync(memoryDir)
    assert.equal(files.length, 1, 'one daily file')
    const content = fs.readFileSync(`${memoryDir}/${files[0]}`, 'utf-8')
    assert.ok(content.includes('<!-- session:session-abc turn:3 db:/path/db.jsonl -->'), 'anchor format')
    assert.ok(content.includes('- a note'), 'body present')
    // dedup: same turn already captured
    assert.equal(captureExists(memoryDir, 'session-abc', 3), true)
    assert.equal(captureExists(memoryDir, 'session-abc', 4), false)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

for (const [zone, instant, day, time] of [
  ['Asia/Shanghai', '2026-03-10T23:30:00Z', '2026-03-11', '07:30'],
  ['America/Los_Angeles', '2026-01-01T00:30:00Z', '2025-12-31', '16:30'],
  ['America/Los_Angeles', '2026-07-01T02:30:00Z', '2026-06-30', '19:30'],
  ['Pacific/Kiritimati', '2026-02-28T11:30:00Z', '2026-03-01', '01:30'],
  ['UTC', '2026-03-10T23:30:00Z', '2026-03-10', '23:30'],
]) {
  test(`writeCapture: uses local date in ${zone} at ${instant}`, (t) => {
    const prevTz = process.env.TZ
    const dir = fs.mkdtempSync(`${os.tmpdir()}/memsearch-localdate-`)
    process.env.TZ = zone
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse(instant) })
    try {
      writeCapture(`${dir}/memory`, '- a note', 'session-tz', 1, '/path/db.jsonl')
      assert.deepEqual(fs.readdirSync(`${dir}/memory`), [`${day}.md`])
      const content = fs.readFileSync(`${dir}/memory/${day}.md`, 'utf-8')
      assert.ok(content.startsWith(`# ${day}\n\n## Session ${time}\n`), 'heading matches local date and time')
      assert.ok(content.includes(`### ${time}\n<!-- session:session-tz turn:1 db:/path/db.jsonl -->\n- a note`))
      assert.equal(captureExists(`${dir}/memory`, 'session-tz', 1), true)
    } finally {
      t.mock.timers.reset()
      if (prevTz === undefined) delete process.env.TZ
      else process.env.TZ = prevTz
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })
}

test('memsearchDirFor: MEMSEARCH_DIR env wins (global scope)', () => {
  const prev = process.env.MEMSEARCH_DIR
  try {
    process.env.MEMSEARCH_DIR = '/global/memsearch'
    assert.equal(memsearchDirFor('/proj/x'), '/global/memsearch')
    delete process.env.MEMSEARCH_DIR
    assert.equal(memsearchDirFor('/proj/x'), '/proj/x/.memsearch')
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('apply: injectEnabled:false makes pre-step injection a no-op', async () => {
  // The listener is always registered; the flag short-circuits inside it so a
  // disabled plugin still forwards the decision unchanged (never injects).
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  apply(ctx, { injectEnabled: false })
  assert.ok(listeners['agent/pre-step'], 'listener registered')
  const decision = { kind: 'enter', messages: [{ role: 'user', content: 'remember marker' }] }
  const result = await listeners['agent/pre-step']({ agent: {}, turn: 1, step: 1, signal: {} }, async () => decision)
  assert.equal(result, decision, 'decision forwarded unchanged when injection disabled')
  assert.equal(result.messages.length, 1, 'no memory message injected')
})

for (const [label, results] of [
  ['empty search results', []],
  ['available relevant results', [{ source: 'memory/2026-09-07.md:4', content: 'PINE-NEBULA-8643' }]],
]) {
  test(`recall hint: prompts for the skill without searching with ${label}`, async () => {
    await withInjectionFixture(results, async ({ result, registeredSkillNames, callLog }) => {
      assert.equal(result.kind, 'enter')
      assert.deepEqual(result.metadata, { preserved: true })
      assert.equal(result.messages.length, 2)
      const hint = result.messages[1]
      assert.match(hint.content[0].text, /Recall available if needed/)
      assert.match(hint.content[0].text, /memory-recall/)
      assert.doesNotMatch(hint.content[0].text, /PINE-NEBULA|Retrieved memory/)
      assert.equal(hint.source.kind, 'plugin:memsearch')
      assert.equal(hint.source.form, 'snapshot')
      assert.equal(hint.source.sections[0].text, hint.content[0].text)
      assert.ok(registeredSkillNames.includes('memory-recall'))
      const calls = fs.readFileSync(callLog, 'utf-8').trim().split('\n')
      assert.ok(!calls.some(call => call.startsWith('search ')))
    })
  })
}

for (const [label, scenario] of [
  ['disabled', { config: { injectEnabled: false } }],
  ['later model step', { step: 2 }],
  ['rejected turn', { kind: 'reject' }],
  ['aborted turn', { aborted: true }],
  ['no memory files', { hasMemory: false }],
]) {
  test(`recall hint: leaves ${label} unchanged`, async () => {
    await withInjectionFixture([], async ({ unchanged, registeredSkillNames, callLog }) => {
      assert.equal(unchanged, true)
      assert.ok(registeredSkillNames.includes('memory-recall'))
      assert.ok(!fs.readFileSync(callLog, 'utf-8').split('\n').some(call => call.startsWith('search ')))
    }, false, '', {}, scenario)
  })
}

test('recall hint: a short prompt and unavailable search do not prevent the reminder', async () => {
  await withInjectionFixture([], async ({ result, error, warnings, callLog }) => {
    assert.equal(error, '')
    assert.equal(result.messages.length, 2)
    assert.match(result.messages[1].content[0].text, /memory-recall/)
    assert.ok(!warnings.some(message => message.includes('search failed')))
    assert.ok(!fs.readFileSync(callLog, 'utf-8').split('\n').some(call => call.startsWith('search ')))
  }, true, 'Collection missing', {}, { question: 'OK' })
})

test('apply: registers a session/disposed maintenance listener', () => {
  // Maintenance uses the dedicated `session/disposed` event (the DSH
  // equivalent of another platform's session end), so it never collides with
  // the capture `session/event` listener.
  const listeners = {}
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: (name, fn) => { listeners[name] = fn },
  }
  apply(ctx, {})
  assert.ok(typeof listeners['session/disposed'] === 'function', 'session/disposed listener registered')
})

test('apply: skill-review retry timer is released through a fiber effect', () => {
  // The retry interval arms while the web server service is still absent; a
  // disposed plugin fiber must clear it instead of retrying in the
  // background (HMR re-composition would otherwise leave the old fiber
  // retrying and logging forever).
  const effects = []
  const ctx = {
    logger: { warn: () => {}, debug: () => {} },
    skills: { register: () => {}, registerProvider: () => {} },
    on: () => {},
    get: () => undefined, // webServer never appears — the retry interval arms
    effect: (callback, label) => {
      effects.push({ label, disposer: callback() })
    },
  }
  apply(ctx, {})
  const cleanup = effects.find((e) => e.label === 'memsearch: skill-review registration retry timer')
  assert.ok(cleanup, 'the retry timer registered a fiber-effect cleanup')
  assert.doesNotThrow(() => cleanup.disposer(), 'the cleanup disposer is safe to call')
})

test('runMaintenance: is exported and tolerant of a missing project dir', async () => {
  // runMaintenance is fire-and-forget: it must not throw for a project whose
  // .memsearch dir does not exist (the runner checks due-state internally).
  const { runMaintenance } = await import('../index.js')
  const tmp = os.tmpdir()
  const projDir = `${tmp}/memsearch-maint-${process.pid}`
  const logger = { warn: () => {} }
  runMaintenance({ logger }, projDir, `${projDir}/.memsearch`)
  // No throw is the assertion; the child is detached + unref'd.
  await new Promise((r) => setTimeout(r, 200))
  assert.ok(true, 'runMaintenance returned without throwing')
})

test('listSkillCandidates: returns parsed meta for each candidate subdir, pending first', () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-list-')
  const candDir = `${tmp}/skill-candidates`
  fs.mkdirSync(`${candDir}/beta`, { recursive: true })
  fs.mkdirSync(`${candDir}/alpha`, { recursive: true })
  fs.mkdirSync(`${candDir}/no-meta`, { recursive: true })
  fs.mkdirSync(`${candDir}/sub/not-a-dir`, { recursive: true })
  fs.writeFileSync(`${candDir}/beta/meta.json`, JSON.stringify({
    name: 'beta', status: 'installed', description: 'B', occurrences: 5,
    sources: ['2026-01-01.md'], installed_paths: ['/tmp/.agents/skills/beta'],
  }))
  fs.writeFileSync(`${candDir}/alpha/meta.json`, JSON.stringify({
    name: 'alpha', status: 'candidate', description: 'A', occurrences: 3,
    sources: ['2026-01-02.md'], reason: 'Recurred across sessions',
  }))
  // no-meta has no meta.json → skipped; sub is not a file entry
  fs.writeFileSync(`${candDir}/no-meta/SKILL.md`, 'x')

  
  const out = listSkillCandidates(tmp)
  assert.deepEqual(out.map((c) => c.name), ['alpha', 'beta'], 'pending candidate sorts first')
  const alpha = out[0]
  assert.equal(alpha.status, 'candidate')
  assert.equal(alpha.description, 'A')
  assert.equal(alpha.occurrences, 3)
  assert.deepEqual(alpha.sources, ['2026-01-02.md'])
  assert.equal(alpha.reason, 'Recurred across sessions')
  assert.deepEqual(alpha.installedPaths, [])
  const beta = out[1]
  assert.equal(beta.status, 'installed')
  assert.deepEqual(beta.installedPaths, ['/tmp/.agents/skills/beta'])
})

test('listSkillCandidates: empty or missing dir returns []', () => {
  
  assert.deepEqual(listSkillCandidates('/nonexistent/path-xyz'), [])
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-empty-')
  assert.deepEqual(listSkillCandidates(tmp), [])
})

test('listSkillCandidates: malformed meta.json is skipped, not fatal', () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-bad-')
  const candDir = `${tmp}/skill-candidates`
  fs.mkdirSync(`${candDir}/broken`, { recursive: true })
  fs.writeFileSync(`${candDir}/broken/meta.json`, '{not json')
  fs.mkdirSync(`${candDir}/good`, { recursive: true })
  fs.writeFileSync(`${candDir}/good/meta.json`, JSON.stringify({ name: 'good', status: 'candidate' }))
  
  const out = listSkillCandidates(tmp)
  assert.equal(out.length, 1)
  assert.equal(out[0].name, 'good')
  assert.equal(out[0].status, 'candidate')
  assert.equal(out[0].occurrences, 0, 'missing occurrences defaults to 0')
})

for (const [name, paths, expected, legacyOutput] of [
  ['relative', ['./custom-skills'], (root) => `${root}/project/custom-skills`, "['./custom-skills']"],
  ['absolute', ['/custom/skills'], () => '/custom/skills', "['/custom/skills']"],
  ['home-relative', ['~/custom-skills'], () => `${os.homedir()}/custom-skills`, "['~/custom-skills']"],
  ['first path only', ['first', 'second'], (root) => `${root}/project/first`, "['first', 'second']"],
  ['quotes and spaces', ["skills' directory"], (root) => `${root}/project/skills' directory`, JSON.stringify(["skills' directory"])],
  ['absolute with quote', ["/custom/skills' directory"], () => "/custom/skills' directory", JSON.stringify(["/custom/skills' directory"])],
  ['empty', [], () => `${process.env.HOME || ''}/.agents/skills`, '[]'],
  ['missing', undefined, () => `${process.env.HOME || ''}/.agents/skills`, '[]'],
]) {
  test(`resolveSkillInstallTarget: ${name} config paths`, () => {
    const root = fs.mkdtempSync(`${os.tmpdir()}/msr-install-`)
    try {
      const script = `${root}/config.cjs`
      // Model both real CLI formats: config get uses Python's list repr,
      // while config list --json-output is the machine-readable interface.
      fs.writeFileSync(script, `
        const args = process.argv.slice(2)
        if (args.join(' ') === 'config list --json-output') {
          console.log(${JSON.stringify(JSON.stringify({ plugins: { dsh: { memory_to_skill: { paths } } } }))})
        } else if (args.join(' ') === 'config get plugins.dsh.memory_to_skill.paths') {
          console.log(${JSON.stringify(legacyOutput)})
        } else { process.exit(1) }
      `)
      const command = [process.execPath, script]
      assert.equal(resolveSkillInstallTarget(command, `${root}/project`), expected(root))
    } finally {
      fs.rmSync(root, { recursive: true, force: true })
    }
  })
}

for (const [name, script] of [
  ['invalid JSON', "console.log('not JSON')"],
  ['command failure', 'process.exit(1)'],
]) {
  test(`resolveSkillInstallTarget: ${name} falls back to DSH default`, () => {
    assert.equal(
      resolveSkillInstallTarget([process.execPath, '-e', script], '/proj'),
      `${process.env.HOME || ''}/.agents/skills`,
    )
  })
}

// A persisted-cwd fixture: no live agent, sessionPersistence.stat returns the
// immutable session header (the shape dsh-session-persistence's stat() serves).
function persistedCtx(statImpl, calls = []) {
  return {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: () => {} },
    sessionPersistence: {
      stat: async (sessionId) => { calls.push(sessionId); return statImpl(sessionId) },
    },
  }
}

for (const [name, sessionId, statBehavior] of [
  ['stale session resolves through the persisted header', 'stale-1', 'persisted'],
  ['unknown session falls back to the boot dir', 'ghost', 'missing'],
  ['stat failure falls back to the boot dir', 'broken', 'throws'],
]) {
  test(`registerSkillReviewRoutes: GET candidates — ${name}`, async () => {
    const bootDir = fs.mkdtempSync(os.tmpdir() + '/msr-stale-boot-')
    const persistedDir = fs.mkdtempSync(os.tmpdir() + '/msr-stale-proj-')
    // The persisted project holds a candidate; the boot dir holds none, so the
    // response body tells which project directory the route resolved to.
    fs.mkdirSync(`${persistedDir}/.memsearch/skill-candidates/persisted-one`, { recursive: true })
    fs.writeFileSync(`${persistedDir}/.memsearch/skill-candidates/persisted-one/meta.json`,
      JSON.stringify({ name: 'persisted-one', status: 'candidate' }))
    fs.mkdirSync(`${bootDir}/.memsearch`, { recursive: true })
    const routes = {}
    const webServer = { register: (r) => { routes[r.path] = r } }
    const calls = []
    const ctx = persistedCtx((id) => {
      if (statBehavior === 'throws') throw new Error('storage unavailable')
      if (statBehavior === 'missing') return undefined
      return { header: { id, cwd: persistedDir } }
    }, calls)
    const { registerSkillReviewRoutes } = await import('../index.js')
    const prev = process.env.MEMSEARCH_DIR
    const prevCwd = process.cwd()
    delete process.env.MEMSEARCH_DIR // exercise the <project>/.memsearch resolution path
    process.chdir(bootDir)
    try {
      registerSkillReviewRoutes(ctx, webServer, 'memsearch')
      const getRoute = routes['/memsearch-dsh/skill-candidates']
      const res = { writeHead: (s) => { res.status = s }, end: (b) => { res.body = JSON.parse(b) } }
      await getRoute.handler({ method: 'GET', url: `/memsearch-dsh/skill-candidates?sessionId=${sessionId}` }, res)
      assert.equal(res.status, 200)
      assert.deepEqual(calls, [sessionId], 'stat consulted for the non-live session')
      if (statBehavior === 'persisted') {
        assert.deepEqual(res.body.candidates.map((c) => c.name), ['persisted-one'],
          'stale session reads the persisted project, not the boot dir')
      } else {
        assert.deepEqual(res.body.candidates, [], 'unresolvable session falls back to the boot dir')
      }
    } finally {
      process.chdir(prevCwd)
      if (prev === undefined) delete process.env.MEMSEARCH_DIR
      else process.env.MEMSEARCH_DIR = prev
      fs.rmSync(bootDir, { recursive: true, force: true })
      fs.rmSync(persistedDir, { recursive: true, force: true })
    }
  })
}

test('registerSkillReviewRoutes: persisted cwd is memoized; a live agent wins without stat', async () => {
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  const calls = []
  let agentLive = false
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => (agentLive ? { session: { header: { cwd: 'S:/proj/live' } } } : undefined) },
    logger: { warn: () => {} },
    sessionPersistence: {
      stat: async (sessionId) => { calls.push(sessionId); return { header: { id: sessionId, cwd: 'S:/proj/persisted' } } },
    },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = fs.mkdtempSync(os.tmpdir() + '/msr-memo-')
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const getRoute = routes['/memsearch-dsh/skill-candidates']
    const mkRes = () => {
      const sink = { writeHead: (s) => { sink.status = s }, end: (b) => { sink.body = JSON.parse(b) } }
      return sink
    }
    // Two requests with no live agent: stat consulted once, then memoized.
    await getRoute.handler({ method: 'GET', url: '/memsearch-dsh/skill-candidates?sessionId=s-1' }, mkRes())
    const second = mkRes()
    await getRoute.handler({ method: 'GET', url: '/memsearch-dsh/skill-candidates?sessionId=s-1' }, second)
    assert.equal(second.status, 200)
    assert.deepEqual(calls, ['s-1'], 'stat called exactly once per session id')
    // A live agent short-circuits: its session cwd wins and stat is never hit.
    agentLive = true
    const third = mkRes()
    await getRoute.handler({ method: 'GET', url: '/memsearch-dsh/skill-candidates?sessionId=s-1' }, third)
    assert.equal(third.status, 200)
    assert.deepEqual(calls, ['s-1'], 'live agent resolution does not consult stat')
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('registerSkillReviewRoutes: GET candidates returns parsed list, pending first', async () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-route-')
  const candDir = `${tmp}/skill-candidates`
  fs.mkdirSync(`${candDir}/zeta`, { recursive: true })
  fs.mkdirSync(`${candDir}/alpha`, { recursive: true })
  fs.writeFileSync(`${candDir}/zeta/meta.json`, JSON.stringify({ name: 'zeta', status: 'installed' }))
  fs.writeFileSync(`${candDir}/alpha/meta.json`, JSON.stringify({ name: 'alpha', status: 'candidate', description: 'A' }))

  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: () => {} },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  // memsearchDirFor reads MEMSEARCH_DIR env; point it at the temp dir.
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const getRoute = routes['/memsearch-dsh/skill-candidates']
    assert.ok(getRoute, 'GET route registered')
    const res = { writeHead: (s) => { res.status = s }, end: (b) => { res.body = JSON.parse(b) } }
    await getRoute.handler({ method: 'GET', url: '/memsearch-dsh/skill-candidates' }, res)
    assert.equal(res.status, 200)
    assert.deepEqual(res.body.candidates.map((c) => c.name), ['alpha', 'zeta'], 'pending first')
    assert.equal(res.body.candidates[0].description, 'A')
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('registerSkillReviewRoutes: GET rejects non-GET, POST review injects into agent inbox', async () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-route2-')
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  let appended = null
  const fakeAgent = {
    inbox: { append: (target, msg) => { appended = { target, msg } } },
  }
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: (id) => (id === 'sess-1' ? fakeAgent : undefined) },
    logger: { warn: () => {} },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const getRoute = routes['/memsearch-dsh/skill-candidates']
    const res = { writeHead: (s) => { res.status = s }, end: (b) => { res.body = JSON.parse(b) } }
    await getRoute.handler({ method: 'POST', url: '/x' }, res)
    assert.equal(res.status, 405) // method check precedes any async project resolution

    const postRoute = routes['/memsearch-dsh/skill-review']
    const { EventEmitter } = await import('node:events')
    const req = Object.assign(new EventEmitter(), { method: 'POST' })
    const pr = { writeHead: (s) => { pr.status = s }, end: (b) => { pr.body = JSON.parse(b) } }
    const done = postRoute.handler(req, pr)
    // The auth gate resolves in microtasks before the handler reads the body;
    // wait for the readers to attach, then stream the request.
    await new Promise((resolve) => setImmediate(resolve))
    req.emit('data', JSON.stringify({ sessionId: 'sess-1', name: 'alpha', action: 'review' }))
    req.emit('end')
    await done
    assert.equal(pr.status, 200)
    assert.equal(pr.body.injected, true)
    assert.ok(appended, 'inbox append called')
    assert.equal(appended.target, 'next-turn')
    assert.ok(appended.msg.content[0].text.startsWith('[memsearch] Skill candidate "alpha"'), 'message text')
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('registerSkillReviewRoutes: POST review with unknown session returns 404', async () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-route3-')
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: () => {} },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const postRoute = routes['/memsearch-dsh/skill-review']
    const { EventEmitter } = await import('node:events')
    const req = Object.assign(new EventEmitter(), { method: 'POST' })
    const pr = { writeHead: (s) => { pr.status = s }, end: (b) => { pr.body = JSON.parse(b) } }
    const done = postRoute.handler(req, pr)
    await new Promise((resolve) => setImmediate(resolve))
    req.emit('data', JSON.stringify({ sessionId: 'ghost', name: 'alpha', action: 'review' }))
    req.emit('end')
    await done
    assert.equal(pr.status, 404)
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('registerSkillReviewRoutes: POST open-memsearch opens existing dir, 404 for missing', async () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-open-')
  fs.mkdirSync(`${tmp}/.memsearch`, { recursive: true })
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  let opened = null
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: (m) => { opened = m } },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  const { execFile } = await import('node:child_process')
  // stub execFile so xdg-open doesn't actually fire
  const { registerSkillReviewRoutes: real } = await import('../index.js')
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const route = routes['/memsearch-dsh/open-memsearch']
    assert.ok(route, 'open-memsearch route registered')
    const { EventEmitter } = await import('node:events')

    // existing dir
    const req1 = Object.assign(new EventEmitter(), { method: 'POST' })
    const res1 = { writeHead: (s) => { res1.status = s }, end: (b) => { res1.body = JSON.parse(b) } }
    const done1 = route.handler(req1, res1)
    await new Promise((resolve) => setImmediate(resolve))
    req1.emit('data', JSON.stringify({ sessionId: 'sess-1', scope: 'memsearch' }))
    req1.emit('end')
    await done1
    assert.equal(res1.status, 200)
    assert.equal(res1.body.ok, true)
    assert.equal(res1.body.path, tmp, 'path is the memsearch dir (MEMSEARCH_DIR override)')

    // missing dir
    const req2 = Object.assign(new EventEmitter(), { method: 'POST' })
    const res2 = { writeHead: (s) => { res2.status = s }, end: (b) => { res2.body = JSON.parse(b) } }
    const done2 = route.handler(req2, res2)
    await new Promise((resolve) => setImmediate(resolve))
    req2.emit('data', JSON.stringify({ sessionId: 'sess-1', scope: 'candidates' }))
    req2.emit('end')
    await done2
    assert.equal(res2.status, 404)
    assert.equal(res2.body.ok, false)
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('registerSkillReviewRoutes: list-memsearch lists dirs/files, blocks traversal', async () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-list-')
  const outside = fs.mkdtempSync(os.tmpdir() + '/msr-list-outside-')
  fs.mkdirSync(`${tmp}/memory`, { recursive: true })
  fs.mkdirSync(`${tmp}/skill-candidates/foo`, { recursive: true })
  fs.writeFileSync(`${tmp}/memory/2026-08-22.md`, '# hello')
  fs.writeFileSync(`${tmp}/config.toml`, 'x = 1')
  fs.writeFileSync(`${tmp}/.hidden`, 'no')
  fs.symlinkSync(outside, `${tmp}/outside-link`)
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: () => {} },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const route = routes['/memsearch-dsh/list-memsearch']
    assert.ok(route, 'list route registered')

    const res = { writeHead: (s) => { res.status = s }, end: (b) => { res.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/list-memsearch' }, res)
    assert.equal(res.status, 200)
    assert.deepEqual(res.body.dirs.sort(), ['memory', 'skill-candidates'])
    assert.deepEqual(res.body.files, ['config.toml'])
    assert.ok(!res.body.files.includes('.hidden'), 'hidden skipped')

    // traversal blocked
    const res2 = { writeHead: (s) => { res2.status = s }, end: (b) => { res2.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/list-memsearch?path=..%2F..%2Fetc' }, res2)
    assert.equal(res2.status, 400)

    // A symlink inside .memsearch must not expose an outside directory.
    const res3 = { writeHead: (s) => { res3.status = s }, end: (b) => { res3.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/list-memsearch?path=outside-link' }, res3)
    assert.equal(res3.status, 400)
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

test('registerSkillReviewRoutes: read-file serves text, rejects binary/traversal/oversize', async () => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-read-')
  const outside = `${tmp}-outside.md`
  fs.mkdirSync(`${tmp}/skill-candidates/foo`, { recursive: true })
  fs.writeFileSync(`${tmp}/skill-candidates/foo/SKILL.md`, '# Foo\n\nDo the thing.\n')
  fs.writeFileSync(`${tmp}/skill-candidates/foo/meta.json`, '{"name":"foo"}')
  fs.writeFileSync(`${tmp}/blob.bin`, Buffer.from([0, 1, 2, 3]))
  fs.writeFileSync(outside, 'outside secret')
  fs.symlinkSync(outside, `${tmp}/escape.md`)
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  const ctx = {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: () => {} },
  }
  const { registerSkillReviewRoutes } = await import('../index.js')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  try {
    registerSkillReviewRoutes(ctx, webServer, 'memsearch')
    const route = routes['/memsearch-dsh/read-file']
    assert.ok(route, 'read route registered')

    // md file
    const res = { writeHead: (s) => { res.status = s }, end: (b) => { res.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/read-file?path=skill-candidates%2Ffoo%2FSKILL.md' }, res)
    assert.equal(res.status, 200)
    assert.ok(res.body.content.includes('# Foo'))

    // binary rejected
    const res2 = { writeHead: (s) => { res2.status = s }, end: (b) => { res2.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/read-file?path=blob.bin' }, res2)
    assert.equal(res2.status, 415)

    // traversal rejected
    const res3 = { writeHead: (s) => { res3.status = s }, end: (b) => { res3.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/read-file?path=..%2F..%2Fetc%2Fpasswd' }, res3)
    assert.equal(res3.status, 400)

    // A text-looking symlink must not expose a file outside .memsearch.
    const res4 = { writeHead: (s) => { res4.status = s }, end: (b) => { res4.body = JSON.parse(b) } }
    await route.handler({ method: 'GET', url: '/memsearch-dsh/read-file?path=escape.md' }, res4)
    assert.equal(res4.status, 400)
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
  }
})

// --- Memory journal routes (#966): browse / search / edit / backups / restore ---

function memoryRouteCtx() {
  return {
    get: () => ({ requestRejection: () => undefined }),
    agents: { get: () => undefined },
    logger: { warn: () => {} },
  }
}

function memoryRoutes(ctx, hooks) {
  const routes = {}
  const webServer = { register: (r) => { routes[r.path] = r } }
  registerSkillReviewRoutes(ctx, webServer, 'memsearch', hooks)
  return routes
}

const mkSink = () => {
  const sink = {}
  sink.writeHead = (s) => { sink.status = s }
  sink.end = (b) => { sink.body = JSON.parse(b) }
  return sink
}

const withMemoryDir = async (run) => {
  const tmp = fs.mkdtempSync(os.tmpdir() + '/msr-mem-')
  const prev = process.env.MEMSEARCH_DIR
  process.env.MEMSEARCH_DIR = tmp
  try {
    await run(tmp)
  } finally {
    if (prev === undefined) delete process.env.MEMSEARCH_DIR
    else process.env.MEMSEARCH_DIR = prev
    fs.rmSync(tmp, { recursive: true, force: true })
  }
}

const journalFixture = `# 2026-01-02

## Session 10:00

### 10:05
<!-- session:s1 turn:1 db:db1 -->
- first entry about milvus

### 10:06
<!-- session:s1 turn:2 db:db2 -->
- second entry
`

test('registerSkillReviewRoutes: memories lists journals; file= returns entry detail', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory/2026-01-02.md`, journalFixture)
    fs.writeFileSync(`${tmp}/memory/notes.txt`, 'ignored')
    const routes = memoryRoutes(memoryRouteCtx())

    const list = mkSink()
    await routes['/memsearch-dsh/memories'].handler({ method: 'GET', url: '/memsearch-dsh/memories?sessionId=s' }, list)
    assert.equal(list.status, 200)
    assert.deepEqual(list.body.files.map((f) => f.name), ['2026-01-02.md'])
    assert.equal(list.body.totalEntries, 2)

    const detail = mkSink()
    await routes['/memsearch-dsh/memories'].handler(
      { method: 'GET', url: '/memsearch-dsh/memories?sessionId=s&file=2026-01-02.md' }, detail)
    assert.equal(detail.status, 200)
    assert.equal(detail.body.entries.length, 2)
    assert.equal(detail.body.entries[0].id, '2026-01-02.md#0')
    assert.equal(detail.body.entries[0].session, 's1')
    assert.equal(detail.body.entries[1].turn, 2)

    const bad = mkSink()
    await routes['/memsearch-dsh/memories'].handler(
      { method: 'GET', url: '/memsearch-dsh/memories?sessionId=s&file=..%2Fescape.md' }, bad)
    assert.equal(bad.status, 400)

    const missing = mkSink()
    await routes['/memsearch-dsh/memories'].handler(
      { method: 'GET', url: '/memsearch-dsh/memories?sessionId=s&file=1999-01-01.md' }, missing)
    assert.equal(missing.status, 404)
  })
})

test('registerSkillReviewRoutes: memory-search matches entries; q is required', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory/2026-01-02.md`, journalFixture)
    const routes = memoryRoutes(memoryRouteCtx())

    const hits = mkSink()
    await routes['/memsearch-dsh/memory-search'].handler(
      { method: 'GET', url: '/memsearch-dsh/memory-search?sessionId=s&q=milvus' }, hits)
    assert.equal(hits.status, 200)
    assert.equal(hits.body.results.length, 1)
    assert.equal(hits.body.results[0].file, '2026-01-02.md')
    assert.equal(hits.body.results[0].time, '10:05')
    assert.equal(hits.body.results[0].turn, 1)
    assert.ok(hits.body.results[0].snippet.includes('milvus'))

    const noq = mkSink()
    await routes['/memsearch-dsh/memory-search'].handler(
      { method: 'GET', url: '/memsearch-dsh/memory-search?sessionId=s' }, noq)
    assert.equal(noq.status, 400)
  })
})

test('registerSkillReviewRoutes: memory-save writes, backs up, and re-indexes', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory/2026-01-02.md`, journalFixture)
    const indexed = []
    const routes = memoryRoutes(memoryRouteCtx(), { indexProject: (p) => indexed.push(p) })
    const { EventEmitter } = await import('node:events')

    const save = (body) => {
      const req = Object.assign(new EventEmitter(), { method: 'POST' })
      const res = mkSink()
      const done = routes['/memsearch-dsh/memory-save'].handler(req, res)
      return new Promise((resolve) => setImmediate(() => {
        req.emit('data', JSON.stringify(body))
        req.emit('end')
        done.then(resolve)
      })).then(() => res)
    }

    const ok = await save({ sessionId: 's', file: '2026-01-02.md', content: '# replaced' })
    assert.equal(ok.status, 200)
    assert.equal(ok.body.ok, true)
    assert.equal(fs.readFileSync(`${tmp}/memory/2026-01-02.md`, 'utf-8'), '# replaced')
    const backups = fs.readdirSync(`${tmp}/memory-backups`)
    assert.equal(backups.length, 1)
    assert.ok(backups[0].startsWith('2026-01-02.md.'), 'backup named after the journal')
    assert.equal(fs.readFileSync(`${tmp}/memory-backups/${backups[0]}`, 'utf-8'), journalFixture)
    assert.deepEqual(indexed, [process.cwd()], 're-index fired for the project')

    const badName = await save({ sessionId: 's', file: '../evil.md', content: 'x' })
    assert.equal(badName.status, 400)
    const badBody = await save({ sessionId: 's', file: '2026-01-02.md', content: 42 })
    assert.equal(badBody.status, 400)
  })
})

test('registerSkillReviewRoutes: same-second mutations keep one backup per change', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    const journal = `${tmp}/memory/2026-01-02.md`
    fs.writeFileSync(journal, 'first body')
    const first = backupMemoryFile(tmp, '2026-01-02.md')
    fs.writeFileSync(journal, 'second body')
    const second = backupMemoryFile(tmp, '2026-01-02.md')
    assert.notEqual(first, second, 'same-second backups do not share a name')
    assert.equal(fs.readFileSync(first, 'utf-8'), 'first body')
    assert.equal(fs.readFileSync(second, 'utf-8'), 'second body')

    // Both backups parse in the listing (the millisecond suffix stays
    // compatible with the backup name format) with identical savedAt.
    const routes = memoryRoutes(memoryRouteCtx())
    const list = mkSink()
    await routes['/memsearch-dsh/memory-backups'].handler(
      { method: 'GET', url: '/memsearch-dsh/memory-backups?sessionId=s' }, list)
    assert.equal(list.status, 200)
    assert.equal(list.body.backups.length, 2)
    assert.ok(list.body.backups.every((b) => b.savedAt === list.body.backups[0].savedAt),
      'both backups carry the same second')

    // Restore accepts the suffixed backup name.
    fs.writeFileSync(journal, 'current body')
    const req = Object.assign(new (await import('node:events')).EventEmitter(), { method: 'POST' })
    const res = mkSink()
    const done = routes['/memsearch-dsh/memory-restore'].handler(req, res)
    await new Promise((resolve) => setImmediate(() => {
      req.emit('data', JSON.stringify({ sessionId: 's', backup: path.basename(second) }))
      req.emit('end')
      done.then(resolve)
    }))
    assert.equal(res.status, 200)
    assert.equal(fs.readFileSync(journal, 'utf-8'), 'second body')
  })
})

test('registerSkillReviewRoutes: backup names stay unique even under millisecond collisions', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    const journal = `${tmp}/memory/2026-01-02.md`
    fs.writeFileSync(journal, 'body')
    // Occupy the plain name and every millisecond variant of the current
    // second, so the next backup can only land on the counter suffix —
    // deterministically exercising the deepest collision branch.
    const backupsDir = `${tmp}/memory-backups`
    fs.mkdirSync(backupsDir, { recursive: true })
    const now = new Date()
    const pad2 = (n) => String(n).padStart(2, '0')
    const stamp = `${now.getFullYear()}${pad2(now.getMonth() + 1)}${pad2(now.getDate())}-${pad2(now.getHours())}${pad2(now.getMinutes())}${pad2(now.getSeconds())}`
    fs.writeFileSync(path.join(backupsDir, `2026-01-02.md.${stamp}.bak`), 'plain')
    for (let ms = 0; ms < 1000; ms++) {
      fs.writeFileSync(path.join(backupsDir, `2026-01-02.md.${stamp}-${String(ms).padStart(3, '0')}.bak`), 'taken')
    }
    const first = backupMemoryFile(tmp, '2026-01-02.md')
    const second = backupMemoryFile(tmp, '2026-01-02.md')
    assert.match(path.basename(first), /-001\.bak$/, 'counter suffix disambiguates')
    assert.match(path.basename(second), /-002\.bak$/, 'each call gets its own counter')
    assert.equal(fs.readFileSync(first, 'utf-8'), 'body')
    assert.equal(fs.readFileSync(second, 'utf-8'), 'body')
  })
})

test('registerSkillReviewRoutes: memory-delete-entry splices one block and backs up', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory/2026-01-02.md`, journalFixture)
    const indexed = []
    const routes = memoryRoutes(memoryRouteCtx(), { indexProject: (p) => indexed.push(p) })
    const { EventEmitter } = await import('node:events')

    const del = (body) => {
      const req = Object.assign(new EventEmitter(), { method: 'POST' })
      const res = mkSink()
      const done = routes['/memsearch-dsh/memory-delete-entry'].handler(req, res)
      return new Promise((resolve) => setImmediate(() => {
        req.emit('data', JSON.stringify(body))
        req.emit('end')
        done.then(resolve)
      })).then(() => res)
    }

    const ok = await del({ sessionId: 's', file: '2026-01-02.md', id: '2026-01-02.md#0' })
    assert.equal(ok.status, 200)
    const remaining = fs.readFileSync(`${tmp}/memory/2026-01-02.md`, 'utf-8')
    assert.ok(!remaining.includes('10:05'), 'first entry removed')
    assert.ok(remaining.includes('10:06'), 'second entry kept')
    assert.ok(fs.readdirSync(`${tmp}/memory-backups`).length === 1)
    assert.equal(indexed.length, 1)

    const outOfRange = await del({ sessionId: 's', file: '2026-01-02.md', id: '2026-01-02.md#7' })
    assert.equal(outOfRange.status, 404)
    const mismatch = await del({ sessionId: 's', file: '2026-01-02.md', id: 'other.md#0' })
    assert.equal(mismatch.status, 400)
  })
})

test('registerSkillReviewRoutes: memory-delete-file removes and backs up; 404 when missing', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory/2026-01-02.md`, journalFixture)
    const indexed = []
    const routes = memoryRoutes(memoryRouteCtx(), { indexProject: (p) => indexed.push(p) })
    const { EventEmitter } = await import('node:events')

    const del = (body) => {
      const req = Object.assign(new EventEmitter(), { method: 'POST' })
      const res = mkSink()
      const done = routes['/memsearch-dsh/memory-delete-file'].handler(req, res)
      return new Promise((resolve) => setImmediate(() => {
        req.emit('data', JSON.stringify(body))
        req.emit('end')
        done.then(resolve)
      })).then(() => res)
    }

    const ok = await del({ sessionId: 's', file: '2026-01-02.md' })
    assert.equal(ok.status, 200)
    assert.ok(!fs.existsSync(`${tmp}/memory/2026-01-02.md`))
    const backups = fs.readdirSync(`${tmp}/memory-backups`)
    assert.equal(backups.length, 1)
    assert.equal(fs.readFileSync(`${tmp}/memory-backups/${backups[0]}`, 'utf-8'), journalFixture)
    assert.equal(indexed.length, 1)

    const gone = await del({ sessionId: 's', file: '2026-01-02.md' })
    assert.equal(gone.status, 404)
  })
})

test('registerSkillReviewRoutes: memory-backups lists newest first; restore writes content back', async () => {
  await withMemoryDir(async (tmp) => {
    fs.mkdirSync(`${tmp}/memory`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory/2026-01-02.md`, 'current body')
    fs.mkdirSync(`${tmp}/memory-backups`, { recursive: true })
    fs.writeFileSync(`${tmp}/memory-backups/2026-01-02.md.20260101-000000.bak`, 'older body')
    fs.writeFileSync(`${tmp}/memory-backups/2026-01-02.md.20260102-000000.bak`, 'newer body')
    fs.writeFileSync(`${tmp}/memory-backups/unrelated.txt`, 'ignored')
    const indexed = []
    const routes = memoryRoutes(memoryRouteCtx(), { indexProject: (p) => indexed.push(p) })
    const { EventEmitter } = await import('node:events')

    const list = mkSink()
    await routes['/memsearch-dsh/memory-backups'].handler(
      { method: 'GET', url: '/memsearch-dsh/memory-backups?sessionId=s' }, list)
    assert.equal(list.status, 200)
    assert.deepEqual(list.body.backups.map((b) => b.savedAt), ['2026-01-02 00:00:00', '2026-01-01 00:00:00'])
    assert.equal(list.body.backups[0].file, '2026-01-02.md')

    const post = (route, body) => {
      const req = Object.assign(new EventEmitter(), { method: 'POST' })
      const res = mkSink()
      const done = routes[route].handler(req, res)
      return new Promise((resolve) => setImmediate(() => {
        req.emit('data', JSON.stringify(body))
        req.emit('end')
        done.then(resolve)
      })).then(() => res)
    }

    const ok = await post('/memsearch-dsh/memory-restore', { sessionId: 's', backup: '2026-01-02.md.20260101-000000.bak' })
    assert.equal(ok.status, 200)
    assert.equal(fs.readFileSync(`${tmp}/memory/2026-01-02.md`, 'utf-8'), 'older body')
    assert.ok(ok.body.backup, 'the replaced current content got its own safety backup')
    assert.equal(indexed.length, 1)

    const bad = await post('/memsearch-dsh/memory-restore', { sessionId: 's', backup: '../escape.bak' })
    assert.equal(bad.status, 400)
    const missing = await post('/memsearch-dsh/memory-restore', { sessionId: 's', backup: '2026-01-02.md.19990101-000000.bak' })
    assert.equal(missing.status, 404)
  })
})

test('registerSkillReviewRoutes: duplicate-route failure rolls back earlier registrations for a clean retry', async () => {
  const registered = []
  const removed = []
  const webServer = {
    register: (route) => {
      if (route.path === '/memsearch-dsh/memory-search') {
        throw new Error('webserver: duplicate exact route "/memsearch-dsh/memory-search"')
      }
      registered.push(route.path)
      return () => { removed.push(route.path) }
    },
  }
  const effects = []
  const ctx = {
    ...memoryRouteCtx(),
    effect: (callback) => {
      const disposer = callback()
      if (typeof disposer === 'function') effects.push(disposer)
    },
  }
  assert.throws(
    () => registerSkillReviewRoutes(ctx, webServer, 'memsearch'),
    /duplicate exact route/,
  )
  assert.deepEqual(removed.sort(), [...registered].sort(), 'all earlier routes rolled back')
  // The fiber's effect list may run the same disposers again on disposal.
  for (const disposer of effects) disposer()
  assert.equal(removed.length, registered.length, 'double dispose is a no-op')
  // A retry after the rollback starts from a clean slate.
  const retry = memoryRoutes(memoryRouteCtx())
  assert.equal(Object.keys(retry).length, 12)
})
