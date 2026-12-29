/**
 * Session-scoped owner of subagent task lifecycles.
 *
 * Why this exists: the subagent tool's execute() used to resolve, spawn,
 * observe, and finish every child inline, and the child's lifetime was the
 * tool call's lifetime (the tool abort signal was the child's kill switch).
 * No other code could start, observe, wait for, or cancel a task. This class
 * is now the single owner; the tool is a thin adapter over it:
 *
 *   start(tasks, context) -> ids   resolve + spawn under a global limit
 *   wait(ids)                      terminal summaries, in id order
 *   steer(id, text)                say something to a queued/running task
 *   cancel(ids, mode)              pause (default) or kill queued/running tasks
 *   closeIdle(id)                  kill a settled task whose child stays alive
 *   onChange(listener)             one notification source for every UI
 *   resetSession()                 kill children, drop state, new broker
 *
 * A task's lifetime is owned here, not by a caller: each task has its own
 * AbortController. A blocking caller that wants "abort my call = stop my
 * tasks" connects its own signal to cancel(). This is what allows a task to
 * outlive the call that started it. The cancel mode rides on the abort
 * reason (SubagentCancelReason) to the backend.
 *
 * Concurrency is limited globally (across all calls), not per call. Per-call
 * limiting was effectively global only while calls blocked; with overlapping
 * calls it would multiply the number of live children.
 */

import * as fs from "node:fs/promises";
import type { AgentConfig } from "./types.js";
import { findAgent, formatAgentList } from "./agents.js";
import type { SubagentBackend, SubagentHandle, SubagentSpec } from "./backends.js";
import type { HistoryPoint } from "./continuation.js";
import type { ChildExtensionUIBroker, ChildUIDialogPresenter, ChildUIRequestOwner } from "./extension-ui-broker.js";
import type { ChildRunResult } from "./runner.js";
import {
  type ModelRegistry,
  type ToolResolutionOptions,
  resolveCwd,
  resolveModel,
  resolveTools,
} from "./resolver.js";
import { SteeringQueue, type SteeringHold } from "./steering.js";
import { applyChildEvent, type ChangeUrgency } from "./task-events.js";
import { createInstance, setInstanceStatus, type RuntimeSubagentInstance, type SubagentTracker } from "./tracker.js";
import {
  type LiveTaskSummary,
  type PersistedTaskSummary,
  type TaskItem,
  type TaskStatus,
  type CancelMode,
  SubagentCancelReason,
  emptyUsage,
  isTaskFailed,
} from "./types.js";

// ─── Public types ────────────────────────────────────────────────────────────

/**
 * Everything resolved from the parent at the moment tasks are started.
 * Captured once per start() so a task's configuration does not change if the
 * parent later switches model, tools, or cwd.
 */
export interface TaskStartContext {
  /**
   * The agents visible from a folder. Called with each task's resolved cwd,
   * not the parent's: project agents (`.pi/agents/`) must come from the
   * folder where the child runs. The child's own nested spawns look up agents
   * from that folder too, so the same agent name means the same file at every
   * nesting level (a parent working in another git worktree used to read the
   * agent files of its own folder instead).
   */
  agentsFor: (cwd: string) => AgentConfig[];
  registry: ModelRegistry;
  /** Models known to the parent registry; used for context-window metadata. */
  availableModels: ReadonlyArray<{ provider: string; id: string; contextWindow?: number }>;
  parentActiveToolNames: string[];
  toolResolutionOptions: ToolResolutionOptions;
  cwd: string;
  parentSessionDir?: string;
  /** Session file of this process; children record it as their parent. */
  parentSessionFile?: string;
  /**
   * Host context used to present child extension dialogs in the parent UI.
   * Opaque to the manager; handed to the presenter factory.
   */
  uiContext: unknown;
}

export interface TaskChange {
  taskId: string;
  urgency: Exclude<ChangeUrgency, "none">;
}

export interface TaskManagerDeps {
  tracker: SubagentTracker;
  backend: SubagentBackend;
  maxConcurrent: number;
  /** Creates a fresh broker; called at construction and on every session reset. */
  createBroker: () => ChildExtensionUIBroker;
  /** Called once per ended task, also for one that a session reset killed. */
  onSettled?: (task: SavedTask) => void;
  /** Builds the presenter that shows one child dialog in the parent UI. */
  createPresenter: (uiContext: unknown, owner: ChildUIRequestOwner) => ChildUIDialogPresenter;
}

/**
 * What a later process needs to know about an ended task: enough to report it
 * and to continue its conversation. Plain JSON, so it can live in the parent's
 * session file. It has no live handles: an idle Herdr pane that outlives the
 * parent is not found again, and a follow-up starts a new child.
 */
