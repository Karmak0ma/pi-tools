import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import { loadConversation } from "../src/conversation.ts";

const dir = mkdtempSync(path.join(tmpdir(), "sm-convo-"));
afterAll(() => rmSync(dir, { recursive: true, force: true }));

const user = (id: string, parentId: string | null, text: string) =>
  ({ type: "message", id, parentId, message: { role: "user", content: text } });
const assistant = (id: string, parentId: string, content: unknown[]) =>
  ({ type: "message", id, parentId, message: { role: "assistant", content } });
const toolResult = (id: string, parentId: string) =>
  ({ type: "message", id, parentId, message: { role: "toolResult", content: [{ type: "text", text: "x".repeat(5000) }] } });

function write(name: string, entries: unknown[]): string {
  const file = path.join(dir, name);
  writeFileSync(file, [{ type: "session", version: 3, id: "s" }, ...entries].map((e) => JSON.stringify(e)).join("\n") + "\n");
  return file;
}

describe("loadConversation", () => {
  it("shows only the active branch, in order, through tool results", async () => {
    // a1 -> b1 (abandoned branch)
    // a1 -> a2 (tool call) -> r1 (tool result) -> a3 (leaf, last line)
    const file = write("branch.jsonl", [
      user("a1", null, "first question"),
      assistant("b1", "a1", [{ type: "text", text: "abandoned answer" }]),
      assistant("a2", "a1", [
        { type: "thinking", thinking: "hidden" },
        { type: "text", text: "let me look" },
        { type: "toolCall", name: "read", arguments: { path: "/src/a.ts", limit: 5 } },
      ]),
      toolResult("r1", "a2"),
      assistant("a3", "r1", [{ type: "text", text: "final answer" }]),
    ]);
    expect(await loadConversation(file)).toEqual([
      { kind: "user", text: "first question" },
      { kind: "assistant", text: "let me look" },
      { kind: "tool", text: "read /src/a.ts" },
      { kind: "assistant", text: "final answer" },
    ]);
  });

  it("ignores a partial last line written while Pi is still running", async () => {
    const file = write("partial.jsonl", [user("a1", null, "hello")]);
    writeFileSync(file, '{"type":"message","id":"a2","parentId":"a1","mess', { flag: "a" });
    expect(await loadConversation(file)).toEqual([{ kind: "user", text: "hello" }]);
  });
});
