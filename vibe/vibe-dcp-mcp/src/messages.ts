/**
 * Between Vibe's message view and Pi's messages.
 *
 * Vibe sends a flat list and takes edits by index. pi-dcp takes Pi messages and
 * returns a new list. Each Pi message carries its Vibe index through pi-dcp,
 * which copies the messages it changes and keeps unknown fields, so the
 * returned list can be read back as edits.
 */
import { stripEchoedLabels, type PiMessage, type PiPart } from "./load-pi-dcp.ts";

export interface VibeMessage {
  index: number;
  role: "system" | "user" | "assistant" | "tool";
  text: string;
  context?: boolean;
  tool_calls?: { id: string; name: string; arguments: unknown }[];
  tool_call_id?: string;
  name?: string;
  outcome?: "success" | "failure";
}

export type Edit =
  | { type: "replace"; start: number; end: number; text: string }
  | { type: "insert"; index: number; text: string }
  | { type: "append"; index: number; text: string }
  | { type: "set_tool_result"; index: number; text: string }
  | { type: "set_reply"; index: number; text?: string; arguments?: Record<string, unknown> };

const INDEX = "vibeIndex";
/** The type of a message Vibe wrote for the user. As a user message it would count as a turn. */
export const CONTEXT_TYPE = "vibe.context";

/**
 * pi-dcp knows a few tools by their Pi name: it never prunes a write or an edit,
 * and users protect tools by name. Vibe also puts this server's own tools under
 * `mcp_<server>__`.
 */
const PI_NAMES: Record<string, string> = { read_file: "read", write_file: "write" };
function piName(name: string): string {
  return /^mcp_.+__(compress|search_compressed)$/.exec(name)?.[1] ?? PI_NAMES[name] ?? name;
}

/** Protected file patterns look for `path`; Vibe's file tools say `file_path`. */
function piArguments(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return {};
  const { file_path: path, ...rest } = value as Record<string, unknown>;
  return path === undefined ? rest : { path, ...rest };
}

export function toPi(message: VibeMessage, timestamp: number, model: { provider: string; id: string; api: string }): PiMessage {
  const base = { timestamp, [INDEX]: message.index };
  switch (message.role) {
    case "system":
      return { ...base, role: "system", content: message.text };
    case "user":
      return message.context
        ? { ...base, role: "custom", customType: CONTEXT_TYPE, display: false, content: message.text }
        : { ...base, role: "user", content: message.text };
    case "tool":
      return {
        ...base, role: "toolResult", toolCallId: message.tool_call_id, toolName: piName(message.name ?? ""),
        isError: message.outcome === "failure", content: [{ type: "text", text: message.text }],
      };
    case "assistant": {
      const calls = message.tool_calls ?? [];
      const reply: PiMessage = {
        ...base, role: "assistant", provider: model.provider, model: model.id, api: model.api,
        stopReason: calls.length ? "toolUse" : "stop",
        content: [
          ...(message.text ? [{ type: "text", text: message.text }] : []),
          ...calls.map((call) => ({ type: "toolCall", id: call.id, name: piName(call.name), arguments: piArguments(call.arguments) })),
        ],
      };
      // Pi removes labels the model imitated before it stores a reply. Vibe has
      // stored it already, so they are removed from each request instead.
      return stripEchoedLabels(reply) ?? reply;
    }
  }
}

/** What turns `before`, the messages pi-dcp received, into `after`, the ones it returned. */
export function toEdits(received: readonly VibeMessage[], before: readonly PiMessage[], after: readonly PiMessage[]): Edit[] {
  const edits: Edit[] = [];
  const kept = new Set(after.map(indexOf));
  const sent = before.map((message) => indexOf(message)!);
  let position = 0;
  let added: string[] = [];
  // One step per kept message, and a last one for what follows them all.
  for (const message of [...after, undefined]) {
    const index = message && indexOf(message);
    if (message && index === undefined) {
      added.push(textOf(message));
      continue;
    }
    const first = position;
    while (position < sent.length && sent[position] !== index) position++;
    const removed = sent.slice(first, position);
    if (removed.some((item) => kept.has(item))) throw new Error("pi-dcp changed the order of the messages");
    if (removed.length) {
      // Several blocks can follow each other: the first takes the place of the
      // whole gap and the others are inserted behind it, in order.
      const text = added.shift();
      if (text === undefined) throw new Error("pi-dcp removed messages without a summary");
      edits.push({ type: "replace", start: removed[0]!, end: removed.at(-1)! + 1, text });
    }
    const next = index ?? received.length;
    for (const text of added) edits.push({ type: "insert", index: next, text });
    added = [];
    if (message) {
      edits.push(...messageEdits(received[index!]!, before[position]!, message));
      position++;
    }
  }
  return edits;
}

function messageEdits(original: VibeMessage, before: PiMessage, after: PiMessage): Edit[] {
  const { index } = original;
  if (after.role === "assistant") {
    const edit: Edit = { type: "set_reply", index };
    // Against Vibe's text, not `before`, which has lost imitated labels already.
    const text = textOf(after);
    // A reply that is only a copied label stays: Vibe refuses to send an empty one,
    // and with it all other edits.
    if (text !== original.text && (text || calls(after).length)) edit.text = text;
    const earlier = new Map(calls(before).map((call) => [call.id, call.arguments]));
    const changed = calls(after).filter((call) => JSON.stringify(call.arguments) !== JSON.stringify(earlier.get(call.id)));
    // Vibe sends arguments as an object; pi-dcp may clear them to plain text.
    if (changed.length) edit.arguments = Object.fromEntries(changed.map((call) => [call.id!, isObject(call.arguments) ? call.arguments : { cleared: call.arguments }]));
    return edit.text === undefined && !edit.arguments ? [] : [edit];
  }
  const edits: Edit[] = [];
  let text = textOf(after);
  if (!text.startsWith(original.text)) {
    // Only a cleared tool result differs before its label.
    const cleared = (after.content as PiPart[])[0]!.text!;
    edits.push({ type: "set_tool_result", index, text: cleared });
    text = text.slice(cleared.length);
  } else text = text.slice(original.text.length);
  if (text) edits.push({ type: "append", index, text });
  return edits;
}

function indexOf(message: PiMessage): number | undefined {
  return message[INDEX] as number | undefined;
}
function calls(message: PiMessage): PiPart[] {
  return (message.content as PiPart[]).filter((part) => part.type === "toolCall");
}
/** Label parts carry their own line break, so parts join without one. */
function textOf(message: PiMessage): string {
  if (typeof message.content === "string") return message.content;
  return message.content.filter((part) => part.type === "text").map((part) => part.text).join("");
}
function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