export interface SavedTask {
  id: string;
  /** Id of the first task of the conversation. */
  conversation: string;
  status: TaskStatus;
  summary: PersistedTaskSummary;
  continuation?: { spec: SubagentSpec } & HistoryPoint;
}

// ─── Implementation ──────────────────────────────────────────────────────────

/**
 * Per-task handle kept for the whole session, like the tracker instance it
 * mirrors: wait() and cancel() must work for any task id the session has
 * seen, including after the call that started it returned. Both are dropped
 * together by resetSession(). A record is small (a controller and a settled
 * summary); the tracker's event history is the larger cost.
 */
interface TaskRecord {
  controller: AbortController;
  result: Promise<PersistedTaskSummary>;
  /** One owner across the whole chain; queued follow-ups also hold the lock. */
  conversation: { firstTaskId: string; latestTaskId: string; activeTaskId?: string };
  continuation?: { spec: SubagentSpec; resume?: SubagentHandle["resume"] } & HistoryPoint;
  /** Kills the child that outlives this settled request (see closeIdle). */
  close?: SubagentHandle["close"];
  settled?: boolean;
  /** What the parent says while the task runs. */
  steering: SteeringQueue;
}

/** What became of a steering message; see SteeringQueue for why it can wait. */
export type SteerOutcome =
  | { kind: "sent" }
  | { kind: "held"; why: SteeringHold }
  /** Tried again when the child does something next. */
  | { kind: "failed"; error: string };

/** Outcome of closeIdle for one task id. */
export type CloseIdleOutcome =
  | { kind: "closed" }
  | { kind: "failed"; error: string }
  /** Nothing alive to close: RPC child, or the request is still running/queued. */
  | { kind: "nothing" }
  /** Another request of the same conversation is running; closing would kill it. */
  | { kind: "busy"; activeTaskId: string };

export class SubagentTaskManager {
  private readonly records = new Map<string, TaskRecord>();
  private readonly listeners = new Set<(change: TaskChange) => void>();
  private readonly slots: Semaphore;
  private _broker: ChildExtensionUIBroker;
  // Runtime-wide and never reset: a per-session counter would let a stale
  // child callback from a replaced session update a new task reusing its id.
  private taskSequence = 0;
  private batchSequence = 0;
  private resetInProgress?: Promise<void>;

  constructor(private readonly deps: TaskManagerDeps) {
    this.slots = new Semaphore(deps.maxConcurrent);
    this._broker = deps.createBroker();
  }

  /** The broker of the current session. Replaced by resetSession(). */
  get broker(): ChildExtensionUIBroker {
    return this._broker;
  }

  /**
   * Register the tasks and start them in the background. Returns the new
   * task ids at once; tasks beyond the global limit wait in FIFO order.
   */
  start(tasks: TaskItem[], context: TaskStartContext): string[] {
    if (this.resetInProgress) throw new Error("Cannot start subagents during session reset");
    const batchId = ++this.batchSequence;
    // Capture the broker for these tasks. A session switch replaces the
    // manager's broker while stale child callbacks are still unwinding;
    // those callbacks must never reach the fresh broker.
    const broker = this._broker;

    const ids: string[] = [];
    tasks.forEach((task, index) => {
      const id = `task-${++this.taskSequence}`;
      const instance = createInstance({
        id,
        batchId,
        agent: task.agent,
        // Display hint while queued; runTaskInSlot sets the final source.
        source: findAgent(context.agentsFor(resolveCwd(task, context.cwd).cwd), task.agent)?.source || "builtin",
        task: task.task,
        cwd: context.cwd,
      });
      this.deps.tracker.add(instance);
      const controller = new AbortController();
      const result = this.runTask(instance, task, index, context, broker, controller.signal);
      this.addRecord(id, { controller, result, conversation: { firstTaskId: id, latestTaskId: id } });
      ids.push(id);
    });
    return ids;
  }

