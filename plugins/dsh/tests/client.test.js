import assert from 'node:assert/strict'
import fs from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'

function createHarness() {
  let cursor = 0
  let stateValues = []
  let stateSetters = []
  const refs = []
  let moduleDefinition
  let dockRenderer

  const React = {
    createElement(type, props, ...children) {
      return {
        type,
        props: {
          ...(props || {}),
          children: children.length <= 1 ? children[0] : children,
        },
      }
    },
    useState(initial) {
      const index = cursor++
      const value = index < stateValues.length ? stateValues[index] : initial
      return [value, stateSetters[index] || (() => {})]
    },
    useCallback(fn) {
      cursor++
      return fn
    },
    useEffect() {
      cursor++
    },
    useRef(initial) {
      const index = cursor++
      if (!refs[index]) refs[index] = { current: initial }
      return refs[index]
    },
  }

  const context = vm.createContext({
    window: {
      __ModuleLoader__: {
        load(definition) {
          moduleDefinition = definition
        },
      },
    },
  })
  const source = fs.readFileSync(new URL('../client.js', import.meta.url), 'utf8')
  vm.runInContext(source, context)
  const client = moduleDefinition.factory((name) => {
    assert.equal(name, 'react')
    return React
  })
  const slots = {
    inject(_name, register) {
      register()
    },
    register(_meta, renderer) {
      dockRenderer = renderer
    },
  }
  client.apply({ get: () => slots })

  function renderWith(values, setters = []) {
    cursor = 0
    stateValues = values
    stateSetters = setters
  }

  renderWith([[], false, true, {}, null, null])
  const panelElement = dockRenderer({ sessionId: 'session-1' })
  const panelTree = panelElement.type(panelElement.props)
  const browserElement = findElement(panelTree, (element) => (
    typeof element.type === 'function' && element.type.name === 'MemsearchBrowser'
  ))
  assert.ok(browserElement, 'MemsearchBrowser component is reachable from the expanded panel')

  return {
    Browser: browserElement.type,
    dockRenderer,
    context,
    renderWith,
  }
}

function visit(value, callback) {
  if (Array.isArray(value)) {
    for (const child of value) visit(child, callback)
    return
  }
  if (!value || typeof value !== 'object') return
  callback(value)
  visit(value.props?.children, callback)
}

function findElement(tree, predicate) {
  let match = null
  visit(tree, (element) => {
    if (match === null && predicate(element)) match = element
  })
  return match
}

function fileRow(tree, name) {
  return findElement(tree, (element) => {
    if (element.type !== 'div' || typeof element.props?.onClick !== 'function') return false
    let found = false
    visit(element.props.children, (child) => {
      const children = child.props?.children
      if (children === name || (Array.isArray(children) && children.includes(name))) found = true
    })
    return found
  })
}

async function flushPromises() {
  await new Promise((resolve) => setImmediate(resolve))
}

test('markdown preview renders inline styles and leaves unsafe links inert', () => {
  const { Browser, renderWith } = createHarness()
  renderWith([
    true,
    { '/': { dirs: [], files: [] } },
    { '/': true },
    null,
    { text: '**bold** *italic* `code` [guide](guide.md) [bad](javascript:alert)', ext: 'md' },
    false,
  ])
  const tree = Browser({ sessionId: 'session-1' })
  const types = []
  visit(tree, (element) => types.push(element.type))
  assert.ok(types.includes('strong'))
  assert.ok(types.includes('em'))
  assert.ok(types.includes('code'))
  const anchors = []
  visit(tree, (element) => {
    if (element.type === 'a') anchors.push(element)
  })
  assert.equal(anchors.length, 1, 'only the safe relative link is clickable')
  assert.equal(anchors[0].props.href, 'guide.md')
})

