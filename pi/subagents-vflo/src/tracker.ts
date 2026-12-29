/**
 * Runtime tracker for subagent instances.
 *
 * Keeps full child JSON events in memory only for the current session.
 * Never persists raw events into tool-result details.
 */

import type { ChildProcess } from "node:child_process";
import type { ActiveChildToolCall } from "./rpc-extension-ui.js";
import {
  type AgentSource,
  type CancelMode,
  type LiveTaskSummary,
  type TaskStatus,
  type TaskUsage,
  type ThinkingLevel,
  emptyUsage,
} from "./types.js";

export type ChildMessageDelivery = "prompt" | "steer";

export interface SubagentProcessControl {
  sendMessage(message: string, delivery: ChildMessageDelivery): Promise<void>;
  /**
   * Like sendMessage with "steer", but a failure leaves the task as it was.
   * Only for backends whose sendMessage fails the task then (Herdr).
   */
  steer?(message: string): Promise<void>;
  /**
   * Stop the running request. Without a mode this means kill: callers that
   * do not choose (session cleanup) must stop everything. A kill after a
   * pause that is still in progress escalates that pause.
   */
  abort(mode?: CancelMode): void;
}

// ─── Subagent Tracker ────────────────────────────────────────────────────────

/**
 * Kill one live RPC child process and report completion via `done`.
 *
 * Abort flows through control (which cancels pending dialogs first); a child
 * without control is signalled directly. SIGTERM escalates to SIGKILL after
 * 5s so shutdown always terminates, and `done` fires exactly once.
 * Session cleanup always kills (see CancelMode): nothing may keep running
 * after its parent session ends.
 */
function killChildProcess(proc: ChildProcess, control: SubagentProcessControl | undefined, done: () => void): void {
  let exited = false;
  let resolved = false;
  const doneOnce = () => {
    if (resolved) return;
    resolved = true;
    done();
  };
  const onExit = () => {
    exited = true;
    doneOnce();
  };
  proc.once("close", onExit);
  proc.once("error", onExit);

  control?.abort("kill");
  if (!control) proc.kill("SIGTERM");
  setTimeout(() => {
    if (!exited) {
      proc.kill("SIGKILL");
      // Give SIGKILL a moment to land, then resolve regardless
      setTimeout(doneOnce, 500);
    }
  }, 5000);
}

// ─── Runtime Instance ────────────────────────────────────────────────────────

export interface RuntimeSubagentInstance {
  id: string;
  batchId: number;
  agent: string;
  source: AgentSource;
  task: string;
  cwd: string;
  model?: string;
  /** Context-window capacity for the resolved model, used by the live inspector header. */
  contextWindow?: number;
  thinking?: ThinkingLevel;
  tools: string[];
  warnings: string[];
  events: any[];
  stderr: string;
  status: TaskStatus;
  summary: LiveTaskSummary;
  process?: ChildProcess;
  control?: SubagentProcessControl;
  /** Runtime-only context for the child dialog broker; never persisted. */
  activeToolCalls: Map<string, ActiveChildToolCall>;
  /** Number of blocking extension dialogs queued or being presented. */
  pendingUIRequestCount: number;
}

// ─── Subagent Tracker ────────────────────────────────────────────────────────

export class SubagentTracker {
  instances: Map<string, RuntimeSubagentInstance> = new Map();
  private _batchCounter = 0;

  /** Get the next batch ID for a new execution invocation. */
  nextBatchId(): number {
    return ++this._batchCounter;
  }

  /** Get the current (latest) batch ID. */
  get currentBatchId(): number {
    return this._batchCounter;
  }

  add(instance: RuntimeSubagentInstance): void {
    this.instances.set(instance.id, instance);
  }

  get(id: string): RuntimeSubagentInstance | undefined {
    return this.instances.get(id);
  }

  getOrdered(): RuntimeSubagentInstance[] {
    return Array.from(this.instances.values());
  }

  getRunning(): RuntimeSubagentInstance[] {
    return this.getOrdered().filter((i) => i.status === "running");
  }

  clear(): void {
    this.instances.clear();
    this._batchCounter = 0;
  }

  killAll(): Promise<void> {
    // Shut down every live child during session cleanup, including children
    // that are between an agent-settled event and their RPC process close.
    // RPC children are killed only while their process is live. Herdr controls
    // stop a still-running request (closing its pane tree); a request that
    // already completed ignores abort, so idle reusable panes stay open.
    const liveInstances = Array.from(this.instances.values()).filter(
      (i) => (i.process ? i.process.exitCode === null : !!i.control),
    );
    if (liveInstances.length === 0) return Promise.resolve();

    return new Promise<void>((resolve) => {
      let remaining = liveInstances.length;
      const done = () => { if (--remaining <= 0) resolve(); };

      for (const instance of liveInstances) {
        const proc = instance.process;
        if (!proc) {
          // Pane-hosted child (Herdr): abort starts pane-tree termination.
          // Not awaited here; the task manager awaits the task results.
          instance.control?.abort("kill");
          done();
          continue;
        }
        killChildProcess(proc, instance.control, done);
      }
    });
  }

  /**
   * Update instance status and synchronize its summary.
   */
  updateStatus(id: string, status: TaskStatus, extra?: Partial<LiveTaskSummary>): void {
    const instance = this.instances.get(id);
    if (!instance) return;
    setInstanceStatus(instance, status, extra);
  }
}

/**
 * Set an instance's status and keep the summary copy in sync.
 *
 * `status` is stored twice (instance and summary) because the summary is
 * the snapshot sent to the tool row. Every status write goes through here so
 * the two copies cannot drift apart.
 */
export function setInstanceStatus(
  instance: RuntimeSubagentInstance,
  status: TaskStatus,
  extra?: Partial<LiveTaskSummary>,
): void {
  instance.status = status;
  instance.summary.status = status;
  if (extra) {
    Object.assign(instance.summary, extra);
  }
}

/**
 * Create a new RuntimeSubagentInstance with default values.
 */
export function createInstance(opts: {
  id: string;
  batchId?: number;
  agent: string;
  source: AgentSource;
  task: string;
  cwd: string;
  model?: string;
  contextWindow?: number;
  thinking?: ThinkingLevel;
  tools?: string[];
  warnings?: string[];
}): RuntimeSubagentInstance {
  const summary: LiveTaskSummary = {
    id: opts.id,
    agent: opts.agent,
    source: opts.source,
    task: opts.task,
    cwd: opts.cwd,
    model: opts.model,
    warnings: opts.warnings || [],
    status: "queued",
    lifecycle: "starting",
    isPartial: false,
    toolCalls: [],
    latestOutput: "",
    usage: emptyUsage(),
  };

  return {
    id: opts.id,
    batchId: opts.batchId ?? 0,
    agent: opts.agent,
    source: opts.source,
    task: opts.task,
    cwd: opts.cwd,
    model: opts.model,
    contextWindow: opts.contextWindow,
    thinking: opts.thinking,
    tools: opts.tools || [],
    warnings: opts.warnings || [],
    events: [],
    stderr: "",
    status: "queued",
    summary,
    activeToolCalls: new Map(),
    pendingUIRequestCount: 0,
  };
}