  /**
   * Continue the latest successful exchange. Reserve ownership synchronously:
   * two simultaneous parent tool calls must not fork competing follow-ups.
   * Failed/cancelled follow-ups leave the last successful exchange retryable.
   */
  continue(id: string, taskText: string, uiContext: unknown): string {
    if (this.resetInProgress) throw new Error("Cannot continue subagents during session reset");
    const previous = this.records.get(id);
    if (!previous) throw new Error(`Unknown subagent task id: ${id}`);
    if (!taskText.trim()) throw new Error("The follow-up request must not be empty");
    if (!previous.continuation) {
      // Say why for an errored task, so the parent does not retry in a loop.
      if (this.deps.tracker.get(id)?.status === "error") {
        throw new Error(`Task ${id} ended in error and its history was not saved, so it cannot be continued. Start a new subagent task instead`);
      }
      throw new Error(`Task ${id} must be completed, paused or killed (termination confirmed) with saved history before continuation`);
    }
    const conversation = previous.conversation;
    if (conversation.activeTaskId) throw new Error(`Subagent conversation is busy (${conversation.activeTaskId})`);
    if (conversation.latestTaskId !== id) throw new Error(`Use the latest completed task id: ${conversation.latestTaskId}`);
    const priorInstance = this.deps.tracker.get(id)!;
    const nextId = `task-${++this.taskSequence}`;
    const instance = createInstance({
      id: nextId,
      batchId: ++this.batchSequence,
      agent: priorInstance.agent,
      source: priorInstance.source,
      task: taskText,
      cwd: priorInstance.cwd,
    });
    instance.model = priorInstance.model;
    instance.summary.model = priorInstance.model;
    instance.contextWindow = priorInstance.contextWindow;
    instance.thinking = priorInstance.thinking;
    instance.tools = [...priorInstance.tools];
    this.deps.tracker.add(instance);
    const controller = new AbortController();
    const broker = this._broker;
    const { sessionFile, bytes } = previous.continuation;
    const spec = { ...previous.continuation.spec, taskText, continueFrom: { sessionFile, bytes } };
    conversation.activeTaskId = nextId;
    const result = this.runContinuation(instance, spec, broker, controller.signal, uiContext, previous.continuation.resume).finally(() => {
      if (conversation.activeTaskId === nextId) conversation.activeTaskId = undefined;
    });
    this.addRecord(nextId, { controller, result, conversation });
    return nextId;
  }

  private async runContinuation(
    instance: RuntimeSubagentInstance,
    spec: SubagentSpec,
    broker: ChildExtensionUIBroker,
    signal: AbortSignal,
    uiContext: unknown,
    resume?: SubagentHandle["resume"],
  ): Promise<PersistedTaskSummary> {
    const acquired = await this.slots.acquire(signal);
    if (!acquired) return this.makeCancelledSummary(instance);
    try {
      if (signal.aborted) return this.makeCancelledSummary(instance);
      this.transition(instance, "running", { lifecycle: "running" });
      return await this.spawnTask(instance, spec, broker, signal, uiContext, resume);
    } finally {
      this.slots.release();
    }
  }

  /** Register a record and mark it settled when its summary is final. */
  private addRecord(id: string, started: Omit<TaskRecord, "steering">): void {
    const steering = new SteeringQueue(id);
    const record: TaskRecord = {
      ...started,
      steering,
      result: started.result.then((summary) => {
        const unreadMessages = steering.unread;
        return unreadMessages.length > 0 ? { ...summary, unreadMessages } : summary;
      }),
    };
    this.records.set(id, record);
    record.result.then((summary) => {
      record.settled = true;
      const saved = record.continuation;
      this.deps.onSettled?.({
        id,
        conversation: record.conversation.firstTaskId,
        status: this.deps.tracker.get(id)?.status ?? "error",
        // The calls are only for display, and can be many.
        summary: { ...summary, toolCalls: [] },
        continuation: saved && { spec: saved.spec, sessionFile: saved.sessionFile, bytes: saved.bytes },
      });
    }, () => { record.settled = true; });
  }

  /**
   * Take over the ended tasks of an earlier process, in the order they ended.
   * `current` replaces what belongs to the parent and may have changed since:
   * a fork has another session file, an update other extension paths.
   */
  restore(tasks: SavedTask[], current: Pick<SubagentSpec, "parentSessionDir" | "parentSessionFile" | "childExtensionPaths">): void {
    for (const { id, conversation: firstTaskId, status, summary, continuation } of tasks) {
      const instance = createInstance({
        ...summary,
        id,
        thinking: continuation?.spec.thinking,
        tools: continuation?.spec.resolvedTools,
      });
      setInstanceStatus(instance, status, {
        lifecycle: summary.lifecycle,
        stopReason: summary.stopReason,
        errorMessage: summary.errorMessage,
        latestOutput: summary.finalOutput,
        usage: summary.usage,
      });
      this.deps.tracker.add(instance);
      const conversation = this.records.get(firstTaskId)?.conversation ?? { firstTaskId, latestTaskId: id };
      // As when it ended: a follow-up without saved history does not take over.
      if (continuation) conversation.latestTaskId = id;
      // Not through addRecord, which would report it as ended once more.
      this.records.set(id, {
        controller: new AbortController(),
        result: Promise.resolve(summary),
        conversation,
        continuation: continuation && { ...continuation, spec: { ...continuation.spec, ...current } },
        settled: true,
        steering: new SteeringQueue(id),
      });
      // The model still knows the old ids, so none may name a new task.
      this.taskSequence = Math.max(this.taskSequence, Number(id.replace("task-", "")) || 0);
    }
  }

