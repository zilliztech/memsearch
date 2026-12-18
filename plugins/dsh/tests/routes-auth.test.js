import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import assert from 'node:assert/strict'
import { registerSkillReviewRoutes } from '../index.js'

function fixture(get) {
  const routes = []
  const ctx = {
    get,
    agents: { get: () => { throw new Error('rejected requests must not access sessions') } },
  }
  registerSkillReviewRoutes(ctx, { register: route => routes.push(route) }, 'memsearch')
  assert.equal(routes.length, 12)
  return routes
}

function response() {
  return {
    writeHead(status) { this.status = status },
    end(body) { this.body = JSON.parse(body) },
  }
}

async function flush() {
  await new Promise((resolve) => setImmediate(resolve))
}

for (const status of [401, 403]) {
  test(`all HTTP routes honor DSH rejection ${status} before reading or executing`, async () => {
    const headers = { host: '127.0.0.1:3080', origin: 'http://127.0.0.1:3081' }
    let checked = 0
    const routes = fixture(name => {
      assert.equal(name, 'connection')
      return { requestRejection(request) {
        assert.deepEqual(Object.keys(request), ['headers'])
        assert.equal(request.headers, headers)
        checked++
        return status
      } }
    })
    for (const route of routes) {
      const res = response()
      await route.handler({
        method: 'POST', headers,
        get url() { throw new Error('must not parse rejected request') },
        on() { throw new Error('must not read rejected request body') },
      }, res)
      assert.equal(res.status, status, route.path)
    }
    assert.equal(checked, 12)
  })
}

for (const [name, get] of [
  ['missing service', () => undefined],
  ['missing API', () => ({})],
  ['lookup failure', () => { throw new Error('unavailable') }],
  ['authentication failure', () => ({ requestRejection() { throw new Error('unavailable') } })],
]) {
  test(`all HTTP routes fail closed on ${name}`, async () => {
    for (const route of fixture(get)) {
      const res = response()
      await route.handler({ headers: {} }, res)
      assert.equal(res.status, 503, route.path)
      assert.equal(res.body.error, 'authentication unavailable')
    }
  })
}

test('routes resolve authentication on every request, including after late mount or disposal', async () => {
  let connection
  const routes = fixture(() => connection)
  for (const status of [503, 405, 401, 503]) {
    connection = status === 503 ? undefined : {
      requestRejection: () => status === 405 ? undefined : 401,
    }
    for (const route of routes) {
      const res = response()
      await route.handler({ method: 'DELETE', headers: {} }, res)
      assert.equal(res.status, status, route.path)
    }
  }
})

// DSH 0.3 removed Connection.requestRejection in favour of admit(); the gate
// must feature-detect it, run it inside a ['connection',
// 'connection.authentication'] inject scope, and keep the legacy path intact.
//
// The inject mock mirrors real Cordis semantics (verified against the DSH
// runtime's @deepseek-ai/cordis in tests/cordis-integration.test.js):
//   - `ctx.inject(deps, callback)` registers a plugin fiber and returns a
//     thenable resolving to that FIBER — never to the callback's return
//     value, which does not propagate;
//   - the callback runs asynchronously, once its dependencies resolve;
//   - a callback return value is treated as an effect — a plain object
//     throws `TypeError: Invalid effect` (exactly the trap the previous
//     implementation fell into).
function cordisLikeInject(connection, options = {}) {
  const state = { fibers: 0, started: 0, depNames: null }
  const isInvalidEffect = (value) => {
    if (value === undefined || value === null) return false // empty effect
    if (typeof value === 'function') return false // disposer
    if (typeof value !== 'object') return true
    if (typeof value.then === 'function') return false // thenable
    if (Symbol.iterator in value || Symbol.asyncIterator in value) return false
    return true // plain object → TypeError: Invalid effect
  }
  const inject = (deps, callback) => {
    state.depNames = deps
    state.fibers += 1
    if (options.neverStart) {
      // A fiber stuck waiting for its dependencies: never starts, never settles.
      return { uid: state.fibers, then: () => {} }
    }
    let settle
    const promise = new Promise((resolve, reject) => { settle = { resolve, reject } })
    promise.catch(() => {}) // a rejecting fiber must not crash the test runner
    queueMicrotask(() => {
      state.started += 1
      let returned
      try {
        returned = callback({ connection })
      } catch (error) {
        settle.reject(error)
        return
      }
      if (isInvalidEffect(returned)) {
        settle.reject(new TypeError('Invalid effect'))
        return
      }
      settle.resolve({ uid: state.fibers, status: 'loaded' })
    })
    return promise
  }
  return { inject, state }
}

