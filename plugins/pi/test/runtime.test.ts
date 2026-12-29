import test from "node:test";
import assert from "node:assert/strict";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import {
  DEFAULT_PI_CONFIG,
  IndexScheduler,
  embeddingArgs,
  isRemoteMilvus,
  logDay,
  logPi,
  logTimestamp,
  memoryPath,
  parsePiConfig,
  redacted,
  resolveEffectiveCollection,
  stateDir,
} from "../runtime.ts";
import { SCOPE_ERROR, allowedRoots, resolveInScope } from "../scope.ts";

test("the config parser tolerates absent and malformed platforms", () => {
  assert.deepEqual(parsePiConfig(undefined), DEFAULT_PI_CONFIG);
  assert.deepEqual(parsePiConfig({}), DEFAULT_PI_CONFIG);
  assert.deepEqual(parsePiConfig({ plugins: {} }), DEFAULT_PI_CONFIG);
  assert.deepEqual(parsePiConfig({ plugins: { pi: null } }), DEFAULT_PI_CONFIG);
});

test("the config parser accepts documented keys and coerces types", () => {
  const config = parsePiConfig({
    plugins: {
      pi: {
        memory_dir: "notes",
        context_injection: false,
        capture: { enabled: false, recover_turns: 7 },
        index: { debounce_ms: 900, min_interval_ms: 5000 },
        summarize: { provider: "anthropic", model: "claude-haiku", max_input_chars: 4000 },
      },
    },
  });
  assert.equal(config.memoryDir, "notes");
  assert.equal(config.contextInjection, false);
  assert.equal(config.captureEnabled, false);
  assert.equal(config.recoverTurns, 7);
  assert.equal(config.debounceMs, 900);
  assert.equal(config.minIntervalMs, 5000);
  assert.equal(config.summarizeProvider, "anthropic");
  assert.equal(config.summarizeModel, "claude-haiku");
  assert.equal(config.summarizeMaxInputChars, 4000);
  assert.equal(config.summarizeEnabled, true);
});

test("summarize.enabled and the shared [prompts] summarize template drive capture", () => {
  const disabled = parsePiConfig({ plugins: { pi: { summarize: { enabled: false } } } });
  assert.equal(disabled.summarizeEnabled, false);
  // `[prompts] summarize` is the one template setting every platform shares.
  const configured = parsePiConfig({ prompts: { summarize: "~/.memsearch/summarize.txt" } });
  assert.equal(configured.summarizePrompt, "~/.memsearch/summarize.txt");
  // The plugin never had its own `summarize.prompt`; a stale key is ignored.
  const stale = parsePiConfig({ plugins: { pi: { summarize: { prompt: "old.txt" } } } });
  assert.equal(stale.summarizePrompt, "");
});

test("TOML booleans and boolean-ish strings both parse", () => {
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: "false" } } }).contextInjection, false);
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: "off" } } }).contextInjection, false);
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: "YES" } } }).contextInjection, true);
  // Unparseable values keep the default instead of guessing.
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: 7 } } }).contextInjection, true);
  assert.equal(parsePiConfig({ plugins: { pi: { index: { debounce_ms: -5 } } } }).debounceMs, DEFAULT_PI_CONFIG.debounceMs);
});

test("memory paths are project-relative and state stays out of the journal", () => {
  assert.equal(memoryPath("/repo", DEFAULT_PI_CONFIG), "/repo/.memsearch/memory");
  assert.equal(memoryPath("/repo", { ...DEFAULT_PI_CONFIG, memoryDir: "notes" }), "/repo/notes");
  assert.equal(memoryPath("/repo", { ...DEFAULT_PI_CONFIG, memoryDir: "/abs/memory" }), "/abs/memory");
  assert.equal(stateDir("/repo/.memsearch/memory"), "/repo/.memsearch");
  assert.equal(stateDir("/repo/memory"), "/repo/memory/.memsearch");
  assert.equal(stateDir("/repo/notes"), "/repo/notes/.memsearch");
});

