import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, readdir, realpath, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { finish, hook, readTurn, recall, scope } from "../scripts/memory.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const time = "2026-03-25T18:24:11.500Z";
const row = (type, id, data, extra = {}) => ({ type, id, data, timestamp: time, ...extra });

async function fixture(t) {
  const tmp = await realpath(await mkdtemp(path.join(os.tmpdir(), "copilot memory ")));
  t.after(() => rm(tmp, { recursive: true, force: true }));
  const project = path.join(tmp, "Project #1");
  const cwd = path.join(project, "src");
  const home = path.join(tmp, "Copilot home #1%");
  const state = path.join(home, "session-state", "session-a");
  await Promise.all([mkdir(cwd, { recursive: true }), mkdir(state, { recursive: true })]);
  execFileSync("git", ["init", "-q", project]);
  const transcript = path.join(state, "events.jsonl");
  t.mock.method(process, "cwd", () => cwd);
  const original = Object.fromEntries(["MEMSEARCH_DIR", "MEMSEARCH_DISABLE", "COPILOT_HOME"].map(k => [k, process.env[k]]));
  t.after(() => {
    for (const [k, v] of Object.entries(original)) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  });
  delete process.env.MEMSEARCH_DIR;
  delete process.env.MEMSEARCH_DISABLE;
  process.env.COPILOT_HOME = home;
  return {
    cwd, project, tmp, transcript,
    payload: { sessionId: "session-a", cwd, transcriptPath: transcript, stopReason: "end_turn" },
    write: rows => writeFile(transcript, rows.map(r => JSON.stringify(r)).join("\r\n") + "\r\n"),
  };
}

test("the manifest wires the installed script and skill", async () => {
  const manifest = JSON.parse(await readFile(path.join(root, "plugin.json")));
  const config = JSON.parse(await readFile(path.join(root, manifest.hooks)));
  assert.equal(config.version, 1);
  for (const [event, name] of [["sessionStart", "session-start"], ["agentStop", "stop"]]) {
    const [{ exec, args }] = config.hooks[event];
    assert.equal(exec, "node");
    assert.deepEqual(args, ["${PLUGIN_ROOT}/scripts/memory.mjs", name]);
  }
  assert.match(await readFile(path.join(root, manifest.skills, "memory-recall", "SKILL.md"), "utf8"), /name: memory-recall/);
});

test("scope uses the checkout root or an explicit shared memory directory", async t => {
  const f = await fixture(t);
  const workspace = await scope(f.cwd);
  const digest = s => createHash("sha256").update(s.split(path.sep).join("/")).digest("hex").slice(0, 8);
  assert.deepEqual(workspace, {
    project: f.project, memory: path.join(f.project, ".memsearch", "memory"), collection: `ms_project_1_${digest(f.project)}`,
  });
  const shared = path.join(f.tmp, "shared");
  assert.equal((await scope(f.cwd, "../shared")).collection, `ms_shared_${digest(shared)}`);
  assert.equal((await scope(f.tmp, shared)).collection, (await scope(f.cwd, shared)).collection);
  assert.notEqual((await scope(f.tmp)).collection, workspace.collection);
  assert.match((await hook("session-start", f.payload)).additionalContext, /memory-recall/);
  await assert.rejects(scope("relative"), /absolute workspace/);
});

test("concurrent stops publish one visible exchange; local transcript drill-down preserves wording", async t => {
  const f = await fixture(t);
  const user = "Why did we use this cache?";
  const answer = "Expiration is mandatory.\nIt is set to five minutes.";
  await f.write([
    row("session.start", "s", { context: { cwd: f.cwd } }),
    row("user.message", "old", { content: "OLD_CONTENT" }),
    row("assistant.message", "old-a", { content: "OLD_ANSWER" }),
    row("user.message", "u1", { content: user, transformedContent: "HOST_CONTEXT", attachments: ["ATTACHMENT"] }),
    row("assistant.message", "work", { content: "checking", toolRequests: [{ arguments: "TOOL_ARGS" }] }),
    row("tool.execution_complete", "tool", { result: { content: "é".repeat(90000) } }),
    row("user.message", "skill", { source: "skill-helper", content: "INJECTED" }),
    row("assistant.message", "a1", { content: answer, reasoningText: "PRIVATE_REASONING" }),
    row("assistant.message", "child", { content: "SUBAGENT" }, { agentId: "agent-1" }),
    row("user.message", "replay", { content: "CHECKPOINT" }, { checkpoint: true }),
  ]);
  await Promise.all([hook("stop", f.payload), hook("stop", f.payload)]);
  const dir = path.join(f.project, ".memsearch", "memory", "copilot", "2026-03-25");
  const files = await readdir(dir);
  assert.equal(files.length, 1);
  const text = await readFile(path.join(dir, files[0]), "utf8");
  assert.ok(text.includes(user) && text.includes("Expiration is mandatory. It is set to five minutes."));
  assert.doesNotMatch(text, /OLD_|HOST_CONTEXT|ATTACHMENT|TOOL_ARGS|INJECTED|PRIVATE_REASONING|SUBAGENT|CHECKPOINT|checking/);
  const [, id, encoded] = text.match(/ turn:(\S+) transcript:(\S+) -->/);
  assert.equal(decodeURIComponent(encoded), f.transcript);
  assert.deepEqual(await readTurn(decodeURIComponent(encoded), id), [
    { role: "user", text: user }, { role: "assistant", text: "checking" }, { role: "assistant", text: answer },
  ]);
  await assert.rejects(readTurn(f.transcript, "nonexistent"), /not found/);
  const other = path.join(f.tmp, "events.jsonl");
  await writeFile(other, "");
  await assert.rejects(readTurn(other, "u1"), /Not a Copilot/);
});

