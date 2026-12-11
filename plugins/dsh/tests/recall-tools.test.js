import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import { join } from 'node:path'

import { createIndexRegistry, createMutex, registerRecallTools, runExpand, runSearch } from '../recall.js'
import { deriveCollection } from '../index.js'

/**
 * A fake `memsearch` CLI that records every argument (one per line, then an
 * `--argv-end--` marker, then the process cwd) and answers `search` / `expand`
 * with fixture payloads. Arguments are logged one per line so tests can prove
 * the query travels as a single argv element — no shell interpretation.
 */
async function withFakeCli({ searchResult, expandResult, searchError = '' } = {}, body) {
  const root = fs.mkdtempSync(join(os.tmpdir(), 'memsearch-recall-'))
  const fakeBin = join(root, 'bin')
  const projectDir = join(root, 'project')
  const callLog = join(root, 'memsearch-args.log')
  fs.mkdirSync(fakeBin, { recursive: true })
  fs.mkdirSync(projectDir, { recursive: true })
  let script = '#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg" >> "$MEMSEARCH_TEST_CALL_LOG"; done\n'
  script += 'printf \'%s\\n\' "cwd=$PWD" >> "$MEMSEARCH_TEST_CALL_LOG"\n'
  script += 'printf \'%s\\n\' "--argv-end--" >> "$MEMSEARCH_TEST_CALL_LOG"\n'
  if (searchResult !== undefined) {
    fs.writeFileSync(join(root, 'search-result.json'), JSON.stringify(searchResult), 'utf-8')
    script += 'if [ "$1" = "search" ]; then cat "$MEMSEARCH_TEST_SEARCH_RESULT"; exit 0; fi\n'
  }
  if (expandResult !== undefined) {
    fs.writeFileSync(join(root, 'expand-result.json'), JSON.stringify(expandResult), 'utf-8')
    script += 'if [ "$1" = "expand" ]; then cat "$MEMSEARCH_TEST_EXPAND_RESULT"; exit 0; fi\n'
  }
  if (searchError) {
    script += 'if [ "$1" = "search" ]; then echo "$MEMSEARCH_TEST_SEARCH_ERROR" >&2; exit 1; fi\n'
  }
  script += 'exit 0\n'
  fs.writeFileSync(join(fakeBin, 'memsearch'), script, 'utf-8')
  fs.chmodSync(join(fakeBin, 'memsearch'), 0o755)

  const previousPath = process.env.PATH
  process.env.PATH = `${fakeBin}:${previousPath}`
  process.env.MEMSEARCH_TEST_CALL_LOG = callLog
  if (searchResult !== undefined) process.env.MEMSEARCH_TEST_SEARCH_RESULT = join(root, 'search-result.json')
  if (expandResult !== undefined) process.env.MEMSEARCH_TEST_EXPAND_RESULT = join(root, 'expand-result.json')
  if (searchError) process.env.MEMSEARCH_TEST_SEARCH_ERROR = searchError

  /** Split the log into per-invocation groups: [...argv, 'cwd=<dir>'] each. */
  const readInvocations = () => {
    const lines = fs.existsSync(callLog) ? fs.readFileSync(callLog, 'utf-8').split('\n').filter(Boolean) : []
    const out = []
    let current = []
    for (const line of lines) {
      if (line === '--argv-end--') { out.push(current); current = []; continue }
      current.push(line)
    }
    if (current.length) out.push(current)
    return out
  }

  const deps = {
    memsearchCmd: ['memsearch'],
    embeddingArgs: () => [],
    projectDirFor: (session) => session?.header?.cwd || projectDir,
    resolveCollection: (dir) => deriveCollection(dir),
  }

  try {
    await body({ root, projectDir, deps, readInvocations })
  } finally {
    if (previousPath === undefined) delete process.env.PATH
    else process.env.PATH = previousPath
    for (const key of ['MEMSEARCH_TEST_CALL_LOG', 'MEMSEARCH_TEST_SEARCH_RESULT', 'MEMSEARCH_TEST_EXPAND_RESULT', 'MEMSEARCH_TEST_SEARCH_ERROR']) {
      delete process.env[key]
    }
    fs.rmSync(root, { recursive: true, force: true })
  }
}

