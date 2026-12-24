/**
 * A Pi session branch, rebuilt from the messages of each Vibe request.
 *
 * pi-dcp keeps its state as entries that sit between the messages of a Pi
 * session. Vibe has no place for them, so they are kept in a file here, each
 * with an anchor that says where it belongs:
 *
 * - a compression belongs to the tool call that made it;
 * - anything else belongs after the message that was last when it was written.
 *
 * A message is named by a hash of itself and every message before it. The name
 * is the same in every request and process, and in a fork, and it changes when
 * the history before it does. An entry whose anchor is not in the conversation
 * is left out, so a rewind or a fork gets the state it had at that point and no
 * one has to report either to this extension.
 */
import { createHash } from "node:crypto";
import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { PiMessage, PiPart } from "./load-pi-dcp.ts";
import { CONTEXT_TYPE, toPi, type VibeMessage } from "./messages.ts";

export interface Entry {
  id: string;
  parentId: string | null;
  timestamp: string;
  type: string;
  message?: PiMessage;
  [field: string]: unknown;
}
type Anchor = { after: string } | { call: string };
type StoredLine = { anchor: Anchor; entry: { id: string; at: number; customType: string; data: unknown } } | { seen: string; at: number };

const digest = (text: string) => createHash("sha256").update(text).digest("hex").slice(0, 32);

/** The names of the messages, in order. The system prompt has its own: Vibe may change it. */
export function messageIds(messages: readonly VibeMessage[]): string[] {
  let previous = "";
  return messages.map((message, position) => {
    if (message.role === "system" && previous === "") return `system-${position}`;
    const { index: _index, ...content } = message;
    previous = digest(previous + JSON.stringify(content));
    return previous;
  });
}

export class Branch {
  /** The conversation this file belongs to: every session that starts with the same message. */
  readonly root: string | undefined;
  entries: Entry[] = [];
  private readonly path: string;
  private readonly stored: Extract<StoredLine, { entry: unknown }>[] = [];
  private readonly seen = new Map<string, number>();
  private messageEntries: Entry[] = [];

  constructor(directory: string, ids: readonly string[]) {
    this.root = rootOf(ids);
    this.path = join(directory, "sessions", `${this.root ?? "empty"}.jsonl`);
    let text = "";
    try { text = readFileSync(this.path, "utf8"); } catch { /* a new conversation */ }
    for (const line of text.split("\n")) {
      if (!line) continue;
      let item: StoredLine;
      // A process killed while writing leaves half a line.
      try { item = JSON.parse(line); } catch { continue; }
      if ("seen" in item) { if (!this.seen.has(item.seen)) this.seen.set(item.seen, item.at); }
      else this.stored.push(item);
    }
  }

  /**
   * Show the branch with these messages. Returns false when something shown
   * before is gone, as after a rewind.
   */
  show(messages: readonly VibeMessage[], ids: readonly string[], model: { provider: string; id: string; api: string }): boolean {
    const before = this.entries.map((entry) => entry.id);
    const now = Date.now();
    const unseen: StoredLine[] = [];
    this.messageEntries = messages.map((message, position) => {
      const id = ids[position]!;
      if (!this.seen.has(id)) {
        // Vibe does not date its messages, and a search orders its hits by date.
        this.seen.set(id, now);
        unseen.push({ seen: id, at: now });
      }
      const at = this.seen.get(id)!;
      const pi = toPi(message, at, model);
      const base = { id, parentId: null, timestamp: new Date(at).toISOString() };
      return pi.role === "custom"
        ? { ...base, type: "custom_message", customType: CONTEXT_TYPE, content: pi.content, display: false, message: pi }
        : { ...base, type: "message", message: pi };
    });
    this.write(unseen);
    this.arrange(false);
    const shown = new Set(this.entries.map((entry) => entry.id));
    return before.every((id) => shown.has(id));
  }

  /** Store one of pi-dcp's entries; `call` is the running tool call, if one is. */
  append(customType: string, data: unknown, call: string | undefined): void {
    const last = this.messageEntries.at(-1);
    if (!last && !call) return;
    const entry = { id: digest(JSON.stringify([customType, data, this.stored.length])), at: Date.now(), customType, data };
    const line = { anchor: call ? { call } : { after: last!.id }, entry };
    this.stored.push(line);
    this.write([line]);
    this.arrange(true);
  }

  get leafId(): string | null {
    return this.entries.at(-1)?.id ?? null;
  }

  /**
   * Put the stored entries in their places. While a tool runs, Vibe has not yet
   * shown the reply that called it: `running` keeps such an entry at the end.
   */
  private arrange(running: boolean): void {
    const after = new Map<string, Entry[]>();
    const loose: Entry[] = [];
    const callers = new Map<string, string>();
    for (const { id, message } of this.messageEntries) {
      if (message?.role !== "assistant") continue;
      for (const part of message.content as PiPart[]) if (part.type === "toolCall") callers.set(part.id!, id);
    }
    const present = new Set(this.messageEntries.map((entry) => entry.id));
    const live = new Set(this.entries.map((entry) => entry.id));
    for (const [position, { anchor, entry }] of this.stored.entries()) {
      const owner = "call" in anchor ? callers.get(anchor.call) : anchor.after;
      const piEntry = { id: entry.id, parentId: null, timestamp: new Date(entry.at).toISOString(), type: "custom", customType: entry.customType, data: entry.data };
      if (owner !== undefined && present.has(owner)) after.set(owner, [...(after.get(owner) ?? []), piEntry]);
      else if (running && "call" in anchor && (live.has(entry.id) || position === this.stored.length - 1)) loose.push(piEntry);
    }
    this.entries = [...this.messageEntries.flatMap((entry) => [entry, ...(after.get(entry.id) ?? [])]), ...loose];
    this.entries.forEach((entry, position) => { entry.parentId = this.entries[position - 1]?.id ?? null; });
  }

  private write(lines: readonly StoredLine[]): void {
    if (!lines.length || !this.root) return;
    // Summaries hold what the conversation held, so only the user may read them.
    mkdirSync(dirname(this.path), { recursive: true, mode: 0o700 });
    appendFileSync(this.path, lines.map((line) => `${JSON.stringify(line)}\n`).join(""), { mode: 0o600 });
  }
}

export function rootOf(ids: readonly string[]): string | undefined {
  return ids.find((id) => !id.startsWith("system-"));
}