test("disabled, interrupted, or incomplete turns never create memory", async t => {
  const f = await fixture(t);
  const start = row("user.message", "u", { content: "Question" });
  const end = row("assistant.message", "a", { content: "Answer" });
  await f.write([start, end]);
  process.env.MEMSEARCH_DISABLE = "1";
  assert.deepEqual(await hook("session-start", {}), {});
  assert.deepEqual(await hook("stop", {}), {});
  delete process.env.MEMSEARCH_DISABLE;
  await hook("stop", { ...f.payload, stopReason: "error" });
  await hook("stop", { ...f.payload, stop_hook_active: true });
  await f.write([start, end, row("user.message", "u2", { content: "No answer yet" })]);
  let deferred;
  await hook("stop", f.payload, async (...args) => { deferred = args; });
  assert.equal(deferred.at(-1), "u2");
  await assert.rejects(readdir(path.join(f.project, ".memsearch")), { code: "ENOENT" });
});

test("a deferred Stop captures its own turn even after the host starts a later one", async t => {
  const f = await fixture(t);
  const user = row("user.message", "u1", { content: "Remember the cache.", parentAgentTaskId: "host-tracking-id" });
  await f.write([user]);
  let args;
  await hook("stop", f.payload, async (...job) => { args = job; });
  await f.write([user, row("assistant.message", "a1", { content: "Using SQLite." }),
    row("user.message", "u2", { content: "Next prompt" }), row("assistant.message", "a2", { content: "Other answer" })]);
  await finish(...args);
  const dir = path.join(f.project, ".memsearch", "memory", "copilot", "2026-03-25");
  const [file] = await readdir(dir);
  const note = await readFile(path.join(dir, file), "utf8");
  assert.match(note, /Using SQLite/);
  assert.doesNotMatch(note, /Other answer|Next prompt/);
});

test("recall indexes before searching, respects configured providers, and keeps queries out of shell syntax", async t => {
  const f = await fixture(t);
  const workspace = await scope(f.cwd);
  await mkdir(workspace.memory, { recursive: true });
  let config = {};
  const calls = [];
  const run = (binary, args, options) => {
    assert.equal(binary, "memsearch");
    assert.equal(options.cwd, f.project);
    calls.push(args);
    return { status: 0, stdout: JSON.stringify(config) };
  };
  const query = "--why $(cache) & retry?";
  await recall(workspace, "search", query, run);
  assert.deepEqual(calls.map(args => args[0]), ["config", "index", "search"]);
  const defaults = ["--default-collection", workspace.collection, "--provider", "onnx"];
  assert.deepEqual(calls[1], ["index", ...defaults, "--", workspace.memory]);
  assert.deepEqual(calls[2], ["search", ...defaults, "--top-k", "5", "--json-output", "--", query]);
  config = { embedding: { provider: "ollama" } };
  calls.length = 0;
  await recall(workspace, "search", query, run);
  assert.ok(calls.every(args => !args.includes("--provider")));
  await recall(workspace, "expand", "1234567890abcdef", run);
  assert.deepEqual(calls.at(-1), ["expand", "--default-collection", workspace.collection, "--json-output", "--", "1234567890abcdef"]);
  await assert.rejects(recall(workspace, "expand", "not-a-hash", run), /chunk hash/);
  await assert.rejects(recall(workspace, "search", query, () => ({ status: 1 })), /config failed/);
});