function admitFixture(connection, options, hooks = {}) {
  const routes = []
  const { inject, state } = cordisLikeInject(connection, options)
  const ctx = {
    get: () => connection,
    inject,
    // Admitted requests run the real handlers, which resolve sessions.
    agents: { get: () => undefined },
  }
  registerSkillReviewRoutes(ctx, { register: route => routes.push(route) }, 'memsearch', hooks)
  assert.equal(routes.length, 12)
  return { routes, state }
}

test('DSH 0.3 admit gate: admission passes request facts through the inject scope', async () => {
  const factsSeen = []
  const connection = {
    admit: (facts) => {
      factsSeen.push(facts)
      return { peer: { authenticated: true } }
    },
  }
  const { routes, state } = admitFixture(connection)
  assert.deepEqual(state.depNames, ['connection', 'connection.authentication'])
  await flush() // the scope fiber fires asynchronously, once deps resolve
  assert.equal(state.fibers, 1, 'exactly one scope fiber for the plugin lifetime')
  for (const route of routes) {
    const res = response()
    await route.handler({ method: 'GET', headers: { host: 'h' }, url: '/x', socket: {} }, res)
    assert.ok(res.status !== 503 && res.status !== 403, `${route.path} admitted`)
  }
  assert.equal(factsSeen.length, 12)
  assert.deepEqual(Object.keys(factsSeen[0]).sort(), ['headers', 'method', 'socket', 'url'])
  // Repeated rounds reuse the same scope: no per-request child fibers.
  for (let round = 0; round < 3; round++) {
    for (const route of routes) {
      const res = response()
      await route.handler({ method: 'GET', headers: { host: 'h' }, url: '/x', socket: {} }, res)
      assert.ok(res.status !== 503 && res.status !== 403, `${route.path} admitted again`)
    }
  }
  assert.equal(state.fibers, 1, 'no fiber accumulation across repeated requests')
})

test('DSH 0.3 admit gate: answers come from admit(), never from the awaited fiber', async () => {
  // Regression guard for the previous implementation, which awaited
  // ctx.inject() and therefore judged the Fiber object itself: a `{ peer }`
  // answer blew up as `TypeError: Invalid effect` (503) and an undefined
  // answer fail-opened. The inject mock reproduces both semantics faithfully,
  // so a 401 here can only originate from the admit answer.
  const connection = { admit: () => ({ rejection: 401 }) }
  const { routes } = admitFixture(connection)
  await flush()
  for (const route of routes) {
    const res = response()
    await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
    assert.equal(res.status, 401, route.path)
    assert.equal(res.body.error, 'request rejected', route.path)
  }
})

