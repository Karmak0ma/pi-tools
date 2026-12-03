/**
 * Session file scanning.
 *
 * This module must stay free of Pi imports: it runs inside a worker thread
 * (see scan-worker.ts), where Pi's module aliases do not exist. It only uses
 * Node built-ins.
 *
 * Why a custom scanner instead of SessionManager.listAll():
 * - listAll() only looks one directory level below ~/.pi/agent/sessions, so
 *   subagent sessions in nested `pi-subagent-*` directories are never found.
 * - listAll() keeps the full text of every session in memory and runs on the
 *   main thread. With thousands of large sessions that freezes the UI.
 */
import { createReadStream } from "node:fs";
import { readdir, readFile, stat } from "node:fs/promises";
import path from "node:path";
import { createInterface } from "node:readline";

/** Light metadata that the UI needs for every session. No body text. */
export interface SessionMeta {
  path: string;
  id: string;
  cwd: string;
  /** Header timestamp, epoch ms. */
  created: number;
  /** File mtime, epoch ms. Pi appends to the file on every turn, so this is "last activity". */
  modified: number;
  size: number;
  /** Latest `session_info` name, if any. */
  name?: string;
  /** First user prompt, cut to FIRST_PROMPT_MAX characters. */
  firstPrompt: string;
  /** Last model used, as `provider/model`. */
  model?: string;
  tokensIn: number;
  tokensOut: number;
  messageCount: number;
  /** True when the file lives under a `pi-subagent-*` directory. */
  isSubagent: boolean;
  /** Path of the parent session file, when it can be found (see resolveParent). */
  parentPath?: string;
}

/** Metadata plus the body text that only the worker keeps, for full-text search. */
export interface ScannedSession {
  meta: SessionMeta;
  /** Lowercase user and assistant text, capped at SEARCH_TEXT_MAX characters. */
  searchText: string;
}

export interface FileStamp {
  path: string;
  mtimeMs: number;
  size: number;
}

const FIRST_PROMPT_MAX = 500;
/**
 * The cap keeps the worker's memory and the cache file bounded. User prompts
 * are added first because they describe the session best; assistant text
 * fills the rest. 12 KB per session x ~3,500 sessions is about 40 MB.
 */
export const SEARCH_TEXT_MAX = 12_000;
const USER_TEXT_MAX = 6_000;
const SUBAGENT_DIR_PREFIX = "pi-subagent-";
/**
 * subagents-vflo writes this file into a subagent session directory with the
 * path of the session that spawned it. Without it, top-level subagent
 * directories have no link to their parent session.
 */
export const PARENT_MARKER_FILE = "parent-session";

/** Walk the sessions tree at any depth and return every `.jsonl` file with its stamp. */
export async function findSessionFiles(root: string): Promise<FileStamp[]> {
  const out: FileStamp[] = [];
  async function walk(dir: string): Promise<void> {
    let entries;
    try {
      entries = await readdir(dir, { withFileTypes: true });
    } catch {
      return; // A directory removed during the walk is not an error.
    }
    await Promise.all(
      entries.map(async (entry) => {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) return walk(full);
        if (!entry.isFile() || !entry.name.endsWith(".jsonl")) return;
        try {
          const s = await stat(full);
          out.push({ path: full, mtimeMs: s.mtimeMs, size: s.size });
        } catch {
          // File removed between readdir and stat.
        }
      }),
    );
  }
  await walk(root);
  return out;
}

export function isSubagentPath(file: string): boolean {
  return file.split(path.sep).some((part) => part.startsWith(SUBAGENT_DIR_PREFIX));
}

/**
 * Text of a message `content` field. Content is a string or a list of blocks;
 * only `text` blocks matter. Thinking and tool calls are not useful for titles
 * or search and can be very large.
 */
export function contentText(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  const parts: string[] = [];
  for (const block of content) {
    if (block && typeof block === "object" && (block as { type?: unknown }).type === "text") {
      const text = (block as { text?: unknown }).text;
      if (typeof text === "string") parts.push(text);
    }
  }
  return parts.join("\n");
}

