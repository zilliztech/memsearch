/**
 * memsearch-dsh — host-side recall tools.
 *
 * The memory-recall skill tells the agent to run `memsearch search` inside the
 * DSH shell. Under DeepSeek Harness's confined (`workspace-write`) sandbox that
 * in-shell process cannot open the Milvus Lite store: Milvus Lite allows one
 * process per database and the sandboxed child is refused the store (upstream
 * issue zilliztech/memsearch#933). Recall therefore failed exactly when
 * sandboxing was on — the normal case — and agents fell back to re-reading the
 * markdown journals by hand.
 *
 * This module powers the `memsearch_search` and `memsearch_expand` tools, which
 * run the same CLI queries from the *host* process — the context that already
 * runs background `memsearch index` — so no sandboxed process ever opens the
 * store. Two details make the host path safe and fresh:
 *
 *   - every search waits for pending background index runs (bounded) before
 *     opening the store, so results reflect a capture written this turn and the
 *     search cannot collide with an index child holding the single-process db;
 *   - store-opening tool calls are serialized, so concurrent tool invocations
 *     never race each other for the store lock.
 *
 * Queries are passed as argv arrays (no shell), so user text can never be
 * interpreted as a command. The tools are registered only when the host
 * exposes a tool service; older DSH builds keep the skill-only behavior.
 *
 * @module memsearch-dsh/recall
 */

import { execCommand } from './runtime.js'

/** Bounded wait for pending background indexes before a search (ms). */
const INDEX_FLUSH_TIMEOUT_MS = 30000
/** Per-invocation CLI limits, mirroring the other platform plugins. */
const SEARCH_TIMEOUT_MS = 30000
const EXPAND_TIMEOUT_MS = 15000
const SEARCH_MAX_BUFFER = 4 * 1024 * 1024

const SEARCH_GUIDE =
  'Start with memsearch_search; call memsearch_expand with a promising chunk_hash for full context.'

/**
 * Registry of in-flight background `memsearch index` runs.
 *
 * The store is single-process, so a search must not open it while an index
 * child holds it — and waiting for the index also makes just-captured memory
 * searchable immediately. `flush` resolves when every tracked run has settled
 * or after `timeoutMs`, whichever comes first (a stuck index must not hang a
 * recall tool forever; the CLI has its own 120s limit).
 */
export function createIndexRegistry() {
  const pending = new Set()
  return {
    /** Track one index-run completion promise. */
    track(promise) {
      pending.add(promise)
      promise.then(() => pending.delete(promise), () => pending.delete(promise))
    },
    /** True when at least one index run has not settled yet. */
    get busy() {
      return pending.size > 0
    },
    /** Resolve when no tracked run is pending, or after timeoutMs. */
    async flush(timeoutMs = INDEX_FLUSH_TIMEOUT_MS) {
      if (!pending.size) return
      await Promise.race([
        Promise.allSettled([...pending]),
        new Promise((resolve) => {
          const timer = setTimeout(resolve, timeoutMs)
          timer.unref?.()
        }),
      ])
    },
  }
}

/**
 * Single-lane scheduler for calls that open the store.
 *
 * Milvus Lite allows one process per database, so two concurrent tool calls
 * would contend for the lock; queuing them keeps every invocation deterministic.
 */
export function createMutex() {
  let tail = Promise.resolve()
  return (task) => {
    const run = tail.then(task)
    tail = run.then(() => {}, () => {})
    return run
  }
}

/** Spawn one memsearch CLI invocation from the host process; resolve stdout. */
function runCli(deps, { projectDir, args, timeoutMs }) {
  return new Promise((resolve, reject) => {
    execCommand(deps.memsearchCmd, args, {
      cwd: projectDir,
      timeout: timeoutMs,
      maxBuffer: SEARCH_MAX_BUFFER,
      env: { ...process.env, MEMSEARCH_NO_WATCH: '1' },
    }, (error, stdout, stderr) => {
      if (error) reject(new Error(stderr.trim() || error.message))
      else resolve(stdout)
    })
  })
}