test("remote Milvus endpoints are detected by scheme", () => {
  for (const uri of ["https://in03-x.serverless.ali-cn-hangzhou.cloud", "http://127.0.0.1:19530", "tcp://host:19530", "unix:/tmp/m.sock"]) {
    assert.equal(isRemoteMilvus(uri), true, uri);
  }
  for (const uri of ["", ".memsearch/milvus.db", "./milvus_lite.db"]) {
    assert.equal(isRemoteMilvus(uri), false, uri);
  }
});

test("embedding args pin onnx unless a config names an embedding provider", t => {
  const root = mkdtempSync(join(tmpdir(), "memsearch-embed-"));
  const home = mkdtempSync(join(tmpdir(), "memsearch-home-"));
  const original = process.env.HOME;
  const globalConfig = join(home, ".memsearch", "config.toml");
  const projectConfig = join(root, ".memsearch.toml");
  t.after(() => {
    process.env.HOME = original;
    rmSync(root, { recursive: true, force: true });
    rmSync(home, { recursive: true, force: true });
  });

  process.env.HOME = home;
  assert.deepEqual(embeddingArgs(root), ["--provider", "onnx"], "no config at all");

  mkdirSync(join(home, ".memsearch"), { recursive: true });
  writeFileSync(globalConfig, "[plugins.claude-code.memory_to_skill]\npaths = [\".claude/skills\"]\n");
  assert.deepEqual(embeddingArgs(root), ["--provider", "onnx"], "config without an embedding section");

  writeFileSync(globalConfig, "[milvus]\nuri = \"~/.memsearch/milvus.db\"\n[compact]\nmodel = \"x\"\n");
  assert.deepEqual(embeddingArgs(root), ["--provider", "onnx"], "unrelated sections only");

  writeFileSync(globalConfig, '[embedding]\nprovider = "openai"\n');
  assert.deepEqual(embeddingArgs(root), [], "explicit provider section");
  writeFileSync(globalConfig, 'embedding.provider = "voyage"\n');
  assert.deepEqual(embeddingArgs(root), [], "dotted key");
  writeFileSync(globalConfig, 'embedding = { provider = "google", model = "m" }\n');
  assert.deepEqual(embeddingArgs(root), [], "inline table");

  rmSync(join(home, ".memsearch"), { recursive: true, force: true });
  writeFileSync(projectConfig, '[embedding]\nmodel = "bge-m3"\n');
  assert.deepEqual(embeddingArgs(root), ["--provider", "onnx"], "embedding section without a provider key");
  writeFileSync(projectConfig, '[embedding]\nprovider = "onnx"\nmodel = "bge-m3"\n');
  assert.deepEqual(embeddingArgs(root), [], "project config pins the provider");
});

test("error messages do not leak command lines or environment", () => {
  assert.match(redacted("search"), /MemSearch search failed/);
  assert.match(redacted(undefined), /MemSearch command failed/);
  assert.equal(redacted("search").includes("--api-key"), false);
});

function fixture(t: { after: (fn: () => void) => void }) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "memsearch-scope-")));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const sessions = join(root, "sessions");
  mkdirSync(sessions, { recursive: true });
  const scope = { root, collection: "ms_demo_12345678", memoryDir: join(root, ".memsearch/memory") };
  return { root, sessions, scope };
}

test("transcripts inside the project or session dir are allowed", t => {
  const { root, sessions, scope } = fixture(t);
  const inside = join(root, "2026-12-03_9f1c.jsonl");
  writeFileSync(inside, "{}\n");
  assert.deepEqual(resolveInScope(scope, inside), { ok: true, path: inside });

  const session = join(sessions, "2026-12-03_9f1c.jsonl");
  writeFileSync(session, "{}\n");
  assert.deepEqual(resolveInScope(scope, session, sessions), { ok: true, path: session });
});

test("transcripts outside the allowed roots are rejected", t => {
  const { root, scope } = fixture(t);
  const outside = join(tmpdir(), `outside-${process.pid}.jsonl`);
  writeFileSync(outside, "{}\n");
  t.after(() => rmSync(outside, { force: true }));
  const result = resolveInScope(scope, outside);
  assert.equal(result.ok, false);
  assert.equal(!result.ok ? result.error : "", SCOPE_ERROR);
});

