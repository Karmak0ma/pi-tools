import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { lastAssistantText } from "../src/preview.ts";
import { findSessionFiles, PARENT_MARKER_FILE, resolveParent, scanSessionFile } from "../src/scan.ts";

const header = (id: string) => JSON.stringify({ type: "session", version: 3, id, timestamp: "2026-01-01T00:00:00.000Z", cwd: "/w" });
const msg = (role: string, text: string, extra: object = {}) =>
  JSON.stringify({ type: "message", id: "x", parentId: null, timestamp: "t", message: { role, content: [{ type: "text", text }], ...extra } });

function tree(): string {
  const root = mkdtempSync(path.join(tmpdir(), "sm-scan-"));
  // <root>/proj/a.jsonl, <root>/proj/pi-subagent-A/s.jsonl, nested pi-subagent-B/n.jsonl
  const proj = path.join(root, "proj");
  const a = path.join(proj, "pi-subagent-A");
  const b = path.join(a, "pi-subagent-B");
  mkdirSync(b, { recursive: true });
  writeFileSync(path.join(proj, "a.jsonl"), header("a") + "\n");
  writeFileSync(path.join(a, "s.jsonl"), header("s") + "\n");
  writeFileSync(path.join(b, "n.jsonl"), header("n") + "\n");
  writeFileSync(path.join(a, "task-1.continuation"), "not a session");
  return root;
}

describe("scan", () => {
  it("finds sessions at any depth, including nested subagent directories", async () => {
    const files = await findSessionFiles(tree());
    expect(files.map((f) => path.basename(f.path)).sort()).toEqual(["a.jsonl", "n.jsonl", "s.jsonl"]);
  });

  it("links nested subagents to the session one directory up, and top-level ones only through the marker", async () => {
    const root = tree();
    const a = path.join(root, "proj", "pi-subagent-A");
    const cache = new Map();
    expect(await resolveParent(path.join(a, "pi-subagent-B", "n.jsonl"), undefined, cache)).toBe(path.join(a, "s.jsonl"));
    expect(await resolveParent(path.join(a, "s.jsonl"), undefined, cache)).toBeUndefined();
    writeFileSync(path.join(a, PARENT_MARKER_FILE), "/p/parent.jsonl\n");
    expect(await resolveParent(path.join(a, "s.jsonl"), undefined, cache)).toBe("/p/parent.jsonl");
  });

  it("collects metadata: latest name, first prompt, model, tokens; skips tool results; rejects non-sessions", async () => {
    const dir = mkdtempSync(path.join(tmpdir(), "sm-file-"));
    const file = path.join(dir, "pi-subagent-X", "f.jsonl");
    mkdirSync(path.dirname(file));
    writeFileSync(
      file,
      [
        header("id1"),
        JSON.stringify({ type: "session_info", name: "explore" }),
        msg("user", "Fix the  login\nbug"),
        msg("assistant", "Done fixing", { provider: "p", model: "m", usage: { input: 10, cacheRead: 5, output: 3 } }),
        JSON.stringify({ type: "message", message: { role: "toolResult", content: [{ type: "text", text: "SECRETDUMP" }] } }),
        JSON.stringify({ type: "session_info", name: "renamed" }),
        "{partial",
      ].join("\n"),
    );
    const r = await scanSessionFile({ path: file, mtimeMs: 1, size: 1 });
    expect(r?.meta).toMatchObject({
      id: "id1",
      name: "renamed",
      firstPrompt: "Fix the  login\nbug",
      model: "p/m",
      tokensIn: 15,
      tokensOut: 3,
      messageCount: 3,
      isSubagent: true,
    });
    expect(r?.searchText).toContain("done fixing");
    expect(r?.searchText).not.toContain("secretdump");

    const bad = path.join(dir, "bad.jsonl");
    writeFileSync(bad, msg("user", "no header"));
    expect(await scanSessionFile({ path: bad, mtimeMs: 1, size: 1 })).toBeUndefined();
  });

  it("preview finds the last assistant text and ignores a cut first line", () => {
    const jsonl = ['ole":"assistant","garbage', msg("assistant", "old"), msg("assistant", "new"), msg("user", "q")].join("\n");
    expect(lastAssistantText(jsonl, true)).toBe("new");
    expect(lastAssistantText(msg("user", "q"), false)).toBeUndefined();
  });
});
