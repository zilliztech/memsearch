import type { Plugin } from "@opencode/plugin";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { join } from "node:path";
import type { Command } from "./runtime.ts";
import { embeddingArgs, pythonEnv, pythonExecutable } from "./runtime.ts";
import { scopeArgs, type Scope } from "./scope.ts";

export interface Batch { initialize: boolean; maintenance: boolean }
export type BatchRunner = (batch: Batch, signal: AbortSignal) => Promise<void | { pending: boolean }>;

class PythonEnvironmentError extends Error {
  constructor() {
    super("[memsearch] MemSearch is unavailable in the helper's Python environment. Set MEMSEARCH_PYTHON to the Python executable in the environment containing MemSearch, or install uv to enable the automatic fallback.");
  }
}

/** Serialize local triggers; the helper's file lock also serializes host instances. */
export class CaptureCoordinator {
  private active?: Promise<void>;
  private controller?: AbortController;
  private maintenanceController?: AbortController;
  private maintenanceActive?: Promise<void>;
  private requested = false;
  private captureRequested = false;
  private maintenance = false;
  private initialized = false;
  private closed = false;
  private recallActive?: Promise<void>;
  private recallPauses = 0;
  private summariesPending = false;
  error = "";
  get ready() { return this.initialized; }
  get status() {
    return this.error || (this.summariesPending
      ? "[memsearch] Some memories are still being summarized or indexed; recall results may be incomplete." : "");
  }
  private readonly execute: BatchRunner;
  constructor(execute: BatchRunner) { this.execute = execute; }

  request(maintenance = false): Promise<void> {
    return this.enqueue(true, maintenance);
  }

  /** Setup establishes cursors only; host agents/providers may still be loading. */
  initialize(): Promise<void> {
    if (this.initialized) return Promise.resolve();
    if (this.active) return this.active;
    return this.enqueue(false, false);
  }

  private enqueue(capture: boolean, maintenance: boolean): Promise<void> {
    if (this.closed) return Promise.resolve();
    this.requested = true;
    this.captureRequested ||= capture;
    this.maintenance ||= maintenance;
    if (!this.active && !this.recallPauses) {
      // Install the promise before drain starts. Drain itself releases ownership
      // synchronously with its final queue check, not in a later Promise.finally.
      this.active = Promise.resolve().then(() => this.drain());
    }
    return this.active ?? Promise.resolve();
  }

  private async drain() {
    try {
      while (this.requested && !this.recallPauses) {
        this.requested = false;
        const capture = this.captureRequested;
        this.captureRequested = false;
        this.controller = new AbortController();
        try {
          const initialize = !this.initialized;
          const result = await this.execute({ initialize, maintenance: false }, this.controller.signal);
          this.summariesPending = result?.pending ?? false;
          this.initialized = true;
          if (initialize && capture && !this.closed) this.requested = true;
          this.error = "";
        } catch (error) {
          if (this.recallPauses && this.controller.signal.aborted) {
            this.requested = true;
            this.captureRequested = true;
            break;
          }
          this.error = error instanceof PythonEnvironmentError ? error.message
            : "[memsearch] Capture/index recovery is pending. Existing memories remain available; check the V2 database, scope and CLI configuration.";
          this.requested = false;
        }
        if (this.closed) break;
      }
    } finally {
      this.active = undefined;
      this.startMaintenance();
    }
  }

  private startMaintenance() {
    if (this.closed || this.recallPauses || !this.ready || this.error || this.active || this.maintenanceActive || !this.maintenance) return;
    this.maintenance = false;
    const controller = this.maintenanceController = new AbortController();
    this.maintenanceActive = Promise.resolve().then(async () => {
      try {
        await this.execute({ initialize: false, maintenance: true }, controller.signal);
      } catch { /* Shared maintenance state records task errors; a later trigger retries. */ }
      finally {
        this.maintenanceActive = undefined;
        this.startMaintenance();
      }
    });
  }

  async recover(): Promise<string> {
    await this.request();
    return this.error;
  }

  /** Recall yields ongoing inference after a short grace, preserving durable work. */
  recall<T>(query: (warning: string) => Promise<T>, graceMs = 1000): Promise<T> {
    const previous = this.recallActive ?? Promise.resolve();
    this.recallPauses++;
    const operation = (async () => {
      await previous;
      if (this.closed) throw new Error("MemSearch is shutting down.");
      const work = this.active;
      let interrupted = false;
      if (work) {
        let timer: ReturnType<typeof setTimeout> | undefined;
        try {
          await Promise.race([work, new Promise<void>(resolve => { timer = setTimeout(resolve, graceMs); })]);
        } finally { clearTimeout(timer); }
        if (this.active === work) {
          interrupted = true;
          this.controller?.abort();
          await work; // Release the helper's project lock before querying.
        }
      }
      const warning = this.status || (interrupted || this.requested
        ? "[memsearch] Some memories are still being summarized or indexed; recall results may be incomplete." : "");
      return query(warning);
    })();
    const settled = operation.then(() => {}, () => {});
    this.recallActive = settled;
    return operation.finally(() => {
      this.recallPauses--;
      if (this.recallActive === settled) this.recallActive = undefined;
      if (!this.closed && !this.recallPauses) void this.request();
    });
  }