test('DSH 0.3 admit gate: an admitted request executes the real handler', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'msr-admit-'))
  process.env.MEMSEARCH_DIR = dir
  try {
    const connection = { admit: () => ({ peer: { kind: 'browser' } }) }
    const { routes } = admitFixture(connection)
    await flush()
    const route = routes.find(r => r.path === '/memsearch-dsh/skill-candidates')
    const res = response()
    await route.handler({ method: 'GET', headers: {}, url: '/x?sessionId=none', socket: {} }, res)
    assert.equal(res.status, 200)
    assert.deepEqual(res.body, { candidates: [] })
  } finally {
    delete process.env.MEMSEARCH_DIR
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('DSH 0.3 admit gate: an async admit answer is awaited before judging', async () => {
  const connection = { admit: () => Promise.resolve({ rejection: 403 }) }
  const { routes } = admitFixture(connection)
  await flush()
  for (const route of routes) {
    const res = response()
    await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
    assert.equal(res.status, 403, route.path)
  }
})

test('DSH 0.3 admit gate: a request racing the starting scope is still judged by admit', async () => {
  // A request arriving before the scope fiber has fired waits for the scope;
  // the verdict must come from the real admit answer, never from the pending
  // gate (no fail-open) or an unresolved 503 while the scope is one microtask
  // away.
  const connection = { admit: () => ({ rejection: 401 }) }
  const { routes } = admitFixture(connection)
  const res = response()
  await routes[0].handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
  assert.equal(res.status, 401)
})

for (const [answer, expected] of [
  [{ rejection: 401 }, 401],
  [{ rejection: 503 }, 503],
  [{ rejection: 200 }, 403],
  [{ rejection: 700 }, 403],
  [{ rejection: NaN }, 403],
  [{ rejection: 401.5 }, 403],
  [undefined, 403],
  [null, 403],
  [{}, 403],
  [{ unrelated: true }, 403],
]) {
  test(`DSH 0.3 admit gate: ${JSON.stringify(answer)} denies ${expected}`, async () => {
    const { routes } = admitFixture({ admit: () => answer })
    await flush()
    for (const route of routes) {
      const res = response()
      await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
      assert.equal(res.status, expected, route.path)
    }
  })
}

test('DSH 0.3 admit gate fails closed when admit throws', async () => {
  const { routes, state } = admitFixture({ admit: () => { throw new Error('boom') } })
  await flush()
  for (const route of routes) {
    const res = response()
    await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
    assert.equal(res.status, 503, route.path)
    assert.equal(res.body.error, 'authentication unavailable')
  }
  assert.equal(state.started, 1, 'the throwing admit never spawns extra fibers')
})

test('DSH 0.3 admit gate: no ctx.inject capability fails closed immediately', async () => {
  const routes = []
  const ctx = {
    get: () => ({ admit: () => ({ peer: {} }) }),
    agents: { get: () => undefined },
  }
  registerSkillReviewRoutes(ctx, { register: route => routes.push(route) }, 'memsearch')
  assert.equal(routes.length, 12)
  await flush()
  for (const route of routes) {
    const res = response()
    await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
    assert.equal(res.status, 503, route.path)
    assert.equal(res.body.error, 'authentication unavailable')
  }
})

test('DSH 0.3 admit gate: a scope that never resolves fails closed after its budget', async () => {
  const connection = { admit: () => ({ peer: {} }) }
  const routes = []
  const { inject, state } = cordisLikeInject(connection, { neverStart: true })
  const ctx = { get: () => connection, inject, agents: { get: () => undefined } }
  registerSkillReviewRoutes(ctx, { register: route => routes.push(route) }, 'memsearch', { authTimeoutMs: 20 })
  assert.equal(routes.length, 12)
  // The gate's fail-closed timer is unref'd (it must never hold a live
  // process open), so this test has to keep the event loop alive itself
  // for every handler call that waits out the budget.
  const holdOpen = setTimeout(() => {}, 30000)
  const started = Date.now()
  try {
    const res = response()
    await routes[0].handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
    assert.ok(Date.now() - started >= 15, 'waited out the fail-closed budget')
    assert.equal(res.status, 503)
    assert.equal(res.body.error, 'authentication unavailable')
    for (const route of routes.slice(1, 3)) {
      const late = response()
      await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, late)
      assert.equal(late.status, 503, route.path)
    }
  } finally {
    clearTimeout(holdOpen)
  }
  assert.equal(state.started, 0, 'the stuck scope fiber never ran the callback')
})
