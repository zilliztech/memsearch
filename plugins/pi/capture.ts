// Pi-native capture pipeline. Replaces plugins/opencode/scripts/capture.py: Pi
// already exposes structured session entries, so no SQLite reader, pending table
// or Python subprocess is involved.
import type { ExtensionAPI, ExtensionContext, SessionEntry } from "@earendil-works/pi-coding-agent";
import { appendFileSync, existsSync, mkdirSync, openSync, closeSync, readFileSync, statSync, unlinkSync, writeSync } from "node:fs";
import { spawn, type ChildProcess } from "node:child_process";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import {
  type Command,
  type IndexScheduler,
  type PiConfig,
  type WatchProcess,
  logPi,
  piInvocation,
  runWithInput,
  stateDir,
} from "./runtime.ts";
import type { Scope } from "./scope.ts";

const MAX_MESSAGE_CHARS = 4000;
const MAX_TOOL_ARGS_CHARS = 300;
const MAX_TOOL_OUTPUT_CHARS = 200;
const MAX_SUMMARY_CHARS = 16_000;
const ANCHOR_ID_CHARS = 8;
const LOCK_STALE_MS = 30_000;
const LOCK_ATTEMPTS = 3;
const NATIVE_TIMEOUT_MS = 60_000;
const FALLBACK_TIMEOUT_MS = 120_000;

export const UNAVAILABLE_SUMMARY =
  "- Memory summary unavailable: summarizer failed or returned no usable output; transcript content was omitted. Use the transcript anchor for details.";

export const CAPTURE_CURSOR_TYPE = "memsearch.capture";

/** A completed user→assistant turn, ready to be summarized and written. */
export interface Turn {
  turnId: string;
  sessionId: string;
  sessionFile: string;
  at: Date;
  userText: string;
  /** `[User]` / `[Assistant]` rendering handed to the summarizer. */
  conversation: string;
}

interface MessageLike {
  role?: string;
  content?: unknown;
  stopReason?: string;
  toolCallId?: string;
  toolName?: string;
}

function messageOf(entry: SessionEntry): MessageLike | undefined {
  if (entry.type !== "message") return undefined;
  const message = (entry as { message?: unknown }).message;
  return message && typeof message === "object" ? (message as MessageLike) : undefined;
}

/** Concatenate the text blocks of a message content value. */
export function contentText(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  const parts: string[] = [];
  for (const block of content) {
    if (!block || typeof block !== "object") continue;
    const value = block as { type?: string; text?: unknown };
    if (value.type === "text" && typeof value.text === "string") parts.push(value.text);
  }
  return parts.join("\n").trim();
}

/** True for the plugin's own injected context, which must never be captured. */
export function isInjectedUserText(text: string): boolean {
  const trimmed = text.trimStart();
  return trimmed.startsWith("<memsearch>") || trimmed.includes("[memsearch] Memory available.");
}