test('runSearch passes the query as one argv element and returns parsed JSON hits', async () => {
  const hits = [{ chunk_hash: 'abc123', source: 'memory/day.md', score: 0.42, content: 'decision text' }]
  await withFakeCli({ searchResult: hits }, async ({ projectDir, deps, readInvocations }) => {
    const result = await runSearch(deps, {
      projectDir,
      collection: deriveCollection(projectDir),
      query: 'release "v2" decision with $HOME and ;rm -rf',
      topK: 3,
    })
    assert.deepEqual(result, hits)
    const [invocation] = readInvocations()
    assert.deepEqual(invocation.slice(0, 3), ['search', 'release "v2" decision with $HOME and ;rm -rf', '--top-k'])
    assert.equal(invocation[3], '3')
    assert.ok(invocation.includes('--default-collection'))
    assert.ok(invocation.includes('--json-output'))
    assert.ok(invocation.includes(deriveCollection(projectDir)))
    assert.equal(invocation[invocation.length - 1], `cwd=${projectDir}`)
  })
})

test('runSearch defaults topK to 5 and passes sourcePrefix and milvusUri when set', async () => {
  await withFakeCli({ searchResult: [] }, async ({ projectDir, deps, readInvocations }) => {
    const result = await runSearch(deps, {
      projectDir,
      collection: 'col',
      milvusUri: 'http://milvus:19530',
      query: 'q',
      topK: 'not-a-number',
      sourcePrefix: '/project/.memsearch',
    })
    assert.deepEqual(result, [])
    const [invocation] = readInvocations()
    assert.deepEqual(invocation.slice(0, 2), ['search', 'q'])
    assert.deepEqual(invocation.slice(2, 4), ['--top-k', '5'])
    assert.deepEqual(invocation.slice(4, 6), ['--source-prefix', '/project/.memsearch'])
    assert.deepEqual(invocation.slice(6, 8), ['--milvus-uri', 'http://milvus:19530'])
    assert.ok(invocation.includes('--default-collection'))
  })
})

test('runSearch rejects empty queries and CLI failures with readable messages', async () => {
  await withFakeCli({ searchResult: [] }, async ({ projectDir, deps }) => {
    await assert.rejects(
      () => runSearch(deps, { projectDir, collection: 'col', query: '   ' }),
      /query must be a nonempty string/,
    )
  })
  await withFakeCli({ searchError: 'Milvus error (code 1): Open local milvus failed' }, async ({ projectDir }) => {
    const deps = {
      memsearchCmd: ['memsearch'],
      embeddingArgs: () => [],
      projectDirFor: () => projectDir,
      resolveCollection: (dir) => deriveCollection(dir),
    }
    await assert.rejects(
      () => runSearch(deps, { projectDir, collection: 'col', query: 'q' }),
      /Open local milvus failed/,
    )
  })
})

test('runExpand returns the parsed section payload', async () => {
  const section = {
    chunk_hash: 'abc123',
    source: 'memory/day.md',
    heading: 'Decisions',
    start_line: 1,
    end_line: 9,
    content: '# Decisions\nwe chose X',
    anchor: { session: 's1', turn: '2', transcript: 'db.sqlite3' },
  }
  await withFakeCli({ expandResult: section }, async ({ projectDir, deps, readInvocations }) => {
    const result = await runExpand(deps, { projectDir, collection: 'col', chunkHash: 'abc123' })
    assert.deepEqual(result, section)
    const [invocation] = readInvocations()
    assert.deepEqual(invocation.slice(0, 4), ['expand', 'abc123', '--default-collection', 'col'])
    assert.ok(invocation.includes('--json-output'))
  })
})

test('runSearch waits for pending background indexes before opening the store', async () => {
  await withFakeCli({ searchResult: [] }, async ({ projectDir, deps, readInvocations }) => {
    const registry = createIndexRegistry()
    let settleIndex
    registry.track(new Promise((resolve) => { settleIndex = resolve }))
    const guarded = { ...deps, indexRegistry: registry, indexFlushTimeoutMs: 5000 }
    const pending = runSearch(guarded, { projectDir, collection: 'col', query: 'q' })
    // Give the pending call a few macrotasks to (wrongly) spawn while the
    // index is still running — it must not.
    for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve))
    assert.equal(readInvocations().length, 0)
    settleIndex()
    await pending
    assert.equal(readInvocations().length, 1)
  })
})

