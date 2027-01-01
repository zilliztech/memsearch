import { execFileSync, spawn, spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { createReadStream } from "node:fs";
import { link, mkdir, open, realpath, stat, unlink, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath, pathToFileURL } from "node:url";

const hash = (value) => createHash("sha256").update(value).digest("hex");

export async function scope(cwd, override = process.env.MEMSEARCH_DIR) {
  if (!cwd || !path.isAbsolute(cwd) || !(await stat(cwd)).isDirectory()) {
    throw new Error("Copilot did not supply an absolute workspace directory.");
  }
  let project = await realpath(cwd);
  try {
    project = await realpath(execFileSync("git", ["-C", project, "rev-parse", "--show-toplevel"], {
      encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], windowsHide: true,
    }).trimEnd());
  } catch (error) {
    if (error.status !== 128 && error.code !== "ENOENT") throw error;
    // Outside Git, use the session's working directory.
  }
  const configured = override?.replace(/^~(?=[/\\]|$)/, () => homedir());
  const memory = path.resolve(project, configured || ".memsearch");
  let key = override ? memory : project;
  try {
    key = await realpath(key);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  const name = path.basename(key).toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "").slice(0, 40);
  return { project, memory: path.join(memory, "memory"), collection: `ms_${name}_${hash(key.split(path.sep).join("/")).slice(0, 8)}` };
}

// Read backwards so a Stop hook costs one turn, not the entire session. Split
// bytes before decoding: UTF-8 characters may straddle a block boundary.
async function* recentEvents(filename) {
  const file = await open(filename, "r");
  try {
    let position = (await file.stat()).size;
    let tail = [];
    while (position) {
      const length = Math.min(64 * 1024, position);
      position -= length;
      const block = Buffer.allocUnsafe(length);
      const { bytesRead } = await file.read(block, 0, length, position);
      let end = bytesRead;
      for (let i = bytesRead - 1; i >= 0; --i) {
        if (block[i] !== 10) continue;
        const line = Buffer.concat([block.subarray(i + 1, end), ...tail.reverse()]).toString("utf8").trim();
        if (line) yield JSON.parse(line);
        tail = [];
        end = i;
      }
      if (end) tail.push(block.subarray(0, end));
    }
    const first = Buffer.concat(tail.reverse()).toString("utf8").trim();
    if (first) yield JSON.parse(first);
  } finally {
    await file.close();
  }
}

function isRootMessage(event) {
  // parentAgentTaskId is also present on ordinary root `copilot -p` prompts.
  return !event.agentId && !event.checkpoint && !event.ephemeral && !event.data?.parentToolCallId;
}

function isHiddenUser(event) {
  const data = event.data;
  return event.type === "user.message" && (data?.agentAuthored || data?.isAutopilotContinuation ||
    /^(?:skill-|agent-|system|hook)/i.test(data?.source || ""));
}

async function exchange(filename, target) {
  let answer;
  for await (const event of recentEvents(filename)) {
    if (!isRootMessage(event) || isHiddenUser(event)) continue;
    const data = event.data;
    if (event.type === "assistant.message" && !answer && data?.content?.trim() &&
        data.phase !== "commentary" && !data.toolRequests?.length) {
      answer = data;
    }
    if (event.type !== "user.message") continue;
    if (target && event.id !== target) {
      answer = undefined;
      continue;
    }
    if (event.id && data?.content?.trim()) {
      const matched = !answer?.interactionId || !data.interactionId || answer.interactionId === data.interactionId;
      return { id: event.id, time: event.timestamp, user: data.content, assistant: matched && answer?.content };
    }
    break;
  }
}

function excerpt(text, limit) {
  const plain = text.trim().replace(/\s+/gu, " ");
  return plain.length <= limit ? plain : `${plain.slice(0, limit)} [truncated]`;
}

async function publish(memory, session, transcript, turn) {
  const iso = new Date(turn.time).toISOString();
  const day = iso.slice(0, 10);
  const dir = path.join(memory, "copilot", day);
  const filename = path.join(dir, `${hash(`${session}\0${turn.id}`)}.md`);
  const encoded = encodeURIComponent(transcript).replace(/%2F/g, "/").replace(/%3A/g, ":");
  const anchor = `<!-- session:${encodeURIComponent(session)} turn:${encodeURIComponent(turn.id)} transcript:${encoded} -->`;
  const body = `# ${day}\n\n### ${iso.slice(11, 16)} UTC - Copilot CLI\n${anchor}\n- User: ${excerpt(turn.user, 1000)}\n- Copilot: ${excerpt(turn.assistant, 3000)}\n`;
  await mkdir(dir, { recursive: true, mode: 0o700 });
  // Publish a complete note exactly once, including concurrent/replayed Stop
  // events. Never rewrite a journal other agents might be appending to.
  const temp = path.join(dir, `.${randomUUID()}.tmp`);
  await writeFile(temp, body, { flag: "wx", mode: 0o600 });
  try {
    await link(temp, filename);
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
  } finally {
    await unlink(temp);
  }
}

async function deferCapture(memory, session, transcript, id) {
  // The host may not append assistant.message until AFTER Stop returns.
  // Bind the worker to this user event before letting another turn start.
  const state = path.dirname(memory);
  await mkdir(state, { recursive: true, mode: 0o700 });
  const log = await open(path.join(state, ".copilot-capture.log"), "a", 0o600);
  try {
    const child = spawn(process.execPath, [fileURLToPath(import.meta.url), "finish", memory, session, transcript, id], {
      detached: true, stdio: ["ignore", "ignore", log.fd], windowsHide: true,
    });
    await new Promise((resolve, reject) => child.once("spawn", resolve).once("error", reject));
    child.unref();
  } finally {
    await log.close();
  }
}