function truncate(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, max)}…`;
}

function renderArguments(args: unknown): string {
  try {
    return truncate(JSON.stringify(args ?? {}), MAX_TOOL_ARGS_CHARS);
  } catch {
    return "{}";
  }
}

function renderUser(message: MessageLike): string {
  return truncate(contentText(message.content), MAX_MESSAGE_CHARS);
}

/**
 * `[Assistant]` text plus folded tool activity for one turn. Only the final
 * assistant answer is quoted; tool calls become one short line each so the
 * summarizer sees what ran without reading raw output.
 */
function renderAssistant(messages: readonly { entry: SessionEntry; message: MessageLike }[]): string {
  const calls = new Map<string, { name: string; args: unknown }>();
  const toolLines: string[] = [];
  let answer = "";

  for (const { message } of messages) {
    if (message.role === "assistant") {
      const text = contentText(message.content);
      if (text) answer = text;
      if (Array.isArray(message.content)) {
        for (const block of message.content) {
          if (!block || typeof block !== "object") continue;
          const call = block as { type?: string; id?: string; name?: string; arguments?: unknown };
          if (call.type === "toolCall" && call.id && call.name) {
            calls.set(call.id, { name: call.name, args: call.arguments });
          }
        }
      }
    } else if (message.role === "toolResult") {
      const call = message.toolCallId ? calls.get(message.toolCallId) : undefined;
      const head = call ? `- $ [${call.name}] ${renderArguments(call.args)}` : `- $ [${message.toolName ?? "tool"}]`;
      const output = truncate(contentText(message.content).replace(/\s+/g, " ").trim(), MAX_TOOL_OUTPUT_CHARS);
      toolLines.push(output ? `${head}\n  ${output}` : head);
    }
  }

  const lines = [`[Assistant]: ${truncate(answer, MAX_MESSAGE_CHARS)}`];
  return [...lines, ...toolLines].join("\n");
}

function sessionIdOf(entries: readonly SessionEntry[]): string {
  // The session header is not part of `getBranch()`; the first entry's id is a
  // stable fallback when the host cannot report an id.
  return entries[0]?.id ?? "unknown";
}

interface TurnMessage {
  index: number;
  entry: SessionEntry;
  message: MessageLike;
}

function messageList(entries: readonly SessionEntry[]): TurnMessage[] {
  const messages: TurnMessage[] = [];
  entries.forEach((entry, index) => {
    const message = messageOf(entry);
    if (message) messages.push({ index, entry, message });
  });
  return messages;
}

function isRealUser(message: MessageLike): boolean {
  return message.role === "user" && !isInjectedUserText(contentText(message.content));
}

/**
 * Every completed user→assistant turn in `entries`, oldest first.
 *
 * A turn is only capturable once it completed: the last assistant message
 * before the next user message must carry `stopReason === "stop"`, which
 * excludes aborted, errored and tool-still-running tails. Enumerating turns
 * instead of re-slicing the branch is what lets recovery fill each distinct
 * gap exactly once.
 */
export function extractTurns(
  entries: readonly SessionEntry[],
  sessionId: string,
  sessionFile: string,
): Turn[] {
  const messages = messageList(entries);
  const users = messages
    .map((item, position) => ({ item, position }))
    .filter(({ item }) => isRealUser(item.message));

  const turns: Turn[] = [];
  users.forEach(({ item: user, position }, index) => {
    const tail = messages.slice(position + 1, users[index + 1]?.position ?? messages.length);
    const assistant = tail.filter(({ message }) => message.role === "assistant").at(-1);
    if (!assistant || assistant.message.stopReason !== "stop") return;

    const userText = renderUser(user.message);
    const at = new Date(user.entry.timestamp ?? Date.now());
    turns.push({
      turnId: user.entry.id,
      sessionId,
      sessionFile,
      at: Number.isNaN(at.getTime()) ? new Date() : at,
      userText,
      conversation: [`[User]: ${userText}`, renderAssistant(tail)].join("\n\n"),
    });
  });
  return turns;
}

/**
 * The newest real user turn, but only when that turn completed.
 *
 * Deliberately keyed on the newest user message: a settle after an aborted turn
 * must capture nothing rather than reach back to the previous turn.
 */
export function extractTurn(
  entries: readonly SessionEntry[],
  sessionId: string,
  sessionFile: string,
  cursorTurnId?: string,
): Turn | undefined {
  const lastUser = messageList(entries).filter(({ message }) => isRealUser(message)).at(-1);
  if (!lastUser) return undefined;

  // Fast path only: the anchor comparison is what guarantees idempotency.
  if (cursorTurnId) {
    const cursor = entries.findIndex((entry) => entry.id.startsWith(cursorTurnId));
    if (cursor >= 0 && lastUser.index <= cursor) return undefined;
  }

  return extractTurns(entries, sessionId, sessionFile).find((turn) => turn.turnId === lastUser.entry.id);
}

/** Anchor id: the first 8 characters of the entry id (prefix-matched by `--turn`). */
export function anchorTurnId(turnId: string): string {
  return turnId.slice(0, ANCHOR_ID_CHARS);
}

export function turnAnchor(turn: Turn): string {
  return `session:${turn.sessionId} turn:${anchorTurnId(turn.turnId)}`;
}

export function turnComment(turn: Turn): string {
  return `<!-- ${turnAnchor(turn)} transcript:${turn.sessionFile} -->`;
}

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

export function dateKey(date: Date): string {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function clockTime(date: Date): string {
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function journalPath(memoryDir: string, date: Date): string {
  return join(memoryDir, `${dateKey(date)}.md`);
}

/** Keep only bullet lines; a summarizer that chats anyway must not corrupt the journal. */
export function normalizeBullets(raw: string): string {
  const bullets = raw
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.startsWith("- ") && line.length > 2);
  return truncate(bullets.join("\n"), MAX_SUMMARY_CHARS);
}

/**
 * Deterministic fallback when every summarizer is unavailable: the raw user
 * question and the tail of the assistant answer, which is still better than an
 * empty entry.
 */
export function deterministicSummary(turn: Turn): string {
  const assistant = turn.conversation.split("[Assistant]: ")[1]?.split("\n")[0] ?? "";
  const lines = [
    `- User asked: ${truncate(turn.userText.replace(/\s+/g, " ").trim(), 800)}`,
    assistant ? `- Pi: ${truncate(assistant.replace(/\s+/g, " ").trim(), 800)}` : "",
  ].filter(Boolean);
  return normalizeBullets(lines.join("\n")) || truncate(turn.conversation.trim(), 1500);
}

/** The block appended for one anchor, including the lazy `## Session` heading. */
export function formatJournalBlock(turn: Turn, summary: string, existing: string): string {
  const time = clockTime(turn.at);
  const parts: string[] = [];
  if (!existing.trim()) parts.push(`# ${dateKey(turn.at)}`, "");
  // Lazy heading: one `## Session` per session per day keeps the journal readable
  // without writing an empty stub when a session captures nothing.
  if (!existing.includes(`session:${turn.sessionId} `)) parts.push(`## Session ${time}`, "");
  parts.push(`### ${time}`, turnComment(turn), summary, "");
  return `${parts.join("\n")}\n`;
}