test('registerRecallTools registers both tools and executes search end to end', async () => {
  const hits = [{ chunk_hash: 'h1', content: 'x' }]
  await withFakeCli({ searchResult: hits }, async ({ projectDir, deps, readInvocations }) => {
    const registered = []
    const ctx = {
      logger: { warn: () => {}, debug: () => {} },
      tools: { register: (tool) => registered.push(tool) },
    }
    const names = registerRecallTools(ctx, { milvusUri: '' }, { ...deps, indexRegistry: createIndexRegistry() })
    assert.deepEqual(names, ['memsearch_search', 'memsearch_expand'])
    assert.equal(registered.length, 2)

    const search = registered[0]
    assert.equal(search.name, 'memsearch_search')
    assert.deepEqual(search.parameters.required, ['query'])
    const result = await search.execute('call-1', { query: 'past decisions', topK: 2 }, { session: { header: { cwd: projectDir } } })
    const [invocation] = readInvocations()
    assert.deepEqual(invocation.slice(0, 4), ['search', 'past decisions', '--top-k', '2'])
    assert.deepEqual(JSON.parse(result.content[0].text), hits)
  })
})

test('registerRecallTools falls back to ctx.get("tools") and reports tool failures as text', async () => {
  await withFakeCli({ searchError: 'lock held' }, async ({ projectDir, deps }) => {
    const services = []
    const ctx = {
      logger: { warn: () => {}, debug: () => {} },
      get(name) { return name === 'tools' ? { register: (tool) => services.push(tool) } : undefined },
    }
    const names = registerRecallTools(ctx, { milvusUri: '' }, { ...deps, projectDirFor: () => projectDir })
    assert.deepEqual(names, ['memsearch_search', 'memsearch_expand'])
    const search = services[0]
    const result = await search.execute({ query: 'q' })
    assert.match(result.content[0].text, /MemSearch search failed: lock held/)
  })
})

test('registerRecallTools skips when the host has no tool service or the feature is off', async () => {
  await withFakeCli({ searchResult: [] }, async ({ projectDir, deps }) => {
    const warnings = []
    const debugs = []
    const ctx = {
      logger: { warn: (m) => warnings.push(m), debug: (m) => debugs.push(m) },
      get: () => undefined,
    }
    // No tool service: no registration, no warn (older hosts stay quiet).
    assert.deepEqual(registerRecallTools(ctx, {}, { ...deps, projectDirFor: () => projectDir, logger: ctx.logger }), [])
    assert.deepEqual(warnings, [])
    assert.ok(debugs.some((m) => m.includes('skill-only')))

    // Feature off: skipped before the service is even inspected.
    const registerCalls = []
    assert.deepEqual(
      registerRecallTools({ tools: { register: (t) => registerCalls.push(t) } }, { recallToolEnabled: false }, {}),
      [],
    )
    assert.deepEqual(registerCalls, [])
  })
})

test('concurrent tool calls are serialized so they never contend for the store lock', async () => {
  await withFakeCli({ searchResult: [] }, async ({ projectDir, deps, readInvocations }) => {
    const registered = []
    const ctx = { logger: { warn: () => {}, debug: () => {} }, tools: { register: (tool) => registered.push(tool) } }
    registerRecallTools(ctx, { milvusUri: '' }, { ...deps, projectDirFor: () => projectDir })
    const search = registered[0]
    // Fire several overlapping calls; the mutex lanes them into distinct
    // invocations instead of parallel store opens.
    await Promise.all([
      search.execute('c1', { query: 'one' }),
      search.execute('c2', { query: 'two' }),
      search.execute('c3', { query: 'three' }),
    ])
    const invocations = readInvocations()
    assert.equal(invocations.length, 3)
    assert.deepEqual(invocations.map((inv) => inv[1]), ['one', 'two', 'three'])
  })
})

test('createMutex runs tasks in submission order and isolates failures', async () => {
  const mutex = createMutex()
  const order = []
  const first = mutex(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20))
    order.push('a')
    return 'a'
  })
  const second = mutex(async () => {
    order.push('b')
    throw new Error('boom')
  })
  const third = mutex(async () => order.push('c'))
  assert.equal(await first, 'a')
  await assert.rejects(() => second, /boom/)
  await third
  assert.deepEqual(order, ['a', 'b', 'c'])
})
