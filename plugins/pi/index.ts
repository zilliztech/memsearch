// memsearch for Pi: capture each completed turn into the project's markdown
// journal, inject one cold-start context block, and expose L1–L3 recall tools.
//
// index.ts only wires things together; capture/context/tools/runtime hold the
// logic (§6.1 of tmp/design/pi-plugin.md).
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { existsSync } from "node:fs";
import { join, sep } from "node:path";
import { CaptureCoordinator } from "./capture.ts";
import { MEMSEARCH_SYSTEM_MARKER, buildMemoryContext, memoryContextHash } from "./context.ts";
import { Maintenance } from "./maintenance.ts";
import { registerTools } from "./tools.ts";
import {
  CLI_MISSING_HINT,
  DEFAULT_PI_CONFIG,
  type IndexScheduler,
  type PiConfig,
  type WatchProcess,
  IndexScheduler as IndexSchedulerClass,
  WatchProcess as WatchProcessClass,
  detectCommand,
  embeddingArgs,
  isRemoteMilvus,
  loadPiConfig,
  logPi,
  memoryPath,
  resolveEffectiveCollection,
  run,
  stateDir,
} from "./runtime.ts";
import { type Scope, resolveScope } from "./scope.ts";

const SKILLS_DIR = "skills";
const INJECT_SECTION = "memsearch";
const FLUSH_ON_SWITCH_MS = 5_000;
const FLUSH_ON_SHUTDOWN_MS = 8_000;

interface Session {
  scope: Scope;
  /** Collection the CLI actually uses: explicit `[milvus] collection` or derived. */
  effectiveCollection: string;
  config: PiConfig;
  indexer: IndexScheduler;
  watcher: WatchProcess;
  capture: CaptureCoordinator;
  maintenance: Maintenance;
  /** Hash of the block already injected, to keep re-injection idempotent. */
  injectedHash?: string;
}

export default function memsearchPi(pi: ExtensionAPI): void {
  // Recursion guard: maintenance, summarizer children and nested sessions must
  // never capture or index on their own.
  if (process.env.MEMSEARCH_NO_WATCH || process.env.MEMSEARCH_DISABLE) return;

  const pluginDir = import.meta.dirname;
  const command = detectCommand();
  let session: Session | undefined;

  const scopeOf = () => session?.scope;

  pi.on("session_start", async (event, ctx) => {
    const initial = await loadPiConfig(command, ctx.cwd, "");
    let scope: Scope;
    try {
      scope = resolveScope(ctx.cwd, pluginDir, initial.memoryDir || DEFAULT_PI_CONFIG.memoryDir);
    } catch (error) {
      logPi(`scope resolution failed: ${(error as Error).message}`);
      return;
    }

    const resolved = await loadPiConfig(command, scope.root, scope.collection);
    const memoryDir = memoryPath(scope.root, resolved);
    const sessionScope: Scope = { ...scope, memoryDir };
    const embedding = embeddingArgs(scope.root);
    const indexer = new IndexSchedulerClass(command, scope.root, scope.collection, memoryDir, embedding, resolved);
    const watcher = new WatchProcessClass(command, scope.root, memoryDir, scope.collection, embedding);
    const maintenance = new Maintenance(sessionScope, pluginDir, command, () => resolved.minIntervalMs);
    const capture = new CaptureCoordinator(sessionScope, {
      pi,
      readCommand: () => command,
      config: async () => resolved,
      indexer,
      watcher,
      maintenance,
    });
    // Commands pass `--default-collection`, so the derived name is only the
    // fallback: resolve the winner once for display (hint + `/memsearch:status`)
    // and reuse the same round trip to learn whether Milvus is remote.
    const [effectiveCollection, uri] = await Promise.all([
      resolveEffectiveCollection(command, scope.root, scope.collection),
      milvusUri(command, scope.root, scope.collection),
    ]);

    session = { scope: sessionScope, effectiveCollection, config: resolved, indexer, watcher, maintenance, capture };

    // Startup index covers edits made while no session was open; per-write
    // indexing keeps the current session searchable (§6.6).
    indexer.request();
    // Remote Milvus is multi-writer, so an external watcher is safe there;
    // embedded Lite would lock its own database file.
    if (isRemoteMilvus(uri)) await watcher.ensure();
    // Recovery snapshots and queues work in the background; session resume must
    // not wait for config I/O or any queued summarizer calls.
    if (event.reason === "resume" || event.reason === "fork") void capture.recover(ctx);
    maintenance.wake();
  });

  pi.on("before_agent_start", async (event, ctx) => {
    if (event.messageType !== "user") return;
    const current = session;
    if (!current?.config.contextInjection) return;

    const text = buildMemoryContext({
      memoryDir: current.scope.memoryDir,
      collection: current.effectiveCollection,
      cliAvailable: Boolean(command),
      hint: CLI_MISSING_HINT,
    });
    const hash = memoryContextHash(text);
    const sections = event.systemPromptOptions.sections ?? {};
    const already = typeof sections[INJECT_SECTION] === "string";

    // Inject once per session; after a compaction Pi rebuilds the sections, so
    // re-inject only when the block actually changed (keeps the prompt cache).
    if (already && current.injectedHash === hash) return;
    if (already && current.injectedHash === undefined) {
      current.injectedHash = hash;
      return;
    }
    current.injectedHash = hash;
    event.systemPromptOptions.sections = { ...sections, [INJECT_SECTION]: text };
    void ctx;
  });

  pi.on("agent_settled", async (event, ctx) => {
    if (event.aborted) return;
    session?.capture.request(ctx);
  });

  pi.on("session_before_fork", async (_event, ctx) => {
    await session?.capture.flush(ctx, FLUSH_ON_SWITCH_MS);
  });

  pi.on("session_before_switch", async (_event, ctx) => {
    await session?.capture.flush(ctx, FLUSH_ON_SWITCH_MS);
  });

  pi.on("session_shutdown", async (_event, ctx) => {
    const current = session;
    session = undefined;
    if (!current) return;
    await current.capture.flush(ctx, FLUSH_ON_SHUTDOWN_MS);
    await current.watcher.stop();
    current.indexer.stop();
  });

  // Package installs let Pi discover `pi.skills`; single-file `-e` loads need
  // the explicit path, or the three skills would be invisible.
  pi.on("resources_discover", () => {
    const packaged = pluginDir.includes(`${sep}node_modules${sep}`);
    return packaged ? {} : { skillPaths: [join(pluginDir, SKILLS_DIR)] };
  });

  registerTools(pi, {
    scope: scopeOf,
    command: () => command,
    indexer: () => session?.indexer,
  });

  registerCommands(pi, {
    session: () => session,
    command: () => command,
  });
}