interface LockHandle {
  path: string;
  release(): void;
}

/** Cross-process mutex via `O_EXCL`, with a 30s stale-file escape hatch. */
export function acquireLock(path: string, attempts = LOCK_ATTEMPTS): LockHandle | undefined {
  for (let attempt = 0; attempt < attempts; attempt++) {
    try {
      mkdirSync(dirname(path), { recursive: true });
      const fd = openSync(path, "wx");
      try {
        writeSync(fd, `${process.pid}\n`);
      } finally {
        closeSync(fd);
      }
      return {
        path,
        release() {
          try {
            unlinkSync(path);
          } catch { /* another process already recovered it */ }
        },
      };
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code !== "EEXIST") throw error;
      try {
        if (Date.now() - statSync(path).mtimeMs > LOCK_STALE_MS) unlinkSync(path);
      } catch { /* raced with another cleanup */ }
    }
  }
  return undefined;
}

function projectLockPath(memoryDir: string): string {
  return join(stateDir(memoryDir), ".pi-capture.lock");
}

function globalLockPath(): string {
  return join(homedir(), ".memsearch", ".pi-cli.lock");
}

/**
 * Append one captured turn, under the project lock then the global CLI lock.
 * Returns false when the anchor already exists (another process or an earlier
 * run wrote it), which is what makes capture idempotent across sessions.
 */
export function appendTurn(memoryDir: string, turn: Turn, summary: string): boolean {
  const project = acquireLock(projectLockPath(memoryDir));
  if (!project) {
    logPi(`capture lock busy; dropping turn ${anchorTurnId(turn.turnId)}`);
    return false;
  }
  const global = acquireLock(globalLockPath());
  try {
    const file = journalPath(memoryDir, turn.at);
    const existing = existsSync(file) ? readFileSync(file, "utf-8") : "";
    if (existing.includes(turnAnchor(turn))) return false;
    mkdirSync(memoryDir, { recursive: true });
    appendFileSync(file, formatJournalBlock(turn, summary, existing), "utf-8");
    return true;
  } finally {
    global?.release();
    project.release();
  }
}

function anchorExists(memoryDir: string, turn: Turn): boolean {
  try {
    return readFileSync(journalPath(memoryDir, turn.at), "utf-8").includes(turnAnchor(turn));
  } catch {
    return false;
  }
}

