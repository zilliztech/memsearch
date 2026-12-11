/**
 * memsearch-dsh — MemSearch plugin for DeepSeek Harness.
 *
 * Gives DSH persistent, cross-agent memory on top of memsearch:
 *
 *   capture  — every completed turn from the `session/event` stream is
 *              summarized (memsearch-managed `[llm.providers.*]` or a one-shot
 *              DSH headless agent, see `summarizeMode`) and appended to
 *              `<project>/.memsearch/memory/YYYY-MM-DD.md` alongside the other
 *              platform plugins (Claude Code, Codex, OpenClaw, OpenCode). The
 *              anchor format is identical, so DSH writes join the same shared
 *              memory store. Processing is fire-and-forget: each turn is
 *              summarized and written asynchronously, serialized so LLM calls
 *              never overlap, with `captureExists` dedup so a turn is recorded
 *              exactly once even across restarts.
 *   inject   — before the first model step of each turn, `agent/pre-step`
 *              reminds the agent to use memory-recall when past context is
 *              useful. The agent chooses when to search through the skill.
 *   recall   — registers a `memory-recall` skill (search → expand → transcript)
 *              that the model can invoke through the native `skill` tool.
 *
 * The plugin is a plain ESM module with no build step. It is installed into a
 * DSH profile via `dsh plugin --profile <name> add <path>` (pnpm link), where
 * the package.json `dsh.bundle` declaration points at `cordis.patch.yml`.
 *
 * @module memsearch-dsh
 */

import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { commandForSkill, detectPythonCmd, execCommand, execCommandSync, findExecutable, killProcessTree, parseCommand, spawnCommand } from './runtime.js'
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  readdirSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { createRequire } from 'node:module'
import { homedir } from 'node:os'
import { basename, dirname, extname, isAbsolute, join, relative, resolve, parse, sep } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))

/**
 * Cordis plugin name; also the producer identity behind the
 * `plugin:memsearch` source kind on injected messages.
 */
export const name = 'memsearch'

/** Services this plugin needs before `apply()` runs. */
export const inject = ['agents', 'tools', 'skills', 'sessionPersistence']

const DEFAULT_AGENT_NAME = 'DeepSeek Harness'
const RECALL_HINT = '[memsearch] Recall available if needed. Use the memory-recall skill when the question could benefit from past sessions, decisions, or work in this project.'
const SUMMARIZE_TIMEOUT_MS = 30000
const CAPTURE_MAX_CHARS = 6000
const DAILY_FILE_RE = /^\d{4}-\d{2}-\d{2}\.md$/
const MAINTENANCE_INTERVAL_MS = 6 * 60 * 60 * 1000 // 6h; runner's due-state gates actual runs
// Three sequential tasks, each allowed ten minutes, plus startup and cleanup.
const MAINTENANCE_TIMEOUT_MS = (3 * 600 + 60) * 1000

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

let dshLlmModule = null

/**
 * Lazily load `@deepseek-ai/dsh-llm` for its `createUserMessage` factory.
 *
 * This plugin is installed as an out-of-tree package (pnpm `link:`), so its
 * real directory is outside the DSH workspace and Node's bare-specifier walk
 * from `import.meta.url` cannot see the DSH packages. DSH maintains a flat
 * module fallback at `$DSH_HOME/profiles/node_modules` covering the whole app
 * dependency closure — the documented "bundles come from the installation"
 * contract — reachable by Node's parent-directory walk from any profile. The
 * loader anchors `ctx.baseUrl` at the profile directory, so we resolve through
 * a `createRequire` there and `import()` the resolved absolute path. When the
 * package is genuinely unreachable we fall back to building the same message
 * shape inline so injection never hard-fails the plugin.
 * @param ctx - the Cordis context (its `baseUrl` is the profile dir).
 * @returns the dsh-llm module namespace, or `null` when unresolvable.
 */
async function loadDshLlm(ctx) {
  if (dshLlmModule) return dshLlmModule
  dshLlmModule = (async () => {
    try {
      let anchor = import.meta.url
      if (ctx?.baseUrl) {
        const base = String(ctx.baseUrl)
        anchor = pathToFileURL(join(base.startsWith('file:') ? fileURLToPath(base) : base, '_memsearch.js')).href
      }
      const resolved = createRequire(anchor).resolve('@deepseek-ai/dsh-llm')
      return await import(pathToFileURL(resolved).href)
    } catch {
      return null
    }
  })()
  return dshLlmModule
}

/**
 * Build one producer-attributed user message carrying the memory block.
 *
 * The source kind is producer-owned: session format V4 rejects the retired
 * shared `kind: 'plugin'` wrapper, and the framework's convention for a
 * plugin producer is `plugin:<plugin name>` — the same kind the released
 * V3-to-V4 migration assigns to this producer's historical rows.
 *
 * @param ctx - the Cordis context (profile anchor for dsh-llm resolution).
 * @param text - the rendered memory block.
 * @returns a frozen `UserMessage` with a producer-owned snapshot source.
 */
async function createMemoryMessage(ctx, text) {
  const dshLlm = await loadDshLlm(ctx)
  if (dshLlm?.createUserMessage) {
    return dshLlm.createUserMessage({
      content: [{ type: 'text', text }],
      source: {
        kind: `plugin:${name}`,
        form: 'snapshot',
        sections: [{ name, text }],
      },
    })
  }
  return Object.freeze({
    id: crypto.randomUUID(),
    role: 'user',
    content: [{ type: 'text', text }],
    source: {
      kind: `plugin:${name}`,
      form: 'snapshot',
      sections: [{ name, text }],
    },
  })
}

/** Resolve an installed CLI or the existing uvx route. */
function detectMemsearchCmd() {
  if (process.env.MEMSEARCH_CMD) return parseCommand(process.env.MEMSEARCH_CMD, 'MEMSEARCH_CMD')
  const executable = findExecutable('memsearch')
  if (executable) return [executable]
  const uvx = findExecutable(join(homedir(), '.local', 'bin', 'uvx')) || findExecutable('uvx')
  return uvx ? [uvx, '--from', 'memsearch[onnx]', 'memsearch'] : ['memsearch']
}