  /** Whether the id names a task of the current session. */
  has(id: string): boolean {
    return this.records.has(id);
  }

  /**
   * Terminal summaries for the given ids, in the same order. Never rejects
   * for a task failure: failures are summaries with `failed: true`.
   */
  wait(ids: string[]): Promise<PersistedTaskSummary[]> {
    return Promise.all(
      ids.map((id) => {
        const record = this.records.get(id);
        return record ? record.result : Promise.reject(new Error(`Unknown subagent task id: ${id}`));
      }),
    );
  }

  /**
   * Say something to a subagent while it works. It goes on with the same task
   * and reads the message after its current tool calls. Throws when the task
   * cannot take one any more.
   */
  async steer(id: string, text: string): Promise<SteerOutcome> {
    const record = this.records.get(id);
    if (!record) throw new Error(`Unknown subagent task id: ${id}`);
    if (!text.trim()) throw new Error("The message must not be empty");
    const instance = this.deps.tracker.get(id);
    const active = instance?.status === "queued" || instance?.status === "running";
    if (record.settled || !active) {
      throw new Error(`Task ${id} has already ended. Use subagent_continue with ${record.conversation.latestTaskId}`);
    }
    if (record.controller.signal.aborted) throw new Error(`Task ${id} is being stopped. Continue it after that`);
    const { steering } = record;
    steering.add(text);
    try {
      await steering.flush(instance?.control);
    } catch (error) {
      return { kind: "failed", error: error instanceof Error ? error.message : String(error) };
    }
    const why = steering.hold ?? (instance?.control ? undefined : "starting");
    return why ? { kind: "held", why } : { kind: "sent" };
  }

  /** How many steering messages the child has not read yet. */
  unreadCount(id: string): number {
    return this.records.get(id)?.steering.unread.length ?? 0;
  }

  /** Pass on what was held, now that the child may be able to listen. */
  private sendHeld(record: TaskRecord, instance: RuntimeSubagentInstance): void {
    // A message during a pause would start the child again.
    if (record.controller.signal.aborted || record.steering.unread.length === 0) return;
    record.steering.flush(instance.control).catch(() => { /* the next event tries again */ });
  }

  /**
   * Stop queued or running tasks. A queued task never spawns (both modes:
   * it has no work to keep). A running task is paused or killed by its
   * backend (see CancelMode) and settles only after the child stopped
   * working. A kill for a task whose pause is still in progress escalates
   * that pause. Unknown or already settled ids are ignored; use closeIdle
   * for a settled task whose child is still open.
   */
  cancel(ids: string[], mode: CancelMode = "pause"): void {
    for (const id of ids) {
      const record = this.records.get(id);
      if (!record || record.settled) continue;
      if (record.controller.signal.aborted) {
        if (mode === "kill") this.deps.tracker.get(id)?.control?.abort("kill");
        continue;
      }
      this._broker.cancelOwner(id, "abort");
      record.controller.abort(new SubagentCancelReason(mode));
    }
  }

  /**
   * Kill the child of a SETTLED request that is still alive: a completed or
   * paused Herdr pane, kept open for subagent_continue. Closes its pane and
   * every descendant pane. The saved history stays, so the conversation can
   * still be continued (in a new pane).
   *
   * Refused while any request of the same conversation runs: the panes are
   * shared along the conversation, so closing them would kill that request
   * behind its back. Cancel that request instead.
   */
  async closeIdle(id: string): Promise<CloseIdleOutcome> {
    const record = this.records.get(id);
    if (!record?.settled || !record.close) return { kind: "nothing" };
    const conversation = record.conversation;
    const active = conversation.activeTaskId;
    if (active) return { kind: "busy", activeTaskId: active };
    // Hold the conversation while the panes close: a continue() during this
    // await would reuse the pane that is being closed.
    conversation.activeTaskId = `${id} (closing)`;
    try {
      const error = await record.close();
      return error ? { kind: "failed", error } : { kind: "closed" };
    } finally {
      conversation.activeTaskId = undefined;
    }
  }