/** Split `provider/modelId` while tolerating bare model ids. */
export function splitModelRef(ref: string): { provider?: string; modelId: string } {
  const at = ref.indexOf("/");
  return at <= 0 ? { modelId: ref } : { provider: ref.slice(0, at), modelId: ref.slice(at + 1) };
}

/** Replace the shared template's agent placeholder; Pi is the agent name. */
export function renderSummarizePrompt(template: string): string {
  return template.replaceAll("{{AGENT_NAME}}", "Pi");
}

/**
 * Summarizer system prompt: the shared template synced by scripts/sync-prompts.sh,
 * with a built-in fallback so a missing file never breaks capture.
 */
export function bundledSummarizePrompt(pluginDir?: string): string {
  const candidates = [
    pluginDir ? join(pluginDir, "prompts", "summarize.txt") : undefined,
    join(import.meta.dirname, "prompts", "summarize.txt"),
  ].filter((path): path is string => Boolean(path));
  for (const path of candidates) {
    try {
      const template = readFileSync(path, "utf-8");
      if (template.trim()) return renderSummarizePrompt(template);
    } catch { /* fall through to the built-in prompt */ }
  }
  return renderSummarizePrompt(FALLBACK_SUMMARY_PROMPT);
}

const FALLBACK_SUMMARY_PROMPT = `You are summarizing a completed coding session turn for long-term memory, as {{AGENT_NAME}}'s third-person notes.

Output 2-5 markdown bullet lines, each starting with "- ". Write concrete notes: what the user wanted, what was done or decided, files/commands that mattered, and anything left open. Use third person ("{{AGENT_NAME}} decided ..."). Output only bullets, no preamble, no headings.`;

export interface CaptureDeps {
  pi: ExtensionAPI;
  readCommand(): Command | undefined;
  config(): Promise<PiConfig>;
  indexer: IndexScheduler;
  watcher: WatchProcess;
  /** Optional: a fresh note can make a background maintenance pass due. */
  maintenance?: { wake(): void };
}

/**
 * Serial queue for capture. `agent_settled` must never wait on a summarizer, so
 * requests are queued and the queue is drained by `flush()` at fork/switch/exit.
 */
export class CaptureCoordinator {
  private chain: Promise<void> = Promise.resolve();
  private warnedModel = false;
  private lastCaptureAt: Date | undefined;

  private readonly scope: Scope;
  private readonly deps: CaptureDeps;

  constructor(scope: Scope, deps: CaptureDeps) {
    this.scope = scope;
    this.deps = deps;
  }

  get lastCapture(): Date | undefined {
    return this.lastCaptureAt;
  }

  /**
   * Queue a capture for the newest completed turn; never throws into the host.
   *
   * The Turn is frozen here, at `agent_settled` time: the queue may still be
   * summarizing an earlier turn when the next one settles, so re-reading the
   * branch at drain time would jump to the newest turn and drop the one in
   * between.
   */
  request(ctx: ExtensionContext): void {
    let turn: Turn | undefined;
    try {
      const entries = ctx.sessionManager.getBranch();
      const { id, file } = this.sessionInfo(ctx, entries);
      turn = extractTurn(entries, id, file, this.cursor(entries));
    } catch (error) {
      logPi(`capture snapshot failed: ${(error as Error).message}`);
      return;
    }
    if (turn) this.enqueue(ctx, turn);
  }

  private enqueue(ctx: ExtensionContext, turn: Turn): void {
    this.chain = this.chain
      .then(() => this.captureTurn(ctx, turn))
      .catch((error) => logPi(`capture failed: ${(error as Error).message}`));
  }

  /** Drain the queue (fork/switch/shutdown) with a caller-supplied budget. */
  async flush(_ctx: ExtensionContext, timeoutMs = 8_000): Promise<void> {
    if (timeoutMs <= 0) return;
    await Promise.race([
      this.chain,
      new Promise<void>((resolve) => setTimeout(resolve, timeoutMs).unref?.()),
    ]);
    await this.deps.indexer.flush();
  }