/** Preserve derive-collection.sh's physical path and collection naming. */
function deriveCollection(projectDir, override) {
  if (override) return override
  const absoluteInput = isAbsolute(projectDir) ? projectDir : `${process.cwd()}${sep}${projectDir}`
  // Match the shell helpers and OpenCode, including Windows short-path spelling.
  const realpath = process.platform === 'win32' ? realpathSync : realpathSync.native
  let absolute
  try {
    // Preserve symlink/.. semantics before any lexical normalization.
    absolute = realpath(absoluteInput)
  } catch {
    absolute = parse(absoluteInput).root
    const parts = absoluteInput.slice(absolute.length).split(process.platform === 'win32' ? /[\\/]/ : /\//)
    for (const part of parts) {
      const candidate = join(absolute, part)
      try { absolute = realpath(candidate) } catch { absolute = candidate }
    }
  }
  absolute = normalizeCollectionPath(absolute)
  const sanitized = basename(absolute)
    .replace(/[A-Z]/g, letter => letter.toLowerCase())
    .replace(/[^a-z0-9]/g, '_').replace(/_+/g, '_').replace(/^_|_$/g, '').slice(0, 40)
  const hash = createHash('sha256').update(absolute).digest('hex').slice(0, 8)
  return `ms_${sanitized}_${hash}`
}

/**
 * Use the same Windows path separators as the shell helpers and OpenCode's
 * native fallback so the same project shares one default collection.
 */
export function normalizeCollectionPath(absolute) {
  if (process.platform !== 'win32') return absolute
  return absolute.replaceAll('\\', '/')
}

function requireDefaultCollectionSupport(memsearchCmd, projectDir, collection) {
  try {
    execCommandSync(
      memsearchCmd,
      ['config', 'get', 'milvus.collection', '--default-collection', collection],
      {
        cwd: projectDir,
        encoding: 'utf-8',
        timeout: 5000,
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    )
  } catch (error) {
    if (error.code === 'ENOENT') {
      throw dependencyError('MemSearch CLI not found; install memsearch on PATH or set MEMSEARCH_CMD to its executable path')
    }
    throw new Error(
      'Installed memsearch CLI is incompatible with this plugin; ' +
        '--default-collection support is required. Upgrade memsearch core and the plugin together.',
    )
  }
}

/**
 * Read a dotted value from the memsearch config (e.g. `plugins.dsh.summarize.provider`).
 *
 * Tolerant of older memsearch installs that predate the `dsh` plugin section:
 * a missing key, missing binary, or any failure returns `null` (treated as
 * "not configured") instead of throwing — so the plugin never breaks on a
 * user's existing memsearch version.
 */
/**
 * Read a dotted memsearch config value. Returns `{ ok, value }` so callers can
 * tell "successfully read and the value is empty" from "the command failed or
 * timed out". A failure must not be mistaken for an authoritative "not
 * configured": a slow/absent memsearch (e.g. first uvx run) would otherwise
 * silently flip auto mode to the wrong backend.
 */
function readMemsearchConfigValue(memsearchCmd, key) {
  try {
    const result = execCommandSync(memsearchCmd, ['config', 'get', key], {
      encoding: 'utf-8',
      timeout: 5000,
      stdio: ['ignore', 'pipe', 'ignore'],
    })
    return { ok: true, value: result.trim() || null }
  } catch {
    return { ok: false, value: null }
  }
}

/**
 * Resolve the effective summarization backend for `summarizeMode`.
 *
 * - explicit `custom-llm` / `dsh-headless` pin the backend;
 * - unset (auto) mirrors the other platform plugins: if the user configured a
 *   provider under `[plugins.dsh.summarize]` (memsearch config), use the
 *   lightweight `custom-llm` route; otherwise fall back to `dsh-headless`
 *   (zero-config DSH agent).
 *
 * A read failure of `[plugins.dsh.summarize]` is NOT treated as "not
 * configured": it is logged (via `logger`) and falls back to `dsh-headless`
 * rather than silently picking a backend the user may not have intended.
 * An unknown explicit mode is also logged and treated as auto.
 *
 * Returns `{ mode, provider, model }` where provider/model carry the
 * memsearch-config values when auto resolved them.
 */
function resolveSummarizeMode(memsearchCmd, opts, config, logger) {
  if (opts.summarizeMode === 'custom-llm' || opts.summarizeMode === 'dsh-headless') {
    return {
      mode: opts.summarizeMode,
      provider: opts.summarizeProvider,
      model: opts.summarizeModel,
    }
  }
  if (opts.summarizeMode !== undefined && opts.summarizeMode !== 'auto') {
    logger?.warn?.(`[memsearch] unknown summarizeMode '${opts.summarizeMode}'; treating as auto`)
  }
  // auto: consult memsearch config [plugins.dsh.summarize], aligned with the
  // other platform plugins. Tolerate missing section / older memsearch.
  const provider = readMemsearchConfigValue(memsearchCmd, 'plugins.dsh.summarize.provider')
  if (!provider.ok) {
    logger?.warn?.(
      '[memsearch] could not read [plugins.dsh.summarize] provider from memsearch config; using dsh-headless',
    )
    return { mode: 'dsh-headless', provider: opts.summarizeProvider, model: opts.summarizeModel }
  }
  if (provider.value) {
    const model = readMemsearchConfigValue(memsearchCmd, 'plugins.dsh.summarize.model')
    const enabled = readMemsearchConfigValue(memsearchCmd, 'plugins.dsh.summarize.enabled')
    if (enabled.ok && (enabled.value === null || enabled.value === 'true')) {
      return { mode: 'custom-llm', provider: provider.value, model: model.ok ? model.value || '' : '' }
    }
  }
  return { mode: 'dsh-headless', provider: opts.summarizeProvider, model: opts.summarizeModel }
}

/** Project directory for a session (its durable cwd) or the process cwd. */
function projectDirFor(session) {
  return session?.header?.cwd || process.cwd()
}

/**
 * Memory directory for a project. `MEMSEARCH_DIR` (explicit → global scope)
 * wins, mirroring the other platform plugins; otherwise `<project>/.memsearch`.
 */
function memsearchDirFor(projectDir) {
  return process.env.MEMSEARCH_DIR || join(projectDir, '.memsearch')
}

/** `[User]`/`[Assistant]` text from a message's content blocks. */
function textFromContent(content) {
  return (Array.isArray(content) ? content : [])
    .filter((block) => block && block.type === 'text' && typeof block.text === 'string')
    .map((block) => block.text)
    .join('\n')
    .trim()
}

/** True when the memory directory holds at least one daily markdown file. */
function hasMemoryFiles(memoryDir) {
  try {
    return readdirSync(memoryDir).some((file) => DAILY_FILE_RE.test(file))
  } catch {
    return false
  }
}

/** Local YYYY-MM-DD date string. */
function todayStr() {
  const now = new Date()
  const pad = (n) => String(n).padStart(2, '0')
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
}

/** Local HH:MM time string. */
function hhmmStr() {
  const now = new Date()
  const pad = (n) => String(n).padStart(2, '0')
  return `${pad(now.getHours())}:${pad(now.getMinutes())}`
}

// ---------------------------------------------------------------------------
// Index (memsearch CLI)
// ---------------------------------------------------------------------------

/**
 * `--milvus-uri '<uri>'` CLI flag when a dedicated Milvus is configured for the
 * profile; empty otherwise (memsearch falls back to its own config).
 */
function milvusUriFlag(milvusUri) {
  return milvusUri ? ['--milvus-uri', milvusUri] : []
}

/** Select the local embedding default only for an unconfigured project. */
function embeddingFlag(projectDir) {
  return !existsSync(join(homedir(), '.memsearch', 'config.toml')) &&
    !existsSync(join(projectDir, '.memsearch.toml'))
    ? ['--provider', 'onnx'] : []
}

/** Fire-and-forget `memsearch index` refresh for a project. */
function indexMemory(ctx, memsearchCmd, memoryDir, collection, projectDir, milvusUri) {
  if (!existsSync(memoryDir)) return
  // Detach on POSIX so indexing can outlive a headless session. On Windows,
  // keep windowsHide effective and keep the host alive until indexing finishes.
  const child = execCommand(memsearchCmd,
    ['index', memoryDir, ...embeddingFlag(projectDir), ...milvusUriFlag(milvusUri), '--default-collection', collection], {
    cwd: projectDir,
    timeout: 120000,
    maxBuffer: 4 * 1024 * 1024,
    detached: process.platform !== 'win32',
    stdio: 'ignore',
    env: { ...process.env, MEMSEARCH_NO_WATCH: '1' },
  }, (error) => {
    if (error) ctx.logger.warn(`[memsearch] background index failed: ${error.message}`)
  })
  if (process.platform !== 'win32') child.unref()
}

/**
 * Run the shared maintenance runner (PROJECT.md / USER.md upkeep and
 * memory-to-skill distillation) for a project, fire-and-forget.
 *
 * Mirrors the other platform plugins: the runner is a due-state machine —
 * each task runs at most once per `min_interval_hours` and only when
 * `[plugins.dsh.<task>].enabled` is true in memsearch config. A missing
 * memsearch CLI or python3 is a no-op (the runner also checks internally).
 */
function runMaintenance(ctx, projectDir, memsearchDir) {
  const runner = join(PLUGIN_DIR, 'scripts', 'maintenance-runner.py')
  if (!existsSync(runner)) return
  const python = detectPythonCmd()
  if (!python) return
  const child = execCommand(python,
    [runner, '--platform', 'dsh', '--project-dir', projectDir, '--memsearch-dir', memsearchDir], {
    cwd: projectDir,
    timeout: MAINTENANCE_TIMEOUT_MS,
    maxBuffer: 4 * 1024 * 1024,
    detached: process.platform !== 'win32',
    stdio: 'ignore',
    env: { ...process.env, MEMSEARCH_NO_WATCH: '1' },
  }, (error) => {
    if (error) ctx.logger.warn(`[memsearch] maintenance run failed: ${error.message}`)
  })
  if (process.platform !== 'win32') child.unref()
}

// ---------------------------------------------------------------------------
// Skill review panel (host side)
// ---------------------------------------------------------------------------

/**
 * Read every skill candidate from the `.memsearch/skill-candidates` directory.
 *
 * The candidates directory is the shared memory-to-skill output across all
 * platform plugins (git-tracked, never auto-installed). Each subdirectory
 * carries a `meta.json` plus a `SKILL.md` draft; a candidate whose status is
 * `candidate` is pending human review, `installed` means it was already
 * copied to an agent skill directory.
 * @param memsearchDir - the project's `.memsearch` directory.
 * @returns a stable array of candidate summaries (pending first, then name).
 */
function listSkillCandidates(memsearchDir) {
  const candidatesDir = join(memsearchDir, 'skill-candidates')
  let entries
  try {
    entries = readdirSync(candidatesDir, { withFileTypes: true })
  } catch {
    return []
  }
  const out = []
  for (const entry of entries) {
    if (!entry.isDirectory()) continue
    const metaPath = join(candidatesDir, entry.name, 'meta.json')
    let meta
    try {
      meta = JSON.parse(readFileSync(metaPath, 'utf-8'))
    } catch {
      continue // malformed or missing meta — not a candidate
    }
    out.push({
      name: meta.name || entry.name,
      status: meta.status || 'candidate',
      description: typeof meta.description === 'string' ? meta.description : '',
      occurrences: typeof meta.occurrences === 'number' ? meta.occurrences : 0,
      sources: Array.isArray(meta.sources) ? meta.sources : [],
      reason: typeof meta.reason === 'string' ? meta.reason : '',
      installedPaths: Array.isArray(meta.installed_paths) ? meta.installed_paths : [],
      updatedAt: meta.updated_at || meta.created_at || '',
    })
  }
  out.sort((a, b) => {
    const pa = a.status === 'candidate' ? 0 : 1
    const pb = b.status === 'candidate' ? 0 : 1
    return pa - pb || a.name.localeCompare(b.name)
  })
  return out
}

/**
 * Resolve the install target directory for a distilled skill on DSH.
 *
 * Mirrors the other platform plugins: the destination is the first entry of
 * `plugins.<agent>.memory_to_skill.paths` in memsearch config when the user
 * set one (relative entries resolve against the project dir). Bare `~` and
 * `~/` expand against the home directory; Windows also accepts a backslash
 * after `~`. Otherwise use DSH's default user-agents skill directory
 * (`~/.agents/skills`), which the
 * `skill-filesystem` provider watches and loads automatically.
 */
function resolveSkillInstallTarget(memsearchCmd, projectDir) {
  try {
    // `config get` renders lists with Python repr, not JSON. Use the CLI's
    // existing machine-readable interface without changing scalar consumers.
    const output = execCommandSync(memsearchCmd, ['config', 'list', '--json-output'], {
      encoding: 'utf-8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'],
    })
    const paths = JSON.parse(output)?.plugins?.dsh?.memory_to_skill?.paths
    if (Array.isArray(paths) && paths.length > 0) {
      const first = String(paths[0])
      if (first === '~') return homedir()
      if (first.startsWith('~/') || first.startsWith(`~${sep}`)) return join(homedir(), first.slice(2))
      return resolve(projectDir, first)
    }
  } catch { /* fall through to the DSH default */ }
  return join(process.env.HOME || '', '.agents', 'skills')
}

/** Hard cap for read-file payloads (protects the browser from huge files). */
const READ_FILE_MAX_BYTES = 256 * 1024

/** File extensions the read-only preview may serve (text only). */
const TEXT_FILE_EXTS = new Set(['md', 'markdown', 'json', 'txt', 'toml', 'yml', 'yaml', 'sh', 'py', 'js', 'ts'])

/**
 * Resolve `rel` inside `root` and reject anything that escapes the root
 * (path traversal). Returns the absolute path or null.
 */
function safeJoinWithin(root, rel) {
  const abs = resolve(root, rel || '.')
  const rootResolved = resolve(root)
  return pathIsWithin(rootResolved, abs) ? abs : null
}

/** Return true when `target` is `root` or one of its descendants. */
function pathIsWithin(root, target) {
  const rel = relative(root, target)
  return rel === '' || (rel !== '..' && !rel.startsWith(`..${sep}`) && !isAbsolute(rel))
}

/**
 * Resolve symlinks for an existing candidate and reject targets outside the
 * real memory root. `undefined` means one of the paths does not exist.
 */
function realPathWithin(root, candidate) {
  try {
    const rootReal = realpathSync(root)
    const candidateReal = realpathSync(candidate)
    return pathIsWithin(rootReal, candidateReal) ? candidateReal : null
  } catch {
    return undefined
  }
}

/**
 * Register the browser-facing skill-review JSON routes on the web server.
 *
 * The memsearch plugin mounts early (base bundle layer), before the DSH web
 * server service is provided, so this must be called with the service already
 * available — `apply` retries until it is (see the wait loop) and headless
 * profiles never see it, so no routes are registered there.
 */
function registerSkillReviewRoutes(ctx, webServer, memsearchCmd) {
  const readJsonBody = (req) => new Promise((resolve) => {
    let body = ''
    req.on('data', (chunk) => { body += chunk })
    req.on('end', () => {
      try { resolve(JSON.parse(body || '{}')) } catch { resolve({}) }
    })
  })
  const sendJson = (res, status, payload) => {
    res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' })
    res.end(JSON.stringify(payload))
  }
  const registerAuthenticatedRoute = (route) => webServer.register({
    ...route,
    handler: (req, res) => {
      let rejection
      try {
        // The connection service mounts after this plugin. Resolve it for each
        // request and reuse DSH's authentication and Host/Origin policy.
        const connection = ctx.get('connection')
        rejection = typeof connection?.requestRejection === 'function'
          ? connection.requestRejection({ headers: req.headers })
          : 503
      } catch {
        rejection = 503
      }
      if (rejection !== undefined) {
        return sendJson(res, rejection, {
          error: rejection === 503 ? 'authentication unavailable' : 'request rejected',
        })
      }
      return route.handler(req, res)
    },
  })
  // Project dir for a session id (its durable cwd), else the process cwd.
  // A long-lived web surface serves many projects, so we never assume the
  // boot dir is the only one (mirrors the capture path).
  //
  // Resolution order: a live agent's session cwd, then the session's persisted
  // header cwd (session headers are immutable), then the process cwd. The
  // middle step matters on multi-session web surfaces: merely browsing a
  // conversation does not materialize a live agent for it, so without the
  // persisted lookup every such request fell back to the boot dir and the
  // review panel read the wrong project's `.memsearch`.
  const persistedCwdCache = new Map()
  const persistedProjectDir = async (sessionId) => {
    if (persistedCwdCache.has(sessionId)) return persistedCwdCache.get(sessionId)
    let cwd = undefined
    try {
      const stat = await ctx.sessionPersistence?.stat?.(sessionId)
      cwd = stat?.header?.cwd
    } catch { /* unknown or unreadable session — keep the boot-dir fallback */ }
    if (typeof cwd === 'string' && cwd) persistedCwdCache.set(sessionId, cwd)
    return cwd
  }
  const projectDirForSession = async (sessionId) => {
    const agent = ctx.agents?.get?.(sessionId)
    const liveCwd = projectDirFor(agent?.session)
    if (agent?.session?.header?.cwd) return liveCwd
    return (await persistedProjectDir(sessionId)) || liveCwd
  }

  registerAuthenticatedRoute({
    kind: 'exact',
    path: '/memsearch-dsh/skill-candidates',
    handler: async (req, res) => {
      if (req.method !== 'GET') return sendJson(res, 405, { error: 'method not allowed' })
      const sessionId = new URL(req.url, 'http://localhost').searchParams.get('sessionId')
      const projectDir = await projectDirForSession(sessionId)
      const memoryDir = memsearchDirFor(projectDir)
      sendJson(res, 200, { candidates: listSkillCandidates(memoryDir) })
    },
  })

  registerAuthenticatedRoute({
    kind: 'exact',
    path: '/memsearch-dsh/skill-review',
    handler: async (req, res) => {
      if (req.method !== 'POST') return sendJson(res, 405, { error: 'method not allowed' })
      const body = await readJsonBody(req)
      const { sessionId, name, action } = body
      if (!name || (action !== 'review' && action !== 'install')) {
        return sendJson(res, 400, { error: 'name and action (review|install) are required' })
      }
      if (action === 'review') {
        // Non-blocking: queue a user message into the live agent's inbox.
        // The agent picks it up on the next turn (never interrupts a running
        // turn, never asks the human via a blocking dialog).
        const agent = ctx.agents?.get?.(sessionId)
        if (!agent) {
          return sendJson(res, 404, { error: `no live agent for session ${sessionId}` })
        }
        const text =
          `[memsearch] Skill candidate "${name}" is ready for review.\n\n` +
          `Read the candidate at .memsearch/skill-candidates/${name}/ (SKILL.md plus meta.json), ` +
          `verify it against the cited memory journals, decide whether it is worth installing, ` +
          `and report your recommendation to the user. Installation stays a manual step: ` +
          `memsearch skills install ${name} --path <dir>.`
        const message = await createMemoryMessage(ctx, text)
        agent.inbox.append('next-turn', message)
        return sendJson(res, 200, { ok: true, action, name, injected: true })
      }
      // install: background `memsearch skills install` to the resolved target.
      // Run independently of the UI; detach on POSIX and hide the console on
      // Windows, keeping its host alive until installation finishes. The skill
      // watcher picks up the new SKILL.md automatically.
      const projectDir = await projectDirForSession(sessionId)
      const target = resolveSkillInstallTarget(memsearchCmd, projectDir)
      const child = execCommand(memsearchCmd, ['skills', 'install', name, '--path', target], {
        cwd: projectDir,
        timeout: 60000,
        maxBuffer: 4 * 1024 * 1024,
        detached: process.platform !== 'win32',
        stdio: 'ignore',
        env: { ...process.env, MEMSEARCH_NO_WATCH: '1' },
      }, (error) => {
        if (error) ctx.logger.warn(`[memsearch] skill install failed: ${error.message}`)
      })
      if (process.platform !== 'win32') child.unref()
      return sendJson(res, 200, { ok: true, action, name, started: true, target })
    },
  })

  registerAuthenticatedRoute({
    kind: 'exact',
    path: '/memsearch-dsh/open-memsearch',
    handler: async (req, res) => {
      if (req.method !== 'POST') return sendJson(res, 405, { error: 'method not allowed' })
      const body = await readJsonBody(req)
      const { sessionId, scope } = body // scope: 'memsearch' (default) | 'candidates'
      const projectDir = await projectDirForSession(sessionId)
      const memsearchDir = memsearchDirFor(projectDir)
      const dir = scope === 'candidates' ? join(memsearchDir, 'skill-candidates') : memsearchDir
      if (!existsSync(dir)) {
        return sendJson(res, 404, { ok: false, error: `no such directory: ${dir}`, path: dir })
      }
      // Open the directory in the local file manager (xdg-open on Linux). The
      // response is success regardless of whether a desktop is present; the
      // path is returned so the client can show it if nothing opens.
      const child = execFile('xdg-open', [dir], {
        detached: true,
        stdio: 'ignore',
        timeout: 10000,
      }, (error) => {
        if (error) ctx.logger.warn(`[memsearch] open dir failed: ${error.message}`)
      })
      child.unref()
      return sendJson(res, 200, { ok: true, path: dir })
    },
  })

  registerAuthenticatedRoute({
    kind: 'exact',
    path: '/memsearch-dsh/list-memsearch',
    handler: async (req, res) => {
      if (req.method !== 'GET') return sendJson(res, 405, { error: 'method not allowed' })
      const sessionId = new URL(req.url, 'http://localhost').searchParams.get('sessionId')
      const relPath = new URL(req.url, 'http://localhost').searchParams.get('path') || ''
      const projectDir = await projectDirForSession(sessionId)
      const memsearchDir = memsearchDirFor(projectDir)
      // Only ever list inside the project's .memsearch tree.
      const abs = safeJoinWithin(memsearchDir, relPath)
      if (abs === null) return sendJson(res, 400, { error: 'path outside .memsearch' })
      const realAbs = realPathWithin(memsearchDir, abs)
      if (realAbs === null) return sendJson(res, 400, { error: 'path outside .memsearch' })
      if (realAbs === undefined) {
        return sendJson(res, 404, { error: `no such directory: ${abs}`, path: abs })
      }
      let entries = []
      try {
        entries = readdirSync(realAbs, { withFileTypes: true })
      } catch {
        return sendJson(res, 404, { error: `no such directory: ${abs}`, path: abs })
      }
      const dirs = []
      const files = []
      for (const e of entries) {
        if (e.name.startsWith('.')) continue // skip hidden (e.g. .git inside candidates)
        if (e.isDirectory()) dirs.push(e.name)
        else if (e.isFile()) files.push(e.name)
      }
      dirs.sort()
      files.sort()
      sendJson(res, 200, {
        path: abs,
        rel: relPath,
        dirs,
        files,
      })
    },
  })

  registerAuthenticatedRoute({
    kind: 'exact',
    path: '/memsearch-dsh/read-file',
    handler: async (req, res) => {
      if (req.method !== 'GET') return sendJson(res, 405, { error: 'method not allowed' })
      const sessionId = new URL(req.url, 'http://localhost').searchParams.get('sessionId')
      const relPath = new URL(req.url, 'http://localhost').searchParams.get('path') || ''
      const projectDir = await projectDirForSession(sessionId)
      const memsearchDir = memsearchDirFor(projectDir)
      const abs = safeJoinWithin(memsearchDir, relPath)
      if (abs === null) return sendJson(res, 400, { error: 'path outside .memsearch' })
      const realAbs = realPathWithin(memsearchDir, abs)
      if (realAbs === null) return sendJson(res, 400, { error: 'path outside .memsearch' })
      if (realAbs === undefined) {
        return sendJson(res, 404, { error: `no such file: ${abs}`, path: abs })
      }
      let stat
      try {
        stat = statSync(realAbs)
      } catch {
        return sendJson(res, 404, { error: `no such file: ${abs}`, path: abs })
      }
      if (!stat.isFile()) return sendJson(res, 400, { error: 'not a file' })
      if (stat.size > READ_FILE_MAX_BYTES) {
        return sendJson(res, 413, { error: `file too large (${stat.size} bytes, max ${READ_FILE_MAX_BYTES})` })
      }
      const ext = extname(realAbs).slice(1).toLowerCase()
      if (!TEXT_FILE_EXTS.has(ext)) {
        return sendJson(res, 415, { error: `unsupported file type: .${ext}` })
      }
      let content
      try {
        content = readFileSync(realAbs, 'utf-8')
      } catch {
        return sendJson(res, 500, { error: 'read failed' })
      }
      sendJson(res, 200, { path: abs, rel: relPath, name: basename(abs), ext, content })
    },
  })
}

// ---------------------------------------------------------------------------
// Capture
// ---------------------------------------------------------------------------

/** Resolve the durable session artifact path for an anchor's `db:` field. */
function sessionLogPath(ctx, session) {
  try {
    const location = ctx.sessionPersistence?.locate?.(session?.header)
    if (location && typeof location.path === 'string' && location.path) {
      return location.path
    }
  } catch { /* leave empty */ }
  return ''
}

/**
 * Render one completed turn as `[User]`/`[Assistant]` text for the summarizer
 * (and as the raw body when summarization is disabled). Returns null when the
 * turn carries no genuine user message.
 */
function renderTurn(session, turnEndEvent) {
  const turn = turnEndEvent?.data?.turn
  if (turn === undefined) return null
  // DSH Session replaced its public `events` array with `snapshotEvents()`.
  // Prefer its immutable projection, but treat a throwing, malformed, empty,
  // or incomplete projection as unusable and retry the legacy events array.
  // Once a complete snapshot turn is found, its content is authoritative.
  let snapshot
  if (typeof session?.snapshotEvents === 'function') {
    try {
      snapshot = session.snapshotEvents()
    } catch { /* retry the legacy projection */ }
  }

  const findTurn = (events) => {
    if (!Array.isArray(events) || events.length === 0) return null

    // Prefer the exact event that triggered capture. Identity works for the
    // legacy array; seq works for immutable projections. Otherwise the latest
    // matching end is the safest choice when malformed input repeats a turn.
    let endIndex = events.findIndex(
      (event) => event === turnEndEvent
        && event?.type === 'turn/end'
        && event?.data?.turn === turn,
    )
    if (endIndex < 0 && Number.isSafeInteger(turnEndEvent?.seq)) {
      endIndex = events.findIndex(
        (event) => event?.seq === turnEndEvent.seq
          && event?.type === 'turn/end'
          && event?.data?.turn === turn,
      )
    }
    if (endIndex < 0) {
      endIndex = events.findLastIndex(
        (event) => event?.type === 'turn/end' && event?.data?.turn === turn,
      )
    }
    if (endIndex < 0) return null

    let startIndex = -1
    for (let index = endIndex - 1; index >= 0; index -= 1) {
      const event = events[index]
      if (event?.type === 'turn/start' && event?.data?.turn === turn) {
        startIndex = index
        break
      }
    }
    if (startIndex < 0) return null
    return events.slice(startIndex + 1, endIndex)
  }

  let turnEvents = findTurn(snapshot)
  if (turnEvents === null && session?.events !== snapshot) {
    turnEvents = findTurn(session?.events)
  }
  if (turnEvents === null) return null

  const lines = [`=== Turn ${turn} ===`]
  let hasUser = false
  for (const event of turnEvents) {
    if (event?.type === 'user/message') {
      if (event.data?.source?.kind !== 'user') continue
      const text = textFromContent(event.data?.content)
      if (!text) continue
      lines.push('', `[User]: ${text}`)
      hasUser = true
    } else if (event?.type === 'assistant/message') {
      const text = textFromContent(event.data?.message?.content)
      if (!text) continue
      lines.push('', `[Assistant]: ${text}`)
    } else if (event?.type === 'tool/call' && event.data?.name) {
      lines.push('', `[Tool call]: ${event.data.name}`)
    }
  }
  if (!hasUser) return null
  const render = lines.join('\n').slice(0, CAPTURE_MAX_CHARS).trim()
  if (render.length <= 10) return null
  return render
}

/** True when a session/turn anchor already exists in any daily memory file. */
function captureExists(memoryDir, sessionId, turn) {
  let files
  try {
    files = readdirSync(memoryDir)
  } catch {
    return false
  }
  const anchor = `<!-- session:${sessionId} turn:${turn} `
  for (const file of files) {
    if (!DAILY_FILE_RE.test(file)) continue
    try {
      if (readFileSync(join(memoryDir, file), 'utf-8').includes(anchor)) return true
    } catch { /* skip unreadable file */ }
  }
  return false
}

/** Append a captured turn to the daily memory file (shared 4-platform format). */
function writeCapture(memoryDir, body, sessionId, turn, dbPath) {
  mkdirSync(memoryDir, { recursive: true })
  const today = todayStr()
  const hhmm = hhmmStr()
  const file = join(memoryDir, `${today}.md`)
  if (!existsSync(file)) {
    writeFileSync(file, `# ${today}\n\n## Session ${hhmm}\n\n`, 'utf-8')
  }
  const anchor = `<!-- session:${sessionId} turn:${turn} db:${dbPath} -->\n`
  const entry = `### ${hhmm}\n${anchor}${body}\n\n`
  appendFileSync(file, entry, 'utf-8')
}

// ---------------------------------------------------------------------------
// Summarization (two modes, selected by `summarizeMode`)
// ---------------------------------------------------------------------------

/**
 * Replace unpaired UTF-16 surrogate code units with U+FFFD.
 *
 * Transcripts can carry lone surrogates (e.g. from console-captured text).
 * Normalize them explicitly so UTF-8 streams and platform argv conversion
 * produce the same replacement text instead of relying on implicit behavior.
 */
function sanitizeSurrogates(text) {
  return String(text).replace(
    /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g,
    '\uFFFD',
  )
}

/** Collect one summarizer child exactly once, waiting for close after timeout. */
function collectSummarizerChild(child, {
  input,
  timeoutMs,
  timeoutMessage,
  exitMessage,
}) {
  return new Promise((resolve, reject) => {
    let stdout = ''
    let stderr = ''
    let processError = null
    let stdinError = null
    let timedOut = false

    child.stdout?.setEncoding('utf8')
    child.stderr?.setEncoding('utf8')
    child.stdout?.on('data', (data) => { stdout += data })
    child.stderr?.on('data', (data) => { stderr += data })
    child.once('error', (error) => { processError ??= error })
    child.stdin?.once('error', (error) => {
      stdinError ??= error
      killProcessTree(child)
    })

    const timer = setTimeout(() => {
      timedOut = true
      killProcessTree(child)
    }, timeoutMs)
    timer.unref?.()

    child.once('close', (code) => {
      clearTimeout(timer)
      if (timedOut) {
        reject(new Error(timeoutMessage))
      } else if (processError) {
        reject(processError)
      } else if (stdinError) {
        reject(stdinError)
      } else if (code === 0) {
        resolve(stdout.trim() || null)
      } else {
        reject(new Error(stderr.trim() || `${exitMessage} ${code}`))
      }
    })

    if (input !== undefined) {
      try {
        child.stdin.end(input)
      } catch (error) {
        stdinError = error
        killProcessTree(child)
      }
    }
  })
}

/**
 * Summarize one rendered turn via scripts/summarize.py — the memsearch-managed
 * `[llm.providers.*]` route (the `custom-llm` mode). Lightweight: a single
 * python process, no DSH boot. Model/provider come from memsearch config
 * (`[plugins.dsh.summarize]` → `[llm.providers.*]`), resolved by
 * `resolveSummarizeMode` into `opts.summarizeProvider` / `opts.summarizeModel`.
 */
function summarizeCustomLlm(opts, render, projectDir) {
  const args = [
    join(PLUGIN_DIR, 'scripts', 'summarize.py'),
    '--agent-name', opts.agentName,
    '--project-dir', projectDir,
  ]
  if (opts.summarizeProvider) args.push('--provider', opts.summarizeProvider)
  if (opts.summarizeModel) args.push('--model', opts.summarizeModel)
  const python = detectPythonCmd()
  if (!python) return Promise.reject(dependencyError('Python 3 not found; install Python 3 on PATH or set MEMSEARCH_PYTHON to its executable path'))
  const child = spawnCommand(python, args, {
    cwd: projectDir,
    detached: process.platform !== 'win32',
  })
  return collectSummarizerChild(child, {
    input: sanitizeSurrogates(render),
    timeoutMs: opts.summarizeTimeoutMs ?? SUMMARIZE_TIMEOUT_MS,
    timeoutMessage: 'summarization timed out',
    exitMessage: 'summarize.py exited with status',
  })
}

/** Prefer explicit configuration, then PATH and the standard pnpm location. */
function detectDshCmd() {
  if (process.env.DSH_CLI) return parseCommand(process.env.DSH_CLI, 'DSH_CLI')
  const executable = findExecutable('dsh') || findExecutable(join(homedir(), '.local', 'share', 'pnpm', 'dsh'))
  return executable ? [executable] : null
}

function dependencyError(message) {
  const error = new Error(message)
  error.code = 'MEMSEARCH_DEPENDENCY_MISSING'
  return error
}

/**
 * Summarize one rendered turn by booting a one-shot DSH headless agent
 * (`dsh --profile headless`), mirroring how the Claude Code / Codex / OpenCode
 * plugins reuse their own agent's headless mode with a small model.
 *
 * The headless profile is the same one the user already has; the plugin does
 * not manage its bundles. The sub-agent's model is the deployment's
 * `agent-default-model` — which the user layer of `~/.dsh/settings.yaml`
 * (`agent-default-model:` section, the same selection the Web UI models
 * settings writes) overrides with highest priority. A `--patch` overlay on
 * `agent-default-model` sits below the user layer and is silently ignored
 * when the user document sets the section, so this mode intentionally does
 * NOT patch the model: the model is whatever the user configured in DSH
 * (Web UI model picker → `settings.yaml`). The `[plugins.dsh.summarize]`
 * provider/model therefore apply only to the `custom-llm` mode
 * (see `summarizeCustomLlm`).
 *
 * Recursion guard: the sub-agent is booted with `MEMSEARCH_DSH_SUMMARIZE=1`.
 * This plugin checks that flag in `apply()` and, when set, skips capture,
 * injection, and skill registration — so the summarizer's own session never
 * gets re-captured and re-summarized in an infinite loop.
 */
function summarizeHeadless(ctx, opts, render, projectDir) {
  const dshCmd = detectDshCmd()
  if (!dshCmd) {
    return Promise.reject(dependencyError('dsh CLI not found; enable the Desktop Manage dsh Command entry or set DSH_CLI for summarizeMode=dsh-headless'))
  }
  try {
    const promptFile = join(PLUGIN_DIR, 'prompts', 'summarize.txt')
    let systemPrompt
    try {
      systemPrompt = readFileSync(promptFile, 'utf-8').replaceAll('{{AGENT_NAME}}', opts.agentName)
    } catch {
      systemPrompt = `You are a third-person note-taker for {{AGENT_NAME}}. Record the following transcript as 2-10 bullet points in the same language as the [User] text. Output ONLY bullet points.`.replaceAll('{{AGENT_NAME}}', opts.agentName)
    }
    const task = `${systemPrompt}\n\nTranscript:\n${sanitizeSurrogates(render)}`

    // Windows command launchers have a small command-line limit; the public
    // headless stdin interface also keeps transcript text out of shell parsing.
    const useStdin = process.platform === 'win32'
    const args = ['--profile', 'headless', ...(useStdin ? [] : [task])]

    const child = spawnCommand(dshCmd, args, {
      cwd: projectDir,
      env: { ...process.env, MEMSEARCH_DSH_SUMMARIZE: '1' },
      detached: process.platform !== 'win32',
      // collectSummarizerChild writes and closes piped input immediately.
      stdio: [useStdin ? 'pipe' : 'ignore', 'pipe', 'pipe'],
    })
    return collectSummarizerChild(child, {
      input: useStdin ? task : undefined,
      timeoutMs: opts.summarizeTimeoutMs ?? SUMMARIZE_TIMEOUT_MS,
      timeoutMessage: 'dsh headless summarization timed out',
      exitMessage: 'dsh headless summarize exited with status',
    })
  } catch (error) {
    return Promise.reject(error)
  }
}

/**
 * Run the configured summarizer for one turn.
 *
 * `opts.summarizeMode` is normally resolved by `apply()` via
 * `resolveSummarizeMode` (auto → custom-llm when a `[plugins.dsh.summarize]`
 * provider is configured, else dsh-headless). When called directly with an
 * unset mode (tests, external callers), the same auto resolution is applied
 * here. There is deliberately NO automatic fallback between modes: whichever
 * backend is resolved either produces a summary or fails visibly (the caller
 * writes the unavailable note) — a silent switch to an unconfigured LLM would
 * be worse than an honest failure.
 * @returns the summary text, or null when the summarizer produced nothing.
 */
async function summarizeTurn(ctx, opts, render, projectDir) {
  let { summarizeMode, summarizeProvider, summarizeModel } = opts
  if (summarizeMode !== 'custom-llm' && summarizeMode !== 'dsh-headless') {
    const resolved = resolveSummarizeMode(detectMemsearchCmd(), opts, {}, ctx.logger)
    summarizeMode = resolved.mode
    summarizeProvider = resolved.provider || summarizeProvider
    summarizeModel = resolved.model || summarizeModel
  }
  if (summarizeMode === 'custom-llm') {
    return await summarizeCustomLlm({ ...opts, summarizeMode, summarizeProvider, summarizeModel }, render, projectDir)
  }
  return await summarizeHeadless(ctx, { ...opts, summarizeMode, summarizeProvider, summarizeModel }, render, projectDir)
}

// ---------------------------------------------------------------------------
// Memory-recall skill
// ---------------------------------------------------------------------------

function registerMemoryRecallSkill(ctx, opts, memsearchCmd, bootProjectDir) {
  const skillPath = join(PLUGIN_DIR, 'skills', 'memory-recall', 'SKILL.md')
  let content
  try {
    content = readFileSync(skillPath, 'utf-8')
  } catch (error) {
    ctx.logger.warn(`[memsearch] could not read memory-recall skill: ${error.message}`)
    return
  }
  const agentName = opts.agentName
  const render = (projectDir) => content
    .replace(/^﻿?---[\s\S]*?---\s*/u, '') // strip optional YAML frontmatter
    .replace(/^<!--[\s\S]*?-->\s*/u, '') // strip the human-facing metadata comment
    .replaceAll('{{AGENT_NAME}}', agentName)
    .replaceAll('{{MEMSEARCH_CMD}}', commandForSkill(memsearchCmd))
    .replaceAll('{{PYTHON_CMD}}', commandForSkill(detectPythonCmd() || ['python3']))
    .replaceAll('{{PLUGIN_DIR}}', PLUGIN_DIR)
    .replaceAll('{{PROJECT_DIR}}', projectDir)
    .replaceAll('{{COLLECTION}}', deriveCollection(projectDir))
    .replaceAll('{{MILVUS_FLAG}}', opts.milvusUri ? `--milvus-uri "${opts.milvusUri}" ` : '')
  const metadata = {
    name: 'memory-recall',
    description:
      'Search memsearch persistent memory for context relevant to the user\'s question. ' +
      'Use when the question could benefit from past sessions, decisions, or work in this project.',
    whenToUse:
      'The user references past work, asks what was done before, or the task could reuse ' +
      'earlier context. Cheap to check; costs one index search.',
    source: 'runtime',
    provider: 'memsearch',
    invocation: { modelInvocable: true, userInvocable: true },
  }
  ctx.skills.registerProvider(() => ({
    name: 'memsearch',
    list: async () => [{
      ...metadata,
      // Keep runtime-skill priority; project-local definitions take precedence.
      rank: 250,
      locator: 'memory-recall',
    }],
    get: async (_candidate, { cwd } = {}) => ({
      ...metadata,
      content: render(cwd || bootProjectDir),
    }),
  }))
}

// ---------------------------------------------------------------------------
// Memory-config + memory-to-skill skills (platform-independent, synced from
// plugins/_shared/skills/ by scripts/sync-skills.sh)
// ---------------------------------------------------------------------------

/**
 * Read and strip a runtime-registered skill body from plugins/dsh/skills/.
 * Returns the body string, or null if the file is missing/unreadable.
 * The leading YAML frontmatter and the sync-script HTML comment are removed;
 * metadata (name/description/whenToUse) is supplied in the register() call.
 */
function readRuntimeSkillBody(ctx, skillName) {
  const skillPath = join(PLUGIN_DIR, 'skills', skillName, 'SKILL.md')
  let content
  try {
    content = readFileSync(skillPath, 'utf-8')
  } catch (error) {
    ctx.logger.warn(`[memsearch] could not read ${skillName} skill: ${error.message}`)
    return null
  }
  return content
    .replace(/^﻿?---[\s\S]*?---\s*/u, '') // strip optional YAML frontmatter
    .replace(/^<!--[\s\S]*?-->\s*/u, '') // strip the human-facing metadata comment
    .trim()
}

function registerMemoryConfigSkill(ctx) {
  const content = readRuntimeSkillBody(ctx, 'memory-config')
  if (content === null) return
  ctx.skills.register({
    name: 'memory-config',
    description:
      'Diagnose and configure MemSearch memory behavior. Use when the user asks about ' +
      'MemSearch configuration, plugin summarization, PROJECT.md/USER.md maintenance, ' +
      'memory directories, index health, provider routing, prompt files, or migration/compatibility questions.',
    whenToUse:
      'The user asks to check, change, or troubleshoot MemSearch memory settings on ' +
      'DeepSeek Harness.',
    content,
    source: 'runtime',
    invocation: { modelInvocable: true, userInvocable: true },
    resourceBase: { kind: 'directory', path: join(PLUGIN_DIR, 'skills', 'memory-config') },
  })
}

function registerMemoryToSkillSkill(ctx) {
  const content = readRuntimeSkillBody(ctx, 'memory-to-skill')
  if (content === null) return
  ctx.skills.register({
    name: 'memory-to-skill',
    description:
      'Turn workflows from your MemSearch memory into reusable skills. Use when the user ' +
      'asks to make/create/extract/distill a skill from what they just did or from past work, ' +
      'review skill candidates, install a distilled skill, or "turn this into a skill".',
    whenToUse:
      'The user wants to capture a recurring workflow as a skill, review or install distilled ' +
      'skill candidates from .memsearch/skill-candidates/, or enable/tune background distillation.',
    content,
    source: 'runtime',
    invocation: { modelInvocable: true, userInvocable: true },
    resourceBase: { kind: 'directory', path: join(PLUGIN_DIR, 'skills', 'memory-to-skill') },
  })
}

// ---------------------------------------------------------------------------
// Model-facing memory tools
// ---------------------------------------------------------------------------

const SEARCH_TIMEOUT_MS = 120000
const EXPAND_TIMEOUT_MS = 60000
const TOOL_CONTENT_MAX_CHARS = 2000

/**
 * Run one memsearch CLI command and resolve with its stdout.
 *
 * The tools execute in the plugin's host process, not through the shell tool
 * of the calling agent, so the CLI keeps access to the user's memory index
 * (its Milvus LOCK file lives outside the workspace the shell sandbox may
 * write). Rejects with the CLI error, including a hint when the failure is the
 * known sandbox denial rather than a real CLI fault.
 * @param memsearchCmd - resolved CLI command array.
 * @param args - CLI arguments.
 * @param cwd - project directory the CLI runs in.
 * @param timeoutMs - hard upper bound for the call.
 * @returns the raw stdout.
 */
function runMemsearchCli(memsearchCmd, args, cwd, timeoutMs) {
  return new Promise((resolve, reject) => {
    execCommand(memsearchCmd, args, {
      cwd,
      timeout: timeoutMs,
      maxBuffer: 8 * 1024 * 1024,
      env: { ...process.env, MEMSEARCH_NO_WATCH: '1' },
    }, (error, stdout, stderr) => {
      if (!error) {
        resolve(stdout)
        return
      }
      const detail = String(stderr || '')
      if (/\bLOCK\b/.test(detail) && /Permission denied|Errno 13/i.test(detail)) {
        reject(new Error(
          'memsearch could not open its local Milvus index (LOCK file permission denied). ' +
          'The plugin process cannot write the index directory; check the permissions of the ' +
          'directory holding milvus.db. Underlying error: ' + error.message,
        ))
        return
      }
      reject(new Error(error.message))
    })
  })
}

/** Keep one chunk's content bounded; the hash still lets the caller expand it. */
function boundedContent(content) {
  const text = typeof content === 'string' ? content : ''
  return text.length > TOOL_CONTENT_MAX_CHARS
    ? `${text.slice(0, TOOL_CONTENT_MAX_CHARS)}\n… [truncated; use memsearch_expand with chunk_hash for the full section]`
    : text
}

/** Parse a `--json-output` payload, blaming the CLI when it is not JSON. */
function parseCliJson(stdout, command) {
  try {
    return JSON.parse(stdout)
  } catch {
    throw new Error(`memsearch ${command} returned unparseable JSON: ${String(stdout).slice(0, 300)}`)
  }
}

/**
 * Register the model-facing `memsearch_search` and `memsearch_expand` tools.
 *
 * The memory-recall skill reaches the same CLI through the shell; these tools
 * expose it as first-class tools so recall does not depend on shell access to
 * the index. A profile-installed plugin cannot import the first-party
 * `defineTool` helper from `@deepseek-ai/dsh-tools` (only `@deepseek-ai/cordis`
 * and `@deepseek-ai/schemastery` resolve from a profile), so the definitions
 * use the registry-ready shape `ctx.tools.register` accepts directly: raw JSON
 * Schema for `parameters` and `output.schema`, plus a `render` callback.
 * @param ctx - the Cordis plugin context.
 * @param options - resolved CLI command, collection resolver, Milvus flag source.
 * @returns when the tools are registered.
 */
function registerMemoryTools(ctx, options) {
  const { memsearchCmd, resolveCollection, milvusUri } = options
  if (!ctx.tools?.register) {
    ctx.logger?.debug?.('[memsearch] host has no tools service; memory tools not registered')
    return
  }

  const toolContext = (exec) => {
    const projectDir = projectDirFor(exec.agent?.session)
    return { projectDir, collection: resolveCollection(projectDir) }
  }

  ctx.tools.register({
    name: 'memsearch_search',
    description:
      'Search persistent memory (daily notes and decisions from past sessions across agents) ' +
      'for context relevant to the current task. Results are markdown chunks with a source file, ' +
      'heading, score and chunk_hash; expand a promising chunk with memsearch_expand. ' +
      'The index is refreshed from the memory files as turns are captured, so a very recent ' +
      'entry may lag the markdown source.',
    parameters: {
      type: 'object',
      additionalProperties: false,
      properties: {
        query: {
          type: 'string',
          description: 'A concise natural-language description of what to recall.',
        },
        top_k: {
          type: 'integer',
          minimum: 1,
          maximum: 20,
          description: 'Number of results to return, 1-20. Defaults to 5.',
        },
      },
      required: ['query'],
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          collection: { type: 'string' },
          results: {
            type: 'array',
            items: {
              type: 'object',
              additionalProperties: false,
              properties: {
                content: { type: 'string' },
                source: { type: 'string' },
                heading: { type: 'string' },
                score: { type: 'number' },
                chunk_hash: { type: 'string' },
              },
              required: ['content', 'source', 'heading', 'score', 'chunk_hash'],
            },
          },
        },
        required: ['collection', 'results'],
      },
      // The render callback is the only projection of the tool result into the
      // model's context (the structured value stays host-side), so the chunks
      // themselves — not just a count — must be rendered here.
      render: (_args, value) => {
        if (value.results.length === 0) return [{ type: 'text', text: 'No matching memory found.' }]
        const sections = value.results.map((row, index) => [
          `### ${index + 1}. ${row.heading || '(no heading)'}`,
          `source: ${row.source}`,
          `score: ${Number(row.score).toFixed(3)} · chunk_hash: ${row.chunk_hash}`,
          '',
          row.content,
        ].join('\n'))
        return [{
          type: 'text',
          text: `Found ${value.results.length} memory chunk(s) in ${value.collection}.\n\n${sections.join('\n\n')}`,
        }]
      },
    },
    async execute(args, exec) {
      const { projectDir, collection } = toolContext(exec)
      const topK = Math.min(Math.max(Number.isInteger(args.top_k) ? args.top_k : 5, 1), 20)
      const stdout = await runMemsearchCli(memsearchCmd, [
        'search', String(args.query),
        '--top-k', String(topK),
        '--json-output',
        ...embeddingFlag(projectDir),
        ...milvusUriFlag(milvusUri),
        '--default-collection', collection,
      ], projectDir, SEARCH_TIMEOUT_MS)
      const rows = parseCliJson(stdout, 'search')
      if (!Array.isArray(rows)) throw new Error('memsearch search returned an unexpected payload')
      return {
        collection,
        results: rows.map((row) => ({
          content: boundedContent(row.content),
          source: String(row.source ?? ''),
          heading: String(row.heading ?? ''),
          score: Number(row.score ?? 0),
          chunk_hash: String(row.chunk_hash ?? ''),
        })),
      }
    },
    presentCall: args => ({ card: 'generic', title: 'Search memory', kind: 'other', rawInput: args }),
  })

  ctx.tools.register({
    name: 'memsearch_expand',
    description:
      'Expand one memory chunk returned by memsearch_search into its full markdown section, ' +
      'including the chunk lines and the surrounding heading section.',
    parameters: {
      type: 'object',
      additionalProperties: false,
      properties: {
        chunk_hash: {
          type: 'string',
          description: 'The chunk_hash value from a memsearch_search result.',
        },
      },
      required: ['chunk_hash'],
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          chunk_hash: { type: 'string' },
          source: { type: 'string' },
          heading: { type: 'string' },
          start_line: { type: 'integer' },
          end_line: { type: 'integer' },
          content: { type: 'string' },
          anchor: {
            type: 'object',
            additionalProperties: false,
            properties: {
              session: { type: 'string' },
              turn: { type: 'string' },
              transcript: { type: 'string' },
            },
            required: ['session', 'turn', 'transcript'],
          },
        },
        required: ['chunk_hash', 'source', 'heading', 'start_line', 'end_line', 'content'],
      },
      render: (_args, value) => {
        const parts = [`${value.source} lines ${value.start_line}-${value.end_line}` +
          (value.heading ? ` · ${value.heading}` : '') +
          ` · chunk_hash: ${value.chunk_hash}`]
        if (value.anchor) {
          parts.push(`session: ${value.anchor.session} · turn: ${value.anchor.turn} · transcript: ${value.anchor.transcript}`)
        }
        parts.push('', value.content)
        return [{ type: 'text', text: parts.join('\n') }]
      },
    },
    async execute(args, exec) {
      const { projectDir, collection } = toolContext(exec)
      const stdout = await runMemsearchCli(memsearchCmd, [
        'expand', String(args.chunk_hash),
        '--json-output',
        ...milvusUriFlag(milvusUri),
        ...embeddingFlag(projectDir),
        '--default-collection', collection,
      ], projectDir, EXPAND_TIMEOUT_MS)
      const row = parseCliJson(stdout, 'expand')
      return {
        chunk_hash: String(row.chunk_hash ?? args.chunk_hash),
        source: String(row.source ?? ''),
        heading: String(row.heading ?? ''),
        start_line: Number(row.start_line ?? 0),
        end_line: Number(row.end_line ?? 0),
        content: String(row.content ?? ''),
        ...(row.anchor ? { anchor: {
          session: String(row.anchor.session ?? ''),
          turn: String(row.anchor.turn ?? ''),
          transcript: String(row.anchor.transcript ?? ''),
        } } : {}),
      }
    },
    presentCall: args => ({ card: 'generic', title: 'Expand memory chunk', kind: 'other', rawInput: args }),
  })
}

