import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  MEMSEARCH_SYSTEM_MARKER,
  MEMSEARCH_UNAVAILABLE_MARKER,
  buildMemoryContext,
  getRecentMemories,
  isDailyJournalFile,
  memoryContextHash,
  recentMemoryPreviewLines,
} from "../context.ts";

test("only daily journal names count as recent memory", () => {
  assert.equal(isDailyJournalFile("2026-12-03.md"), true);
  assert.equal(isDailyJournalFile("notes.md"), false);
  assert.equal(isDailyJournalFile("2026-12-03.markdown"), false);
});

test("preview keeps headings and bullets but drops prose", () => {
  const content = [
    "# 2026-12-03",
    "",
    "## Session 09:14",
    "",
    "### 09:14",
    "- user asked about indexing",
    "  - nested detail",
    "Some free-form paragraph that should not be injected.",
  ].join("\n");
  const lines = recentMemoryPreviewLines(content, 10);
  assert.deepEqual(lines, ["## Session 09:14", "### 09:14", "- user asked about indexing"]);
  assert.equal(recentMemoryPreviewLines(content, 2).length, 2);
});

test("recent memories are labelled by date and capped", () => {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-context-"));
  try {
    writeFileSync(join(memoryDir, "2026-12-02.md"), "# 2026-12-02\n\n- older note\n");
    writeFileSync(join(memoryDir, "2026-12-03.md"), "# 2026-12-03\n\n- newer note\n");
    writeFileSync(join(memoryDir, "notes.md"), "- not a journal\n");
    const recent = getRecentMemories(memoryDir, 1);
    assert.match(recent, /^### 2026-12-03$/m);
    assert.match(recent, /- newer note/);
    assert.equal(recent.includes("2026-12-02"), false);
    assert.equal(recent.includes("not a journal"), false);
  } finally {
    rmSync(memoryDir, { recursive: true, force: true });
  }
});

test("recent memories tolerate a missing directory", () => {
  assert.equal(getRecentMemories("/definitely/not/here", 2), "");
});

test("context advertises the marker, tools, and the collection", () => {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-hint-"));
  try {
    mkdirSync(memoryDir, { recursive: true });
    writeFileSync(join(memoryDir, "2026-12-03.md"), "# 2026-12-03\n\n- remembered\n");
    const text = buildMemoryContext({ memoryDir, collection: "ms_demo_12345678", cliAvailable: true });
    assert.ok(text.startsWith(MEMSEARCH_SYSTEM_MARKER));
    assert.match(text, /memory: .* \(collection: ms_demo_12345678\)/);
    assert.match(text, /memory_search/);
    assert.match(text, /memory_get/);
    assert.match(text, /memory_transcript/);
    assert.match(text, /- remembered/);
    assert.ok(text.length <= 1200);
  } finally {
    rmSync(memoryDir, { recursive: true, force: true });
  }
});

test("unavailable CLI is stated instead of advertised as working", () => {
  const text = buildMemoryContext({ memoryDir: "/tmp/x", collection: "c", cliAvailable: false });
  assert.ok(text.startsWith(MEMSEARCH_UNAVAILABLE_MARKER));
  assert.equal(text.includes(MEMSEARCH_SYSTEM_MARKER), false);
  assert.match(text, /not found/i);
  assert.equal(text.includes("memory_search"), false);
  assert.equal(text.includes("memory-recall skill"), false);
});

test("context hash is stable and short", () => {
  assert.equal(memoryContextHash("a"), memoryContextHash("a"));
  assert.equal(memoryContextHash("a").length, 16);
  assert.notEqual(memoryContextHash("a"), memoryContextHash("b"));
});

test("a long older journal cannot crowd the latest notes out of the character budget", () => {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-budget-"));
  try {
    writeFileSync(join(memoryDir, "2026-12-02.md"), "- " + "x".repeat(1200));
    writeFileSync(join(memoryDir, "2026-12-03.md"), "- earlier\n- latest\n");
    const text = buildMemoryContext({ memoryDir, collection: "demo", cliAvailable: true });
    assert.ok(text.endsWith("### 2026-12-03\n- earlier\n- latest"));
    assert.ok(!text.includes("2026-12-02"));
    assert.ok(text.length <= 1200);
  } finally {
    rmSync(memoryDir, { recursive: true, force: true });
  }
});

test("the line budget includes the separator and keeps dates with the newest notes", () => {
  const memoryDir = mkdtempSync(join(tmpdir(), "memsearch-budget-"));
  try {
    for (const day of ["02", "03"]) {
      const lines = Array.from({ length: 30 }, (_, i) => `- ${day}.${i}`);
      writeFileSync(join(memoryDir, `2026-12-${day}.md`), lines.join("\n"));
    }
    const text = buildMemoryContext({ memoryDir, collection: "demo", cliAvailable: true });
    assert.equal(text.split("\n").length, 60);
    assert.ok(text.includes("### 2026-12-02\n- 02.7\n"));
    assert.ok(text.includes("- 02.29\n### 2026-12-03\n- 03.0\n"));
    assert.ok(text.endsWith("- 03.29"));
  } finally {
    rmSync(memoryDir, { recursive: true, force: true });
  }
});