  private cursor(entries: readonly SessionEntry[]): string | undefined {
    for (let index = entries.length - 1; index >= 0; index--) {
      const entry = entries[index];
      if (entry.type !== "custom" || (entry as { customType?: string }).customType !== CAPTURE_CURSOR_TYPE) continue;
      const turnId = (entry as { data?: { turnId?: unknown } }).data?.turnId;
      if (typeof turnId === "string" && turnId) return turnId;
    }
    return undefined;
  }

  private sessionInfo(ctx: ExtensionContext, entries: readonly SessionEntry[]): { id: string; file: string } {
    const manager = ctx.sessionManager;
    const id = manager.getSessionId() || sessionIdOf(entries);
    const file = manager.getSessionFile() ?? "";
    return { id, file };
  }

  /**
   * Fill gaps after a crash or a missed `agent_settled`: keep the newest
   * `recover_turns` completed turns whose anchors are missing and queue them
   * oldest-first. It never awaits a summarizer, so resuming a session stays
   * instant.
   */
  async recover(ctx: ExtensionContext): Promise<void> {
    try {
      const config = await this.deps.config();
      if (!config.captureEnabled || !config.summarizeEnabled || config.recoverTurns <= 0) return;
      const entries = ctx.sessionManager.getBranch();
      const { id, file } = this.sessionInfo(ctx, entries);
      const missing = extractTurns(entries, id, file)
        .filter((turn) => !anchorExists(this.scope.memoryDir, turn))
        .slice(-config.recoverTurns);
      for (const turn of missing) this.enqueue(ctx, turn);
    } catch (error) {
      logPi(`recover failed: ${(error as Error).message}`);
    }
  }

  private async captureTurn(ctx: ExtensionContext, turn: Turn): Promise<void> {
    const config = await this.deps.config();
    // `summarize.enabled = false` means "do not spend a model call and do not
    // write a note" — the journal only ever holds model-written summaries.
    if (!config.captureEnabled || !config.summarizeEnabled) return;
    const summary = await this.summarize(ctx, turn, config);
    const written = appendTurn(this.scope.memoryDir, turn, summary);
    if (!written) return;
    this.lastCaptureAt = new Date();
    try {
      this.deps.pi.appendEntry(CAPTURE_CURSOR_TYPE, { turnId: turn.turnId, at: new Date().toISOString() });
    } catch (error) {
      logPi(`cursor append failed: ${(error as Error).message}`);
    }
    this.deps.indexer.request();
    // A new note may make a maintenance task due. The runner still decides
    // (enabled, digest change, min_interval_hours), so this is only a hint.
    this.deps.maintenance?.wake();
  }

  /**
   * Summarizer routing (§6.5): configured provider → in-process model →
   * one-shot `pi -p` → deterministic bullets → explicit unavailable marker.
   */
  private async summarize(ctx: ExtensionContext, turn: Turn, config: PiConfig): Promise<string> {
    const turnText = truncate(turn.conversation, config.summarizeMaxInputChars);
    const systemPrompt = this.systemPrompt(config);
    const provider = config.summarizeProvider.trim();
    const command = this.deps.readCommand();

    if (provider && provider !== "native" && command) {
      // The CLI reads the same `[prompts] summarize` file and the same
      // `plugins.pi.summarize.*` provider/model, so both paths agree.
      try {
        const output = await runWithInput(
          command,
          ["summarize", "--plugin", "pi", "--agent-name", "Pi"],
          this.scope.root,
          turnText,
          undefined,
          NATIVE_TIMEOUT_MS,
        );
        const bullets = normalizeBullets(output);
        if (bullets) return bullets;
      } catch (error) {
        logPi(`managed summarize failed: ${(error as Error).message}`);
      }
    }

    const native = await this.summarizeWithHostModel(ctx, turnText, systemPrompt, config);
    if (native) return native;

    const fallback = await summarizeWithChildProcess(turnText, systemPrompt, config, this.scope.root);
    if (fallback) return fallback;

    return deterministicSummary(turn) || UNAVAILABLE_SUMMARY;
  }

