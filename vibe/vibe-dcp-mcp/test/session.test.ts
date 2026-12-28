/**
 * pi-dcp has its own tests. These cover what the adapter adds: that pi-dcp's
 * decisions reach the request as edits, and that its state follows the
 * conversation through restarts, rewinds and forks.
 */
import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { beforeEach, test } from "node:test";
import type { Edit, VibeMessage } from "../src/messages.ts";
import type { Session as OpenSession } from "../src/session.ts";

process.env.PI_CODING_AGENT_DIR = mkdtempSync(join(tmpdir(), "vibe-dcp-mcp-"));
const { Session } = await import("../src/session.ts");

type Message = Omit<VibeMessage, "index">;

/** Plays Vibe: keeps the history, asks for edits before each call and applies them. */
class Conversation {
  messages: Message[] = [{ role: "system", text: "rules" }];
  session: OpenSession | undefined;
  sessionId = "session-1";
  tokens: number | null = null;
  notices: string[] = [];
  edits: Edit[] = [];
  private turn = 0;
  private calls = 0;
  readonly directory: string;

  constructor(directory = mkdtempSync(join(tmpdir(), "vibe-dcp-mcp-"))) { this.directory = directory; }

  async request(): Promise<string[]> {
    const messages = this.messages.map((message, index) => ({ ...message, index }));
    const { session, answer } = await Session.transform(this.directory, this.session, {
      session_id: this.sessionId, turn_id: `turn-${this.turn}`, model: "medium", provider: "mistral",
      context_window: 100_000, context_tokens: this.tokens, cwd: "/work", messages,
    });
    this.session = session;
    this.edits = answer.edits;
    this.notices.push(...answer.notices);
    return apply(messages, answer.edits);
  }
  async user(text: string): Promise<string[]> {
    this.turn++;
    this.messages.push({ role: "user", text });
    return this.request();
  }
  async tool(name: string, args: Record<string, unknown>, text: string): Promise<string[]> {
    const id = `call-${++this.calls}`;
    this.messages.push({ role: "assistant", text: "", tool_calls: [{ id, name, arguments: args }] }, { role: "tool", tool_call_id: id, name, outcome: "success", text });
    return this.request();
  }
  reply(text: string): void { this.messages.push({ role: "assistant", text, tool_calls: [] }); }
  /** The model calls one of pi-dcp's own tools. */
  async dcp(name: string, args: Record<string, unknown>): Promise<{ result: string; sent: string[] }> {
    const result = await this.session!.callTool(name, `call-${this.calls + 1}`, args);
    return { result, sent: await this.tool(`mcp_dcp__${name}`, args, result) };
  }
  compress(startId: string, endId: string, summary = "Read the notes.") {
    return this.dcp("compress", { topic: "Notes", content: [{ startId, endId, summary, recall: ["port number"] }] });
  }
}

/** Applies edits as docs/context-tools.md defines them, and shows each message as one string. */
function apply(messages: VibeMessage[], edits: Edit[]): string[] {
  const texts: (string | undefined)[] = messages.map((message) => message.text + (message.tool_calls?.length ? JSON.stringify(message.tool_calls) : ""));
  const before = new Map<number, string[]>();
  for (const edit of edits) {
    if (edit.type === "replace") texts.fill(undefined, edit.start, edit.end);
    else if (edit.type === "append") texts[edit.index] += edit.text;
    else if (edit.type === "set_tool_result") texts[edit.index] = edit.text;
    else if (edit.type === "insert") before.set(edit.index, [...(before.get(edit.index) ?? []), edit.text]);
    else {
      const { text, tool_calls: calls } = messages[edit.index]!;
      texts[edit.index] = (edit.text ?? text) + (calls?.length ? JSON.stringify(calls.map((call) => ({ ...call, arguments: edit.arguments?.[call.id] ?? call.arguments }))) : "");
    }
  }
  const replaced = new Map(edits.flatMap((edit) => edit.type === "replace" ? [[edit.start, edit.text] as const] : []));
  return [...texts.flatMap((text, index) => [...(before.get(index) ?? []), replaced.get(index) ?? text]), ...(before.get(texts.length) ?? [])].filter((text) => text !== undefined);
}

const NOTES = `the port is 48213\n${"line of the notes\n".repeat(300)}`;
let vibe: Conversation;
beforeEach(async () => {
  vibe = new Conversation();
  await vibe.user("read the notes");
  await vibe.tool("read_file", { file_path: "notes.txt" }, NOTES);
  vibe.reply("Read them.");
  await vibe.user("next");
});

test("the model gets pi-dcp's guidance and a label on each message", async () => {
  const sent = await vibe.request();
  assert.match(sent[0]!, /^rules\n\nThe tools compress and search_compressed .*<pi_dcp_context_compression>/s);
  assert.deepEqual(sent.slice(1).map((text) => />(\w+)<\/pi-dcp-message-id>$/.exec(text)?.[1]), ["m0002", undefined, "m0003", "m0004", "m0005"]);
});

