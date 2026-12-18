import test from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  CAPTURE_CURSOR_TYPE,
  CaptureCoordinator,
  UNAVAILABLE_SUMMARY,
  anchorTurnId,
  appendTurn,
  clockTime,
  dateKey,
  deterministicSummary,
  extractTurn,
  extractTurns,
  formatJournalBlock,
  isInjectedUserText,
  journalPath,
  normalizeBullets,
  renderSummarizePrompt,
  splitModelRef,
  summarizeWithChildProcess,
  turnAnchor,
  type Turn,
} from "../capture.ts";
import { DEFAULT_PI_CONFIG } from "../runtime.ts";

const SESSION = "session-9f1c";
const FILE = "/Users/x/.pi/agent/sessions/--repo--/2026-12-03T06-20-00_9f1c.jsonl";

function userEntry(id: string, text: string, at = "2026-12-03T06:20:00Z") {
  return { type: "message", id, parentId: null, timestamp: at, message: { role: "user", content: [{ type: "text", text }] } };
}

function assistantEntry(id: string, text: string, stopReason = "stop", at = "2026-12-03T06:21:00Z") {
  return { type: "message", id, parentId: null, timestamp: at, message: { role: "assistant", content: [{ type: "text", text }], stopReason } };
}

function toolCallEntry(id: string, toolId: string, name: string, args: unknown) {
  return {
    type: "message",
    id,
    parentId: null,
    timestamp: "2026-12-03T06:21:10Z",
    message: { role: "assistant", content: [{ type: "toolCall", id: toolId, name, arguments: args }], stopReason: "toolUse" },
  };
}

function toolResultEntry(id: string, toolId: string, name: string, text: string) {
  return {
    type: "message",
    id,
    parentId: null,
    timestamp: "2026-12-03T06:21:20Z",
    message: { role: "toolResult", toolCallId: toolId, toolName: name, content: [{ type: "text", text }] },
  };
}

function entry(entries: unknown[]): never {
  return entries as never;
}

test("extractTurn takes the last real user turn and its final answer", () => {
  const entries = [
    userEntry("a1b2c3d4-0000-4000-8000-000000000001", "first question"),
    assistantEntry("a1b2c3d4-0000-4000-8000-000000000002", "first answer"),
    userEntry("b1b2c3d4-0000-4000-8000-000000000003", "second question"),
    assistantEntry("b1b2c3d4-0000-4000-8000-000000000004", "second answer"),
  ];
  const turn = extractTurn(entry(entries), SESSION, FILE);
  assert.ok(turn);
  assert.equal(turn.userText, "second question");
  assert.equal(turn.sessionId, SESSION);
  assert.equal(turn.sessionFile, FILE);
  assert.match(turn.conversation, /\[User\]: second question/);
  assert.match(turn.conversation, /\[Assistant\]: second answer/);
});

test("extractTurn ignores injected memsearch context", () => {
  const entries = [
    userEntry("a0000000-0000-4000-8000-000000000001", "real question"),
    assistantEntry("a0000000-0000-4000-8000-000000000002", "answer"),
    userEntry("a0000000-0000-4000-8000-000000000003", "<memsearch>\nMemory available.\n</memsearch>"),
  ];
  const turn = extractTurn(entry(entries), SESSION, FILE);
  assert.equal(turn?.userText, "real question");
});

test("extractTurn refuses an unfinished turn", () => {
  const entries = [
    userEntry("c0000000-0000-4000-8000-000000000001", "question"),
    assistantEntry("c0000000-0000-4000-8000-000000000002", "partial", "aborted"),
  ];
  assert.equal(extractTurn(entry(entries), SESSION, FILE), undefined);
});

test("extractTurn skips turns at or before the cursor", () => {
  const entries = [
    userEntry("a1b2c3d4-0000-4000-8000-000000000001", "old question"),
    assistantEntry("a1b2c3d4-0000-4000-8000-000000000002", "old answer"),
  ];
  assert.equal(extractTurn(entry(entries), SESSION, FILE, "a1b2c3d4"), undefined);
});

