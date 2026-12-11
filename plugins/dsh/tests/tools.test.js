// Tests for the host-side memory tools registered by the DSH plugin.
//
// The tools call the memsearch CLI in the plugin's host process; these tests
// replace that CLI with a node script (MEMSEARCH_CMD accepts a JSON argv).

import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'

import { apply } from '../index.js'

const FAKE_CLI = `const [command, ...rest] = process.argv.slice(2)
if (command === 'config') {
  // The plugin gates the tools on \`--default-collection\` support by probing
  // \`config get milvus.collection --default-collection <name>\`.
  process.stdout.write('ms_fake_00000000\\n')
} else if (command === 'search') {
  if (process.env.FAKE_FAIL === '1') {
    process.stderr.write('boom')
    process.exit(1)
  }
  process.stdout.write(JSON.stringify([
    { content: 'Keep the plan short.', source: '/mem/2026-01-02.md', heading: 'Plan', score: 0.81, chunk_hash: 'abc123' },
    { content: 'x'.repeat(3000), source: '/mem/2026-01-03.md', heading: 'Long', score: 0.42, chunk_hash: 'def456' },
  ]))
} else if (command === 'expand') {
  process.stdout.write(JSON.stringify({
    chunk_hash: rest[0], source: '/mem/2026-01-02.md', heading: 'Plan',
    start_line: 3, end_line: 9, content: 'full section',
    anchor: { session: 's1', turn: '2', transcript: '/mem/t.jsonl' },
  }))
}
`

function makeFixture() {
  const root = fs.mkdtempSync(`${os.tmpdir()}/memsearch-tools-`)
  const project = `${root}/project`
  const state = `${root}/state`
  const fakeCli = `${root}/fake-memsearch.js`
  fs.mkdirSync(project, { recursive: true })
  fs.mkdirSync(`${state}/memory`, { recursive: true })
  fs.writeFileSync(`${state}/memory/2026-01-02.md`, '# Plan\n')
  fs.writeFileSync(fakeCli, FAKE_CLI)
  return { root, project, state, fakeCli }
}

/** Apply the plugin with a minimal host context and return the registered tools. */
async function loadTools(fixture) {
  const tools = []
  const ctx = {
    baseUrl: fixture.root,
    logger: { warn: () => {}, debug: () => {} },
    tools: { register: (definition) => tools.push(definition) },
    skills: { register: () => {}, registerProvider: () => {} },
    on: () => {},
  }
  const previousCmd = process.env.MEMSEARCH_CMD
  process.env.MEMSEARCH_CMD = JSON.stringify([process.execPath, fixture.fakeCli])
  process.env.MEMSEARCH_DIR = fixture.state
  try {
    await apply(ctx, { captureEnabled: false, injectEnabled: false })
  } finally {
    if (previousCmd === undefined) delete process.env.MEMSEARCH_CMD
    else process.env.MEMSEARCH_CMD = previousCmd
  }
  return tools
}

const execFor = (fixture) => ({ agent: { session: { header: { cwd: fixture.project } } } })

test('registers memsearch_search and memsearch_expand', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    assert.deepEqual(tools.map((tool) => tool.name).sort(), ['memsearch_expand', 'memsearch_search'])
    for (const tool of tools) assert.equal(typeof tool.output.render, 'function')
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})

test('search maps CLI JSON, bounds long chunks, and reports the collection', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    const search = tools.find((tool) => tool.name === 'memsearch_search')
    const result = await search.execute({ query: 'plan', top_k: 2 }, execFor(fixture))
    assert.equal(result.results.length, 2)
    assert.equal(result.results[0].chunk_hash, 'abc123')
    assert.equal(result.results[0].score, 0.81)
    assert.ok(result.results[1].content.length <= 2000 + 120)
    assert.match(result.results[1].content, /truncated/)
    assert.match(result.collection, /^ms_/)
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})

test('expand returns the anchor when the CLI supplies one', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    const expand = tools.find((tool) => tool.name === 'memsearch_expand')
    const result = await expand.execute({ chunk_hash: 'abc123' }, execFor(fixture))
    assert.equal(result.chunk_hash, 'abc123')
    assert.equal(result.content, 'full section')
    assert.deepEqual(result.anchor, { session: 's1', turn: '2', transcript: '/mem/t.jsonl' })
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})

test('search render projects the chunks, not just a count', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    const search = tools.find((tool) => tool.name === 'memsearch_search')
    const result = await search.execute({ query: 'plan', top_k: 2 }, execFor(fixture))
    const [part] = search.output.render({ query: 'plan' }, result)
    assert.equal(part.type, 'text')
    assert.match(part.text, /Found 2 memory chunk\(s\)/)
    assert.match(part.text, /Keep the plan short\./)
    assert.match(part.text, /abc123/)
    assert.match(part.text, /\/mem\/2026-01-02\.md/)
    assert.match(part.text, /score: 0\.810/)
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})

test('expand render projects the section body', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    const expand = tools.find((tool) => tool.name === 'memsearch_expand')
    const result = await expand.execute({ chunk_hash: 'abc123' }, execFor(fixture))
    const [part] = expand.output.render({ chunk_hash: 'abc123' }, result)
    assert.match(part.text, /full section/)
    assert.match(part.text, /lines 3-9/)
    assert.match(part.text, /session: s1/)
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})

test('search handles an empty result set without a header-only body', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    const search = tools.find((tool) => tool.name === 'memsearch_search')
    const [part] = search.output.render({ query: 'none' }, { collection: 'ms_x', results: [] })
    assert.equal(part.text, 'No matching memory found.')
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})

test('search surfaces CLI failures instead of returning empty results', async () => {
  const fixture = makeFixture()
  try {
    const tools = await loadTools(fixture)
    const search = tools.find((tool) => tool.name === 'memsearch_search')
    process.env.FAKE_FAIL = '1'
    try {
      await assert.rejects(search.execute({ query: 'plan' }, execFor(fixture)))
    } finally {
      delete process.env.FAKE_FAIL
    }
  } finally {
    fs.rmSync(fixture.root, { recursive: true, force: true })
  }
})
