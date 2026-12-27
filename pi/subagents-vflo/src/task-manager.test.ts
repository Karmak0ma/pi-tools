/**
 * Task manager contract: the properties that make tasks independent of the
 * tool call that started them. A fake backend stands in for real children;
 * each spawned child stays running until the test finishes it or its task
 * signal aborts it (the same contract both real backends follow).
 */
import { describe, expect, it, vi } from "vitest";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { SubagentBackend, SubagentHandle, SubagentSpec } from "./backends.js";
import { ChildExtensionUIBroker } from "./extension-ui-broker.js";
import type { ChildRunResult } from "./runner.js";
import { SubagentTaskManager, type TaskChange, type TaskStartContext } from "./task-manager.js";
import { SubagentTracker } from "./tracker.js";
import { type AgentConfig, type CancelMode, cancelModeOf, emptyUsage } from "./types.js";

interface FakeChild {
  spec: SubagentSpec;
  finish(output: string, sessionFile?: string, sessionBytes?: number): void;
}

function fakeBackend(live = false) {
  const children: FakeChild[] = [];
  const resume = vi.fn(async (spec: SubagentSpec): Promise<SubagentHandle> => backend.spawn(spec));
  const backend: SubagentBackend = {
    async spawn(spec) {
      let resolveResult!: (result: ChildRunResult) => void;
      const result = new Promise<ChildRunResult>((resolve) => (resolveResult = resolve));
      const base = { exitCode: 0, usage: emptyUsage(), toolCalls: [] };
      spec.signal?.addEventListener("abort", () =>
        resolveResult({ ...base, lifecycle: "closed", finalOutput: "", stopReason: "aborted" }),
      );
      children.push({
        spec,
        finish: (output, sessionFile, sessionBytes) => resolveResult({
          ...base,
          lifecycle: "completed",
          finalOutput: output,
          stopReason: "stop",
          sessionFile,
          sessionBytes,
        }),
      });
      return { result, control: { sendMessage: async () => {}, abort: () => {} }, resume: live ? resume : undefined };
    },
  };
  return { backend, children, resume };
}

const agent: AgentConfig = { name: "explore", description: "", tools: ["read"], systemPrompt: "", source: "builtin" };

function context(): TaskStartContext {
  return {
    agentsFor: () => [agent],
    registry: { resolve: () => undefined, getParentModel: () => ({ provider: "p", id: "m" }) },
    availableModels: [],
    parentActiveToolNames: ["read"],
    toolResolutionOptions: { parentToolSources: new Map(), childExtensionPaths: [] },
    cwd: process.cwd(),
    uiContext: undefined,
  };
}

function setup(maxConcurrent = 2, live = false) {
  const tracker = new SubagentTracker();
  const { backend, children, resume } = fakeBackend(live);
  const manager = new SubagentTaskManager({
    tracker,
    backend,
    maxConcurrent,
    createBroker: () => new ChildExtensionUIBroker(),
    createPresenter: () => ({ present: async () => ({ kind: "cancelled" }) }),
  });
  return { tracker, manager, children, resume };
}

/** Let queued microtasks (slot hand-off, spawn) run. */
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

const task = (text: string) => ({ agent: "explore", task: text });

