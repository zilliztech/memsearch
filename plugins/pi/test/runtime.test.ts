import test from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import {
  DEFAULT_PI_CONFIG,
  embeddingArgs,
  isRemoteMilvus,
  memoryPath,
  parsePiConfig,
  redacted,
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
        summarize: { enabled: false, provider: "anthropic", model: "claude-haiku", max_input_chars: 4000 },
      },
    },
  });
  assert.equal(config.memoryDir, "notes");
  assert.equal(config.contextInjection, false);
  assert.equal(config.captureEnabled, false);
  assert.equal(config.recoverTurns, 7);
  assert.equal(config.debounceMs, 900);
  assert.equal(config.minIntervalMs, 5000);
  assert.equal(config.summarizeEnabled, false);
  assert.equal(config.summarizeProvider, "anthropic");
  assert.equal(config.summarizeModel, "claude-haiku");
  assert.equal(config.summarizeMaxInputChars, 4000);
});

test("TOML booleans and boolean-ish strings both parse", () => {
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: "false" } } }).contextInjection, false);
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: "off" } } }).contextInjection, false);
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: "YES" } } }).contextInjection, true);
  // Unparseable values keep the default instead of guessing.
  assert.equal(parsePiConfig({ plugins: { pi: { context_injection: 7 } } }).contextInjection, true);
  assert.equal(parsePiConfig({ plugins: { pi: { summarize: { enabled: "false" } } } }).summarizeEnabled, false);
  assert.equal(parsePiConfig({ plugins: { pi: { summarize: { enabled: "off" } } } }).summarizeEnabled, false);
  assert.equal(parsePiConfig({ plugins: { pi: { summarize: { enabled: "YES" } } } }).summarizeEnabled, true);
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