// ---------------------------------------------------------------------------
// Plugin entry
// ---------------------------------------------------------------------------

/**
 * Start the memsearch plugin on the DSH context.
 * @param ctx - the Cordis plugin context.
 * @param config - resolved patch config (see cordis.patch.yml).
 */
export async function apply(ctx, config = {}) {
  // Recursion guard: when DSH booted this plugin as the summarizer's own
  // headless sub-agent (`summarizeMode: dsh-headless` sets this flag), stay
  // inert — no capture, no injection, no skill. Otherwise the summarizer's
  // session would itself be captured and re-summarized forever.
  if (process.env.MEMSEARCH_DSH_SUMMARIZE === '1') {
    ctx.logger?.debug?.('[memsearch] summarize sub-agent: plugin inert')
    return
  }

  const opts = {
    captureEnabled: config.captureEnabled !== false,
    injectEnabled: config.injectEnabled !== false,
    summarizeEnabled: config.summarizeEnabled !== false,
    summarizeMode: config.summarizeMode,
  }
  const summarizeTimeoutMs = config.summarizeTimeoutMs
  // Node timers accept integer milliseconds through the signed 32-bit limit.
  if (Number.isInteger(summarizeTimeoutMs) && summarizeTimeoutMs > 0 && summarizeTimeoutMs <= 2147483647) {
    opts.summarizeTimeoutMs = summarizeTimeoutMs
  }

  const memsearchCmd = detectMemsearchCmd()
  // Legacy plugin-config fields were removed in favor of memsearch config /
  // environment (aligned with the other platform plugins). A leftover field in
  // the profile patch is now ignored; warn once so an upgrade is not silent.
  const LEGACY_CONFIG_FIELDS = ['summarizeProvider', 'summarizeModel', 'memsearchDir', 'collection', 'milvusUri', 'agentName']
  const legacyField = LEGACY_CONFIG_FIELDS.find((field) => config[field] !== undefined)
  if (legacyField) {
    ctx.logger.warn(
      `[memsearch] config field '${legacyField}' is no longer used; provider/model/milvus/memory-dir now come from memsearch config (see README "Configuration")`,
    )
  }
  // Resolve the effective summarize backend now: explicit summarizeMode wins;
  // otherwise (auto) mirror the other plugins — a configured
  // [plugins.dsh.summarize] provider selects custom-llm, else dsh-headless.
  const resolvedSummarize = resolveSummarizeMode(memsearchCmd, opts, config, ctx.logger)
  opts.summarizeMode = resolvedSummarize.mode
  if (resolvedSummarize.provider) opts.summarizeProvider = resolvedSummarize.provider
  if (resolvedSummarize.model) opts.summarizeModel = resolvedSummarize.model
  // Everything below comes from memsearch config / environment, mirroring the
  // other platform plugins (no per-plugin config fields):
  //   - memory dir:   MEMSEARCH_DIR env (explicit → global scope), else <project>/.memsearch
  //   - collection:   derived from the project path (derive-collection.sh)
  //   - milvus:       memsearch config [milvus] uri (CLI reads it; we only
  //                   surface it for the skill's MILVUS_FLAG)
  //   - agent name:   fixed display name
  opts.agentName = DEFAULT_AGENT_NAME
  opts.milvusUri = readMemsearchConfigValue(memsearchCmd, 'milvus.uri').value || ''
  const memoryDirFor = (projectDir) => join(memsearchDirFor(projectDir), 'memory')

  const collectionCache = new Map()
  const compatibleCollectionCache = new Set()
  const bootProjectDir = process.cwd()
  const bootCollection = deriveCollection(bootProjectDir, '')

  const resolveCollection = (projectDir) => {
    let resolved = collectionCache.get(projectDir)
    if (!collectionCache.has(projectDir)) {
      resolved = deriveCollection(projectDir, '')
      collectionCache.set(projectDir, resolved)
    }
    if (resolved && !compatibleCollectionCache.has(projectDir)) {
      requireDefaultCollectionSupport(memsearchCmd, projectDir, resolved)
      compatibleCollectionCache.add(projectDir)
    }
    return resolved
  }

  // --- Recall skill (always available) ---
  registerMemoryRecallSkill(ctx, opts, memsearchCmd, bootProjectDir)

  // --- Config + distillation skills (always available) ---
  registerMemoryConfigSkill(ctx)
  registerMemoryToSkillSkill(ctx)

  // --- Host-side memory tools (search/expand without the shell sandbox) ---
  if (config.toolsEnabled !== false) {
    try {
      registerMemoryTools(ctx, { memsearchCmd, resolveCollection, milvusUri: opts.milvusUri })
    } catch (error) {
      ctx.logger?.warn?.(`[memsearch] memory tools not registered: ${error.message}`)
    }
  }

  // --- Pre-step recall hint: the agent decides when to search ---
  ctx.on(
    'agent/pre-step',
    async ({ agent, step, signal }, next) => {
      const decision = await next()
      if (!opts.injectEnabled) return decision
      if (decision.kind === 'reject' || signal.aborted) return decision
      if (step !== 1) return decision

      const memoryDir = memoryDirFor(projectDirFor(agent.session))
      if (!hasMemoryFiles(memoryDir)) return decision

      const memoryMessage = await createMemoryMessage(ctx, RECALL_HINT)
      return {
        ...decision,
        messages: [...decision.messages, memoryMessage],
      }
    },
    { prepend: true },
  )

  // --- Capture: summarize + write each completed turn, fire-and-forget ---
  // Each turn is processed against its *own* project directory (from
  // `session.header.cwd`), which on a long-lived web surface is not
  // necessarily `process.cwd()` — the boot directory. Turns are serialized
  // through a promise chain so LLM summarize calls never overlap, and the
  // `captureExists` dedup keeps a turn idempotent if its event replays.
  const captureWarnings = new Set()
  let captureChain = Promise.resolve()
  const enqueueCapture = (work) => {
    captureChain = captureChain
      .then(work)
      .catch((error) => ctx.logger.warn(`[memsearch] capture failed: ${error.message}`))
  }

  const processTurn = async (session, turnEndEvent) => {
    const projectDir = projectDirFor(session)
    const render = renderTurn(session, turnEndEvent)
    if (!render) return
    const sessionId = session.id
    const turn = turnEndEvent.data.turn
    const dbPath = sessionLogPath(ctx, session)
    const memoryDir = memoryDirFor(projectDir)
    if (captureExists(memoryDir, sessionId, turn)) return

    let body = render
    if (opts.summarizeEnabled) {
      try {
        const summary = await summarizeTurn(ctx, opts, render, projectDir)
        if (summary) {
          body = summary
        } else {
          ctx.logger.warn('[memsearch] summarizer returned empty output; wrote unavailable note')
          body = '- Memory summary unavailable: summarizer returned empty output. Use the transcript anchor for progressive disclosure.'
        }
      } catch (error) {
        // Collapse newlines so the reason stays a single `- ` bullet in the
        // daily file (summarize.py stderr can span lines).
        const reason = String(error.message).replace(/\s+/g, ' ').trim()
        const missingCredential = opts.summarizeMode === 'dsh-headless' && /\bMISSING_CREDENTIAL\b/.test(reason)
        const warning = missingCredential
          ? 'DSH headless reported MISSING_CREDENTIAL. Use memory-config to check summary credentials.'
          : `summarization failed (${reason}); wrote unavailable note`
        const warnOnce = missingCredential || error.code === 'MEMSEARCH_DEPENDENCY_MISSING'
        if (!warnOnce || !captureWarnings.has(warning)) {
          ctx.logger.warn(`[memsearch] ${warning}`)
          if (warnOnce) captureWarnings.add(warning)
        }
        body = `- Memory summary unavailable: ${reason}; transcript content was omitted. Use the transcript anchor for progressive disclosure.`
      }
    }
    writeCapture(memoryDir, body, sessionId, turn, dbPath)
    // Index right after the write so the memory is searchable by the next
    // session (or by this one's later turns) instead of waiting for a future
    // boot-time index. The index is idempotent via chunk_hash dedup.
    const collection = resolveCollection(projectDir)
    if (collection && hasMemoryFiles(memoryDir)) {
      indexMemory(ctx, memsearchCmd, memoryDir, collection, projectDir, opts.milvusUri)
    }
  }

  if (opts.captureEnabled) {
    ctx.on('session/event', (session, event) => {
      if (event.type !== 'turn/end') return
      try {
        enqueueCapture(() => processTurn(session, event))
      } catch (error) {
        ctx.logger.warn(`[memsearch] capture listener failed: ${error.message}`)
      }
    })
  }

  // Maintenance (PROJECT.md / USER.md upkeep, memory-to-skill distillation)
  // runs when a session is disposed (`session/disposed`), mirroring the other
  // platform plugins' session-end triggers. The runner is a due-state machine,
  // so this fires at most once per task per `min_interval_hours` and only for
  // tasks the user enabled in memsearch config. An explicit interval fallback
  // keeps upkeep going on long-lived web sessions that rarely dispose.
  const maintenanceTimer = setInterval(() => {
    try {
      const projectDir = bootProjectDir
      const memoryDir = memoryDirFor(projectDir)
      if (!existsSync(memoryDir)) return
      runMaintenance(ctx, projectDir, memsearchDirFor(projectDir))
    } catch (error) {
      ctx.logger.warn(`[memsearch] maintenance timer failed: ${error.message}`)
    }
  }, MAINTENANCE_INTERVAL_MS)
  maintenanceTimer.unref?.()

  ctx.on('session/disposed', (session) => {
    try {
      const projectDir = projectDirFor(session)
      const memoryDir = memoryDirFor(projectDir)
      if (!existsSync(memoryDir)) return
      runMaintenance(ctx, projectDir, memsearchDirFor(projectDir))
    } catch (error) {
      ctx.logger.warn(`[memsearch] maintenance listener failed: ${error.message}`)
    }
  })

  // --- Skill review panel: browser-facing JSON API (web only) ---
  // The memsearch plugin mounts in the base bundle layer, before the DSH web
  // server service exists. Retry until the service appears (web profile) or
  // give up silently (headless / tui profiles never provide it). The retry
  // timer is unref'd so it never keeps the process alive, and the routes are
  // registered exactly once.
  let skillReviewAttempted = false
  const tryRegisterSkillReview = () => {
    if (skillReviewAttempted) return
    const webServer = typeof ctx.get === 'function' ? ctx.get('webServer') : undefined
    if (webServer === undefined) return // not available yet; retry later
    skillReviewAttempted = true
    try {
      registerSkillReviewRoutes(ctx, webServer, memsearchCmd)
    } catch (error) {
      ctx.logger.warn(`[memsearch] skill-review route registration failed: ${error.message}`)
    }
  }
  tryRegisterSkillReview()
  const skillReviewTimer = setInterval(tryRegisterSkillReview, 1000)
  skillReviewTimer.unref?.()

  // Warm the index for this project once at startup (fire-and-forget).
  const bootMemoryDir = memoryDirFor(bootProjectDir)
  if (bootCollection && hasMemoryFiles(bootMemoryDir)) {
    indexMemory(ctx, memsearchCmd, bootMemoryDir, bootCollection, bootProjectDir)
  }
}