test("symlinked transcripts that escape the root are rejected", t => {
  const { root, scope } = fixture(t);
  const outside = join(tmpdir(), `linked-${process.pid}.jsonl`);
  writeFileSync(outside, "{}\n");
  t.after(() => rmSync(outside, { force: true }));
  const link = join(root, "link.jsonl");
  symlinkSync(outside, link);
  assert.equal(resolveInScope(scope, link).ok, false);
});

test("non-jsonl paths are rejected; existence is left to the CLI", t => {
  const { root, scope } = fixture(t);
  const txt = join(root, "notes.txt");
  writeFileSync(txt, "x");
  assert.equal(resolveInScope(scope, txt).ok, false);
  const missing = resolveInScope(scope, join(root, "missing.jsonl"));
  assert.equal(missing.ok, true);
});

test("allowed roots include the project and Pi's session store", t => {
  const { root, sessions, scope } = fixture(t);
  assert.deepEqual(allowedRoots(scope, sessions), [root, sessions]);
  // Without an explicit session dir the default Pi store stays allowed.
  assert.deepEqual(allowedRoots(scope), [root, join(homedir(), ".pi", "agent", "sessions")]);
});

/** A stand-in CLI that records its argv and prints a collection. */
function fakeCli(): { command: [string]; dir: string; args(): string[] } {
  const dir = mkdtempSync(join(tmpdir(), "memsearch-cli-"));
  const path = join(dir, "memsearch");
  writeFileSync(
    path,
    `#!/bin/sh
printf '%s\\n' "$@" > "${dir}/args.txt"
if [ "$1" = "config" ]; then
  echo "\${FAKE_COLLECTION:-}"
fi
`,
  );
  chmodSync(path, 0o755);
  return {
    command: [path],
    dir,
    args: () => readFileSync(join(dir, "args.txt"), "utf-8").trim().split("\n"),
  };
}

test("index and watch pass --default-collection so an explicit collection wins", async () => {
  const cli = fakeCli();
  try {
    const scheduler = new IndexScheduler(cli.command, cli.dir, "ms_repo_1a2b3c4d", "/repo/.memsearch/memory", ["--provider", "onnx"], {
      debounceMs: 0,
      minIntervalMs: 0,
    });
    await scheduler.flush();
    const args = cli.args();
    assert.equal(args[0], "index");
    assert.equal(args.includes("--collection"), false);
    assert.equal(args[args.indexOf("--default-collection") + 1], "ms_repo_1a2b3c4d");
  } finally {
    rmSync(cli.dir, { recursive: true, force: true });
  }
});

function indexFixture(t: test.TestContext, minIntervalMs = 0) {
  const dir = mkdtempSync(join(tmpdir(), "memsearch-index-"));
  const command = [process.execPath, "-e", 'require("node:fs").appendFileSync("passes", "x")'] as const;
  const scheduler = new IndexScheduler(command, dir, "ms_test", dir, [], { debounceMs: 60_000, minIntervalMs });
  t.after(() => {
    scheduler.stop();
    rmSync(dir, { recursive: true, force: true });
  });
  return { scheduler, passes: () => readFileSync(join(dir, "passes")).length };
}

test("flush waits for one trailing index when a capture arrives during a pass", async t => {
  const { scheduler, passes } = indexFixture(t);
  const first = scheduler.flush();
  scheduler.request();
  scheduler.request();
  await Promise.all([first, scheduler.flush(), scheduler.flush()]);
  scheduler.stop(); // session_shutdown stops the scheduler immediately after flushing.
  assert.equal(passes(), 2);
});

test("flush waits for a pending capture during the minimum interval", async t => {
  // Keep the interval open regardless of the child process startup time.
  t.mock.method(Date, "now", () => 1_000);
  const { scheduler, passes } = indexFixture(t, 20);
  await scheduler.flush();
  scheduler.request();
  const pending = scheduler.flush();
  scheduler.request();
  await Promise.all([pending, scheduler.flush()]);
  assert.equal(passes(), 2);
});