test('an older file response cannot replace a newer preview after rerender', async () => {
  const { Browser, context, renderWith } = createHarness()
  const pending = []
  const previewUpdates = []
  context.fetch = (url) => new Promise((resolve) => pending.push({ url, resolve }))

  const values = [
    true,
    { '/': { dirs: [], files: ['first.md', 'second.md'] } },
    { '/': true },
    null,
    null,
    false,
  ]
  const setters = []
  setters[4] = (value) => previewUpdates.push(value)

  renderWith(values, setters)
  const firstTree = Browser({ sessionId: 'session-1' })
  fileRow(firstTree, 'first.md').props.onClick()

  renderWith(values, setters)
  const secondTree = Browser({ sessionId: 'session-1' })
  fileRow(secondTree, 'second.md').props.onClick()
  assert.equal(pending.length, 2)

  pending[1].resolve({ ok: true, json: async () => ({ content: 'SECOND', ext: 'md' }) })
  await flushPromises()
  pending[0].resolve({ ok: true, json: async () => ({ content: 'FIRST', ext: 'md' }) })
  await flushPromises()

  assert.equal(previewUpdates.at(-1).text, 'SECOND')
  assert.ok(!previewUpdates.some((update) => update.text === 'FIRST'))
})

test('the collapsed capsule shows the real memory entry count (and pending candidates)', () => {
  const { dockRenderer, renderWith } = createHarness()
  // Panel state order: candidates, collapsed, open, dismissed, toast, busy,
  // tab, memories, query, hits, backupsOpen, backups.
  const candidates = [{
    name: 'sample-skill', status: 'candidate', description: '',
    occurrences: 0, sources: [], installedPaths: [],
  }]
  renderWith([candidates, true, false, {}, null, null, 'memory', { files: [{ name: 'a' }], totalEntries: 5 }])
  const panelElement = dockRenderer({ sessionId: 'session-1' })
  const tree = panelElement.type(panelElement.props)
  const capsule = findElement(tree, (element) => element.type === 'button' &&
    String(element.props.className || '').includes('msr-capsule'))
  assert.ok(capsule, 'collapsed capsule rendered')
  const dots = []
  visit(capsule, (element) => {
    if (String(element.props?.className || '').includes('msr-capsule-dot')) dots.push(element)
  })
  assert.deepEqual(dots.map((dot) => dot.props.children), ['5', '1'],
    'first dot counts memory entries, second counts pending candidates')
})

// --- Entries strip cache (Memory tab) -------------------------------------

// MemsearchBrowser state order: open, listings, expanded, sel, preview,
// loading, editing, draft, busy, confirm, entries, showEntries.
function journalBrowserState({ sel = '2026-01-02.md', editing = false, entries = null, showEntries = false, files = ['2026-01-02.md'] } = {}) {
  return [
    true,
    { '/': { dirs: [], files } },
    { '/': true },
    sel ? { rel: sel, name: sel, ext: 'md' } : null,
    { text: 'old body', ext: 'md' },
    false,
    editing,
    editing ? 'new body' : '',
    false,
    null,
    entries,
    showEntries,
  ]
}

function buttonByText(tree, label) {
  return findElement(tree, (element) => element.type === 'button' && element.props?.children === label)
}

function entriesHeader(tree) {
  return findElement(tree, (element) => (
    element.type === 'div' && String(element.props?.className || '').includes('msr-entries-head')
  ))
}

test('entering edit mode drops the cached entries list', () => {
  const { Browser, renderWith } = createHarness()
  const cached = [{ id: '2026-01-02.md#0', time: '10:05', session: 's1', turn: 1, preview: 'old' }]
  const values = journalBrowserState({ entries: cached, showEntries: true })
  const entriesSet = []
  const showSet = []
  const setters = []
  setters[10] = (value) => entriesSet.push(value)
  setters[11] = (value) => showSet.push(value)
  renderWith(values, setters)
  const tree = Browser({ sessionId: 'session-1' })
  buttonByText(tree, 'Edit').props.onClick()
  assert.ok(entriesSet.includes(null), 'entries cache cleared so the next expansion refetches')
  assert.ok(showSet.includes(false), 'entries strip closed while editing')
})

