// Background maintenance: profile/compact/skill-distill passes run through the
// shared Python runner, which drives the host agent (`pi -p`) for "native"
// providers. Failures are swallowed — maintenance must never break a session.
import { spawn } from "node:child_process";
import { join } from "node:path";
import type { Scope } from "./scope.ts";
import { type Command, logPi, piInvocationEnv, pythonEnv, pythonExecutable, run, stateDir } from "./runtime.ts";

const HINT_TIMEOUT_MS = 5_000;
const WAKE_TIMEOUT_MS = 120_000;

export class Maintenance {
  private running = false;
  private lastWake = 0;

  private readonly scope: Scope;
  private readonly pluginDir: string;
  private readonly command: Command | undefined;
  private readonly minIntervalMs: () => number;

  constructor(scope: Scope, pluginDir: string, command: Command | undefined, minIntervalMs: () => number) {
    this.scope = scope;
    this.pluginDir = pluginDir;
    this.command = command;
    this.minIntervalMs = minIntervalMs;
  }

  /**
   * Fire-and-forget: a detached child so a long pass outlives the session, with
   * a min-interval gate so rapid turns do not spawn a runner each time.
   */
  wake(): void {
    if (this.running) return;
    const now = Date.now();
    if (now - this.lastWake < this.minIntervalMs()) return;
    this.lastWake = now;
    const runner = join(this.pluginDir, "scripts", "maintenance-runner.py");
    try {
      const child = spawn(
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
      this.running = true;
      child.on("error", () => {
        this.running = false;
      });
      child.on("exit", () => {
        this.running = false;
      });
      child.unref();
      logPi("maintenance pass scheduled");
    } catch (error) {
      this.running = false;
      logPi(`maintenance spawn failed: ${(error as Error).message}`);
    }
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