/** Entry types whose JSON we parse. Others are only counted or ignored. */
const PARSED_TYPES = new Set(["session", "session_info", "model_change", "message"]);
const TYPE_PREFIX = /^\{"type":"([a-z_]+)"/;
/**
 * Tool results are the largest lines (file dumps, command output) and carry
 * nothing we need. Detecting them on the raw text skips the JSON parse, which
 * is the main cost of a scan. The role sits right after the entry header, so
 * looking at the first part of the line is enough.
 */
const TOOL_RESULT_MARK = /"message":\{"role":"toolResult"/;

/**
 * Read one session file line by line and collect its metadata.
 * Returns undefined for files without a valid session header.
 */
export async function scanSessionFile(stamp: FileStamp): Promise<ScannedSession | undefined> {
  let header: { id?: string; cwd?: string; timestamp?: string; parentSession?: string } | undefined;
  let name: string | undefined;
  let firstPrompt = "";
  let model: string | undefined;
  let tokensIn = 0;
  let tokensOut = 0;
  let messageCount = 0;
  let userText = "";
  let assistantText = "";

  const rl = createInterface({ input: createReadStream(stamp.path, { encoding: "utf8" }), crlfDelay: Infinity });
  try {
    for await (const line of rl) {
      if (!line) continue;
      if (!header) {
        // The first line must be the header; anything else is not a session file.
        try {
          const h = JSON.parse(line);
          if (h?.type !== "session" || typeof h.id !== "string") return undefined;
          header = h;
        } catch {
          return undefined;
        }
        continue;
      }
      const type = TYPE_PREFIX.exec(line)?.[1];
      if (!type || !PARSED_TYPES.has(type)) continue;
      if (type === "message" && TOOL_RESULT_MARK.test(line.slice(0, 200))) {
        messageCount++;
        continue;
      }
      let entry: any;
      try {
        entry = JSON.parse(line);
      } catch {
        continue; // A partly written last line while Pi is appending.
      }
      if (type === "session_info") {
        // Pi uses the latest entry; an empty name clears it.
        name = typeof entry.name === "string" && entry.name.trim() ? entry.name.trim() : undefined;
      } else if (type === "model_change") {
        if (entry.provider && entry.modelId) model = `${entry.provider}/${entry.modelId}`;
      } else if (type === "message") {
        messageCount++;
        const msg = entry.message;
        if (msg?.role === "user") {
          const text = contentText(msg.content).trim();
          if (text && !firstPrompt) firstPrompt = text.slice(0, FIRST_PROMPT_MAX);
          if (text && userText.length < USER_TEXT_MAX) userText += text.slice(0, USER_TEXT_MAX - userText.length) + "\n";
        } else if (msg?.role === "assistant") {
          if (msg.provider && msg.model) model = `${msg.provider}/${msg.model}`;
          const u = msg.usage;
          if (u) {
            // Pi bills cache reads and writes as input; count them so the
            // number matches what the context really held.
            tokensIn += (u.input ?? 0) + (u.cacheRead ?? 0) + (u.cacheWrite ?? 0);
            tokensOut += u.output ?? 0;
          }
          const room = SEARCH_TEXT_MAX - USER_TEXT_MAX - assistantText.length;
          if (room > 0) {
            const text = contentText(msg.content).trim();
            if (text) assistantText += text.slice(0, room) + "\n";
          }
        }
      }
    }
  } catch {
    return undefined; // Unreadable file.
  } finally {
    rl.close();
  }
  if (!header?.id) return undefined;

  const created = Date.parse(header.timestamp ?? "");
  return {
    meta: {
      path: stamp.path,
      id: header.id,
      cwd: header.cwd ?? "",
      created: Number.isFinite(created) ? created : stamp.mtimeMs,
      modified: stamp.mtimeMs,
      size: stamp.size,
      name,
      firstPrompt,
      model,
      tokensIn,
      tokensOut,
      messageCount,
      isSubagent: isSubagentPath(stamp.path),
      parentPath: header.parentSession?.endsWith(".jsonl") ? header.parentSession : undefined,
    },
    searchText: (userText + assistantText).toLowerCase(),
  };
}

/**
 * Find the session that spawned a subagent session.
 *
 * Layout produced by subagents-vflo:
 *   <project>/pi-subagent-A/<a>.jsonl                 (child of a project session)
 *   <project>/pi-subagent-A/pi-subagent-B/<b>.jsonl   (child of <a>.jsonl)
 *
 * - Nested directory: the parent is the session file in the directory above.
 * - Top-level directory: only the PARENT_MARKER_FILE knows the parent.
 * A header `parentSession` (set by Pi on forks) wins when it names a .jsonl.
 *
 * `dirSessions` caches the session files of each directory for one scan.
 */
export async function resolveParent(
  file: string,
  headerParent: string | undefined,
  dirSessions: Map<string, Promise<string[]>>,
): Promise<string | undefined> {
  if (headerParent) return headerParent;
  const dir = path.dirname(file);
  if (!path.basename(dir).startsWith(SUBAGENT_DIR_PREFIX)) return undefined;
  try {
    const marker = (await readFile(path.join(dir, PARENT_MARKER_FILE), "utf8")).trim();
    if (marker) return marker;
  } catch {
    // No marker: older subagent runs, or not written by subagents-vflo.
  }
  const up = path.dirname(dir);
  if (!path.basename(up).startsWith(SUBAGENT_DIR_PREFIX)) return undefined;
  let list = dirSessions.get(up);
  if (!list) {
    list = readdir(up)
      .then((names) => names.filter((n) => n.endsWith(".jsonl")).sort().map((n) => path.join(up, n)))
      .catch(() => []);
    dirSessions.set(up, list);
  }
  // A subagent directory normally holds one session. If a continuation
  // created more, the first one (sorted by timestamped name) is the origin.
  return (await list)[0];
}
