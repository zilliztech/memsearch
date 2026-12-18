import test from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  CaptureCoordinator,
  UNAVAILABLE_SUMMARY,
  anchorTurnId,
  appendTurn,
  clockTime,
  dateKey,
  deterministicSummary,
  extractTurn,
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
import { DEFAULT_PI_CONFIG, IndexScheduler, WatchProcess } from "../runtime.ts";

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