test('a successful save drops the cached entries list and refreshes an open strip', async () => {
  const { Browser, context, renderWith } = createHarness()
  const pending = []
  context.fetch = (url, init) => new Promise((resolve) => pending.push({ url, init, resolve }))
  const cached = [{ id: '2026-01-02.md#0', time: '10:05', session: 's1', turn: 1, preview: 'old' }]
  // Strip open while saving: possible because the entries header stays
  // clickable in edit mode, so saveEdit must both drop the cache and reload.
  const values = journalBrowserState({ editing: true, entries: cached, showEntries: true })
  const entriesSet = []
  const setters = []
  setters[10] = (value) => entriesSet.push(value)
  renderWith(values, setters)
  const tree = Browser({ sessionId: 'session-1' })
  buttonByText(tree, 'Save').props.onClick()
  const save = pending.find((p) => p.url === '/memsearch-dsh/memory-save')
  assert.ok(save, 'save posted')
  save.resolve({ ok: true, json: async () => ({ ok: true, file: '2026-01-02.md', backup: '/b/2026-01-02.md.20260101-000000.bak' }) })
  await flushPromises()
  assert.ok(entriesSet.includes(null), 'cache dropped after save — no stale entries on the next expansion')
  const reload = pending.filter((p) => p.url.includes('/memsearch-dsh/memories?'))
  assert.equal(reload.length, 1, 'the open entries strip is refreshed with fresh data')
})

test('an older entries response cannot replace a newer journal load', async () => {
  const { Browser, context, renderWith } = createHarness()
  const pending = []
  context.fetch = (url) => new Promise((resolve) => pending.push(({
    url, resolve,
  })))
  const files = ['2026-01-01.md', '2026-01-02.md']
  const entriesSet = []
  const setters = []
  setters[10] = (value) => entriesSet.push(value)

  renderWith(journalBrowserState({ sel: '2026-01-01.md', files }), setters)
  let tree = Browser({ sessionId: 'session-1' })
  entriesHeader(tree).props.onClick() // expand entries for file A (fetch #1)

  renderWith(journalBrowserState({ sel: '2026-01-01.md', files }), setters)
  tree = Browser({ sessionId: 'session-1' })
  fileRow(tree, '2026-01-02.md').props.onClick() // open file B: cache must drop

  renderWith(journalBrowserState({ sel: '2026-01-02.md', files }), setters)
  tree = Browser({ sessionId: 'session-1' })
  entriesHeader(tree).props.onClick() // expand entries for file B (fetch #2)

  const loads = pending.filter((p) => p.url.includes('/memsearch-dsh/memories?'))
  assert.equal(loads.length, 2)
  assert.ok(loads[0].url.includes('file=2026-01-01.md'))
  assert.ok(loads[1].url.includes('file=2026-01-02.md'))

  // The older response settles last; it must not overwrite the newer load.
  loads[1].resolve({ ok: true, json: async () => ({ entries: [{ id: '2026-01-02.md#0', preview: 'B' }] }) })
  await flushPromises()
  loads[0].resolve({ ok: true, json: async () => ({ entries: [{ id: '2026-01-01.md#0', preview: 'A' }] }) })
  await flushPromises()

  assert.ok(entriesSet.includes(null), 'opening file B cleared the cache')
  const applied = entriesSet.filter((value) => Array.isArray(value))
  assert.equal(applied.length, 1, 'only the newest load was applied')
  assert.equal(applied[0][0].preview, 'B')
})

