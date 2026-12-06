/**
 * Full conversation of one session, for the focused preview pane (→ key).
 *
 * Memory and disk rules (agreed with the user):
 * - Nothing is written to disk. The session file is the only copy; this
 *   module reads it on demand for the one session the user is looking at.
 *   The UI keeps one loaded conversation at a time and drops it when focus
 *   leaves the preview.
 * - The file is streamed line by line. Some sessions are hundreds of MB,
 *   mostly tool results, so reading the whole file into one string is not
 *   safe. Tool result lines are skipped before JSON.parse.
 * - Only the text that is shown is kept, cut per message (MAX_BLOCK_CHARS).
 *
 * Sessions are trees (/tree can branch them). The pane shows the active
 * branch: the path from the last entry in the file back to the root, which
 * is the branch Pi opens. A plain top-to-bottom read would mix in abandoned
 * branches.
 */
import { createReadStream } from "node:fs";
import { createInterface } from "node:readline";
import { contentText } from "./scan.ts";

export type Block =
  | { kind: "user"; text: string }
  | { kind: "assistant"; text: string }
  | { kind: "tool"; text: string };

/** A long code dump in one message is not worth rendering in full here. */
const MAX_BLOCK_CHARS = 8_000;
const TOOL_SUMMARY_CHARS = 120;

/** The part of one entry the tree walk needs. Small, so big entries can be freed. */
export interface Node {
  id: string;
  parentId: string | null | undefined;
  blocks: Block[];
}

function cut(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}\n\n… (${text.length - max} more characters)` : text;
}

/** One line per tool call: the name and its first string argument (path, command, …). */
function toolSummary(block: any): string {
  const args = block?.arguments;
  let detail = "";
  if (args && typeof args === "object") {
    const first = Object.values(args).find((v) => typeof v === "string" && v.trim());
    if (typeof first === "string") detail = first.replace(/\s+/g, " ").trim();
  }
  if (detail.length > TOOL_SUMMARY_CHARS) detail = `${detail.slice(0, TOOL_SUMMARY_CHARS)}…`;
  return detail ? `${block.name} ${detail}` : String(block.name);
}

/** The blocks of one message entry; empty for anything that is not shown. */
export function entryBlocks(entry: any): Block[] {
  if (entry?.type !== "message") return [];
  const msg = entry.message;
  if (msg?.role === "user") {
    const text = contentText(msg.content).trim();
    return text ? [{ kind: "user", text: cut(text, MAX_BLOCK_CHARS) }] : [];
  }
  if (msg?.role !== "assistant") return [];
  const out: Block[] = [];
  // Keep the order inside the message: text and tool calls interleave.
  // Thinking is skipped: it is long and Pi hides it by default too.
  const parts = typeof msg.content === "string" ? [{ type: "text", text: msg.content }] : msg.content;
  if (!Array.isArray(parts)) return out;
  for (const part of parts) {
    if (part?.type === "text" && typeof part.text === "string" && part.text.trim()) {
      out.push({ kind: "assistant", text: cut(part.text.trim(), MAX_BLOCK_CHARS) });
    } else if (part?.type === "toolCall" && part.name) {
      out.push({ kind: "tool", text: toolSummary(part) });
    }
  }
  return out;
}

/** Reduce a parsed entry to a Node. Undefined for lines without an id (the header). */
export function toNode(entry: any): Node | undefined {
  if (typeof entry?.id !== "string") return undefined;
  return { id: entry.id, parentId: entry.parentId, blocks: entryBlocks(entry) };
}

/** Blocks of the active branch: from the last node back to the root, then reversed. */
export function buildConversation(nodes: Node[]): Block[] {
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const chain: Block[][] = [];
  const seen = new Set<string>(); // Guards against a cycle in a corrupt file.
  for (let node = nodes.at(-1); node && !seen.has(node.id); node = byId.get(node.parentId ?? "")) {
    seen.add(node.id);
    if (node.blocks.length) chain.push(node.blocks);
  }
  return chain.reverse().flat();
}

/**
 * Stream a session file into its active-branch conversation.
 * `signal` stops the read when the user moves on before it finishes.
 */
export async function loadConversation(file: string, signal?: AbortSignal): Promise<Block[]> {
  const stream = createReadStream(file, { encoding: "utf8", signal });
  const lines = createInterface({ input: stream, crlfDelay: Infinity });
  const nodes: Node[] = [];
  try {
    for await (const line of lines) {
      if (line.includes('"role":"toolResult"')) {
        // Tool results are most of the bytes and are never shown. Keep only
        // their tree links. The entry's own "id" and "parentId" come before
        // the message body in Pi's JSONL, so the first matches are the right ones.
        const id = /"id":"([^"]+)"/.exec(line)?.[1];
        const parent = /"parentId":(?:"([^"]+)"|null)/.exec(line);
        if (id && parent) nodes.push({ id, parentId: parent[1] ?? null, blocks: [] });
        continue;
      }
      try {
        const node = toNode(JSON.parse(line));
        if (node) nodes.push(node);
      } catch {
        // A partial last line while Pi is writing: skip it.
      }
    }
  } finally {
    lines.close();
    stream.destroy();
  }
  return buildConversation(nodes);
}
