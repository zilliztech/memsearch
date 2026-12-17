import assert from 'node:assert/strict'
import fs from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'

function createConfigForm(options = {}) {
  const ready = options.status === undefined || options.status === 'ready'
  const value = options.hideSkillDock === undefined ? { hideSkillDock: false } : { hideSkillDock: options.hideSkillDock }
  let snapshot = {
    status: ready ? 'ready' : options.status,
    value: ready ? value : undefined,
    writable: true,
    revision: 1,
  }
  const listeners = new Set()
  const setCalls = []
  const form = {
    getSnapshot() { return snapshot },
    subscribe(listener) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    async set(field, next) {
      setCalls.push([field, next])
      if (options.failSet) return false
      snapshot = {
        ...snapshot,
        revision: snapshot.revision + 1,
        value: { ...snapshot.value, [field]: next },
      }
      for (const listener of [...listeners]) listener()
      return true
    },
  }
  return { form, setCalls }
}

function createHarness(options = {}) {
  let cursor = 0
  let stateValues = []
  let stateSetters = []
  const refs = []
  let moduleDefinition
  let dockRenderer
  let settingsRenderer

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
    useSyncExternalStore(_subscribe, getSnapshot) {
      return getSnapshot()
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
  const { form, setCalls } = createConfigForm(options)
  const locales = new Map()
  const locale = {
    register(namespace, dictionaries) {
      locales.set(namespace, dictionaries)
    },
    bind(namespace) {
      return (key) => {
        const dictionaries = locales.get(namespace)
        return (dictionaries && (dictionaries.en?.[key] ?? dictionaries.zh?.[key])) ?? key
      }
    },
  }
  const slots = {
    inject(_name, register) {
      register()
    },
    register(meta, renderer) {
      if (meta.name === 'conversation.input.dock') dockRenderer = renderer
      if (meta.name === 'settings.section') settingsRenderer = renderer
    },
  }
  const configForms = {
    get(entryId) {
      assert.equal(entryId, 'memsearch')
      return form
    },
  }
  const ctx = {
    get(name) {
      if (name === 'slots') return slots
      if (name === 'configForms') return configForms
      if (name === 'locale') return locale
      return undefined
    },
    slots,
    configForms,
    locale,
    effect(callback) {
      const dispose = callback()
      return typeof dispose === 'function' ? () => dispose() : undefined
    },
  }
  client.apply(ctx)

  function renderWith(values, setters = []) {
    cursor = 0
    stateValues = values
    stateSetters = setters
  }

  renderWith([[], false, true, {}, null, null])
  const panelElement = dockRenderer === undefined ? null : renderDock(dockRenderer)
  let Browser = null
  if (panelElement !== null) {
    const panelTree = panelElement.type(panelElement.props)
    const browserElement = findElement(panelTree, (element) => (
      typeof element.type === 'function' && element.type.name === 'MemsearchBrowser'
    ))
    assert.ok(browserElement, 'MemsearchBrowser component is reachable from the expanded panel')
    Browser = browserElement.type
  }

  return {
    Browser,
    context,
    renderWith,
    formState: { form, setCalls },
    dockRenderer,
    settingsRenderer,
    locale,
    slots,
    client,
  }
}

function renderDock(dockRenderer, props = { sessionId: 'session-1' }) {
  let element = dockRenderer(props)
  if (element !== null && typeof element.type === 'function' && element.type.name !== 'SkillReviewPanel') {
    element = element.type(element.props)
  }
  return element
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

test('dock is hidden when the persisted hideSkillDock setting is true', () => {
  const { dockRenderer } = createHarness({ hideSkillDock: true })
  assert.equal(renderDock(dockRenderer), null)
})

test('dock stays visible when settings cannot be read yet or are unavailable', () => {
  for (const status of ['loading', 'unavailable']) {
    const { dockRenderer } = createHarness({ status })
    const panel = renderDock(dockRenderer)
    assert.ok(panel, 'dock is not hidden while settings are ' + status)
    assert.equal(panel.type.name, 'SkillReviewPanel')
  }
})

test('the settings switch writes hideSkillDock true and hides the dock', async () => {
  const h = createHarness()
  h.renderWith([])
  const page = h.settingsRenderer({ close() {} })
  assert.ok(page, 'the MemSearch settings page is registered')
  const tree = page.type(page.props)
  const toggle = findElement(tree, (element) => element.props?.role === 'switch')
  assert.ok(toggle, 'the settings page renders a switch')
  assert.equal(toggle.props['aria-checked'], false)
  await toggle.props.onClick()
  await flushPromises()
  assert.deepEqual(h.formState.setCalls, [['hideSkillDock', true]])
  assert.equal(h.formState.form.getSnapshot().value.hideSkillDock, true)
  assert.equal(renderDock(h.dockRenderer), null)
})

test('the settings switch reflects and reverses an already hidden dock', async () => {
  const h = createHarness({ hideSkillDock: true })
  h.renderWith([])
  const page = h.settingsRenderer({ close() {} })
  const tree = page.type(page.props)
  const toggle = findElement(tree, (element) => element.props?.role === 'switch')
  assert.equal(toggle.props['aria-checked'], true)
  await toggle.props.onClick()
  await flushPromises()
  assert.deepEqual(h.formState.setCalls, [['hideSkillDock', false]])
  assert.ok(renderDock(h.dockRenderer), 'the dock is visible again after switching it off')
})
