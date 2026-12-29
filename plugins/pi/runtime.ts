// Copied from plugins/opencode/runtime.ts @ b20fc10 (memsearch v0.4.27).
// Adapt in place: never import across plugin directories (npm tarballs are
// self-contained, and the two packages version independently).
import { execFile, spawn, spawnSync, type ChildProcess } from "node:child_process";
import { accessSync, appendFileSync, constants, existsSync, mkdirSync, readFileSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, delimiter, dirname, join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

export type Command = readonly [string, ...string[]];

const CLI_TIMEOUT_MS = 120_000;
/** The first index downloads the embedding model (bge-m3 ≈ 2.2 GB), so it gets its own budget. */
const INDEX_TIMEOUT_MS = 900_000;
const MAX_BUFFER = 2 * 1024 * 1024;

function findExecutable(name: string, directories: string[]): string | undefined {
  for (const dir of directories.filter(Boolean)) {
    const file = resolve(dir.replace(/^"|"$/g, ""), process.platform === "win32" ? name + ".exe" : name);
    try {
      accessSync(file, constants.X_OK);
      if (statSync(file).isFile()) return file;
    } catch { /* Try the next directory. */ }
  }
}

/** Locate the memsearch CLI, preferring a real install over the uvx fallback. */
export function detectCommand(env: NodeJS.ProcessEnv = process.env): Command | undefined {
  const dirs = [...(env.PATH ?? "").split(delimiter), join(homedir(), ".local/bin")];
  const cli = findExecutable("memsearch", dirs);
  if (cli) return [cli];
  const uvx = findExecutable("uvx", dirs);
  if (uvx) return [uvx, "--from", "memsearch[onnx]", "memsearch"];
  return undefined;
}

export const CLI_MISSING_HINT =
  "install it with `uv tool install 'memsearch[onnx]'` (or `pipx install 'memsearch[onnx]'`) and restart Pi";

let windowsPython: string | undefined;

export function pythonExecutable(): string {
  if (process.platform !== "win32") return "python3";
  if (windowsPython) return windowsPython;
  const dirs = (process.env.PATH ?? "").split(delimiter);
  for (const name of ["python3", "python", "py"]) {
    const launcher = findExecutable(name, dirs);
    if (!launcher) continue;
    // Ask the launcher for the interpreter; Store aliases may exist without an installation.
    const probe = spawnSync(launcher, [...(name === "py" ? ["-3"] : []), "-c",
      "import sys; assert sys.version_info >= (3, 11); print(sys.executable)"], {
      encoding: "utf8", env: pythonEnv(), windowsHide: true, timeout: 3000,
    });
    if (probe.status === 0 && probe.stdout.trim()) {
      windowsPython = probe.stdout.trim();
      return windowsPython;
    }
  }
  throw new Error("MemSearch requires Python 3.11 or later on PATH (python3, python or py -3).");
}

/** The plugin exchanges UTF-8 over pipes, including when a helper starts the CLI. */
export function pythonEnv(): Record<string, string | undefined> {
  return { ...process.env, PYTHONIOENCODING: "utf-8" };
}

function cliEnv(cwd: string): Record<string, string | undefined> {
  return { ...pythonEnv(), MEMSEARCH_NO_WATCH: "1", MEMSEARCH_DIR: join(cwd, ".memsearch") };
}

/**
 * Run the CLI and return trimmed stdout.
 * Provider errors may carry request details (keys, URIs), so the message is
 * redacted before it can reach the host context.
 */
export function run(
  command: Command,
  args: string[],
  cwd: string,
  signal?: AbortSignal,
  timeout = CLI_TIMEOUT_MS,
): Promise<string> {
  return new Promise((resolve, reject) => {
    execFile(command[0], [...command.slice(1), ...args], {
      cwd, signal, timeout, maxBuffer: MAX_BUFFER, encoding: "utf8", env: cliEnv(cwd), windowsHide: true,
    }, (error, stdout) => {
      if (error) reject(new Error(redacted(args[0])));
      else resolve(stdout.trim());
    });
  });
}

/** Same contract as {@link run}, but feeds `input` on stdin (summarize, helpers). */
export function runWithInput(
  command: Command,
  args: string[],
  cwd: string,
  input: string,
  signal?: AbortSignal,
  timeout = CLI_TIMEOUT_MS,
): Promise<string> {
  return new Promise((resolve, reject) => {
    const child = spawn(command[0], [...command.slice(1), ...args], {
      cwd, env: cliEnv(cwd), windowsHide: true, stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let settled = false;
    const finish = (error?: Error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      if (error) reject(error);
      else resolve(stdout.trim());
    };
    const onAbort = () => {
      child.kill("SIGTERM");
      finish(new Error(redacted(args[0])));
    };
    const timer = setTimeout(() => {
      child.kill("SIGTERM");
      finish(new Error(redacted(args[0])));
    }, timeout);
    timer.unref?.();
    signal?.addEventListener("abort", onAbort, { once: true });
    child.stdout?.on("data", (chunk) => {
      stdout += String(chunk);
      if (stdout.length > MAX_BUFFER) child.kill("SIGTERM");
    });
    child.on("error", () => finish(new Error(redacted(args[0]))));
    child.on("close", (code) => finish(code === 0 ? undefined : new Error(redacted(args[0]))));
    child.stdin?.on("error", () => { /* the CLI may exit before reading stdin */ });
    child.stdin?.end(input);
  });
}

/** Keep provider/URI details out of host context. */
export function redacted(commandName: string | undefined): string {
  return `MemSearch ${commandName ?? "command"} failed; check CLI/configuration and .memsearch/.index-state.json.`;
}

/**
 * Whether a TOML document pins the embedding provider.
 *
 * Section-aware on purpose: a config that only sets `[milvus]` or `[plugins.*]`
 * must not be mistaken for "the user chose an embedding provider", or the
 * plugin would index with the core default (OpenAI) and fail without a key.
 */
function tomlSetsEmbeddingProvider(text: string): boolean {
  let section = "";
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.replace(/(^|\s)#.*$/, "").trim();
    if (!line) continue;
    const header = /^\[\s*([^\]]+?)\s*\]$/.exec(line);
    if (header) {
      section = header[1];
      continue;
    }
    if (/^embedding\s*=\s*\{[^}]*\bprovider\s*=/i.test(line)) return true;
    const key = /^([A-Za-z0-9_.\-"]+)\s*=/.exec(line);
    if (!key) continue;
    const name = key[1].replace(/"/g, "");
    if (name === "embedding.provider") return true;
    if (section === "embedding" && name === "provider") return true;
  }
  return false;
}

/**
 * Keep the plugin's zero-config embedding default without writing shared
 * configuration: pin ONNX unless the user's own config names an embedding
 * provider (a config that merely exists is not a choice).
 */
export function embeddingArgs(root: string): string[] {
  for (const path of [join(homedir(), ".memsearch/config.toml"), join(root, ".memsearch.toml")]) {
    if (!existsSync(path)) continue;
    try {
      if (tomlSetsEmbeddingProvider(readFileSync(path, "utf8"))) return [];
    } catch {
      // Unreadable config: let the CLI report it instead of guessing a provider.
      return [];
    }
  }
  return ["--provider", "onnx"];
}

export function projectRoot(directory: string): string {
  const result = spawnSync("git", ["-C", directory, "rev-parse", "--show-toplevel"], { encoding: "utf8", timeout: 5000 });
  return result.status === 0 ? result.stdout.trim() : directory;
}

/**
 * Absolute Pi invocation. A version manager (Volta/asdf) may put a shim on PATH
 * that refuses to run when the project has no local install, so prefer the
 * interpreter and entry script of the running process.
 */
export function piInvocation(): Command {
  const entry = process.argv[1];
  if (entry && /pi(\.[cm]?js)?$/.test(entry) && existsSync(entry)) {
    // `node <entry>` — keep the loader flags Pi itself may have been started with.
    const flags: string[] = [];
    for (const flag of process.execArgv ?? []) {
      if (flag.startsWith("--experimental") || flag === "--no-warnings") flags.push(flag);
    }
    return [process.execPath, ...flags, entry];
  }
  return ["pi"];
}

/** Shell-free environment value for helpers that must spawn Pi themselves. */
export function piInvocationEnv(): string {
  return piInvocation().join(" ");
}

/** Milvus Server deployments use a URI scheme; everything else is embedded Lite. */
export function isRemoteMilvus(uri: string): boolean {
  return /^(https?|tcp|unix):/i.test(uri.trim());
}

/**
 * Collection name the CLI will actually use.
 *
 * Every command passes `--default-collection <derived>`, so an explicit
 * `[milvus] collection` in a config file wins while the per-project derived
 * name stays the fallback. This resolves that precedence for display (`/memsearch:status`,
 * the injected hint) so nothing reports the derived name as if it were in use.
 */
export async function resolveEffectiveCollection(
  command: Command | undefined,
  root: string,
  derived: string,
  signal?: AbortSignal,
): Promise<string> {
  if (!command) return derived;
  try {
    const value = await run(
      command,
      ["config", "get", "milvus.collection", "--default-collection", derived],
      root,
      signal,
      5_000,
    );
    return value || derived;
  } catch {
    return derived;
  }
}

export interface PiConfig {
  memoryDir: string;
  contextInjection: boolean;
  captureEnabled: boolean;
  recoverTurns: number;
  debounceMs: number;
  minIntervalMs: number;
  summarizeEnabled: boolean;
  summarizeProvider: string;
  summarizeModel: string;
  /** Template file (`[prompts] summarize`); empty = bundled template. */
  summarizePrompt: string;
  summarizeMaxInputChars: number;
}

export const DEFAULT_PI_CONFIG: PiConfig = {
  memoryDir: ".memsearch/memory",
  contextInjection: true,
  captureEnabled: true,
  recoverTurns: 3,
  debounceMs: 500,
  minIntervalMs: 0,
  summarizeEnabled: true,
  summarizeProvider: "native",
  summarizeModel: "",
  summarizePrompt: "",
  summarizeMaxInputChars: 8000,
};

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function stringValue(value: unknown, fallback: string): string {
  return typeof value === "string" && value.trim() ? value.trim() : fallback;
}

function numberValue(value: unknown, fallback: number, min: number): number {
  const parsed = typeof value === "number" ? value : typeof value === "string" ? Number(value) : Number.NaN;
  return Number.isFinite(parsed) && parsed >= min ? parsed : fallback;
}

function booleanValue(value: unknown, fallback: boolean): boolean {
  if (typeof value === "boolean") return value;
  if (typeof value === "string") {
    if (/^(1|true|yes|on)$/i.test(value.trim())) return true;
    if (/^(0|false|no|off)$/i.test(value.trim())) return false;
  }
  return fallback;
}

/**
 * Read `[plugins.pi]` out of an already-resolved config object.
 * Unknown or missing keys fall back to {@link DEFAULT_PI_CONFIG}, so an older
 * memsearch build (without the Pi runtime knobs) still works.
 */
export function parsePiConfig(config: unknown): PiConfig {
  const root = record(config);
  const pi = record(record(root.plugins).pi);
  const capture = record(pi.capture);
  const index = record(pi.index);
  const summarize = record(pi.summarize);
  const prompts = record(root.prompts);
  return {
    memoryDir: stringValue(pi.memory_dir, DEFAULT_PI_CONFIG.memoryDir),
    contextInjection: booleanValue(pi.context_injection, DEFAULT_PI_CONFIG.contextInjection),
    captureEnabled: booleanValue(capture.enabled, DEFAULT_PI_CONFIG.captureEnabled),
    recoverTurns: numberValue(capture.recover_turns, DEFAULT_PI_CONFIG.recoverTurns, 0),
    debounceMs: numberValue(index.debounce_ms, DEFAULT_PI_CONFIG.debounceMs, 0),
    minIntervalMs: numberValue(index.min_interval_ms, DEFAULT_PI_CONFIG.minIntervalMs, 0),
    summarizeEnabled: booleanValue(summarize.enabled, DEFAULT_PI_CONFIG.summarizeEnabled),
    summarizeProvider: stringValue(summarize.provider, DEFAULT_PI_CONFIG.summarizeProvider),
    summarizeModel: stringValue(summarize.model, DEFAULT_PI_CONFIG.summarizeModel),
    // Shared with the CLI and every other plugin: `[prompts] summarize` is a
    // template file, so there is one prompt setting, not one per platform.
    summarizePrompt: stringValue(prompts.summarize, DEFAULT_PI_CONFIG.summarizePrompt),
    summarizeMaxInputChars: numberValue(summarize.max_input_chars, DEFAULT_PI_CONFIG.summarizeMaxInputChars, 200),
  };
}

const configCache = new Map<string, PiConfig>();

/** Resolve `[plugins.pi]` through the CLI once per process; failures use defaults. */
export async function loadPiConfig(
  command: Command | undefined,
  root: string,
  collection: string,
  signal?: AbortSignal,
): Promise<PiConfig> {
  const envOverride = process.env.MEMSEARCH_PI_MEMORY_DIR;
  const key = `${root}\u0000${collection}`;
  const cached = configCache.get(key);
  if (cached) return envOverride ? { ...cached, memoryDir: envOverride } : cached;
  let config = DEFAULT_PI_CONFIG;
  if (command) {
    try {
      const raw = await run(command, ["config", "list", "--json-output", "--default-collection", collection], root, signal, 30_000);
      config = parsePiConfig(JSON.parse(raw));
    } catch { /* defaults are safe: capture and recall only need the collection */ }
  }
  const merged = envOverride ? { ...config, memoryDir: envOverride } : config;
  configCache.set(key, merged);
  return merged;
}

/** Drop cached config (used by `/memsearch:status` after a TOML edit). */
export function invalidatePiConfig(): void {
  configCache.clear();
}

export function memoryPath(root: string, config: PiConfig): string {
  return resolve(root, config.memoryDir);
}

/**
 * Directory holding this plugin's locks and PID files: the project's
 * `.memsearch/` when the journal lives inside it, `<memory>/.memsearch` when the
 * user pointed `memory_dir` somewhere else.
 */
export function stateDir(memoryDir: string): string {
  const parent = dirname(memoryDir);
  return basename(parent) === ".memsearch" ? parent : join(memoryDir, ".memsearch");
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

/**
 * Local calendar day (`YYYY-MM-DD`). Log files must roll over at local midnight:
 * `toISOString()` would split a local day at the UTC boundary and file the first
 * hours of a day under yesterday's name in every timezone east of UTC.
 */
export function logDay(date: Date): string {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

/**
 * Local timestamp (`YYYY-MM-DDTHH:mm:ss.SSS+HH:MM`). Never `toISOString()`:
 * a UTC stamp from a log written at 10:50 local in UTC+8 reads as 02:50, which
 * is actively misleading when debugging a failed capture or index pass.
 * The offset is explicit, so a pasted line still resolves to one instant.
 */
export function logTimestamp(date: Date): string {
  const offset = -date.getTimezoneOffset();
  const sign = offset < 0 ? "-" : "+";
  const absolute = Math.abs(offset);
  const zone = `${sign}${pad2(Math.floor(absolute / 60))}:${pad2(absolute % 60)}`;
  const time = `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
  const millis = String(date.getMilliseconds()).padStart(3, "0");
  return `${logDay(date)}T${time}.${millis}${zone}`;
}

/** Diagnostics never reach the host context; they land in ~/.memsearch/logs. */
export function logPi(message: string, now: Date = new Date()): void {
  try {
    const dir = join(homedir(), ".memsearch", "logs");
    mkdirSync(dir, { recursive: true });
    appendFileSync(join(dir, `pi-${logDay(now)}.log`), `${logTimestamp(now)} ${message}\n`);
  } catch { /* logging must never break a turn */ }
}

/**
 * Single-flight index refresh with a debounce window.
 *
 * Capturing several turns in a row would otherwise stack CLI processes; one
 * in-flight run plus a trailing re-run keeps the index fresh without piling up.
 * The index pass uses `--default-collection`, exactly like search/expand, so an
 * explicit `[milvus] collection` writes and reads the same collection.
 */
export class IndexScheduler {
  private timer: NodeJS.Timeout | undefined;
  private running: Promise<void> | undefined;
  private queued = false;
  private lastStart = 0;
  private readonly shutdown = new AbortController();

  private readonly command: Command | undefined;
  private readonly cwd: string;
  private readonly collection: string;
  private readonly memoryDir: string;
  private readonly embedding: string[];
  private readonly config: Pick<PiConfig, "debounceMs" | "minIntervalMs">;

  constructor(
    command: Command | undefined,
    cwd: string,
    collection: string,
    memoryDir: string,
    embedding: string[],
    config: Pick<PiConfig, "debounceMs" | "minIntervalMs">,
  ) {
    this.command = command;
    this.cwd = cwd;
    this.collection = collection;
    this.memoryDir = memoryDir;
    this.embedding = embedding;
    this.config = config;
  }

  /** Ask for a refresh; returns immediately. */
  request(): void {
    if (this.shutdown.signal.aborted) return;
    this.queued = true;
    if (!this.running) this.schedule(Math.max(this.config.debounceMs, this.remainingInterval()));
  }

  private remainingInterval(): number {
    return this.config.minIntervalMs - (Date.now() - this.lastStart);
  }

  private schedule(ms: number): void {
    this.timer ??= setTimeout(() => {
      this.timer = undefined;
      void this.flush();
    }, ms);
    this.timer.unref?.();
  }

  /** Wait for a pass that covers the writes requested before this call. */
  async flush(): Promise<void> {
    if (!this.command || this.shutdown.signal.aborted) return;
    if (this.running) {
      if (!this.queued) return this.running;
      await this.running;
      // Another caller may already have started the trailing pass.
      if (this.running || !this.queued || this.shutdown.signal.aborted) return this.running;
    }
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    const wait = this.remainingInterval();
    if (wait > 0 && !this.queued) {
      // A read with no pending writes can still use the recent index.
      this.schedule(wait);
      return;
    }
    this.running = this.index(this.command, wait);
    await this.running;
    this.running = undefined;
    if (this.queued) this.request();
  }

  private async index(command: Command, wait: number): Promise<void> {
    const { signal } = this.shutdown;
    try {
      if (wait > 0) await delay(wait, undefined, { signal });
      if (signal.aborted) return;
      // Writes during the cooldown are covered by this pass.
      this.queued = false;
      this.lastStart = Date.now();
      await run(command, ["index", this.memoryDir, "--default-collection", this.collection, ...this.embedding], this.cwd, undefined, INDEX_TIMEOUT_MS);
    } catch (error) {
      if (!signal.aborted) logPi(`index failed: ${(error as Error).message}`);
    }
  }

  stop(): void {
    this.shutdown.abort();
    if (this.timer) clearTimeout(this.timer);
    this.timer = undefined;
  }
}

/**
 * `memsearch watch` singleton for Milvus Server deployments, where a long-lived
 * watcher is safe and catches edits made outside Pi. Embedded Lite keeps a
 * single-writer lock, so the plugin indexes on write instead (§6.6).
 *
 * Like the scheduler, it passes `--default-collection` so the watcher follows
 * the same collection precedence as every other command.
 */
export class WatchProcess {
  private child: ChildProcess | undefined;

  private readonly command: Command | undefined;
  private readonly cwd: string;
  private readonly memoryDir: string;
  private readonly collection: string;
  private readonly embedding: string[];

  constructor(
    command: Command | undefined,
    cwd: string,
    memoryDir: string,
    collection: string,
    embedding: string[],
  ) {
    this.command = command;
    this.cwd = cwd;
    this.memoryDir = memoryDir;
    this.collection = collection;
    this.embedding = embedding;
  }

  private get pidFile(): string {
    return join(stateDir(this.memoryDir), ".watch.pid");
  }

  private alive(pid: number): boolean {
    try {
      process.kill(pid, 0);
      return true;
    } catch {
      return false;
    }
  }

  async ensure(): Promise<void> {
    if (!this.command || this.child) return;
    const existing = this.readPid();
    if (existing && existing !== process.pid && this.alive(existing)) return;
    try {
      mkdirSync(stateDir(this.memoryDir), { recursive: true });
      const child = spawn(
        this.command[0],
        [...this.command.slice(1), "watch", this.memoryDir, "--default-collection", this.collection, ...this.embedding],
        {
          cwd: this.cwd, detached: true, stdio: "ignore", windowsHide: true,
          env: { ...pythonEnv(), MEMSEARCH_NO_WATCH: "1", MEMSEARCH_DIR: stateDir(this.memoryDir) },
        },
      );
      child.unref();
      this.child = child;
      if (child.pid) {
        try {
          writeFileSync(this.pidFile, String(child.pid), "utf8");
        } catch { /* the PID file is an optimization, not a correctness gate */ }
      }
    } catch (error) {
      logPi(`watch start failed: ${(error as Error).message}`);
    }
  }

  private readPid(): number | undefined {
    try {
      const pid = Number(readFileSync(this.pidFile, "utf8").trim());
      return Number.isFinite(pid) && pid > 0 ? pid : undefined;
    } catch {
      return undefined;
    }
  }

  async stop(): Promise<void> {
    const pid = this.child?.pid ?? this.readPid();
    this.child = undefined;
    if (!pid) return;
    try {
      process.kill(pid, "SIGTERM");
    } catch { /* already gone */ }
    await new Promise((resolve) => setTimeout(resolve, 2000).unref?.());
    try {
      if (this.alive(pid)) process.kill(pid, "SIGKILL");
    } catch { /* already gone */ }
    try {
      unlinkSync(this.pidFile);
    } catch { /* ignore */ }
  }
}
