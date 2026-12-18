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
function injectContext(connection) {
  return {
    get: () => connection,
    inject: (deps, callback) => {
      assert.deepEqual(deps, ['connection', 'connection.authentication'])
      return Promise.resolve(callback({ connection }))
    },
    // Admitted requests run the real handlers, which resolve sessions.
    agents: { get: () => undefined },
  }
}

function admitFixture(connection) {
  const routes = []
  registerSkillReviewRoutes(injectContext(connection), { register: route => routes.push(route) }, 'memsearch')
  assert.equal(routes.length, 12)
  return routes
}

test('DSH 0.3 admit gate: admission passes request facts through the inject scope', async () => {
  const factsSeen = []
  const connection = {
    admit: (facts) => {
      factsSeen.push(facts)
      return { peer: { authenticated: true } }
    },
  }
  const routes = admitFixture(connection)
  for (const route of routes) {
    const res = response()
    await route.handler({ method: 'GET', headers: { host: 'h' }, url: '/x', socket: {} }, res)
    assert.ok(res.status !== 503 && res.status !== 403, `${route.path} admitted`)
  }
  assert.equal(factsSeen.length, 12)
  assert.deepEqual(Object.keys(factsSeen[0]).sort(), ['headers', 'method', 'socket', 'url'])
})

for (const [answer, expected] of [
  [{ rejection: 401 }, 401],
  [{ rejection: 503 }, 503],
  [{ rejection: 200 }, 403],
  [{ rejection: NaN }, 403],
  [undefined, 403],
  [null, 403],
]) {
  test(`DSH 0.3 admit gate: ${JSON.stringify(answer)} denies ${expected}`, async () => {
    const routes = admitFixture({ admit: () => answer })
    for (const route of routes) {
      const res = response()
      await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
      assert.equal(res.status, expected, route.path)
    }
  })
}

for (const [name, makeConnection] of [
  ['admit throws', () => ({ admit: () => { throw new Error('boom') } })],
  ['inject scope missing', null],
]) {
  test(`DSH 0.3 admit gate fails closed on ${name}`, async () => {
    const connection = makeConnection ? makeConnection() : { admit: () => ({ peer: {} }) }
    const ctx = injectContext(connection)
    if (name === 'admit throws') {
      // admit throws synchronously inside the scope callback
    } else {
      delete ctx.inject
    }
    const routes = []
    registerSkillReviewRoutes(ctx, { register: route => routes.push(route) }, 'memsearch')
    for (const route of routes) {
      const res = response()
      await route.handler({ method: 'GET', headers: {}, url: '/x', socket: {} }, res)
      assert.equal(res.status, 503, route.path)
      assert.equal(res.body.error, 'authentication unavailable')
    }
  })
}