test("tool activity is folded into short lines", () => {
  const entries = [
    userEntry("d0000000-0000-4000-8000-000000000001", "run the tests"),
    toolCallEntry("d0000000-0000-4000-8000-000000000002", "call-1", "bash", { command: "uv run python -m pytest -q" }),
    toolResultEntry("d0000000-0000-4000-8000-000000000003", "call-1", "bash", "12 passed in 1.4s"),
    assistantEntry("d0000000-0000-4000-8000-000000000004", "All 12 tests passed."),
  ];
  const turn = extractTurn(entry(entries), SESSION, FILE);
  assert.ok(turn);
  assert.match(turn.conversation, /- \$ \[bash\] \{"command":"uv run python -m pytest -q"\}/);
  assert.match(turn.conversation, /12 passed/);
  assert.match(turn.conversation, /\[Assistant\]: All 12 tests passed\./);
});

test("injected-context detection covers both markers", () => {
  assert.equal(isInjectedUserText("<memsearch>…</memsearch>"), true);
  assert.equal(isInjectedUserText("[memsearch] Memory available."), true);
  assert.equal(isInjectedUserText("how do I index?"), false);
});

test("anchor uses the 8-character turn id and the transcript key", () => {
  const turn: Turn = {
    turnId: "a1b2c3d4e5f6",
    sessionId: SESSION,
    sessionFile: FILE,
    at: new Date("2026-12-03T06:21:00Z"),
    userText: "q",
    conversation: "[User]: q",
  };
  assert.equal(anchorTurnId(turn.turnId), "a1b2c3d4");
  assert.equal(turnAnchor(turn), `session:${SESSION} turn:a1b2c3d4`);
  assert.equal(
    formatJournalBlock(turn, "- a note", "").includes(`<!-- ${turnAnchor(turn)} transcript:${FILE} -->`),
    true,
  );
});