  /**
   * `[prompts] summarize` (a template file, resolved like the CLI does) wins
   * over the bundled template so every summarizer path shares one prompt.
   */
  private systemPrompt(config: PiConfig): string {
    const configured = config.summarizePrompt.trim();
    if (!configured) return bundledSummarizePrompt();
    const expanded = configured.startsWith("~")
      ? join(homedir(), configured.slice(1))
      : resolve(this.scope.root, configured);
    try {
      const template = readFileSync(expanded, "utf-8");
      if (template.trim()) return renderSummarizePrompt(template);
      logPi(`summarize prompt ${configured} is empty; using the bundled template`);
    } catch (error) {
      logPi(`summarize prompt ${configured} unreadable (${(error as Error).message}); using the bundled template`);
    }
    return bundledSummarizePrompt();
  }

  /**
   * Native path: spend the session model (or the cheaper configured one) on an
   * out-of-band completion. It never enters the session, so no recursion.
   */
  private async summarizeWithHostModel(
    ctx: ExtensionContext,
    turnText: string,
    systemPrompt: string,
    config: PiConfig,
  ): Promise<string | undefined> {
    const registry = ctx.modelRegistry;
    if (!registry || !ctx.model) return undefined;
    let model = ctx.model;
    if (config.summarizeModel) {
      const ref = splitModelRef(config.summarizeModel);
      const found = ref.provider
        ? registry.find(ref.provider, ref.modelId)
        : registry.getAll().find((candidate) => candidate.id === ref.modelId);
      if (found) model = found;
      else if (!this.warnedModel) {
        this.warnedModel = true;
        logPi(`summarize model ${config.summarizeModel} not found; using the session model`);
      }
    }
    try {
      const result = await registry.complete(
        model,
        {
          systemPrompt,
          messages: [{ role: "user", content: turnText, timestamp: Date.now() }],
        },
        { signal: AbortSignal.timeout(NATIVE_TIMEOUT_MS), maxTokens: 800 },
      );
      return normalizeBullets(contentText(result.content)) || undefined;
    } catch (error) {
      logPi(`native summarize failed: ${(error as Error).message}`);
      return undefined;
    }
  }

}

/**
 * Last-resort child process. A cold agent start per turn is expensive, so it
 * is level 3 only; the recursion guards keep the child from capturing itself.
 * The turn text goes over stdin (`pi -p` reads a piped stdin as the prompt);
 * only flags and the short system prompt stay on argv.
 */
export function summarizeWithChildProcess(
  turnText: string,
  systemPrompt: string,
  config: PiConfig,
  cwd: string,
  invocation: Command = piInvocation(),
): Promise<string | undefined> {
  const env: NodeJS.ProcessEnv = { ...process.env, MEMSEARCH_NO_WATCH: "1", MEMSEARCH_DISABLE: "1" };
  const args = ["-p", "--no-session", "--no-tools", "--no-skills", "--no-context-files", "--system-prompt", systemPrompt];
  if (config.summarizeModel) args.push("--model", config.summarizeModel);
  return new Promise<string | undefined>((settle) => {
    let settled = false;
    const done = (value?: string) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      settle(value);
    };
    const child = spawnQuiet(invocation[0], [...invocation.slice(1), ...args], cwd, env);
    const timer = setTimeout(() => {
      child?.kill("SIGTERM");
      done(undefined);
    }, FALLBACK_TIMEOUT_MS);
    timer.unref?.();
    if (!child) return done(undefined);
    let stdout = "";
    child.stdout?.on("data", (chunk) => {
      stdout += String(chunk);
    });
    // `pi -p` waits for EOF when stdin is a pipe: write the prompt and close.
    child.stdin?.on("error", () => { /* ignore */ });
    child.stdin?.end(turnText);
    child.on("error", () => done(undefined));
    child.on("close", () => done(normalizeBullets(stdout) || undefined));
  });
}

function spawnQuiet(file: string, args: string[], cwd: string, env: NodeJS.ProcessEnv): ChildProcess | undefined {  try {
    return spawn(file, args, { cwd, env, stdio: ["pipe", "pipe", "ignore"], windowsHide: true });
  } catch (error) {
    logPi(`pi fallback spawn failed: ${(error as Error).message}`);
    return undefined;
  }
}