/** Parse one CLI `--json-output` payload, blaming the command on garbage. */
function parseJsonOutput(stdout, command) {
  try {
    return JSON.parse(stdout)
  } catch {
    const snippet = String(stdout).trim().slice(0, 200)
    throw new Error(`unexpected output from memsearch ${command}; expected JSON${snippet ? `: ${snippet}` : ''}`)
  }
}

/** Coerce a model-supplied topK to the supported range, else the default 5. */
function normalizeTopK(topK) {
  const value = Number(topK)
  return Number.isInteger(value) && value >= 1 && value <= 20 ? value : 5
}

/**
 * Run `memsearch search` from the host process and return the CLI's JSON hits.
 *
 * Waits for pending background indexes first (freshness + store-lock safety).
 * @param deps - { memsearchCmd, embeddingArgs, indexRegistry?, searchTimeoutMs? }
 * @param request - { projectDir, collection, milvusUri?, query, topK?, sourcePrefix? }
 * @returns the same JSON shape as `memsearch search --json-output`.
 */
export async function runSearch(deps, { projectDir, collection, milvusUri = '', query, topK, sourcePrefix }) {
  const queryText = String(query ?? '').trim()
  if (!queryText) throw new Error('query must be a nonempty string')
  await deps.indexRegistry?.flush(deps.indexFlushTimeoutMs)
  const stdout = await runCli(deps, {
    projectDir,
    timeoutMs: deps.searchTimeoutMs ?? SEARCH_TIMEOUT_MS,
    args: [
      'search', queryText,
      '--top-k', String(normalizeTopK(topK)),
      ...(sourcePrefix ? ['--source-prefix', String(sourcePrefix)] : []),
      ...(milvusUri ? ['--milvus-uri', milvusUri] : []),
      ...deps.embeddingArgs(projectDir),
      '--default-collection', collection,
      '--json-output',
    ],
  })
  const hits = parseJsonOutput(stdout, 'search')
  if (!Array.isArray(hits)) throw new Error('unexpected output from memsearch search; expected a JSON array')
  return hits
}

/**
 * Run `memsearch expand` from the host process and return the CLI's JSON section.
 * @param deps - { memsearchCmd, expandTimeoutMs? }
 * @param request - { projectDir, collection, milvusUri?, chunkHash }
 * @returns the same JSON shape as `memsearch expand --json-output`.
 */
export async function runExpand(deps, { projectDir, collection, milvusUri = '', chunkHash }) {
  const hash = String(chunkHash ?? '').trim()
  if (!hash) throw new Error('chunkHash must be a nonempty string')
  const stdout = await runCli(deps, {
    projectDir,
    timeoutMs: deps.expandTimeoutMs ?? EXPAND_TIMEOUT_MS,
    args: [
      'expand', hash,
      ...(milvusUri ? ['--milvus-uri', milvusUri] : []),
      '--default-collection', collection,
      '--json-output',
    ],
  })
  return parseJsonOutput(stdout, 'expand')
}

/** Tool-result shape shared with the other platform plugins. */
function textResult(text) {
  return { content: [{ type: 'text', text }] }
}

/** Accept both `(toolCallId, params, options)` and `(params, options)` calls. */
function normalizeToolCall(args) {
  const [first, second, third] = args
  if (typeof first === 'string' && second && typeof second === 'object') {
    return { params: second ?? {}, meta: third ?? {} }
  }
  return { params: first ?? {}, meta: second ?? {} }
}

/** Resolve the session carrying this tool call, when the host provides one. */
function sessionFromMeta(meta) {
  return meta?.session ?? meta?.agent?.session ?? null
}

