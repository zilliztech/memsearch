// Agent-facing recall tools. Each tool shells out to the memsearch CLI with
// argv arrays (no shell), so user text can never be interpreted as a command.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import type { Scope } from "./scope.ts";
import { resolveInScope } from "./scope.ts";
import {
  type Command,
  type IndexScheduler,
  CLI_MISSING_HINT,
  embeddingArgs,
  run,
} from "./runtime.ts";

const RECALL_FAILED = "MemSearch recall failed; check CLI/configuration and .memsearch/.index-state.json.";
const TRANSCRIPT_UNAVAILABLE = "Transcript unavailable: helper failed or was cancelled.";

const GUIDELINES = [
  "Start with memory_search; only call memory_get for a promising chunk_hash, and use memory_transcript only when the original dialogue is needed.",
  "Never read the whole memory directory: search first, then expand a single hit.",
];

interface Hit {
  chunk_hash?: unknown;
  source?: unknown;
  score?: unknown;
  start_line?: unknown;
  end_line?: unknown;
}

function parseHits(text: string): Hit[] {
  try {
    const parsed: unknown = JSON.parse(text);
    return Array.isArray(parsed) ? (parsed as Hit[]) : [];
  } catch {
    return [];
  }
}

/** Structured details for TUI renderers and tests; never contains file bodies. */
function searchDetails(hits: Hit[]) {
  return {
    count: hits.length,
    hits: hits.map((hit) => ({
      chunkHash: typeof hit.chunk_hash === "string" ? hit.chunk_hash : undefined,
      score: typeof hit.score === "number" ? hit.score : undefined,
      source: typeof hit.source === "string" ? hit.source : undefined,
      lines:
        typeof hit.start_line === "number" && typeof hit.end_line === "number"
          ? [hit.start_line, hit.end_line]
          : undefined,
    })),
  };
}

function textResult(text: string, details: unknown = {}) {
  return { content: [{ type: "text" as const, text }], details };
}

/**
 * Session state is resolved on `session_start`, but tools are registered at load
 * time; every accessor is therefore lazy and may legitimately be empty.
 */
export interface ToolDeps {
  scope(): Scope | undefined;
  command(): Command | undefined;
  /** Flushes the debounced index so a just-written journal is searchable. */
  indexer(): Pick<IndexScheduler, "flush"> | undefined;
}

export function registerTools(pi: ExtensionAPI, deps: ToolDeps): void {
  const ready = () => {
    const scope = deps.scope();
    const command = deps.command();
    return scope && command ? { scope, command } : undefined;
  };

  const flush = async () => {
    try {
      await deps.indexer()?.flush();
    } catch { /* search still works on the last indexed state */ }
  };

  pi.registerTool({
    name: "memory_search",
    label: "Search memory",
    description:
      "Search past conversation memories for this project. Returns a JSON array of hits with chunk_hash, source and score. Inspect them before choosing a chunk_hash for memory_get.",
    promptSnippet: "memory_search: semantic + BM25 recall over past sessions of this project",
    promptGuidelines: GUIDELINES,
    parameters: Type.Object({
      query: Type.String({ minLength: 1, maxLength: 4000 }),
      top_k: Type.Optional(Type.Integer({ minimum: 1, maximum: 20, description: "Number of hits (default 5)" })),
    }),
    async execute(_toolCallId, params, signal) {
      const context = ready();
      if (!context) return textResult(CLI_MISSING_HINT);
      await flush();
      const produced = await run(
        context.command,
        [
          "search",
          params.query,
          "--top-k", String(params.top_k ?? 5),
          "--json-output",
          "--default-collection", context.scope.collection,
          ...embeddingArgs(context.scope.root),
        ],
        context.scope.root,
        signal,
      ).catch(() => {
        throw new Error(RECALL_FAILED);
      });
      const text = produced || "[]";
      return textResult(text, searchDetails(parseHits(text)));
    },
  });

  pi.registerTool({
    name: "memory_get",
    label: "Expand memory",
    description:
      "Expand a memory_search chunk hash into its full Markdown section, including the session/turn/transcript anchor for memory_transcript.",
    promptSnippet: "memory_get: expand a chunk_hash into its full section",
    promptGuidelines: GUIDELINES,
    parameters: Type.Object({
      chunk_hash: Type.String({ minLength: 1, maxLength: 256 }),
    }),
    async execute(_toolCallId, params, signal) {
      const context = ready();
      if (!context) return textResult(CLI_MISSING_HINT);
      const produced = await run(
        context.command,
        ["expand", params.chunk_hash, "--json-output", "--default-collection", context.scope.collection],
        context.scope.root,
        signal,
      ).catch(() => {
        throw new Error(RECALL_FAILED);
      });
      let details: Record<string, unknown> = {};
      try {
        const parsed = JSON.parse(produced) as { source?: unknown; heading?: unknown; anchor?: unknown };
        details = { source: parsed.source, heading: parsed.heading, anchor: parsed.anchor };
      } catch { /* plain-text fallback: details stay empty */ }
      return textResult(produced, details);
    },
  });

  pi.registerTool({
    name: "memory_transcript",
    label: "Read transcript",
    description:
      "Read the original Pi session dialogue behind a memory anchor. Pass file, turn_id and context from the anchor. Access is limited to this checkout/workspace.",
    promptSnippet: "memory_transcript: read the original session turn behind a memory",
    promptGuidelines: GUIDELINES,
    parameters: Type.Object({
      file: Type.String({ minLength: 1, maxLength: 4096, description: "Absolute .jsonl session path from the anchor" }),
      turn_id: Type.Optional(Type.String({ minLength: 1, maxLength: 256 })),
      context: Type.Optional(Type.Integer({ minimum: 0, maximum: 10, description: "Turns before/after (default 3)" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      const context = ready();
      if (!context) return textResult(CLI_MISSING_HINT);
      const sessionDir = ctx?.sessionManager?.getSessionDir?.();
      const resolved = resolveInScope(context.scope, params.file, sessionDir);
      if (!resolved.ok) return textResult(resolved.error);
      const args = ["transcript", resolved.path, "--context", String(params.context ?? 3), "--json-output"];
      if (params.turn_id) args.push("--turn", params.turn_id);
      const produced = await run(context.command, args, context.scope.root, signal).catch(
        () => TRANSCRIPT_UNAVAILABLE,
      );
      const text = produced.trim() || TRANSCRIPT_UNAVAILABLE;
      return textResult(text, { transcript: resolved.path });
    },
  });
}
