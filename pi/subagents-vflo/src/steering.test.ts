import { describe, expect, it, vi } from "vitest";
import type { SubagentBackend, SubagentSpec } from "./backends.js";
import { ChildExtensionUIBroker } from "./extension-ui-broker.js";
import { FakeRpcChild } from "./fake-rpc-child.js";
import { buildMultiTaskToolResult, buildSingleTaskToolResult } from "./multi-task-result.js";
import { type ChildRunResult, runChild } from "./runner.js";
import { SteeringQueue } from "./steering.js";
import { SubagentTaskManager } from "./task-manager.js";
import { SubagentTracker, type SubagentProcessControl } from "./tracker.js";
import { type AgentConfig, emptyUsage } from "./types.js";

const agent: AgentConfig = { name: "explore", description: "", tools: ["read"], systemPrompt: "", source: "builtin" };

/** One task at a time, with the test in the place of its child. */
function setup() {
  const sent: string[] = [];
  const specs: SubagentSpec[] = [];
  const finish: Array<(output: string) => void> = [];
  const control = {
    sendMessage: vi.fn(async (text: string) => { sent.push(text); }),
    abort: () => {},
  } satisfies SubagentProcessControl;
  const backend: SubagentBackend = {
    async spawn(spec) {
      specs.push(spec);
      const base = { exitCode: 0, usage: emptyUsage(), toolCalls: [] };
      const result = new Promise<ChildRunResult>((resolve) => {
        finish.push((finalOutput) => resolve({ ...base, lifecycle: "completed", stopReason: "stop", finalOutput }));
        spec.signal?.addEventListener("abort", () => setTimeout(() =>
          resolve({ ...base, lifecycle: "closed", stopReason: "aborted", finalOutput: "", paused: true }), 5));
      });
      return { result, control };
    },
  };
  const tracker = new SubagentTracker();
  const manager = new SubagentTaskManager({
    tracker, backend, maxConcurrent: 1,
    createBroker: () => new ChildExtensionUIBroker(),
    createPresenter: () => ({ present: async () => ({ kind: "cancelled" }) }),
  });
  const start = (...texts: string[]) => manager.start(texts.map((task) => ({ agent: "explore", task })), {
    agentsFor: () => [agent],
    registry: { resolve: () => undefined, getParentModel: () => ({ provider: "p", id: "m" }) },
    availableModels: [],
    parentActiveToolNames: ["read"],
    toolResolutionOptions: { parentToolSources: new Map(), childExtensionPaths: [] },
    cwd: process.cwd(),
    uiContext: undefined,
  });
  return { manager, sent, specs, finish, control, start };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const user = (text: string) => ({ type: "message_end", message: { role: "user", content: [{ type: "text", text }] } });
const status = (agentStatus: string) => ({ type: "agent_status", agentStatus });

describe("steering a subagent", () => {
  it("sends to a working child and counts a message as read once its session has it", async () => {
    const { manager, sent, specs, finish, start } = setup();
    const [id] = start("a");
    await settle();
    specs[0].onEvent!({ type: "agent_start" });

    expect(await manager.steer(id, "/look left")).toEqual({ kind: "sent" });
    // Not a command for the child's editor.
    expect(sent[0]).toMatch(/^\[Message 1 for task-1, .*\]\n\n\/look left$/);
    expect(manager.unreadCount(id)).toBe(1);
    specs[0].onEvent!(user(sent[0]));
    expect(manager.unreadCount(id)).toBe(0);

    // The same words again are another message; this one comes too late.
    await manager.steer(id, "/look left");
    specs[0].onEvent!(user(sent[0]));
    finish[0]("done");
    const [result] = await manager.wait([id]);
    expect(result).toMatchObject({ finalOutput: "done", failed: false, unreadMessages: ["/look left"] });
    await expect(manager.steer(id, "more")).rejects.toThrow("already ended. Use subagent_continue with task-1");
    await expect(manager.steer("task-9", "more")).rejects.toThrow("Unknown subagent task id");
  });

  it("holds messages for a task in the queue until its child works, and keeps their order", async () => {
    const { manager, sent, specs, finish, start } = setup();
    const [, queued] = start("a", "b");
    await settle();
    expect(await manager.steer(queued, "one")).toEqual({ kind: "held", why: "starting" });
    finish[0]("A");
    await settle();
    expect(await manager.steer(queued, "two")).toEqual({ kind: "held", why: "starting" });
    specs[1].onEvent!(status("idle"));
    await settle();
    expect(sent).toEqual([]);

    specs[1].onEvent!(status("working"));
    await vi.waitFor(() => expect(sent).toHaveLength(2));
    expect(sent.map((text) => text.split("\n\n")[1])).toEqual(["one", "two"]);
  });

  it("does not restart a turn the user stopped, nor type into a dialog", async () => {
    const { manager, sent, specs, start } = setup();
    const [id] = start("a");
    await settle();
    specs[0].onEvent!(status("working"));
    specs[0].onEvent!({ type: "message_end", message: { role: "assistant", content: [], stopReason: "aborted" } });
    expect(await manager.steer(id, "one")).toEqual({ kind: "held", why: "interrupted" });
    specs[0].onEvent!({ type: "agent_start" });
    await vi.waitFor(() => expect(sent).toHaveLength(1));

    specs[0].onEvent!(status("blocked"));
    expect(await manager.steer(id, "two")).toEqual({ kind: "held", why: "blocked" });
    // A message now would undo the pause.
    manager.cancel([id], "pause");
    specs[0].onEvent!(status("working"));
    await expect(manager.steer(id, "three")).rejects.toThrow("being stopped");
    const [result] = await manager.wait([id]);
    expect(sent).toHaveLength(1);
    expect(result).toMatchObject({ cancelledByParent: true, unreadMessages: ["one", "two"] });
  });

  it("tries a message that could not be delivered again", async () => {
    const { manager, sent, specs, control, start } = setup();
    const [id] = start("a");
    await settle();
    specs[0].onEvent!({ type: "agent_start" });
    control.sendMessage.mockRejectedValueOnce(new Error("agent_blocked"));
    expect(await manager.steer(id, "one")).toEqual({ kind: "failed", error: "agent_blocked" });
    specs[0].onEvent!(status("working"));
    await vi.waitFor(() => expect(sent).toHaveLength(1));
  });

  it("sends a message once although a send reports events itself", async () => {
    const queue = new SteeringQueue("task-1");
    queue.observe({ type: "agent_start" });
    const sent: string[] = [];
    const control: SubagentProcessControl = {
      sendMessage: async () => { throw new Error("steer is preferred"); },
      steer: async (text) => {
        queue.observe({ type: "agent_start" });
        void queue.flush(control);
        await settle();
        sent.push(text);
      },
      abort: () => {},
    };
    queue.add("one");
    await queue.flush(control);
    queue.add("two");
    await queue.flush(control);
    expect(sent).toHaveLength(2);
  });

  it("tells the parent what was not read, before the answer", () => {
    const summary = {
      agent: "explore", source: "builtin" as const, task: "", cwd: "", warnings: [], lifecycle: "completed" as const,
      stopReason: "stop", toolCalls: [], finalOutput: "done", usage: emptyUsage(), unreadMessages: ["look\nleft", "x".repeat(300)],
    };
    const single = buildSingleTaskToolResult(summary, false).content[0].text;
    const multi = buildMultiTaskToolResult([summary], { toolCallId: "c" }).content[0].text;
    for (const text of [single, multi]) {
      expect(text).toMatch(/ended before it read[^]*- look left\n- x{200}\.\.\.\n\ndone/);
    }
  });

  it("rejects a message to an RPC child whose run settled, without a stream error", async () => {
    const proc = new FakeRpcChild([{ type: "agent_settled" }], { stayOpen: true });
    const streamError = vi.fn();
    proc.stdin.on("error", streamError);
    let control!: SubagentProcessControl;
    const run = runChild({
      resolvedModel: undefined, resolvedTools: [], resolvedCwd: process.cwd(), agentName: "explore",
      agentPrompt: "", taskText: "go", spawnProcess: (() => proc) as any,
      onProcessReady: (_proc, childControl) => { control = childControl; },
    });
    await vi.waitFor(() => expect(proc.stdin.writable).toBe(false));
    await expect(control.sendMessage("late", "steer")).rejects.toThrow("no longer running");
    await settle();
    expect(streamError).not.toHaveBeenCalled();
    proc.kill();
    await run;
  });
});