/** Build the `memsearch_search` tool definition (see registerRecallTools). */
function createSearchTool(deps, opts, schedule) {
  return {
    name: 'memsearch_search',
    label: 'Search memory',
    description:
      'Search MemSearch persistent memory for this project (semantic + BM25 hybrid). ' +
      'Runs in the host process, so it also works in confined shells where in-shell ' +
      'CLI calls cannot open the memory store. Returns a JSON array of hits with ' +
      'content, source, heading, score, and chunk_hash. ' + SEARCH_GUIDE,
    parameters: {
      type: 'object',
      properties: {
        query: { type: 'string', description: 'What to look for — a concise natural-language description' },
        topK: { type: 'integer', minimum: 1, maximum: 20, description: 'Number of hits (default 5)' },
        sourcePrefix: { type: 'string', description: 'Only return chunks whose source path starts with this prefix' },
      },
      required: ['query'],
    },
    async execute(...callArgs) {
      const { params, meta } = normalizeToolCall(callArgs)
      try {
        const projectDir = deps.projectDirFor(sessionFromMeta(meta))
        const collection = deps.resolveCollection(projectDir)
        const hits = await schedule(() => runSearch(deps, {
          projectDir,
          collection,
          milvusUri: opts.milvusUri || '',
          query: params?.query,
          topK: params?.topK,
          sourcePrefix: params?.sourcePrefix,
        }))
        return textResult(JSON.stringify(hits, null, 2))
      } catch (error) {
        return textResult(`MemSearch search failed: ${error.message}`)
      }
    },
  }
}

/** Build the `memsearch_expand` tool definition (see registerRecallTools). */
function createExpandTool(deps, opts, schedule) {
  return {
    name: 'memsearch_expand',
    label: 'Expand memory chunk',
    description:
      'Expand a MemSearch chunk to the full markdown section around it. Use after ' +
      'memsearch_search with the chunk_hash of a promising hit. The result may carry ' +
      'a transcript anchor (session/turn) for inspecting the original conversation.',
    parameters: {
      type: 'object',
      properties: {
        chunkHash: { type: 'string', description: 'The chunk_hash from a memsearch_search hit' },
      },
      required: ['chunkHash'],
    },
    async execute(...callArgs) {
      const { params, meta } = normalizeToolCall(callArgs)
      try {
        const projectDir = deps.projectDirFor(sessionFromMeta(meta))
        const collection = deps.resolveCollection(projectDir)
        const section = await schedule(() => runExpand(deps, {
          projectDir,
          collection,
          milvusUri: opts.milvusUri || '',
          chunkHash: params?.chunkHash,
        }))
        return textResult(JSON.stringify(section, null, 2))
      } catch (error) {
        return textResult(`MemSearch expand failed: ${error.message}`)
      }
    },
  }
}

/**
 * Detect the host's tool service, tolerating both API shapes seen across DSH
 * builds: a `tools` service property or `ctx.get('tools')`. Returns null when
 * the host has none (older builds keep the skill-only recall path).
 */
function resolveToolService(ctx) {
  const candidates = [ctx.tools, undefined]
  if (typeof ctx.get === 'function') {
    try {
      candidates[1] = ctx.get('tools')
    } catch { /* unknown service id — treat as absent */ }
  }
  for (const service of candidates) {
    if (service && typeof service.register === 'function') return service
  }
  return null
}

/**
 * Register the host-side recall tools on the DSH context.
 *
 * Skipped entirely when `opts.recallToolEnabled` is false or the host exposes
 * no tool service (debug-level note only — older hosts must keep the
 * skill-only recall behavior unchanged). Registration failures degrade to the
 * skill path with a warning instead of failing the plugin.
 * @param ctx - the Cordis plugin context.
 * @param opts - resolved plugin options (milvusUri, recallToolEnabled).
 * @param deps - { memsearchCmd, embeddingArgs, projectDirFor, resolveCollection, indexRegistry?, logger? }
 * @returns the names of the tools that were registered (empty when skipped).
 */
export function registerRecallTools(ctx, opts, deps) {
  if (opts?.recallToolEnabled === false) return []
  const service = resolveToolService(ctx)
  if (!service) {
    deps?.logger?.debug?.('[memsearch] no host tool service; recall tools skipped (skill-only recall)')
    return []
  }
  const schedule = createMutex()
  const registered = []
  for (const tool of [createSearchTool(deps, opts, schedule), createExpandTool(deps, opts, schedule)]) {
    try {
      service.register(tool)
      registered.push(tool.name)
    } catch (error) {
      deps?.logger?.warn?.(`[memsearch] could not register ${tool.name}: ${error.message}`)
    }
  }
  return registered
}