  async close(graceMs = 1200): Promise<void> {
    if (this.closed) return;
    // Only active work gets grace. Starting inference during teardown can turn
    // unavailable host services into a permanent failure note instead of replay.
    const work = this.active ?? Promise.resolve();
    this.closed = true;
    this.maintenance = false;
    this.maintenanceController?.abort();
    let timer: ReturnType<typeof setTimeout> | undefined;
    await Promise.race([work, new Promise<void>(resolve => { timer = setTimeout(resolve, graceMs); })]);
    clearTimeout(timer);
    this.controller?.abort();
  }
}

export function parseModel(value: string) {
  const [base, variant] = value.split("#", 2);
  const slash = base.indexOf("/");
  if (slash < 1 || slash === base.length - 1) throw new Error("Native model must be provider/model[#variant].");
  return { providerID: base.slice(0, slash), id: base.slice(slash + 1), ...(variant ? { variant } : {}) };
}

/** Explicit timeout/late-result guard: the pinned Promise SDK does not forward abort options. */
export async function nativeText(ctx: Pick<Plugin.Context, "agent" | "generate">, request: { prompt: string; model: string; task: string }, signal: AbortSignal, timeoutMs = 30_000): Promise<string> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let abort: () => void = () => {};
  let finished = false;
  const cancelled = new Promise<never>((_, reject) => {
    abort = () => reject(new Error("Native generation cancelled"));
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
    timer = setTimeout(() => reject(new Error("Native generation deadline exceeded")), timeoutMs);
  });
  const generate = async () => {
    const model = request.model ? parseModel(request.model) : request.task === "summarize"
      ? (await ctx.agent.get({ agentID: "title" })).data.model : undefined;
    if (finished || signal.aborted) throw new Error("Native generation cancelled");
    return (await ctx.generate.text({ prompt: request.prompt, ...(model ? { model } : {}) })).text;
  };
  try { return await Promise.race([generate(), cancelled]); }
  finally { finished = true; clearTimeout(timer); signal.removeEventListener("abort", abort); }
}

export function helperRunner(ctx: Plugin.Context, pluginDir: string, scope: Scope, db: string, collection: string, command: Command): BatchRunner {
  return (batch, signal) => new Promise((resolve, reject) => {
    const child = spawn(pythonExecutable(), [join(pluginDir, "scripts/capture.py"), ...scopeArgs(scope), "--db", db,
      "--collection", collection, "--command", JSON.stringify(command),
      ...(embeddingArgs(scope.root).length ? ["--default-onnx"] : []),
      ...(batch.initialize ? ["--initialize"] : []), ...(batch.maintenance ? ["--maintenance"] : []),
    ], { cwd: scope.root, stdio: ["pipe", "pipe", "pipe"], env: { ...pythonEnv(), MEMSEARCH_NO_WATCH: "1", MEMSEARCH_DIR: join(scope.root, ".memsearch") }, windowsHide: true });
    let stopped = false;
    let done = false;
    let pythonUnavailable = false;
    let pending = false;
    let killTimer: ReturnType<typeof setTimeout> | undefined;
    const stop = () => {
      stopped = true;
      child.kill("SIGTERM");
      killTimer = setTimeout(() => child.kill("SIGKILL"), 300);
      killTimer.unref();
    };
    signal.addEventListener("abort", stop, { once: true });
    // Keep the whole finite batch bounded even when a subprocess/lock stalls.
    const deadline = setTimeout(stop, 180_000);
    child.stderr.resume();
    child.stdin.on("error", () => {}); // An unload may close stdin while inference is finishing.
    const lines = createInterface({ input: child.stdout });
    lines.on("line", async line => {
      try {
        const request = JSON.parse(line);
        if (request.type === "done") { done = true; pending = request.pending === true; }
        if (request.type === "error" && request.code === "python_unavailable") pythonUnavailable = true;
        if (request.type !== "generate" || stopped) return;
        let response;
        // The helper owns the configured summary budget and passes it per request;
        // malformed or missing values keep the built-in defaults.
        const timeoutMs = typeof request.timeout_ms === "number" && Number.isFinite(request.timeout_ms) && request.timeout_ms > 0
          ? request.timeout_ms : request.task === "summarize" ? 30_000 : 120_000;
        try { response = { text: await nativeText(ctx, request, signal, timeoutMs) }; }
        catch { response = signal.aborted ? { cancelled: true } : { error: "Native summary unavailable" }; }
        if (!stopped && !signal.aborted && !child.stdin.destroyed) child.stdin.write(JSON.stringify(response) + "\n");
      } catch { stop(); }
    });
    const finish = (error?: Error) => {
      stopped = true;
      clearTimeout(deadline); clearTimeout(killTimer);
      signal.removeEventListener("abort", stop); lines.close();
      if (error) reject(error); else resolve({ pending });
    };
    child.on("error", () => finish(new Error("Capture helper could not start")));
    child.on("close", code => finish(code === 0 && done && !signal.aborted ? undefined
      : pythonUnavailable ? new PythonEnvironmentError() : new Error("Capture remains pending")));
    if (signal.aborted) stop();
  });
}