test("a read with no pending capture can use the recent index", async t => {
  const { scheduler, passes } = indexFixture(t, 60_000);
  await scheduler.flush();
  await scheduler.flush();
  assert.equal(passes(), 1);
});

test("stop cancels an index waiting for the minimum interval", async t => {
  const { scheduler, passes } = indexFixture(t, 60_000);
  await scheduler.flush();
  scheduler.request();
  const pending = scheduler.flush();
  scheduler.stop();
  await pending;
  assert.equal(passes(), 1);
});

test("diagnostic logs use the local clock, not UTC", () => {
  const previous = process.env.TZ;
  process.env.TZ = "Asia/Shanghai";
  try {
    // 02:50:59.077Z is 10:50:59.077 in UTC+8 — the exact shape of the bug report.
    const instant = new Date("2026-12-08T02:50:59.077Z");
    assert.equal(logDay(instant), "2026-12-08");
    assert.equal(logTimestamp(instant), "2026-12-08T10:50:59.077+08:00");
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});

test("log files roll over at local midnight, not the UTC boundary", () => {
  const previous = process.env.TZ;
  process.env.TZ = "Asia/Shanghai";
  try {
    // 2026-12-07T23:30Z is already 2026-12-08 07:30 locally.
    const instant = new Date("2026-12-07T23:30:00.000Z");
    assert.equal(logDay(instant), "2026-12-08");
    assert.equal(logTimestamp(instant), "2026-12-08T07:30:00.000+08:00");

    // A negative offset still formats with an explicit sign and real hours.
    process.env.TZ = "America/New_York";
    const west = new Date("2026-12-08T02:50:59.077Z");
    assert.equal(logDay(west), "2026-12-07");
    assert.equal(logTimestamp(west), "2026-12-07T21:50:59.077-05:00");
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});

test("logPi writes one local-day file with a local timestamp", () => {
  const previousTz = process.env.TZ;
  const previousHome = process.env.HOME;
  const home = mkdtempSync(join(tmpdir(), "memsearch-log-home-"));
  process.env.HOME = home;
  process.env.TZ = "Asia/Shanghai";
  try {
    // Freeze the instant so the file name and the stamp cannot disagree across midnight.
    const now = new Date("2026-12-08T02:50:59.077Z");
    logPi("maintenance pass scheduled", now);
    logPi("index failed", now);

    const day = "2026-12-08";
    const body = readFileSync(join(home, ".memsearch", "logs", `pi-${day}.log`), "utf8");
    const lines = body.trimEnd().split("\n");
    assert.deepEqual(lines, [
      "2026-12-08T10:50:59.077+08:00 maintenance pass scheduled",
      "2026-12-08T10:50:59.077+08:00 index failed",
    ]);
    assert.equal(body.includes("Z "), false);
  } finally {
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
    if (previousHome === undefined) delete process.env.HOME;
    else process.env.HOME = previousHome;
    rmSync(home, { recursive: true, force: true });
  }
});

test("the displayed collection follows the CLI's precedence", async () => {
  const cli = fakeCli();
  try {
    process.env.FAKE_COLLECTION = "user_collection";
    assert.equal(await resolveEffectiveCollection(cli.command, cli.dir, "ms_repo_1a2b3c4d"), "user_collection");
    const args = cli.args();
    assert.deepEqual(args.slice(0, 4), ["config", "get", "milvus.collection", "--default-collection"]);
    assert.equal(args[4], "ms_repo_1a2b3c4d");

    // No config file: the CLI falls back to the derived name we passed.
    process.env.FAKE_COLLECTION = "";
    assert.equal(await resolveEffectiveCollection(cli.command, cli.dir, "ms_repo_1a2b3c4d"), "ms_repo_1a2b3c4d");

    // A missing CLI must not break status output.
    assert.equal(await resolveEffectiveCollection(undefined, cli.dir, "ms_repo_1a2b3c4d"), "ms_repo_1a2b3c4d");
  } finally {
    delete process.env.FAKE_COLLECTION;
    rmSync(cli.dir, { recursive: true, force: true });
  }
});