export async function finish(memory, session, transcript, id) {
  for (const delay of [0, 100, 250, 500, 1000, 2000, 4000]) {
    if (delay) await sleep(delay);
    const turn = await exchange(transcript, id);
    if (turn?.assistant) return publish(memory, session, transcript, turn);
  }
  throw new Error(`No completed assistant message appeared for turn ${id}.`);
}

export async function hook(event, payload, defer = deferCapture) {
  if (process.env.MEMSEARCH_DISABLE === "1") return {};
  const workspace = await scope(payload.cwd);
  if (event === "session-start") {
    return { additionalContext: "[memsearch] Use the memory-recall skill for previous decisions or project history." };
  }
  if (event !== "stop") throw new Error("Unknown Copilot hook.");
  if (payload.stopReason !== "end_turn" || payload.agentId || payload.stop_hook_active) return {};
  const transcript = payload.transcriptPath;
  if (!payload.sessionId || !transcript || !path.isAbsolute(transcript)) {
    throw new Error("Stop hook requires a session ID and an absolute transcript path.");
  }
  const turn = await exchange(transcript);
  if (turn?.assistant) await publish(workspace.memory, payload.sessionId, transcript, turn);
  else if (turn) await defer(workspace.memory, payload.sessionId, transcript, turn.id);
  return {};
}

// Drill down on just the anchored exchange, never dump the whole event log.
export async function readTurn(filename, id) {
  const home = process.env.COPILOT_HOME || path.join(homedir(), ".copilot");
  const root = await realpath(path.join(home, "session-state"));
  const file = await realpath(filename);
  const relative = path.relative(root, file);
  if (relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative) || path.basename(file) !== "events.jsonl") {
    throw new Error("Not a Copilot session-state events.jsonl.");
  }
  const input = createReadStream(file, { encoding: "utf8" });
  const lines = createInterface({ input, crlfDelay: Infinity });
  const messages = [];
  let transcriptProject;
  try {
    for await (const line of lines) {
      if (!line.trim()) continue;
      const event = JSON.parse(line);
      if (event.type === "session.start" && event.data?.context?.cwd) {
        transcriptProject = (await scope(event.data.context.cwd)).project;
      }
      if (!isRootMessage(event) || isHiddenUser(event)) continue;
      if (event.type === "user.message") {
        if (messages.length) break;
        if (event.id === id) {
          if (transcriptProject !== (await scope(process.cwd())).project) {
            throw new Error("The original transcript is not from this checkout.");
          }
          messages.push({ role: "user", text: event.data.content });
        }
      } else if (messages.length && event.type === "assistant.message" && event.data?.content) {
        messages.push({ role: "assistant", text: event.data.content });
      }
    }
  } finally {
    lines.close();
    input.destroy();
  }
  if (!messages.length) throw new Error("Turn not found in this transcript.");
  return messages;
}

// The standalone CLI defaults to OpenAI. Select local ONNX only when the user
// has not configured a provider. The global config must never go to stdout.
export async function recall(workspace, command, argument, run = spawnSync) {
  const invoke = (args, stdio) => {
    const child = run("memsearch", args, { cwd: workspace.project, stdio, encoding: "utf8", windowsHide: true });
    if (child.error?.code === "ENOENT") throw new Error('Install "memsearch[onnx]" and put memsearch on PATH.');
    if (child.error) throw child.error;
    if (child.status !== 0) throw new Error(`memsearch ${args[0]} failed (${child.status ?? child.signal}).`);
    return child.stdout;
  };
  const scoped = ["--default-collection", workspace.collection];
  if (command === "expand") {
    if (!/^[a-f0-9]{16}$/.test(argument)) throw new Error("Expected a memsearch chunk hash.");
    invoke(["expand", ...scoped, "--json-output", "--", argument], "inherit");
    return;
  }
  const global = JSON.parse(invoke(["config", "list", "--global", "--json-output"], ["ignore", "pipe", "inherit"]));
  if (!global.embedding?.provider) scoped.push("--provider", "onnx");
  const directory = await stat(workspace.memory).catch(error => {
    if (error.code !== "ENOENT") throw error;
  });
  if (directory) invoke(["index", ...scoped, "--", workspace.memory], ["ignore", "ignore", "inherit"]);
  invoke(["search", ...scoped, "--top-k", "5", "--json-output", "--", argument], "inherit");
}

async function main([command, ...args]) {
  if (process.env.MEMSEARCH_DISABLE === "1") {
    if (["session-start", "stop"].includes(command)) return {};
    throw new Error("Memory is disabled (MEMSEARCH_DISABLE=1).");
  }
  if (command === "scope") return scope(process.cwd());
  if (command === "finish" && args.length === 4) return finish(...args);
  if (command === "turn" && args.length === 2) return readTurn(decodeURIComponent(args[0]), decodeURIComponent(args[1]));
  if (["search", "expand"].includes(command) && args.length === 1) return recall(await scope(process.cwd()), command, args[0]);
  if (!["session-start", "stop"].includes(command)) throw new Error("Expected a hook, scope, search QUERY, expand HASH, or turn PATH ID.");
  let input = "";
  process.stdin.setEncoding("utf8");
  for await (const part of process.stdin) input += part;
  return hook(command, JSON.parse(input));
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.argv.slice(2)).then(result => {
    if (result !== undefined) process.stdout.write(`${JSON.stringify(result)}\n`);
  }).catch(error => {
    // JSON parser errors can quote transcript content; don't leak it to logs.
    process.stderr.write(`[memsearch] ${error instanceof SyntaxError ? "Invalid JSON input." : error.message}\n`);
    process.exitCode = 1;
  });
}