// ---------------------------------------------------------------------------
// Exports for tests / external use
// ---------------------------------------------------------------------------

/** Register the recall skill with the calling workspace's collection. */
export { registerMemoryRecallSkill }

/** Detect the dsh CLI command used by `summarizeMode: dsh-headless`. */
export { detectDshCmd }

/** Detect the MemSearch CLI or uvx command used by plugin operations. */
export { detectMemsearchCmd }

/** One-shot DSH-headless summarizer (see README "dsh-headless" mode). */
export { summarizeHeadless }

/** Summarize one rendered turn with the configured backend. */
export { summarizeTurn }

/** Resolve the effective summarize backend (auto → config-driven). */
export { resolveSummarizeMode }

/** Read a dotted memsearch config value (tolerant of missing sections). */
export { readMemsearchConfigValue }

/** Render one turn's events into the shared transcript format. */
export { renderTurn }

/** True when a session/turn anchor already exists in the memory dir. */
export { captureExists }

/** Replace unpaired UTF-16 surrogates with U+FFFD before child I/O. */
export { sanitizeSurrogates }

/** Append a captured turn to the daily memory file (shared format). */
export { writeCapture }

/** Fire-and-forget maintenance runner invocation (PROJECT.md/USER.md/skills). */
export { runMaintenance }

/** Memory dir for a project (MEMSEARCH_DIR env override, else <project>/.memsearch). */
export { memsearchDirFor }

/** Read skill candidates from the `.memsearch/skill-candidates` directory. */
export { listSkillCandidates }

/** Register the skill-review JSON routes on a web server service. */
export { registerSkillReviewRoutes }

/** Resolve the distilled-skill install target (paths config, else ~/.agents/skills). */
export { resolveSkillInstallTarget }

export { deriveCollection }