describe("SubagentTaskManager", () => {
  it("limits live children across separate start() calls, in FIFO order", async () => {
    const { manager, children } = setup(2);
    const first = manager.start([task("a"), task("b")], context());
    const second = manager.start([task("c")], context());
    await settle();

    // A per-call limit would have started "c" too.
    expect(children.map((c) => c.spec.taskText)).toEqual(["a", "b"]);

    children[0].finish("A");
    await settle();
    expect(children.map((c) => c.spec.taskText)).toEqual(["a", "b", "c"]);

    children[1].finish("B");
    children[2].finish("C");
    const results = await manager.wait([...second, ...first]);
    expect(results.map((r) => r.finalOutput)).toEqual(["C", "A", "B"]);
    expect(results.every((r) => !r.failed)).toBe(true);
  });

  it("cancels a queued task before it spawns and a running task through its own signal", async () => {
    const { manager, tracker, children } = setup(1);
    const [running, queued] = manager.start([task("a"), task("b")], context());
    await settle();

    manager.cancel([queued]);
    // The queued task closes at once, without waiting for a free slot.
    await settle();
    expect(tracker.get(queued)?.status).toBe("aborted");
    manager.cancel([running]);
    const [runningResult, queuedResult] = await manager.wait([running, queued]);

    expect(children.map((c) => c.spec.taskText)).toEqual(["a"]);
    expect(runningResult).toMatchObject({
      failed: true,
      lifecycle: "closed",
      stopReason: "aborted",
      errorMessage: "Cancelled by the parent",
      cancelledByParent: true,
    });
    expect(queuedResult).toMatchObject({
      failed: true,
      lifecycle: "closed",
      errorMessage: "Cancelled by the parent",
      cancelledByParent: true,
    });
  });

  it("keeps running after the starter stops listening and notifies every observer", async () => {
    const { manager, tracker, children } = setup();
    const changes: TaskChange[] = [];
    manager.onChange((change) => changes.push(change));
    // A caller that subscribes and leaves (like a tool call that returned).
    const unsubscribe = manager.onChange(() => {});
    const [id] = manager.start([task("a")], context());
    unsubscribe();
    await settle();

    children[0].spec.onEvent?.({ type: "agent_start" });
    children[0].finish("done");
    const [result] = await manager.wait([id]);

    expect(result.finalOutput).toBe("done");
    expect(tracker.get(id)?.status).toBe("completed");
    expect(changes.some((c) => c.taskId === id && c.urgency === "immediate")).toBe(true);
  });

  it("fails an unknown agent on its own without affecting the rest of the batch", async () => {
    const { manager, children } = setup();
    const ids = manager.start([{ agent: "nope", task: "x" }, task("a")], context());
    await settle();
    children[0].finish("A");

    const [unknown, known] = await manager.wait(ids);
    expect(unknown.failed).toBe(true);
    expect(unknown.errorMessage).toContain('Agent "nope" not found');
    expect(known.finalOutput).toBe("A");
  });

  // Regression: a parent in one git worktree delegating with `cwd` set to
  // another worktree read the agent file of its own folder, so a fixed agent
  // file in the task's worktree had no effect.
  it("looks up the agent in the task's cwd, not the parent's", async () => {
    const { manager, children } = setup();
    const taskDir = fs.mkdtempSync(path.join(os.tmpdir(), "subagent-task-cwd-"));
    const fromTaskDir: AgentConfig = { ...agent, tools: ["read", "bash"] };
    try {
      const ctx = { ...context(), agentsFor: (cwd: string) => (cwd === taskDir ? [fromTaskDir] : [agent]) };
      const [id] = manager.start([{ ...task("a"), cwd: taskDir }], ctx);
      await settle();
      expect(children[0].spec.resolvedTools).toEqual(["read", "bash"]);
      children[0].finish("A");
      await manager.wait([id]);
    } finally {
      fs.rmSync(taskDir, { recursive: true, force: true });
    }
  });

  // A follow-up must inherit the child's resolved configuration and frozen
  // history, not re-resolve current parent settings or overwrite old results.
  it("continues completed context with independent ids and exclusive conversation ownership", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "continuation-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    const history = fs.readFileSync(new URL("./fixtures/real-pi-session.jsonl", import.meta.url), "utf8");
    fs.writeFileSync(sessionFile, history);
    const { manager, children, tracker, resume } = setup(1, true);
    try {
      const [first] = manager.start([task("first")], context());
      expect(() => manager.continue(first, "too early", undefined)).toThrow(/completed/i);
      await settle();
      // The pane may append again before the completion promise reaches the
      // manager. Only the monitor's completed-entry prefix belongs to first.
      fs.appendFileSync(sessionFile, "later user activity\n");
      children[0].finish("original", sessionFile, Buffer.byteLength(history));
      // Cancellation after the authoritative completion must not erase its
      // saved context while still returning a successful task to the caller.
      manager.cancel([first]);
      expect((await manager.wait([first]))[0].lifecycle).toBe("completed");
      const second = manager.continue(first, "follow-up", undefined);
      expect(second).not.toBe(first);
      expect(() => manager.continue(first, "overlap", undefined)).toThrow(/busy/i);
      await settle();
      expect(children[1].spec).toMatchObject({
        agentName: children[0].spec.agentName,
        resolvedModel: children[0].spec.resolvedModel,
        resolvedTools: children[0].spec.resolvedTools,
        resolvedCwd: children[0].spec.resolvedCwd,
        taskText: "follow-up",
      });
      // The adapter must pass fresh request callbacks to the backend's live
      // capability. Calling spawn instead would silently open a second pane.
      expect(resume).toHaveBeenCalledOnce();
      expect(children[1].spec.signal).not.toBe(children[0].spec.signal);
      expect(children[1].spec.continueFrom).toEqual({ sessionFile, bytes: Buffer.byteLength(history) });
      // A second copy of each transcript once filled the disk.
      expect(fs.readdirSync(path.dirname(sessionFile)).filter((name) => name.endsWith(".continuation"))).toEqual([]);
      children[1].finish("follow-up result", sessionFile);
      const [oldResult, newResult] = await manager.wait([first, second]);
      expect([oldResult.finalOutput, newResult.finalOutput]).toEqual(["original", "follow-up result"]);
      // Use the newest successful id: silently using an ancestor loses the
      // follow-up exchange and would look like a context-preserving resume.
      expect(() => manager.continue(first, "stale", undefined)).toThrow(/latest/i);
      const third = manager.continue(second, "cancel me", undefined);
      manager.cancel([third]);
      expect((await manager.wait([third]))[0].cancelledByParent).toBe(true);
      const retry = manager.continue(second, "retry", undefined);
      manager.cancel([retry]);
      await manager.wait([retry]);
      // Hold reset after its kill pass. New work here would escape cleanup
      // and keep running after the manager drops its tracking records.
      let releaseReset!: () => void;
      const resetGate = new Promise<void>((resolve) => { releaseReset = resolve; });
      const killAll = tracker.killAll.bind(tracker);
      tracker.killAll = async () => { await killAll(); await resetGate; };
      const resetting = manager.resetSession();
      try {
        await settle();
        expect(manager.resetSession()).toBe(resetting);
        expect(() => manager.continue(second, "during reset", undefined)).toThrow(/reset/i);
        expect(() => manager.start([task("during reset")], context())).toThrow(/reset/i);
      } finally {
        releaseReset();
        await resetting;
        tracker.killAll = killAll;
      }
      expect(() => manager.continue(second, "old session", undefined)).toThrow(/unknown/i);
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("resetSession aborts queued tasks and drops all state", async () => {
    const { manager, tracker, children } = setup(1);
    const ids = manager.start([task("a"), task("b")], context());
    await settle();

    await manager.resetSession();
    expect(tracker.instances.size).toBe(0);
    await expect(manager.wait(ids)).rejects.toThrow(/Unknown subagent task id/);
    await settle();
    expect(children.map((c) => c.spec.taskText)).toEqual(["a"]);
  });

  /** Backend whose cancel takes a while, like closing a pane tree. */
  function slowCancelBackend(terminationError?: string, sessionFile?: string) {
    let terminated = false;
    const backend: SubagentBackend = {
      async spawn(spec) {
        const result = new Promise<ChildRunResult>((resolve) => {
          spec.signal?.addEventListener("abort", () => setTimeout(() => {
            terminated = true;
            resolve({ exitCode: 0, usage: emptyUsage(), toolCalls: [], lifecycle: "closed", finalOutput: "", stopReason: "aborted", terminationError, sessionFile });
          }, 30));
        });
        return { result, control: { sendMessage: async () => {}, abort: () => {} } };
      },
    };
    return { backend, isTerminated: () => terminated };
  }

  function managerWith(backend: SubagentBackend) {
    const tracker = new SubagentTracker();
    const manager = new SubagentTaskManager({
      tracker,
      backend,
      maxConcurrent: 2,
      createBroker: () => new ChildExtensionUIBroker(),
      createPresenter: () => ({ present: async () => ({ kind: "cancelled" }) }),
    });
    return { tracker, manager };
  }

  it("resetSession waits until running children are confirmed terminated", async () => {
    const { backend, isTerminated } = slowCancelBackend();
    const { manager } = managerWith(backend);
    manager.start([task("a")], context());
    await settle();

    await manager.resetSession();

    // Shutdown returning early would let the process exit with children alive.
    expect(isTerminated()).toBe(true);
  });

  it("reports a failed termination instead of a clean cancel", async () => {
    const { backend } = slowCancelBackend("Could not confirm termination of pane(s): p1 (pane still exists)");
    const { manager } = managerWith(backend);
    const [id] = manager.start([task("a")], context());
    await settle();

    manager.cancel([id]);
    const [summary] = await manager.wait([id]);

    expect(summary.errorMessage).toContain("termination FAILED");
    expect(summary.errorMessage).toContain("p1");
  });

  it("does not offer to continue a kill whose termination failed", async () => {
    // The old child may still be running: a second child on the same
    // history would race it on the same files.
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kill-failed-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    fs.writeFileSync(sessionFile, "history\n");
    const { backend } = slowCancelBackend("Could not confirm termination of pane(s): p1 (pane still exists)", sessionFile);
    const { manager } = managerWith(backend);
    try {
      const [id] = manager.start([task("a")], context());
      await settle();
      manager.cancel([id], "kill");
      await manager.wait([id]);

      expect(() => manager.continue(id, "go on", undefined)).toThrow(/must be completed, paused or killed/);
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  /** Backend whose child ends by itself with a failed turn (provider limit). */
  function failingBackend(sessionFile: string | undefined) {
    const specs: SubagentSpec[] = [];
    const closes: string[] = [];
    const backend: SubagentBackend = {
      async spawn(spec) {
        specs.push(spec);
        // Only the first child fails; a continuation completes.
        const failing = specs.length === 1;
        return {
          result: Promise.resolve<ChildRunResult>({
            exitCode: 0,
            usage: emptyUsage(),
            toolCalls: [],
            finalOutput: "",
            sessionFile,
            lifecycle: failing ? "failed" : "completed",
            stopReason: failing ? "error" : "stop",
            errorMessage: failing ? "Subagent turn failed: 429 rate_limit_error" : undefined,
          }),
          control: { sendMessage: async () => {}, abort: () => {} },
          close: async () => { closes.push(spec.taskText); return undefined; },
        };
      },
    };
    return { backend, specs, closes };
  }

  it("an errored task (provider rate limit) can be continued from its saved history", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "error-continue-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    fs.writeFileSync(sessionFile, '{"entry":1}\n{"entry":');
    const { backend, specs } = failingBackend(sessionFile);
    const { manager, tracker } = managerWith(backend);
    try {
      const [id] = manager.start([task("long job")], context());
      const [summary] = await manager.wait([id]);
      expect(summary.errorMessage).toContain("429");
      expect(tracker.get(id)?.status).toBe("error");

      manager.continue(id, "go on", undefined);
      await settle();
      expect(specs[1]!.continueFrom).toEqual({ sessionFile, bytes: Buffer.byteLength('{"entry":1}\n') });
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an errored task that was then killed can still be continued", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "error-kill-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    fs.writeFileSync(sessionFile, '{"entry":1}\n');
    const { backend, closes } = failingBackend(sessionFile);
    const { manager } = managerWith(backend);
    try {
      const [id] = manager.start([task("long job")], context());
      await manager.wait([id]);

      expect(await manager.closeIdle(id)).toEqual({ kind: "closed" });
      expect(closes).toHaveLength(1);
      expect(() => manager.continue(id, "go on", undefined)).not.toThrow();
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an errored task without saved history says so", async () => {
    const { backend } = failingBackend(undefined);
    const { manager } = managerWith(backend);
    const [id] = manager.start([task("long job")], context());
    await manager.wait([id]);

    expect(() => manager.continue(id, "go on", undefined)).toThrow(/ended in error and its history was not saved/);
    await manager.resetSession();
  });

  /**
   * Backend that records how each child was stopped. A pause resolves like
   * the real backends: a paused result with the child's history file.
   */
  function modeRecordingBackend(sessionFile: string) {
    const modes: CancelMode[] = [];
    const controlAborts: Array<CancelMode | undefined> = [];
    const closes: string[] = [];
    const specs: SubagentSpec[] = [];
    const backend: SubagentBackend = {
      async spawn(spec) {
        specs.push(spec);
        const result = new Promise<ChildRunResult>((resolve) => {
          spec.signal?.addEventListener("abort", () => {
            const mode = cancelModeOf(spec.signal);
            modes.push(mode);
            const base = { exitCode: 0, usage: emptyUsage(), toolCalls: [], finalOutput: "", stopReason: "aborted" };
            resolve(mode === "pause"
              ? { ...base, lifecycle: "closed", paused: true, sessionFile, sessionBytes: fs.statSync(sessionFile).size }
              // Like the real backends, a kill still reports the history file.
              : { ...base, lifecycle: "closed", sessionFile });
          });
        });
        return {
          result,
          control: { sendMessage: async () => {}, abort: (mode?: CancelMode) => { controlAborts.push(mode); } },
          close: async () => { closes.push(spec.taskText); return undefined; },
        };
      },
    };
    return { backend, modes, controlAborts, closes, specs };
  }

  it("a killed task can be continued from its history, cut at the last complete line", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kill-continue-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    // The kill landed while the child was writing its last entry.
    fs.writeFileSync(sessionFile, '{"entry":1}\n{"entry":2}\n{"entry":');
    const { backend, modes, specs } = modeRecordingBackend(sessionFile);
    const { manager } = managerWith(backend);
    try {
      const [id] = manager.start([task("long job")], context());
      await settle();

      manager.cancel([id], "kill");
      const [summary] = await manager.wait([id]);

      expect(modes).toEqual(["kill"]);
      expect(summary).toMatchObject({ cancelledByParent: true, lifecycle: "closed" });
      expect(summary.pausedByParent).toBeFalsy();
      // The parent model must learn that it can resume, and what is lost.
      expect(summary.errorMessage).toContain("killed");
      expect(summary.errorMessage).toContain(`subagent_continue({ taskId: "${id}"`);

      manager.continue(id, "go on", undefined);
      await settle();
      // A broken last JSONL line would break the replay of the history.
      expect(specs[1]?.continueFrom).toEqual({ sessionFile, bytes: Buffer.byteLength('{"entry":1}\n{"entry":2}\n') });
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("cancel pauses by default; a paused task keeps its history and can be continued", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pause-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    fs.writeFileSync(sessionFile, "history up to the interrupted turn\n");
    const { backend, modes } = modeRecordingBackend(sessionFile);
    const { manager } = managerWith(backend);
    try {
      const [id] = manager.start([task("long job")], context());
      await settle();

      manager.cancel([id]);
      const [summary] = await manager.wait([id]);

      expect(modes).toEqual(["pause"]);
      expect(summary).toMatchObject({ cancelledByParent: true, pausedByParent: true, lifecycle: "closed" });
      // The parent model must learn how to resume instead of redoing the work.
      expect(summary.errorMessage).toContain(`subagent_continue({ taskId: "${id}"`);
      const next = manager.continue(id, "go on", undefined);
      expect(next).not.toBe(id);
      // Session cleanup always kills, never pauses.
      await settle();
      await manager.resetSession();
      expect(modes).toEqual(["pause", "kill"]);
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("a kill for a task that is still pausing escalates through its control", async () => {
    // This backend never settles on abort: the pause is "in progress".
    const controlAborts: Array<CancelMode | undefined> = [];
    const backend: SubagentBackend = {
      async spawn() {
        return {
          result: new Promise<ChildRunResult>(() => {}),
          control: { sendMessage: async () => {}, abort: (mode?: CancelMode) => { controlAborts.push(mode); } },
        };
      },
    };
    const { manager } = managerWith(backend);
    const [id] = manager.start([task("a")], context());
    await settle();

    manager.cancel([id]);
    manager.cancel([id]); // a repeated pause is a no-op
    manager.cancel([id], "kill");

    expect(controlAborts).toEqual(["kill"]);
  });

  it("closeIdle kills a settled task's open child, but never under a running follow-up", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "close-idle-test-"));
    const sessionFile = path.join(dir, "session.jsonl");
    fs.writeFileSync(sessionFile, "history\n");
    const { backend, closes } = modeRecordingBackend(sessionFile);
    const { manager } = managerWith(backend);
    try {
      const [id] = manager.start([task("first")], context());
      await settle();
      expect(await manager.closeIdle(id)).toEqual({ kind: "nothing" }); // still running
      manager.cancel([id]);
      await manager.wait([id]);

      const follow = manager.continue(id, "follow-up", undefined);
      await settle();
      // The follow-up shares the conversation's pane: closing it would kill
      // the running request behind the manager's back.
      expect(await manager.closeIdle(id)).toEqual({ kind: "busy", activeTaskId: follow });
      expect(closes).toEqual([]);

      manager.cancel([follow]);
      await manager.wait([follow]);
      expect(await manager.closeIdle(follow)).toEqual({ kind: "closed" });
      expect(closes).toEqual(["follow-up"]);
    } finally {
      await manager.resetSession();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
