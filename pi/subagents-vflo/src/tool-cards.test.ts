/** The cards of the tools that only look at tasks or tell them something. */
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { expect, it, vi } from "vitest";
import * as agents from "./agents.js";
import * as backends from "./backends.js";
import extension from "./index.js";
import type { RenderTheme } from "./render.js";
import * as resolver from "./resolver.js";
import type { ChildRunResult } from "./runner.js";
import { emptyUsage } from "./types.js";

const theme: RenderTheme = {
  fg: (_color, text) => text,
  bg: (_color, text) => text,
  bold: (text) => text,
  getBgAnsi: () => "",
};

it("draws status, steer, cancel and an early wait as snapshots of their tasks", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "tool-cards-"));
  vi.spyOn(backends, "createBackend").mockReturnValue({
    async spawn(spec) {
      const base = { exitCode: 0, usage: emptyUsage(), toolCalls: [] };
      const result = spec.taskText === "quick"
        ? Promise.resolve({ ...base, lifecycle: "completed" as const, stopReason: "stop", finalOutput: "SECRET ANSWER" })
        : new Promise<ChildRunResult>((resolve) => {
          spec.signal?.addEventListener("abort", () => setTimeout(() =>
            resolve({ ...base, lifecycle: "closed", stopReason: "aborted", finalOutput: "", paused: true }), 5));
        });
      return { result, control: { sendMessage: async () => {}, abort: () => {} } };
    },
  });
  vi.spyOn(agents, "discoverAgents").mockReturnValue({
    agents: [{ name: "worker", description: "", source: "builtin", systemPrompt: "", tools: ["read"] }],
    projectAgentsDir: null, userAgentsDir: dir,
  });
  vi.spyOn(resolver, "buildToolResolutionOptions").mockReturnValue({ parentToolSources: new Map(), childExtensionPaths: [] });
  const tools = new Map<string, any>();
  const hooks = new Map<string, any>();
  extension({
    registerTool: (tool: any) => tools.set(tool.name, tool),
    on: (event: string, fn: any) => hooks.set(event, fn),
    registerShortcut: () => {}, getActiveTools: () => ["read"], appendEntry: () => {}, sendMessage: () => {},
  } as any);
  const ctx = {
    cwd: dir, mode: "tui", sessionManager: { getSessionDir: () => dir },
    model: { provider: "test", id: "model" }, modelRegistry: { getAvailable: async () => [] },
  };
  const run = (name: string, params: any) => tools.get(name).execute("call", params, undefined, undefined, ctx);
  const draw = (name: string, params: any, result: any, expanded = false) => {
    const slot = { executionStarted: true, expanded };
    const tool = tools.get(name);
    // Every tool draws its own background, as Pi would otherwise put a box around it.
    expect(tool.renderShell).toBe("self");
    // Through JSON, as the session file does it.
    const stored = JSON.parse(JSON.stringify(result));
    return [tool.renderCall(params, theme, slot), tool.renderResult(stored, { expanded }, theme, slot)]
      .flatMap((part) => part.render(120)).map((line: string) => line.trimEnd()).join("\n");
  };
  const show = async (name: string, params: any) => draw(name, params, await run(name, params));
  try {
    expect(await show("subagent_status", {})).toContain("No subagent tasks in this session.");
    expect(await show("subagent_wait", {})).toContain("No background subagent results are pending.");

    await run("subagent", { tasks: [{ agent: "worker", task: "quick" }] });
    await run("subagent", { tasks: [{ agent: "worker", task: "x".repeat(5000) }], async: true });
    await vi.waitFor(async () =>
      expect((await run("subagent_status", { ids: ["task-2"] })).content[0].text).toContain("running"));

    const early = await show("subagent_wait", { ids: ["task-2"], timeoutSeconds: 0.01 });
    expect(early).toMatch(/● RUN +worker task-2/);
    expect(early).toContain("still running (not cancelled)");

    const message = `look left\n${"y".repeat(400)}`;
    const steered = await run("subagent_steer", { taskId: "task-2", message });
    const short = draw("subagent_steer", { taskId: "task-2", message }, steered);
    expect(short).toMatch(/Message to task-2\n +→ look left\n +yyy/);
    expect(short).toContain("Kept for task-2, which gets it soon after it starts.");
    expect(short.match(/y/g)!.length).toBeLessThan(310);
    expect(draw("subagent_steer", { taskId: "task-2", message }, steered, true).match(/y/g)!.length).toBeGreaterThanOrEqual(400);

    const status = await run("subagent_status", { ids: ["task-1", "task-2", "task-9"] });
    const card = draw("subagent_status", { ids: ["task-1", "task-2", "task-9"] }, status);
    expect(card).toContain("Status of task-1, task-2, task-9");
    expect(card).toContain("2 TASKS · 1 done · 1 running");
    expect(card).toMatch(/DONE +worker task-1/);
    expect(card).toContain("! 1 message(s) not read yet");
    expect(card).toContain("Unknown task ids");
    // Pi stores the details of every call.
    expect(JSON.stringify(status.details)).not.toContain("SECRET ANSWER");
    expect(JSON.stringify(status.details).length).toBeLessThan(2500);

    const params = { ids: ["task-1", "task-2"] };
    const cancelled = await run("subagent_cancel", params);
    const before = draw("subagent_cancel", params, cancelled);
    expect(before).toContain("Pause task-1, task-2");
    expect(before).toContain("! already finished");
    expect(before).toContain("! pause requested");
    await run("subagent_wait", { ids: ["task-2"] });
    expect(draw("subagent_cancel", params, cancelled)).toBe(before);
    expect(await show("subagent_status", { ids: ["task-2"] })).toContain("STOP");

    await expect(run("subagent_steer", { taskId: "task-2", message: "more" })).rejects.toThrow("already ended");
  } finally {
    await hooks.get("session_shutdown")({}, ctx);
    vi.restoreAllMocks();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