test('a stale in-flight entries load cannot backfill after switching files without expanding', async () => {
  // Repro: expand A's entries (fetch in flight) → click file B (cache cleared,
  // B NOT expanded) → A's response arrives. It must not repopulate the cache:
  // the next expansion of B has to issue its own request.
  const { Browser, context, renderWith } = createHarness()
  const pending = []
  context.fetch = (url) => new Promise((resolve) => pending.push({ url, resolve }))
  const files = ['2026-01-01.md', '2026-01-02.md']
  const entriesSet = []
  const setters = []
  setters[10] = (value) => entriesSet.push(value)

  renderWith(journalBrowserState({ sel: '2026-01-01.md', files }), setters)
  let tree = Browser({ sessionId: 'session-1' })
  entriesHeader(tree).props.onClick() // loadEntries(A) in flight (seq 1)

  renderWith(journalBrowserState({ sel: '2026-01-01.md', files }), setters)
  tree = Browser({ sessionId: 'session-1' })
  fileRow(tree, '2026-01-02.md').props.onClick() // openFile(B): cache cleared, NOT expanded

  // A's response lands AFTER the switch — must be dropped by the guard.
  const loadA = pending.find((p) => p.url.includes('file=2026-01-01.md'))
  loadA.resolve({ ok: true, json: async () => ({ entries: [{ id: '2026-01-01.md#0', preview: 'A' }] }) })
  await flushPromises()
  assert.ok(entriesSet.includes(null), 'openFile(B) cleared the cache')
  assert.ok(!entriesSet.some((value) => Array.isArray(value)),
    "A's stale response did not backfill the cleared cache")

  // Expanding B now sees an empty cache and issues its own request.
  renderWith(journalBrowserState({ sel: '2026-01-02.md', files }), setters)
  tree = Browser({ sessionId: 'session-1' })
  entriesHeader(tree).props.onClick()
  const loads = pending.filter((p) => p.url.includes('/memsearch-dsh/memories?'))
  assert.equal(loads.length, 2, 'a fresh request was issued for file B')
  assert.ok(loads[1].url.includes('file=2026-01-02.md'))
  assert.ok(!entriesSet.some((value) => Array.isArray(value)), 'B entries still pending, nothing applied')
})

test('a pre-edit in-flight entries response arriving after a successful save stays dropped', async () => {
  // Repro: expand the current file's entries (fetch in flight) → Edit → Save
  // succeeds (cache cleared) → the pre-edit response arrives afterwards. The
  // cache must stay null: no backfill of pre-edit entries on the next expansion.
  const { Browser, context, renderWith } = createHarness()
  const pending = []
  context.fetch = (url, init) => new Promise((resolve) => pending.push({ url, init, resolve }))
  const entriesSet = []
  const setters = []
  setters[10] = (value) => entriesSet.push(value)

  renderWith(journalBrowserState({ sel: '2026-01-02.md' }), setters)
  let tree = Browser({ sessionId: 'session-1' })
  entriesHeader(tree).props.onClick() // pre-edit loadEntries in flight (seq 1)

  renderWith(journalBrowserState({ sel: '2026-01-02.md' }), setters)
  tree = Browser({ sessionId: 'session-1' })
  buttonByText(tree, 'Edit').props.onClick() // entering edit mode invalidates (seq 2)

  renderWith(journalBrowserState({ sel: '2026-01-02.md', editing: true }), setters)
  tree = Browser({ sessionId: 'session-1' })
  buttonByText(tree, 'Save').props.onClick()
  const save = pending.find((p) => p.url === '/memsearch-dsh/memory-save')
  save.resolve({ ok: true, json: async () => ({ ok: true, file: '2026-01-02.md', backup: '/b/x.bak' }) })
  await flushPromises()

  // The pre-edit response lands AFTER the save — must stay dropped.
  const preEdit = pending.find((p) => p.url.includes('/memsearch-dsh/memories?'))
  preEdit.resolve({ ok: true, json: async () => ({ entries: [{ id: '2026-01-02.md#0', preview: 'pre-edit' }] }) })
  await flushPromises()

  assert.ok(entriesSet.includes(null), 'save cleared the cache')
  assert.ok(!entriesSet.some((value) => Array.isArray(value)),
    'the stale pre-edit response did not backfill after the save')
  assert.equal(pending.filter((p) => p.url.includes('/memsearch-dsh/memories?')).length, 1,
    'no reload while the strip is closed; the next expansion refetches')
})