  /** Subscribe to task changes. Returns the unsubscribe function. */
  onChange(listener: (change: TaskChange) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /**
   * End the current session's tasks: dispose the broker, kill live children,
   * drop all task state, and start the next session with a fresh broker.
   */
  resetSession(): Promise<void> {
    if (this.resetInProgress) return this.resetInProgress;
    const oldBroker = this._broker;
    // Publish the admission gate before cleanup callbacks can run. Otherwise
    // a new request can miss the kill pass and outlive its tracking records.
    // Concurrent reset callers share cleanup instead of reopening the gate.
    this.resetInProgress = Promise.resolve().then(async () => {
      await oldBroker.dispose();
      // Abort queued tasks first so none spawns while live ones are killed.
      // Always kill: nothing may keep running after its session ended.
      // Settled (completed or paused) children stay open, as before: they
      // are idle and do no work.
      for (const record of this.records.values()) record.controller.abort(new SubagentCancelReason("kill"));
      await this.deps.tracker.killAll();
      // Herdr cancel is asynchronous (it closes the pane tree and verifies).
      // Shutdown must wait for it, otherwise the parent exits while children
      // and their descendants keep working unsupervised. Each backend bounds
      // its own termination time, so this wait is bounded too.
      await Promise.allSettled(Array.from(this.records.values(), (record) => record.result));
      this.deps.tracker.clear();
      this.records.clear();
      this._broker = this.deps.createBroker();
    }).finally(() => { this.resetInProgress = undefined; });
    return this.resetInProgress;
  }

  // ─── Task execution ────────────────────────────────────────────────────────

  private notify(taskId: string, urgency: ChangeUrgency): void {
    if (urgency === "none") return;
    for (const listener of this.listeners) listener({ taskId, urgency });
  }

  /** Set a status and notify observers immediately (status transitions). */
  private transition(instance: RuntimeSubagentInstance, status: TaskStatus, extra?: Partial<LiveTaskSummary>): void {
    setInstanceStatus(instance, status, extra);
    this.notify(instance.id, "immediate");
  }

  private async runTask(
    instance: RuntimeSubagentInstance,
    task: TaskItem,
    index: number,
    context: TaskStartContext,
    broker: ChildExtensionUIBroker,
    signal: AbortSignal,
  ): Promise<PersistedTaskSummary> {
    // A task cancelled while queued leaves the queue at once (acquire returns
    // false) so its status changes now, not when some slot frees up later.
    const acquired = await this.slots.acquire(signal);
    if (!acquired) return this.makeCancelledSummary(instance);
    try {
      return await this.runTaskInSlot(instance, task, index, context, broker, signal);
    } finally {
      this.slots.release();
    }
  }

  private async runTaskInSlot(
    instance: RuntimeSubagentInstance,
    task: TaskItem,
    index: number,
    context: TaskStartContext,
    broker: ChildExtensionUIBroker,
    signal: AbortSignal,
  ): Promise<PersistedTaskSummary> {
    const id = instance.id;

    // Cancelled in the same tick the slot was granted.
    if (signal.aborted) return this.makeCancelledSummary(instance);

    // Resolve cwd first: the agent is looked up in the folder the child runs
    // in (see TaskStartContext.agentsFor).
    const cwdResult = resolveCwd(task, context.cwd);
    if (cwdResult.error) {
      this.transition(instance, "error", { lifecycle: "failed", errorMessage: cwdResult.error });
      return makeErrorSummaryFromInstance(instance, cwdResult.error);
    }
    instance.cwd = cwdResult.cwd;
    instance.summary.cwd = cwdResult.cwd;

    const agents = context.agentsFor(cwdResult.cwd);
    const agent = findAgent(agents, task.agent);
    if (!agent) {
      const errorMsg = `Agent "${task.agent}" not found. Available agents:\n${formatAgentList(agents)}`;
      this.transition(instance, "error", { lifecycle: "failed", errorMessage: errorMsg });
      return makeErrorSummaryFromInstance(instance, errorMsg);
    }
    instance.source = agent.source;
    instance.summary.source = agent.source;

    // Resolve model
    const modelResult = resolveModel(task, agent, context.registry);
    instance.warnings.push(...modelResult.warnings);
    instance.summary.warnings = [...instance.warnings];
    if (!modelResult.model) {
      this.transition(instance, "error", { lifecycle: "failed", errorMessage: "No model available" });
      return makeErrorSummaryFromInstance(instance, "No model available");
    }
    instance.model = modelResult.model;
    instance.summary.model = modelResult.model;
    // Resolve the same model metadata used by the parent registry so the
    // inspector can show context capacity before the first response.
    const modelParts = modelResult.model.split("/");
    const resolvedModel = context.availableModels.find(
      (m) => m.provider === modelParts[0] && m.id === modelParts.slice(1).join("/"),
    );
    instance.contextWindow = resolvedModel?.contextWindow;

    // Resolve tools (see resolveTools for the one rule)
    const toolResult = resolveTools(agent, context.parentActiveToolNames, context.toolResolutionOptions);
    instance.warnings.push(...toolResult.warnings);
    instance.summary.warnings = [...instance.warnings];
    if (toolResult.error) {
      this.transition(instance, "error", { lifecycle: "failed", errorMessage: toolResult.error });
      return makeErrorSummaryFromInstance(instance, toolResult.error);
    }

    instance.thinking = task.thinking ?? agent.thinking;
    instance.tools = [...toolResult.tools];

    // Mark the delegated task as live. This compatibility status stays
    // `running` even when its current Pi turn later becomes `interrupted`;
    // the separate lifecycle field carries that detail without disabling
    // inspector steering.
    this.transition(instance, "running", { lifecycle: "running" });

    return this.spawnTask(instance, {
      resolvedModel: modelResult.model,
      resolvedTools: toolResult.tools,
      resolvedCwd: cwdResult.cwd,
      agentName: agent.name,
      agentPrompt: agent.systemPrompt,
      taskText: task.task,
      thinking: instance.thinking,
      // Exactly the `packages` list: the child loads nothing else.
      childExtensionPaths: context.toolResolutionOptions.childExtensionPaths,
      parentSessionDir: context.parentSessionDir,
      parentSessionFile: context.parentSessionFile,
      splitDirection: index === 0 ? "right" : "down",
    }, broker, signal, context.uiContext);
  }

  /** Both new and continued requests share observation, dialogs and cleanup. */
  private async spawnTask(
    instance: RuntimeSubagentInstance,
    spec: SubagentSpec,
    broker: ChildExtensionUIBroker,
    signal: AbortSignal,
    uiContext: unknown,
    resume?: SubagentHandle["resume"],
  ): Promise<PersistedTaskSummary> {
    const id = instance.id;
    // Capture this record before any await. A session reset must not let a
    // stale completion register continuation data in the replacement session.
    const record = this.records.get(id)!;
    try {
      // A live backend owns reuse and closure checks. The manager must not
      // infer pane death from a failed resume and start a duplicate worker.
      const launch = resume ?? ((nextSpec: SubagentSpec) => this.deps.backend.spawn(nextSpec));
      const handle = await launch({
        ...spec,
        signal,
        onEvent: (event) => {
          record.steering.observe(event);
          this.notify(id, applyChildEvent(instance, event));
          this.sendHeld(record, instance);
        },
        onExtensionUIRequest: (request, channel) => {
          const owner = { instanceId: instance.id, agent: instance.agent, task: instance.task, cwd: instance.cwd };
          broker.enqueue({
            owner,
            request,
            channel,
            presenter: this.deps.createPresenter(uiContext, owner),
            activeToolCalls: Array.from(instance.activeToolCalls.values()),
          });
          instance.pendingUIRequestCount = broker.getOwnerPendingCount(instance.id);
          this.notify(id, "immediate");
        },
        onStderr: (data) => {
          instance.stderr += data;
          instance.summary.stderrPreview = instance.stderr.slice(0, 500);
          this.notify(id, "throttled");
        },
      });

      // Herdr instances carry no process (the pane hosts the child); control
      // still routes abort/steer through the backend.
      instance.process = handle.process;
      instance.control = handle.control;
      this.sendHeld(record, instance);

      const childResult = await handle.result;
      releaseChildRuntime(broker, instance);
      if (this.records.get(id) === record) record.close = handle.close;
      // A clean pause is continuable like a completion: the child stopped at
      // a turn boundary and its history is complete (see CancelMode).
      //
      // A confirmed kill is continuable too. Its history may stop in the
      // middle of a turn, but Pi repairs that when the history is sent to a
      // model again: an assistant message that ended "aborted"/"error" is
      // skipped, and a tool call without a result gets a synthetic "No result
      // provided" result (pi-ai transformMessages). Only a partly written
      // last JSONL line could break the replay, so the history ends at the
      // last complete line. The old process is gone, so the continuation
      // always starts a new child from that history.
      // A kill whose termination FAILED is not continuable: the old child may
      // still be running, and a second child on the same work would race it.
      const killed = signal.aborted
        && !childResult.paused
        && childResult.lifecycle !== "completed"
        && !childResult.terminationError;
      // A failed child (provider rate/usage limit, a failed turn, a crash) is
      // continuable too: the parent did not stop it, the process is gone, and
      // its history was written by Pi. Without this the parent loses the whole
      // conversation after a transient provider limit. Like a kill, a crash
      // may leave a partly written last line, so the history ends before it.
      // A parent abort whose termination failed stays excluded (see above).
      const failedWithHistory = !signal.aborted && childResult.lifecycle === "failed";
      const continuable = childResult.paused
        || killed
        || failedWithHistory
        || (childResult.lifecycle === "completed" && !isTaskFailed(childResult));
      let continuationSaved = false;
      if (continuable && childResult.sessionFile) {
        try {
          // Fix a replacement child's context at the completed boundary: a
          // position in the transcript, not a copy (see HistoryPoint).
          // An open Herdr child instead keeps its live conversation, including
          // manual input; only its backend decides whether reuse is possible.
          const history = await fs.readFile(childResult.sessionFile);
          // A kill or a failure has no clean stop boundary. Otherwise use the
          // monitor's exact one, not later input from the still-live pane. A
          // late abort cannot revoke a completed reply.
          const end = killed || failedWithHistory ? history.length : childResult.sessionBytes ?? history.length;
          if (history.length < end) throw new Error("Completed history was truncated");
          const bytes = history.subarray(0, end).lastIndexOf(0x0a) + 1;
          if (bytes === 0) throw new Error("No complete history entry to continue from");
          if (this.records.get(id) === record) {
            record.continuation = { spec, sessionFile: childResult.sessionFile, bytes, resume: handle.resume };
            record.conversation.latestTaskId = id;
            continuationSaved = true;
          }
        } catch {
          instance.warnings.push("Continuation unavailable: could not save child history");
          instance.summary.warnings = [...instance.warnings];
        }
      }
      return this.makeChildResultSummary(instance, childResult, signal, continuationSaved);
    } catch (err: any) {
      // A failed spawn or a backend error. Release anything the child may
      // have registered so no dialog stays queued for a dead task.
      releaseChildRuntime(broker, instance);
      return this.makeBackendErrorSummary(instance, signal, err);
    }
  }

  /** Classify one terminal backend result using the parent-owned abort signal. */
  private makeChildResultSummary(
    instance: RuntimeSubagentInstance,
    childResult: ChildRunResult,
    signal: AbortSignal,
    continuationSaved = false,
  ): PersistedTaskSummary {
    instance.summary.usage = childResult.usage;
    instance.summary.latestOutput = childResult.finalOutput;
    instance.summary.toolCalls = childResult.toolCalls;
    instance.summary.model = childResult.model || instance.model;

    // The manager's signal records who initiated cancellation. Child-level
    // stopReason "aborted" also means a user interrupted a turn, so it must
    // not be used alone to label the whole task as parent-cancelled.
    if (signal.aborted && childResult.lifecycle !== "completed") {
      if (childResult.paused) return this.makePausedSummary(instance, continuationSaved);
      return this.makeCancelledSummary(instance, childResult.terminationError, continuationSaved);
    }

    instance.summary.lifecycle = childResult.lifecycle;
    instance.summary.stopReason = childResult.stopReason;
    instance.summary.errorMessage = childResult.errorMessage;

    // Lifecycle is the logical task contract. A raw process exit code is
    // not enough: the child may close noisily after a valid final stop,
    // while a closed task may have exit code zero.
    const isError = childResult.lifecycle !== "completed" || isTaskFailed(childResult);
    if (isError) {
      this.transition(instance, childResult.stopReason === "aborted" ? "aborted" : "error", {
        lifecycle: childResult.lifecycle,
      });
    } else {
      this.transition(instance, "completed", { lifecycle: "completed" });
    }
    return makePersistedSummary(instance);
  }

  /** Keep a backend failure distinct from cancellation unless our signal says otherwise. */
  private makeBackendErrorSummary(
    instance: RuntimeSubagentInstance,
    signal: AbortSignal,
    error: any,
  ): PersistedTaskSummary {
    if (signal.aborted) return this.makeCancelledSummary(instance);
    const errorMessage = error?.message || "Unknown error";
    this.transition(instance, "error", { lifecycle: "failed", errorMessage });
    return makeErrorSummaryFromInstance(instance, errorMessage);
  }

  /**
   * Record the manager-owned abort as provenance for parent-facing results.
   * Lifecycle "closed" and stopReason "aborted" alone also cover child-side
   * interruptions and pane death, which must remain failures.
   */
  private makeCancelledSummary(
    instance: RuntimeSubagentInstance,
    terminationError?: string,
    continuationSaved = false,
  ): PersistedTaskSummary {
    this.transition(instance, "aborted", {
      lifecycle: "closed",
      stopReason: "aborted",
      // A cancel whose processes could not be confirmed dead must say so:
      // the child may still be editing files.
      // A saved kill history must also say what a resume loses, so the
      // parent model can choose between resuming and starting again.
      errorMessage: terminationError
        ? `Cancel requested, but termination FAILED (the subagent may still be running): ${terminationError}`
        : continuationSaved
          ? `Cancelled by the parent (killed). Its process and nested subagents are stopped; files it wrote and its history are kept. `
            + `subagent_continue({ taskId: "${instance.id}", task: "..." }) starts a new process from that history. `
            + `The interrupted tool call has no result, and the ids of its own nested subagents are lost (their work must be started again).`
          : "Cancelled by the parent",
    });
    // Keep failed:true from the existing terminal-failure accounting; this
    // marker changes only how the result explains the task to the parent.
    return { ...makePersistedSummary(instance), cancelledByParent: true };
  }

  /**
   * A clean pause. The text tells the parent model that the work is kept
   * and how to resume it, so it does not redo the work in a new subagent.
   */
  private makePausedSummary(instance: RuntimeSubagentInstance, continuationSaved: boolean): PersistedTaskSummary {
    this.transition(instance, "aborted", {
      lifecycle: "closed",
      stopReason: "aborted",
      errorMessage: continuationSaved
        ? `Paused by the parent. The subagent stopped its turn and kept its history and work. `
          + `Resume it with subagent_continue({ taskId: "${instance.id}", task: "..." }); do not start the same work again in a new subagent.`
        : "Paused by the parent, but its history could not be saved, so it cannot be continued.",
    });
    return { ...makePersistedSummary(instance), cancelledByParent: true, pausedByParent: continuationSaved };
  }
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

/**
 * FIFO counting semaphore. `release()` hands the slot directly to the next
 * waiter, so a late `acquire()` cannot overtake tasks already queued. An
 * aborted waiter is removed from the queue and never takes a slot.
 */
class Semaphore {
  private active = 0;
  private readonly waiters: Array<() => void> = [];

  constructor(private readonly limit: number) {}

  /** Resolves true when a slot is held, false when `signal` aborted first. */
  acquire(signal: AbortSignal): Promise<boolean> {
    if (signal.aborted) return Promise.resolve(false);
    if (this.active < this.limit) {
      this.active++;
      return Promise.resolve(true);
    }
    return new Promise<boolean>((resolve) => {
      const grant = () => {
        signal.removeEventListener("abort", onAbort);
        resolve(true);
      };
      const onAbort = () => {
        const position = this.waiters.indexOf(grant);
        if (position >= 0) this.waiters.splice(position, 1);
        resolve(false);
      };
      this.waiters.push(grant);
      signal.addEventListener("abort", onAbort, { once: true });
    });
  }

  release(): void {
    const next = this.waiters.shift();
    if (next) next();
    else this.active--;
  }
}

/**
 * Release a child's runtime handles once its backend result has settled:
 * cancel any dialog still queued for it and drop the steering references.
 */
function releaseChildRuntime(
  broker: ChildExtensionUIBroker,
  instance: RuntimeSubagentInstance,
): void {
  broker.cancelOwner(instance.id, "exit");
  instance.activeToolCalls.clear();
  instance.pendingUIRequestCount = 0;
  instance.process = undefined;
  instance.control = undefined;
}

function makePersistedSummary(instance: RuntimeSubagentInstance): PersistedTaskSummary {
  const failed = isTaskFailed({
    status: instance.status,
    lifecycle: instance.summary.lifecycle,
    stopReason: instance.summary.stopReason,
    errorMessage: instance.summary.errorMessage,
  });
  return {
    agent: instance.agent,
    source: instance.summary.source,
    task: instance.task,
    cwd: instance.cwd,
    model: instance.summary.model || instance.model,
    warnings: [...instance.warnings],
    lifecycle: instance.summary.lifecycle,
    stopReason: instance.summary.stopReason,
    errorMessage: instance.summary.errorMessage,
    stderrPreview: instance.stderr ? instance.stderr.slice(0, 500) : undefined,
    toolCalls: [...instance.summary.toolCalls],
    finalOutput: instance.summary.latestOutput,
    usage: { ...instance.summary.usage },
    contextWindow: instance.contextWindow,
    failed,
  };
}

function makeErrorSummaryFromInstance(instance: RuntimeSubagentInstance, error: string): PersistedTaskSummary {
  return {
    agent: instance.agent,
    source: instance.summary.source,
    task: instance.task,
    cwd: instance.cwd,
    warnings: [...instance.warnings],
    lifecycle: "failed",
    errorMessage: error,
    toolCalls: [...instance.summary.toolCalls],
    finalOutput: instance.summary.latestOutput || "",
    usage: instance.summary.usage ? { ...instance.summary.usage } : emptyUsage(),
    failed: true,
  };
}