test("a compressed range is replaced, stays searchable and leaves no copy of its summary", async () => {
  const { result, sent } = await vibe.compress("m0002", "m0004");
  assert.match(result, /compressed 1 range/);
  assert.ok(vibe.notices.some((notice) => /Compression #1/.test(notice)), "the user sees the receipt");
  assert.equal(sent.length, 5);
  assert.match(sent[1]!, /pi-dcp summary b0001.*Read the notes\..*- port number.*b0001/s);
  assert.equal(sent.filter((text) => text.includes("Read the notes.")).length, 1);
  assert.ok(!sent.some((text) => text.includes("line of the notes")));
  assert.match((await vibe.dcp("search_compressed", { action: "search", query: "48213" })).result, /the port is 48213/);
});

test("a restart and a fork send what was sent before", async () => {
  const { sent } = await vibe.compress("m0002", "m0004");
  vibe.session = undefined;
  assert.deepEqual(await vibe.request(), sent);
  vibe.session = undefined;
  vibe.sessionId = "a fork";
  assert.deepEqual(await vibe.request(), sent);
});

test("a rewind to before the compression brings the messages back", async () => {
  const before = await vibe.request();
  const history = [...vibe.messages];
  await vibe.compress("m0002", "m0004");
  vibe.messages = history;
  assert.deepEqual(await vibe.request(), before);
  // The same state is there to compress again.
  assert.match((await vibe.compress("m0002", "m0003")).result, /compressed 1 range/);
});

test("a range the rules forbid is refused and changes nothing", async () => {
  const before = await vibe.request();
  const { result, sent } = await vibe.compress("m0002", "m0005");
  assert.doesNotMatch(result, /compressed 1 range/);
  assert.deepEqual(sent.slice(0, before.length), before);
});

test("a nudge comes with the next message once the context fills, and stays in place", async () => {
  vibe.tokens = 75_000;
  await vibe.request();
  vibe.reply("Done.");
  const nudged = await vibe.user("go on");
  assert.match(nudged.at(-1)!, /^\[pi-dcp nudge\] Use pi-dcp compress as your next tool call/);
  const later = await vibe.tool("bash", { command: "ls" }, "files");
  assert.deepEqual(later.slice(0, nudged.length), nudged);
  vibe.session = undefined;
  assert.deepEqual(await vibe.request(), later);
});

test("duplicate results are cleared by the next compression, never before it", async () => {
  await vibe.tool("read_file", { file_path: "a" }, "same text");
  await vibe.tool("read_file", { file_path: "a" }, "same text");
  vibe.reply("Done.");
  await vibe.user("go on");
  // pi-dcp leaves a turn's own results alone until the next turn has ended.
  vibe.reply("Done.");
  const before = await vibe.user("go on");
  assert.equal(before.filter((text) => text.startsWith("same text")).length, 2);
  const { sent } = await vibe.compress("m0002", "m0004");
  assert.equal(sent.filter((text) => text.startsWith("same text")).length, 1);
  assert.equal(sent.filter((text) => text.startsWith("[Old tool result content cleared by pi-dcp]")).length, 1);
});

test("labels the model imitates are not sent back to it", async () => {
  vibe.reply("Sure.\n<pi-dcp-message-id>m0099</pi-dcp-message-id>");
  assert.ok(!(await vibe.user("go on")).some((text) => text.includes("m0099")));
});

test("a reply that is only a label stays, for Vibe refuses all edits with an empty one", async () => {
  vibe.reply("<pi-dcp-message-id>m0099</pi-dcp-message-id>");
  await vibe.user("go on");
  assert.ok(vibe.edits.length > 0);
  assert.ok(!vibe.edits.some((edit) => edit.type === "set_reply" && edit.text === ""));
});

test("the user's commands act on the session", async () => {
  const run = async (args: string) => (await vibe.session!.run(args)).text;
  await vibe.compress("m0002", "m0004");
  const compressed = await vibe.request();

  assert.match(await run("decompress b0001"), /decompressed Notes/);
  assert.ok((await vibe.request()).some((text) => text.includes("48213")));
  assert.match(await run("recompress 1"), /recompressed Notes/);
  assert.deepEqual(await vibe.request(), compressed);

  await vibe.tool("bash", { command: "ls" }, "many files");
  assert.match(await run("sweep 1"), /swept 1/);
  assert.ok(!(await vibe.request()).some((text) => text.startsWith("many files")));

  assert.match(await run("status"), /pi-dcp enabled/);
  assert.match(await run("context"), /1 active block/);
  assert.match(await run("debug"), /raw requests: 0 of/);
  assert.match(await run("stats"), /Range compression +1 /);
  const manual = await vibe.session!.run("compress the notes");
  assert.match(manual.prompt!, /exactly one pi-dcp compression pass.*Focus: the notes/s);
});

test("a setting is checked, saved and used at once", async () => {
  assert.match((await vibe.session!.run("")).text, /nudge\.maxContextPercent = 70/);
  assert.match((await vibe.session!.run("set nudge.maxContextPercent high")).text, /Not saved/);
  assert.match((await vibe.session!.run("set compress.permission deny")).text, /saved/);
  try {
    assert.match((await vibe.compress("m0002", "m0004")).result, /denied|not allowed|unavailable/i);
  } finally {
    await vibe.session!.run("set compress.permission allow");
  }
});

test("manual mode outlives a compaction by Vibe, which rewrites the history", async () => {
  await vibe.session!.run("manual on");
  vibe.messages = [vibe.messages[0]!, { role: "user", context: true, text: "Summary of the conversation" }];
  await vibe.user("go on");
  assert.match((await vibe.session!.run("status")).text, /manual on/);
});
