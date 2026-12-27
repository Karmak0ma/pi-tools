/** Exercise the real Pi adapter: manager-only tests cannot catch lost async
 * notifications, missing blocking ids or unregistered failure handling. */
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, expect, it, vi } from "vitest";
import extension from "./index.js";
import * as backends from "./backends.js";
import * as agents from "./agents.js";
import * as resolver from "./resolver.js";
import { emptyUsage } from "./types.js";

describe("subagent continuation tool", () => {
  it("returns usable ids and delivers blocking, async and fallback follow-ups", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "continuation-tool-"));
    const source = path.join(dir, "session.jsonl");
    fs.copyFileSync(new URL("./fixtures/real-pi-session.jsonl", import.meta.url), source);
    const specs: backends.SubagentSpec[] = [];
    vi.spyOn(backends, "createBackend").mockReturnValue({
      async spawn(spec) {
        specs.push(spec);
        return {
          result: Promise.resolve({
            exitCode: 0, lifecycle: "completed", stopReason: "stop",
            finalOutput: `answer ${specs.length}`, usage: emptyUsage(), toolCalls: [], sessionFile: source,
          }),
        };
      },
    });
    vi.spyOn(agents, "discoverAgents").mockReturnValue({
      agents: [{ name: "worker", description: "", source: "builtin", systemPrompt: "", tools: ["read"] }],
      projectAgentsDir: null, userAgentsDir: dir,
    });
    vi.spyOn(resolver, "buildToolResolutionOptions").mockReturnValue({ parentToolSources: new Map(), childExtensionPaths: [] });
    const tools = new Map<string, any>();
    const hooks = new Map<string, any>();
    const sendMessage = vi.fn();
    extension({
      registerTool: (tool: any) => tools.set(tool.name, tool),
      on: (event: string, fn: any) => hooks.set(event, fn),
      registerShortcut: () => {},
      getActiveTools: () => ["read"],
      appendEntry: () => {},
      sendMessage,
    } as any);
    const ctx = {
      cwd: dir, mode: "tui", sessionManager: { getSessionDir: () => dir },
      model: { provider: "test", id: "model" }, modelRegistry: { getAvailable: async () => [] },
    };
    const call = (name: string, params: any, context = ctx) =>
      tools.get(name).execute("test-call", params, undefined, undefined, context);
    try {
      const first = await call("subagent", { tasks: [{ agent: "worker", task: "first" }], async: true });
      const [firstId] = first.details.taskIds;
      await vi.waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
      const second = await call("subagent_continue", { taskId: firstId, task: "second" });
      const [secondId] = second.details.taskIds;
      expect(secondId).not.toBe(firstId);
      expect(second.content[0].text).toContain(secondId);
      expect(second.content[0].text).toContain("answer 2");
      expect(specs[1].continueFrom).toEqual({ sessionFile: source, bytes: fs.statSync(source).size });

      const third = await call("subagent_continue", { taskId: secondId, task: "third", async: true });
      expect(third.details.background).toBe(true);
      await vi.waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(2));
      // The background notification must identify this request, not its
      // ancestor; the parent needs that id for its next follow-up.
      expect(sendMessage.mock.calls[1][0].details.taskIds).toEqual(third.details.taskIds);
      expect(sendMessage.mock.calls[1][0].content).toContain("answer 3");
      expect(sendMessage.mock.calls[1][1]).toEqual({ triggerTurn: true, deliverAs: "steer" });

      const fourth = await call("subagent_continue", {
        taskId: third.details.taskIds[0], task: "fourth", async: true,
      }, { ...ctx, mode: "rpc" });
      expect(fourth.details.background).not.toBe(true);
      expect(fourth.content[0].text).toContain("tasks ran blocking");
      expect(fourth.content[0].text).toContain("answer 4");
      expect(sendMessage).toHaveBeenCalledTimes(2);

      const failed = await call("subagent_continue", { taskId: "unknown", task: "no" });
      expect(failed.details.overallFailed).toBe(true);
      expect(await hooks.get("tool_result")({ toolName: "subagent_continue", details: failed.details })).toEqual({ isError: true });
      expect(specs).toHaveLength(4);
    } finally {
      await hooks.get("session_shutdown")({}, ctx);
      vi.restoreAllMocks();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("continues tasks after a restart and reports background work that the exit killed", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "continuation-restart-"));
    const source = path.join(dir, "session.jsonl");
    fs.copyFileSync(new URL("./fixtures/real-pi-session.jsonl", import.meta.url), source);
    const specs: backends.SubagentSpec[] = [];
    vi.spyOn(backends, "createBackend").mockReturnValue({
      async spawn(spec) {
        specs.push(spec);
        const ended = { exitCode: 0, usage: emptyUsage(), toolCalls: [], sessionFile: source };
        const killed = new Promise<any>((resolve) => spec.signal?.addEventListener("abort", () =>
          resolve({ ...ended, lifecycle: "closed", stopReason: "aborted", finalOutput: "" })));
        const answered = { ...ended, lifecycle: "completed" as const, stopReason: "stop", finalOutput: `did ${spec.taskText}` };
        return { result: spec.taskText === "endless" ? killed : Promise.resolve(answered) };
      },
    });
    vi.spyOn(agents, "discoverAgents").mockReturnValue({
      agents: [{ name: "worker", description: "", source: "builtin", systemPrompt: "", tools: ["read"] }],
      projectAgentsDir: null, userAgentsDir: dir,
    });
    vi.spyOn(resolver, "buildToolResolutionOptions").mockReturnValue({ parentToolSources: new Map(), childExtensionPaths: [] });
    // Through JSON, as the session file does it.
    const entries: string[] = [];
    const sendMessage = vi.fn();
    const ctx = {
      cwd: dir, mode: "tui",
      sessionManager: { getSessionDir: () => dir, getEntries: () => entries.map((entry) => JSON.parse(entry)) },
      model: { provider: "test", id: "model" }, modelRegistry: { getAvailable: async () => [] },
    };
    const open = () => {
      const tools = new Map<string, any>();
      const hooks = new Map<string, any>();
      extension({
        registerTool: (tool: any) => tools.set(tool.name, tool),
        on: (event: string, fn: any) => hooks.set(event, fn),
        registerShortcut: () => {},
        getActiveTools: () => ["read"],
        appendEntry: (customType: string, data: unknown) => entries.push(JSON.stringify({ type: "custom", customType, data })),
        sendMessage,
      } as any);
      hooks.get("session_start")({}, ctx);
      return {
        close: () => hooks.get("session_shutdown")({}, ctx),
        call: async (name: string, params: any) => (await tools.get(name).execute("call", params, undefined, undefined, ctx)),
      };
    };
    try {
      const before = open();
      await before.call("subagent", { tasks: [{ agent: "worker", task: "one" }] });
      await before.call("subagent_continue", { taskId: "task-1", task: "two" });
      await before.call("subagent", { tasks: [{ agent: "worker", task: "endless" }], async: true });
      await vi.waitFor(() => expect(specs).toHaveLength(3));
      await before.close();
      expect(sendMessage).toHaveBeenCalledTimes(1);
      expect(sendMessage.mock.calls[0][0].content).toContain("task-3");
      expect(sendMessage.mock.calls[0][1]).toEqual({ triggerTurn: false });

      const after = open();
      expect((await after.call("subagent_status", {})).content[0].text).toMatch(/task-1.*completed[^]*task-2.*completed[^]*task-3.*aborted/);
      expect((await after.call("subagent_wait", { ids: ["task-2"] })).content[0].text).toContain("did two");
      // The conversation still has one line: only its latest task goes on.
      expect((await after.call("subagent_continue", { taskId: "task-1", task: "no" })).content[0].text).toContain("task-2");
      const next = await after.call("subagent_continue", { taskId: "task-2", task: "three" });
      expect(next.details.taskIds).toEqual(["task-4"]);
      // The position must survive the session file, or later input leaks in.
      const history = { sessionFile: source, bytes: fs.statSync(source).size };
      expect(specs[3].continueFrom).toEqual(history);
      await after.call("subagent_continue", { taskId: "task-3", task: "four" });
      expect(specs[4].continueFrom).toEqual(history);

      // What was restored is not saved again.
      await after.close();
      expect(entries).toHaveLength(5);
      const third = open();
      expect((await third.call("subagent_continue", { taskId: "task-2", task: "no" })).content[0].text).toContain("task-4");
      await third.close();
    } finally {
      vi.restoreAllMocks();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
