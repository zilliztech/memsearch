// Copied from plugins/opencode/scope.ts @ b20fc10. Adapt in place: never import
// across plugin directories (npm tarballs are self-contained, and the two
// packages version independently).
import { realpathSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve, sep } from "node:path";
import { projectRoot } from "./runtime.ts";
import { deriveCollectionNameFromScript } from "./derive-collection.ts";

export interface Scope {
  /** Real path of the project checkout (git top level when available). */
  root: string;
  /** Per-project Milvus collection: `ms_<slug>_<8hex>`. */
  collection: string;
  /** Absolute memory directory; markdown here is the source of truth. */
  memoryDir: string;
}

export const SCOPE_ERROR = "Memory request is outside this plugin's project checkout/workspace.";

function realOrSelf(path: string): string {
  try {
    return realpathSync(path);
  } catch {
    return path;
  }
}

/** Derive the per-project collection, falling back to the TS implementation. */
export function deriveCollection(pluginDir: string, root: string): string {
  return deriveCollectionNameFromScript(join(pluginDir, "scripts/derive-collection.sh"), root);
}

export function resolveScope(cwd: string, pluginDir: string, memoryDir: string): Scope {
  const root = realOrSelf(projectRoot(realOrSelf(cwd)));
  return {
    root,
    collection: deriveCollection(pluginDir, root),
    memoryDir: resolve(root, memoryDir),
  };
}

/** Directories a recall request may read from: this checkout and Pi's session store. */
export function allowedRoots(scope: Scope, sessionDir?: string): string[] {
  const roots = [scope.root];
  const sessions = sessionDir ?? join(homedir(), ".pi", "agent", "sessions");
  roots.push(realOrSelf(sessions));
  return roots;
}

function contains(parent: string, candidate: string): boolean {
  if (candidate === parent) return true;
  const prefix = parent.endsWith(sep) ? parent : `${parent}${sep}`;
  return candidate.startsWith(prefix);
}

/**
 * Validate a path that came from a markdown anchor before reading it.
 * Symlinks are resolved first, so an anchor cannot point outside the checkout
 * or Pi's own session store.
 */
export function resolveInScope(
  scope: Scope,
  file: string,
  sessionDir?: string,
): { ok: true; path: string } | { ok: false; error: string } {
  const candidate = resolve(scope.root, file);
  const real = realOrSelf(candidate);
  if (!real.endsWith(".jsonl")) {
    return { ok: false, error: "memory_transcript only reads .jsonl session files." };
  }
  if (!allowedRoots(scope, sessionDir).some((parent) => contains(parent, real))) {
    return { ok: false, error: SCOPE_ERROR };
  }
  return { ok: true, path: real };
}
