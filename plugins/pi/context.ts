// Rewritten for Pi: memory context is injected once as a system-prompt section
// instead of being spliced into a system message. The recent-journal reader is
// adapted from plugins/opencode/context.ts @ b20fc10.
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

/** Marks the injected block; also the idempotency marker for re-injection. */
export const MEMSEARCH_SYSTEM_MARKER = "[memsearch] Memory available.";
/** Used instead of the marker when the CLI is missing, so the block never lies about recall. */
export const MEMSEARCH_UNAVAILABLE_MARKER = "[memsearch] Memory unavailable: the memsearch CLI was not found.";

const MAX_CONTEXT_CHARS = 1200;
const MAX_CONTEXT_LINES = 60;

/**
 * Summarize the N most recent daily journals for cold-start context.
 * Only headings and bullet lines survive, so an empty `## Session` heading does
 * not crowd out the notes underneath it.
 */
export function recentMemoryPreviewLines(content: string, maxLines: number): string[] {
  const sections: string[][] = [];
  let current: string[] = [];
  let hasBody = false;

  const flush = () => {
    if (current.length > 0 && hasBody) sections.push(current);
    current = [];
    hasBody = false;
  };

  for (const rawLine of content.split("\n")) {
    const line = rawLine.trimEnd();
    if (/^##\s/.test(line)) {
      flush();
      current = [line];
      continue;
    }
    if (/^#{3,4}\s/.test(line)) {
      current.push(line);
      continue;
    }
    if (line.startsWith("- ") || line.startsWith("[User]") || line.startsWith("[Assistant]")) {
      current.push(line);
      hasBody = true;
    }
  }

  flush();
  return sections.flat().slice(-maxLines);
}

export function isDailyJournalFile(file: string): boolean {
  return /^\d{4}-\d{2}-\d{2}\.md$/.test(file);
}

/** Recent journal excerpts as `### <date>` blocks, newest last. */
export function getRecentMemories(memoryDir: string, count?: number, maxLinesPerFile?: number): string {
  return recentJournalBlocks(memoryDir, count, maxLinesPerFile).flat().join("\n");
}

function recentJournalBlocks(memoryDir: string, count = 2, maxLinesPerFile = 30): string[][] {
  if (!existsSync(memoryDir)) return [];

  const files = readdirSync(memoryDir)
    .filter(isDailyJournalFile)
    .sort()
    .slice(-count);
  if (files.length === 0) return [];

  const blocks: string[][] = [];
  for (const file of files) {
    try {
      const lines = recentMemoryPreviewLines(readFileSync(join(memoryDir, file), "utf-8"), maxLinesPerFile);
      if (lines.length > 0) blocks.push([`### ${file.replace(/\.md$/, "")}`, ...lines]);
    } catch { /* skip unreadable files */ }
  }
  return blocks;
}

export interface MemoryContextInput {
  memoryDir: string;
  collection: string;
  /** False when the memsearch CLI could not be found. */
  cliAvailable: boolean;
  hint?: string;
}

/**
 * Build the injected block. It states where memory lives and how to reach it;
 * it never inlines chunks or search results, so recall stays model-driven.
 */
export function buildMemoryContext(input: MemoryContextInput): string {
  const header = [
    input.cliAvailable ? MEMSEARCH_SYSTEM_MARKER : MEMSEARCH_UNAVAILABLE_MARKER,
    `memory: ${input.memoryDir} (collection: ${input.collection})`,
  ];
  if (input.cliAvailable) {
    header.push(
      'Recall: memory_search("...") → memory_get(chunk_hash) → memory_transcript(file, turn_id, context).',
      "Use the memory-recall skill when historical context may matter.",
    );
  } else {
    // Never advertise tools that cannot work: the recall tools all shell out to the CLI.
    header.push(`MemSearch CLI not found; ${input.hint ?? "install memsearch to enable memory."}`);
  }

  const prefix = header.join("\n");
  // Reserve the blank separator. Each retained line also costs one newline.
  let charsLeft = MAX_CONTEXT_CHARS - prefix.length - 1;
  let linesLeft = MAX_CONTEXT_LINES - header.length - 1;
  const lines: string[] = [];
  // Allocate newest first, then render chronologically with a date for each day.
  for (const [date, ...notes] of recentJournalBlocks(input.memoryDir).reverse()) {
    const selected: string[] = [];
    for (const line of notes.reverse()) {
      if (linesLeft < 2 || line.length + date.length + 2 > charsLeft) break;
      selected.unshift(line);
      charsLeft -= line.length + 1;
      linesLeft--;
    }
    if (!selected.length) continue;
    lines.unshift(date, ...selected);
    charsLeft -= date.length + 1;
    linesLeft--;
  }

  return lines.length ? `${prefix}\n\n${lines.join("\n")}` : prefix;
}

/** Stable hash of the injected block, used to skip no-op re-injections. */
export function memoryContextHash(text: string): string {
  return createHash("sha256").update(text).digest("hex").slice(0, 16);
}