async function milvusUri(
  command: ReturnType<typeof detectCommand>,
  root: string,
  collection: string,
): Promise<string> {
  if (!command) return "";
  try {
    return await run(command, ["config", "get", "milvus.uri", "--default-collection", collection], root, undefined, 5_000);
  } catch {
    return "";
  }
}

interface CommandDeps {
  session(): Session | undefined;
  command(): ReturnType<typeof detectCommand>;
}

/** Slash commands (§6.13); non-interactive runs print instead of notifying. */
function registerCommands(pi: ExtensionAPI, deps: CommandDeps): void {
  const say = (ctx: ExtensionContext, text: string) => {
    if (ctx.hasUI) ctx.ui.notify(text, "info");
    else console.log(text);
  };

  pi.registerCommand("memsearch:status", {
    description: "Show the memsearch collection, memory directory and index state",
    handler: async (_args, ctx) => {
      const current = deps.session();
      if (!current) return say(ctx, "memsearch: no project session resolved yet.");
      const pidFile = join(stateDir(current.scope.memoryDir), ".watch.pid");
      const last = current.capture.lastCapture?.toISOString() ?? "never";
      say(
        ctx,
        [
          `collection: ${current.effectiveCollection}`,
          ...(current.effectiveCollection === current.scope.collection
            ? []
            : [`derived collection: ${current.scope.collection} (overridden by config)`]),
          `memory: ${current.scope.memoryDir}`,
          `cli: ${deps.command()?.join(" ") ?? "not found"}`,
          `watch: ${existsSync(pidFile) ? "running" : "not running (Lite indexes on write)"}`,
          `last capture: ${last}`,
        ].join("\n"),
      );
    },
  });

  pi.registerCommand("memsearch:index", {
    description: "Re-index the memory journal now",
    handler: async (_args, ctx) => {
      const current = deps.session();
      if (!current) return say(ctx, "memsearch: no project session resolved yet.");
      await current.indexer.flush();
      say(ctx, `memsearch: indexed ${current.scope.memoryDir}`);
    },
  });

  pi.registerCommand("memsearch:search", {
    description: "Search memory and show the top hits",
    handler: async (args, ctx) => {
      const current = deps.session();
      const command = deps.command();
      if (!current || !command) return say(ctx, CLI_MISSING_HINT);
      const query = args.trim();
      if (!query) return say(ctx, "usage: /memsearch:search <query>");
      try {
        const output = await run(
          command,
          ["search", query, "--top-k", "5", "--json-output", "--default-collection", current.scope.collection, ...embeddingArgs(current.scope.root)],
          current.scope.root,
          ctx.signal,
        );
        const hits = JSON.parse(output || "[]") as { chunk_hash?: string; source?: string; score?: number }[];
        if (hits.length === 0) return say(ctx, "memsearch: no results.");
        say(
          ctx,
          hits
            .map((hit, index) => `${index + 1}. ${hit.source ?? "?"} (${(hit.score ?? 0).toFixed(3)}) ${hit.chunk_hash ?? ""}`)
            .join("\n"),
        );
      } catch (error) {
        say(ctx, `memsearch: search failed (${(error as Error).message})`);
      }
    },
  });
}

// Kept as a named export for tests that assert the marker text.
export { MEMSEARCH_SYSTEM_MARKER };
