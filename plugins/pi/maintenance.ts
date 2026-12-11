// Background maintenance: profile/compact/skill-distill passes run through the
// shared Python runner, which drives the host agent (`pi -p`) for "native"
// providers. Failures are swallowed — maintenance must never break a session.
import { spawn, type ChildProcess } from "node:child_process";
import { join } from "node:path";
import type { Scope } from "./scope.ts";
import { type Command, logPi, piInvocationEnv, pythonEnv, pythonExecutable, run, stateDir } from "./runtime.ts";

const HINT_TIMEOUT_MS = 5_000;
const WAKE_TIMEOUT_MS = 120_000;
/** Prevent a burst of captures from spawning a short-lived runner per turn. */
export const MAINTENANCE_SPAWN_COOLDOWN_MS = 5_000;

interface RunnerChild {
  on(event: "error" | "exit", listener: () => void): unknown;
  unref(): unknown;
}

export class Maintenance {
  private running = false;
  private lastWake = 0;
  private pendingWake = false;
  private wakeTimer: NodeJS.Timeout | undefined;

  private readonly scope: Scope;
  private readonly pluginDir: string;
  private readonly command: Command | undefined;
  private readonly minIntervalMs: () => number;
  private readonly spawnRunner: () => RunnerChild;
  private readonly spawnCooldownMs: number;

  constructor(
    scope: Scope,
    pluginDir: string,
    command: Command | undefined,
    minIntervalMs: () => number,
    spawnRunner?: () => RunnerChild,
    spawnCooldownMs = MAINTENANCE_SPAWN_COOLDOWN_MS,
  ) {
    this.scope = scope;
    this.pluginDir = pluginDir;
    this.command = command;
    this.minIntervalMs = minIntervalMs;
    this.spawnRunner = spawnRunner ?? (() => this.startRunner());
    this.spawnCooldownMs = Math.max(0, spawnCooldownMs);
  }

  /**
   * Fire-and-forget: a detached child so a long pass outlives the session.
   *
   * Wakes are coalesced rather than dropped: a wake that arrives while a pass
   * is running, or within the cooldown, sets a trailing flag so the pass that
   * ends last is the one that sees the newest notes. The runner still decides
   * whether anything is due, so a trailing wake usually costs one exit.
   */
  wake(): void {
    if (this.running) {
      this.pendingWake = true;
      return;
    }
    const now = Date.now();
    // A hard floor, because spawning a Python process per captured turn is
    // worse than skipping the check: `min_interval_ms` can only lengthen it.
    const interval = Math.max(this.spawnCooldownMs, this.minIntervalMs());
    const wait = interval - (now - this.lastWake);
    if (wait > 0) {
      this.pendingWake = true;
      this.scheduleWake(wait);
      return;
    }

    this.lastWake = now;
    try {
      const child = this.spawnRunner();
      // Cleared only after the spawn worked, so a throwing `spawnRunner` keeps
      // the request queued for the next wake instead of swallowing it.
      this.pendingWake = false;
      this.running = true;
      let settled = false;
      const done = () => {
        // A failed spawn can emit `error` and `exit`; the trailing wake must run
        // once, not twice (which would spawn a second runner immediately).
        if (settled) return;
        settled = true;
        this.running = false;
        if (this.pendingWake) this.wake();
      };
      child.on("error", done);
      child.on("exit", done);
      child.unref();
      logPi("maintenance pass scheduled");
    } catch (error) {
      this.running = false;
      logPi(`maintenance spawn failed: ${(error as Error).message}`);
    }
  }

  private scheduleWake(delayMs: number): void {
    if (this.wakeTimer) return;
    this.wakeTimer = setTimeout(() => {
      this.wakeTimer = undefined;
      if (this.pendingWake && !this.running) this.wake();
    }, delayMs);
    this.wakeTimer.unref?.();
  }

  private startRunner(): ChildProcess {
    const runner = join(this.pluginDir, "scripts", "maintenance-runner.py");
    return spawn(
      pythonExecutable(),
      [
        runner,
        "--platform", "pi",
        "--project-dir", this.scope.root,
        "--memsearch-dir", stateDir(this.scope.memoryDir),
      ],
      {
        cwd: this.scope.root,
        detached: true,
        stdio: "ignore",
        windowsHide: true,
        env: {
          ...pythonEnv(),
          MEMSEARCH_NO_WATCH: "1",
          MEMSEARCH_DISABLE: "1",
          // The runner shells out to the host agent for native providers.
          MEMSEARCH_PI_BIN: piInvocationEnv(),
        },
      },
    );
  }

  /** One-line "candidate skill" notice for the system prompt, empty when none. */
  async skillHint(signal?: AbortSignal): Promise<string> {
    if (!this.command) return "";
    try {
      const output = await run(
        this.command,
        ["skills", "status", "--hint", "--default-collection", this.scope.collection],
        this.scope.root,
        signal,
        HINT_TIMEOUT_MS,
      );
      return output.split("\n").map((line) => line.trim()).find(Boolean) ?? "";
    } catch {
      return "";
    }
  }

  /** Bounded variant used by tests and shutdown paths. */
  get timeoutMs(): number {
    return WAKE_TIMEOUT_MS;
  }
}
