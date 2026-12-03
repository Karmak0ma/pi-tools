/**
 * Last assistant message of a session, for the preview pane.
 *
 * Reads only the end of the file: the last message is near the end, and
 * session files can be many MB. Reads a bigger tail only when the small one
 * has no assistant text (for example a long run of tool results at the end).
 */
import { open } from "node:fs/promises";
import { contentText } from "./scan.ts";

const TAIL_STEPS = [256 * 1024, 4 * 1024 * 1024];

async function readTail(file: string, bytes: number): Promise<{ text: string; whole: boolean }> {
  const fh = await open(file, "r");
  try {
    const { size } = await fh.stat();
    const start = Math.max(0, size - bytes);
    const buf = Buffer.alloc(size - start);
    await fh.read(buf, 0, buf.length, start);
    return { text: buf.toString("utf8"), whole: start === 0 };
  } finally {
    await fh.close();
  }
}

/** Last non-empty assistant text in JSONL text, searching from the end. */
export function lastAssistantText(jsonl: string, firstLineIsPartial: boolean): string | undefined {
  const lines = jsonl.split("\n");
  const first = firstLineIsPartial ? 1 : 0;
  for (let i = lines.length - 1; i >= first; i--) {
    const line = lines[i];
    if (!line.includes('"role":"assistant"')) continue;
    try {
      const entry = JSON.parse(line);
      if (entry?.type !== "message" || entry.message?.role !== "assistant") continue;
      const text = contentText(entry.message.content).trim();
      if (text) return text;
    } catch {
      // Partial line (Pi still writing) or not JSON: keep looking.
    }
  }
  return undefined;
}

export async function loadPreview(file: string): Promise<string | undefined> {
  for (const bytes of TAIL_STEPS) {
    const { text, whole } = await readTail(file, bytes);
    const found = lastAssistantText(text, !whole);
    if (found || whole) return found;
  }
  return undefined;
}