test("journal block lazily creates the day and session headings", () => {
  const at = new Date(2026, 11, 3, 14, 21);
  const turn: Turn = { turnId: "a1b2c3d4e5", sessionId: SESSION, sessionFile: FILE, at, userText: "q", conversation: "" };
  const fresh = formatJournalBlock(turn, "- note", "");
  assert.match(fresh, /^# 2026-12-03\n/);
  assert.match(fresh, /^## Session 14:21$/m);
  assert.match(fresh, /^### 14:21$/m);

  const existing = `# 2026-12-03\n\n## Session 14:21\n\n### 14:01\n<!-- session:${SESSION} turn:00000000 transcript:x -->\n- old\n`;
  const appended = formatJournalBlock(turn, "- note", existing);
  assert.equal(appended.includes("## Session"), false);
  assert.match(appended, /^### 14:21$/m);

  const otherSession = formatJournalBlock({ ...turn, sessionId: "session-other" }, "- note", existing);
  assert.match(otherSession, /^## Session 14:21$/m);
});

test("normalizeBullets keeps only bullets and caps size", () => {
  assert.equal(normalizeBullets("Sure!\n- one\n\n  - two  \ntrailing"), "- one\n- two");
  assert.equal(normalizeBullets("no bullets"), "");
  assert.equal(normalizeBullets(`- ${"x".repeat(20_000)}`).length, 16_001);
});

test("deterministicSummary always produces a bullet", () => {
  const turn: Turn = {
    turnId: "a1b2c3d4e5",
    sessionId: SESSION,
    sessionFile: FILE,
    at: new Date(),
    userText: "  why did   it fail? ",
    conversation: "[User]: why?\n\n[Assistant]: because the lock was stale",
  };
  const summary = deterministicSummary(turn);
  assert.match(summary, /^- User asked: why did it fail\?/m);
  assert.match(summary, /^- Pi: because the lock was stale/m);
  assert.ok(UNAVAILABLE_SUMMARY.startsWith("- Memory summary unavailable"));
});

test("appendTurn is idempotent per anchor", () => {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-capture-"));
  const at = new Date(2026, 11, 3, 9, 5);
  const turn: Turn = { turnId: "a1b2c3d4e5f6", sessionId: SESSION, sessionFile: FILE, at, userText: "q", conversation: "" };
  try {
    assert.equal(appendTurn(memoryDir, turn, "- first"), true);
    assert.equal(appendTurn(memoryDir, turn, "- second"), false);
    const content = readFileSync(journalPath(memoryDir, at), "utf-8");
    assert.equal(content.match(/^- first$/gm)?.length, 1);
    assert.equal(content.includes("- second"), false);
  } finally {
    rmSync(memoryDir, { recursive: true, force: true });
  }
});

test("appendTurn recovers from a stale project lock", () => {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-lock-"));
  const at = new Date(2026, 11, 3, 10, 0);
  const turn: Turn = { turnId: "ffffffff0000", sessionId: SESSION, sessionFile: FILE, at, userText: "q", conversation: "" };
  try {
    const lock = join(memoryDir, ".memsearch", ".pi-capture.lock");
    mkdirSync(join(memoryDir, ".memsearch"), { recursive: true });
    writeFileSync(lock, "999999\n");
    // Backdate the lock beyond the 30s stale window.
    utimesSync(lock, new Date(0), new Date(0));
    assert.equal(appendTurn(memoryDir, turn, "- recovered"), true);
    assert.match(readFileSync(journalPath(memoryDir, at), "utf-8"), /- recovered/);
  } finally {
    rmSync(memoryDir, { recursive: true, force: true });
  }
});

test("model refs and prompt placeholders resolve", () => {
  assert.deepEqual(splitModelRef("anthropic/claude-haiku"), { provider: "anthropic", modelId: "claude-haiku" });
  assert.deepEqual(splitModelRef("claude-haiku"), { modelId: "claude-haiku" });
  assert.equal(renderSummarizePrompt("You are {{AGENT_NAME}}."), "You are Pi.");
});

test("date helpers are zero-padded and local", () => {
  const at = new Date(2026, 0, 5, 7, 8);
  assert.equal(dateKey(at), "2026-01-05");
  assert.equal(clockTime(at), "07:08");
});

// --- capture queue -----------------------------------------------------------

test("extractTurns enumerates every completed turn and skips a partial tail", () => {
  const entries = [
    userEntry("a0000000-0000-4000-8000-000000000001", "first question"),
    assistantEntry("a0000000-0000-4000-8000-000000000002", "first answer"),
    userEntry("b0000000-0000-4000-8000-000000000003", "second question"),
    assistantEntry("b0000000-0000-4000-8000-000000000004", "second answer"),
    userEntry("c0000000-0000-4000-8000-000000000005", "third question"),
  ];
  const turns = extractTurns(entry(entries), SESSION, FILE);
  assert.deepEqual(turns.map((turn) => turn.userText), ["first question", "second question"]);
});

test("extractTurns keeps tool activity inside its own turn", () => {
  const entries = [
    userEntry("a0000000-0000-4000-8000-000000000001", "run the tests"),
    assistantEntry("a0000000-0000-4000-8000-000000000002", "partial", "toolUse"),
    toolCallEntry("a0000000-0000-4000-8000-000000000003", "call-1", "bash", { command: "npm test" }),
    toolResultEntry("a0000000-0000-4000-8000-000000000004", "call-1", "bash", "ok"),
    assistantEntry("a0000000-0000-4000-8000-000000000005", "done"),
    userEntry("b0000000-0000-4000-8000-000000000006", "next question"),
    assistantEntry("b0000000-0000-4000-8000-000000000007", "next answer"),
  ];
  const turns = extractTurns(entry(entries), SESSION, FILE);
  assert.equal(turns.length, 2);
  assert.match(turns[0].conversation, /\[bash\]/);
  assert.equal(turns[1].userText, "next question");
});

interface Harness {
  memoryDir: string;
  /** Summarizer system prompts, in call order. */
  prompts: string[];
  indexRequests(): number;
  maintenanceWakes(): number;
  setBranch(entries: unknown[]): void;
  /** Settle one request per completed turn currently on the branch. */
  request(): void;
  recover(): Promise<void>;
  flush(): Promise<void>;
  cleanup(): void;
}

function harness(options: { summarizeEnabled?: boolean; promptFile?: string; summary?: string } = {}): Harness {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-queue-"));
  const prompts: string[] = [];
  let releaseGate: () => void = () => {};
  const gate = new Promise<void>((resolve) => { releaseGate = resolve; });
  let branch: unknown[] = [];
  let indexRequests = 0;
  let maintenanceWakes = 0;

  const coordinator = new CaptureCoordinator(
    { root: memoryDir, collection: "ms_test", memoryDir } as never,
    {
      pi: { appendEntry: () => {} } as never,
      readCommand: () => undefined,
      config: async () => ({
        ...DEFAULT_PI_CONFIG,
        summarizeProvider: "",
        summarizeEnabled: options.summarizeEnabled ?? true,
        summarizePrompt: options.promptFile ?? "",
      }),
      indexer: {
        request: () => { indexRequests += 1; },
        flush: async () => {},
      } as never,
      watcher: {} as never,
      maintenance: { wake: () => { maintenanceWakes += 1; } },
    },
  );

  const ctx = {
    sessionManager: {
      getBranch: () => branch,
      getSessionId: () => SESSION,
      getSessionFile: () => FILE,
    },
    model: { provider: "test", id: "model" },
    modelRegistry: {
      complete: async (_model: unknown, payload: { systemPrompt: string }) => {
        prompts.push(payload.systemPrompt);
        // Holding the native completion open is what used to drop a turn.
        await gate;
        return { content: [{ type: "text", text: options.summary ?? "- captured note" }] };
      },
      find: () => undefined,
      getAll: () => [],
    },
  } as never;

  return {
    memoryDir,
    prompts,
    indexRequests: () => indexRequests,
    maintenanceWakes: () => maintenanceWakes,
    setBranch(entries) { branch = entries; },
    request() {
      const turn = extractTurns(branch as never, SESSION, FILE).at(-1);
      assert.ok(turn, "request needs a completed turn on the branch");
      coordinator.request(ctx);
      // Mirror the host: the cursor entry lands right after the turn settles.
      branch = [...branch, {
        type: "custom",
        id: `cursor-${turn.turnId}`,
        parentId: null,
        timestamp: "",
        customType: CAPTURE_CURSOR_TYPE,
        data: { turnId: turn.turnId },
      }];
    },
    async recover() { await coordinator.recover(ctx); },
    async flush() {
      // Nothing settles until the caller is ready to drain the queue.
      releaseGate();
      await coordinator.flush(ctx, 2000);
    },
    cleanup() { releaseGate(); rmSync(memoryDir, { recursive: true, force: true }); },
  };
}

function count(haystack: string, needle: string): number {
  return haystack.split(needle).length - 1;
}

function journalText(memoryDir: string): string {
  const file = readdirSync(memoryDir).find((name) => name.endsWith(".md"));
  return file ? readFileSync(join(memoryDir, file), "utf-8") : "";
}

test("request freezes three turns so a slow summarizer cannot drop the middle one", async () => {
  const h = harness();
  try {
    h.setBranch([
      userEntry("a0000000-0000-4000-8000-000000000001", "first question"),
      assistantEntry("a0000000-0000-4000-8000-000000000002", "first answer"),
    ]);
    h.request();
    // Turn 1 is still summarizing when turn 2 settles.
    h.setBranch([
      userEntry("a0000000-0000-4000-8000-000000000001", "first question"),
      assistantEntry("a0000000-0000-4000-8000-000000000002", "first answer"),
      userEntry("b0000000-0000-4000-8000-000000000003", "second question"),
      assistantEntry("b0000000-0000-4000-8000-000000000004", "second answer"),
    ]);
    h.request();

    // Turn 2 is also queued when turn 3 settles.
    h.setBranch([
      userEntry("a0000000-0000-4000-8000-000000000001", "first question"),
      assistantEntry("a0000000-0000-4000-8000-000000000002", "first answer"),
      userEntry("b0000000-0000-4000-8000-000000000003", "second question"),
      assistantEntry("b0000000-0000-4000-8000-000000000004", "second answer"),
      userEntry("c0000000-0000-4000-8000-000000000005", "third question"),
      assistantEntry("c0000000-0000-4000-8000-000000000006", "third answer"),
    ]);
    h.request();
    await h.flush();
    const text = journalText(h.memoryDir);
    // All anchors, oldest first: the queued snapshots must not overwrite one another.
    assert.equal(count(text, "turn:a0000000"), 1);
    assert.equal(count(text, "turn:b0000000"), 1);
    assert.equal(count(text, "turn:c0000000"), 1);
    assert.ok(text.indexOf("turn:a0000000") < text.indexOf("turn:b0000000"));
    assert.ok(text.indexOf("turn:b0000000") < text.indexOf("turn:c0000000"));
    assert.equal(h.indexRequests(), 3);
    assert.equal(h.maintenanceWakes(), 3);
  } finally {
    h.cleanup();
  }
});

test("recover queues each missing turn exactly once", async () => {
  const h = harness();
  try {
    h.setBranch([
      userEntry("a0000000-0000-4000-8000-000000000001", "first question"),
      assistantEntry("a0000000-0000-4000-8000-000000000002", "first answer"),
      userEntry("b0000000-0000-4000-8000-000000000003", "second question"),
      assistantEntry("b0000000-0000-4000-8000-000000000004", "second answer"),
      userEntry("c0000000-0000-4000-8000-000000000005", "third question"),
      assistantEntry("c0000000-0000-4000-8000-000000000006", "third answer"),
    ]);
    await h.recover();
    // Recovery only enqueues work; the blocked summarizer must not delay resume.
    assert.equal(journalText(h.memoryDir), "");
    await h.flush();
    let text = journalText(h.memoryDir);
    for (const turn of ["turn:a0000000", "turn:b0000000", "turn:c0000000"]) {
      assert.equal(count(text, turn), 1, `${turn} should appear once`);
    }
    assert.ok(text.indexOf("turn:a0000000") < text.indexOf("turn:b0000000"));

    // A second recovery finds every anchor and queues nothing.
    await h.recover();
    await h.flush();
    text = journalText(h.memoryDir);
    assert.equal(count(text, "turn:a0000000"), 1);
    assert.equal(h.indexRequests(), 3);
  } finally {
    h.cleanup();
  }
});

test("recover only revisits the newest recover_turns", async () => {
  const h = harness();
  try {
    const branch: unknown[] = [];
    for (let index = 0; index < 5; index++) {
      branch.push(userEntry(`a000000${index}-0000-4000-8000-00000000000${index}`, `question ${index}`));
      branch.push(assistantEntry(`b000000${index}-0000-4000-8000-00000000000${index}`, `answer ${index}`));
    }
    h.setBranch(branch);
    await h.recover();
    await h.flush();
    const text = journalText(h.memoryDir);
    assert.equal(text.includes("turn:a0000001"), false);
    assert.equal(text.includes("turn:a0000000"), false);
    assert.equal(text.includes("turn:a0000002"), true);
    assert.equal(count(text, "turn:a000000"), 3);
  } finally {
    h.cleanup();
  }
});

test("summarize.enabled = false writes no note and spends no model call", async () => {
  const h = harness({ summarizeEnabled: false });
  try {
    h.setBranch([
      userEntry("a0000000-0000-4000-8000-000000000001", "question"),
      assistantEntry("a0000000-0000-4000-8000-000000000002", "answer"),
    ]);
    await h.recover();
    h.request();
    await h.flush();
    assert.equal(journalText(h.memoryDir), "");
    assert.deepEqual(h.prompts, []);
    assert.equal(h.indexRequests(), 0);
  } finally {
    h.cleanup();
  }
});

test("a configured [prompts] summarize template reaches the model", async () => {
  const dir = mkdtempSync(join(tmpdir(), "memsearch-prompt-"));
  const promptFile = join(dir, "summarize.txt");
  writeFileSync(promptFile, "You are {{AGENT_NAME}}'s memory clerk.");
  const h = harness({ promptFile });
  try {
    h.setBranch([
      userEntry("a0000000-0000-4000-8000-000000000001", "question"),
      assistantEntry("a0000000-0000-4000-8000-000000000002", "answer"),
    ]);
    await h.recover();
    await h.flush();
    assert.deepEqual(h.prompts, ["You are Pi's memory clerk."]);
  } finally {
    h.cleanup();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("pi -p summarizer fallback passes the turn text on stdin, not argv", async t => {
  const root = mkdtempSync(join(tmpdir(), "memsearch-pi-fallback-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const record = join(root, "spawn.json");
  const fake = join(root, "fake-pi.cjs");
  writeFileSync(
    fake,
    `const fs = require("node:fs");
let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { input += chunk; });
process.stdin.on("end", () => {
  fs.writeFileSync(${JSON.stringify(record)}, JSON.stringify({ argv: process.argv.slice(2), stdin: input }));
  process.stdout.write("- summary from stdin\\n");
});
`,
  );
  const turnText = `[User]: secret prompt ${"x".repeat(20_000)}`;

  const summary = await summarizeWithChildProcess(
    turnText,
    "You are Pi's memory clerk.",
    { ...DEFAULT_PI_CONFIG, summarizeModel: "anthropic/claude-haiku" },
    root,
    [process.execPath, fake],
  );

  assert.equal(summary, "- summary from stdin");
  const captured = JSON.parse(readFileSync(record, "utf-8")) as { argv: string[]; stdin: string };
  assert.equal(captured.stdin, turnText);
  assert.equal(captured.argv.includes(turnText), false);
  assert.equal(captured.argv.some((arg) => arg.includes("secret prompt")), false);
  assert.equal(captured.argv.includes("--system-prompt"), true);
  assert.equal(captured.argv[captured.argv.indexOf("--model") + 1], "anthropic/claude-haiku");
});
