import { createRequire } from 'node:module'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import test from 'node:test'
import assert from 'node:assert/strict'
import { registerSkillReviewRoutes } from '../index.js'

/**
 * Integration assertions against the REAL @deepseek-ai/cordis shipped with a
 * local DSH runtime (the package the memsearch-dsh plugin actually runs on).
 *
 * The gate's Cordis contract is subtle — `ctx.inject()` registers a plugin
 * fiber whose callback runs asynchronously, whose return value is treated as
 * an effect (`TypeError: Invalid effect` for plain objects), and whose await
 * result is the child Fiber, never the callback's return value — so when a
 * DSH installation is present we additionally verify the whole lifecycle on
 * the genuine implementation: scope opened once per plugin lifetime, real
 * PeerAdmission answers judged per request, and route disposers released on
 * fiber disposal. Without the package (e.g. upstream CI) these tests skip;
 * routes-auth.test.js covers the same matrix with a Cordis-faithful mock.
 */
function resolveCordis() {
  const require = createRequire(import.meta.url)
  const candidates = [
    process.env.MEMSEARCH_CORDIS_PATH,
    path.join(process.env.HOME || '', '.dsh', 'profiles', 'node_modules', '@deepseek-ai', 'cordis'),
    '/usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/cordis',
  ].filter(Boolean)
  for (const dir of candidates) {
    try {
      return require.resolve('@deepseek-ai/cordis', { paths: [dir] })
    } catch { /* next candidate */ }
  }
  try {
    return require.resolve('@deepseek-ai/cordis')
  } catch {
    return null
  }
}

const cordisPath = resolveCordis()

async function waitUntil(predicate, ms, what) {
  const deadline = Date.now() + ms
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`)
    await new Promise((resolve) => setImmediate(resolve))
  }
}

if (cordisPath) {
  const { Context, Service } = await import(pathToFileURL(cordisPath).href)

  // Minimal stand-ins shaped like the real dsh-client-connection services
  // (sync `admit()` returning a PeerAdmission union, `authenticate()` on a
  // registry scoped to its providing fiber).
  class FakeAuthentication extends Service {
    constructor(ctx) {
      super(ctx, 'connection.authentication')
      this.calls = 0
    }
    authenticate(request) {
      this.calls += 1
      if (request.headers?.authorization) return { peer: { kind: 'browser', user: 'tester' } }
      return { rejection: 401 }
    }
  }

  class FakeConnection extends Service {
    constructor(ctx, authentication) {
      super(ctx, 'connection')
      this.authentication = authentication
      this.admits = 0
      this.lastRequest = null
    }
    admit(request) {
      this.admits += 1
      this.lastRequest = request
      return this.authentication.authenticate(request)
    }
  }

  test('real cordis: the admit gate rides a genuine inject scope fiber', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'msr-cordis-'))
    process.env.MEMSEARCH_DIR = dir
    const root = new Context()
    const routes = []
    const removed = []
    try {
      // Host half mounts AFTER the guest, exactly like dsh-client-connection:
      // the authentication registry first, then `connection` inside a scope
      // that declares it.
      let authentication = null
      let connection = null
      root.inject([], (hostCtx) => {
        authentication = new FakeAuthentication(hostCtx)
        hostCtx.inject(['connection.authentication'], (connectionCtx) => {
          connection = new FakeConnection(connectionCtx, authentication)
        })
      })

      // Guest half: routes + gate registered on the real context. The gate
      // must open its scope while `connection` is still absent and stay
      // pending until the host provides it.
      const webServer = {
        register: (route) => {
          routes.push(route)
          return () => { removed.push(route.path) }
        },
      }
      registerSkillReviewRoutes(root, webServer, 'memsearch')
      assert.equal(routes.length, 12)

      await waitUntil(() => connection !== null, 2000, 'host services to mount')
      const route = routes.find(r => r.path === '/memsearch-dsh/skill-candidates')
      const response = () => ({
        writeHead(status) { this.status = status },
        end(body) { this.body = JSON.parse(body) },
      })

      // Rejected first (scope just fired, no credentials): the real admit
      // answer flows through the gate untouched.
      let res = response()
      await route.handler({ method: 'GET', headers: {}, url: '/x?sessionId=none', socket: {} }, res)
      assert.equal(res.status, 401)
      assert.equal(res.body.error, 'request rejected')

      // Admitted: the handler executes with the real credential facts.
      res = response()
      await route.handler({
        method: 'GET',
        headers: { authorization: 'Bearer token', host: 'h' },
        url: '/x?sessionId=none',
        socket: {},
      }, res)
      assert.equal(res.status, 200)
      assert.deepEqual(res.body, { candidates: [] })
      assert.deepEqual(Object.keys(connection.lastRequest).sort(), ['headers', 'method', 'socket', 'url'])
      assert.equal(connection.admits, 2)
      assert.equal(authentication.calls, 2, 'every request re-runs the host verifier')
    } finally {
      delete process.env.MEMSEARCH_DIR
      fs.rmSync(dir, { recursive: true, force: true })
      // Disposal releases the plugin's child scope fiber and every route
      // disposer registered through ctx.effect.
      await root.fiber.dispose()
    }
    assert.ok(removed.length > 0, 'route disposers ran on fiber disposal')
    assert.equal(removed.length, 12, 'every registered route was removed exactly once')
  })
} else {
  test('real cordis integration: DSH runtime cordis not found on this host', (t) => {
    t.skip('set MEMSEARCH_CORDIS_PATH or install the DSH runtime to enable')
  })
}
