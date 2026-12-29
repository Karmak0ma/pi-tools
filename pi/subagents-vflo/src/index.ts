/**
 * Subagent Extension — Entry Point
 *
 * Delegates tasks to specialized subagents with isolated context windows.
 * Each task runs as a separate pi subprocess (or Herdr pane).
 *
 * This file is the adapter between Pi and the task manager: it registers the
 * tool, the inspector shortcuts, and the session hooks. Task lifecycles
 * (resolve, spawn, observe, cancel) live in task-manager.ts.
 *
 * Adapted from the official pi subagent example.
 */

import type { ExtensionAPI, ExtensionContext, ToolDefinition } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { discoverAgents, findAgent, formatAgentList } from "./agents.js";
import { renderCall, renderResult, SPINNER_MS } from "./render.js";
import { type ModelRegistry, buildToolResolutionOptions, resolveCwd } from "./resolver.js";
import { buildMultiTaskToolResult, buildSingleTaskToolResult } from "./multi-task-result.js";
import { BackgroundDeliveries, type BackgroundResult } from "./background-deliveries.js";
import { currentNestingDepth } from "./runner.js";
import { createBackend } from "./backends.js";
import { getPaneClosePolicy, setPaneClosePolicy, type PaneClosePolicy } from "./child-extensions.js";
import { ChildExtensionUIBroker } from "./extension-ui-broker.js";
import { ExtensionUIDialogPresenter } from "./extension-ui-presenter.js";
import { type SavedTask, SubagentTaskManager } from "./task-manager.js";
import { Throttle } from "./throttle.js";
import { type RuntimeSubagentInstance, SubagentTracker } from "./tracker.js";
import {
  type LiveSubagentToolDetails,
  type LiveTaskSummary,
  MAX_CONCURRENT,
  MAX_TOTAL_TASKS,
  type PersistedSubagentToolDetails,
  type PersistedTaskSummary,
  type SnapshotSubagentToolDetails,
  type TaskItem,
  THINKING_LEVELS,
  isTaskFailed,
} from "./types.js";
import { SubagentTuiManager } from "./tui.js";
export { INSPECTOR_VISIBILITY_CHANNEL } from "./tui.js";
export type { InspectorVisibilityEvent } from "./tui.js";

// ─── Tool Schema ─────────────────────────────────────────────────────────────

const TaskItemSchema = Type.Object({
  agent: Type.String({ description: "Name of the agent to invoke" }),
  task: Type.String({ description: "Detailed task for the agent" }),
  model: Type.Optional(
    Type.String({
      description:
        'Optional model override. Accepted forms: exact "provider/model-id" or exact unique bare model-id. If omitted, built-in agents use their configured default (or the bundled default), custom agents use their frontmatter model, then the parent model is used as fallback. Fuzzy aliases are not allowed.',
    }),
  ),
  cwd: Type.Optional(Type.String({ description: "Working directory override" })),
  thinking: Type.Optional(
    Type.Union(
      THINKING_LEVELS.map((level) => Type.Literal(level)),
      {
        description:
          'Optional thinking effort level for the subagent. Values: "off", "minimal", "low", "medium", "high", "xhigh", "max". If omitted, built-in agents use their configured or bundled level; custom agents use the model\'s default.',
      },
    ),
  ),
});

const SubagentParams = Type.Object({
  tasks: Type.Array(TaskItemSchema, {
    description: "Array of tasks to delegate. Each runs as a separate subagent process.",
    minItems: 1,
    maxItems: MAX_TOTAL_TASKS,
  }),
  async: Type.Optional(
    Type.Boolean({
      description:
        "Default false (blocking: the call waits and returns the results). true = start the tasks in the background and return their ids at once; the results arrive later as one message when all tasks of this call have finished. See the tool guidelines for when to use it.",
    }),
  ),
});

const SubagentContinueParams = Type.Object({
  taskId: Type.String({ description: "Latest successfully completed or paused task id from this conversation (for example task-3)." }),
  task: Type.String({ description: "New request. The child retains its completed conversation and original configuration.", minLength: 1 }),
  async: SubagentParams.properties.async,
});

/** Task id list. Ids are "task-N", as returned by subagent calls. */
const taskIdsSchema = (description: string) => Type.Array(Type.String(), { description });

const SubagentStatusParams = Type.Object({
  ids: Type.Optional(taskIdsSchema("Task ids to report. Omit to report every task of this session.")),
});

/** Upper bound for subagent_wait, so one call can not block the parent for hours. */
const MAX_WAIT_SECONDS = 1800;
const DEFAULT_WAIT_SECONDS = 300;

const SubagentWaitParams = Type.Object({
  ids: Type.Optional(
    taskIdsSchema("Task ids to wait for. Omit to wait for every background task whose result you have not received yet."),
  ),
  timeoutSeconds: Type.Optional(
    Type.Number({
      description: `Maximum time to wait. Default ${DEFAULT_WAIT_SECONDS}, maximum ${MAX_WAIT_SECONDS}. On timeout you get the finished results plus the status of the rest; the rest keep running.`,
      minimum: 1,
      maximum: MAX_WAIT_SECONDS,
    }),
  ),
});

const SubagentSteerParams = Type.Object({
  taskId: Type.String({ description: 'A queued or running task (for example "task-3").' }),
  message: Type.String({ description: "What the subagent must know now. It keeps its task and its context.", minLength: 1 }),
});

const SubagentCancelParams = Type.Object({
  ids: Type.Array(Type.String(), { description: 'Task ids to cancel (for example "task-3").', minItems: 1 }),
  kill: Type.Optional(
    Type.Boolean({
      description:
        "Default false = pause: the subagent stops its current turn and keeps its work, and you can resume it with subagent_continue. " +
        "true = kill: end the subagent and all its nested subagents; also closes an idle (completed or paused) subagent that is still open. A killed task can still be continued: a new process starts from its saved history, without its interrupted tool call and nested subagents.",
    }),
  ),
});

/** customType of the message that pushes background results to the parent. */
export const BACKGROUND_RESULT_MESSAGE = "subagent-background-result";

/** customType of the session entries that let a later process continue a task. */
export const ENDED_TASK_ENTRY = "subagent-ended-task";

/**
 * Async mode is offered only where a later push can reach an agent whose
 * answer somebody still reads:
 * - Mode: only the interactive TUI keeps the session alive after the turn.
 *   In print / json mode the process exits when the prompt ends and kills
 *   the background tasks.
 * - Depth: a nested subagent (depth > 0) has a parent that takes the child's
 *   FIRST normal turn end as the task result (both backends do this). With
 *   async, that first turn ends with "started in the background", so the
 *   parent records that as the answer. The real results arrive later and
 *   are lost: the RPC runner has already shut the child down, and on Herdr
 *   the pane is still open but the parent no longer watches it.
 *   The mode check alone does not catch this: Herdr children run as
 *   interactive pi, so their mode is "tui".
 * At the top level (depth 0) nobody collects the turn as a result; the user
 * does, and the push starts a new turn they see.
 * Elsewhere an async request runs blocking and the result says so.
 */
function asyncAvailable(ctx: Pick<ExtensionContext, "mode">): boolean {
  return ctx.mode === "tui" && currentNestingDepth() === 0;
}

// ─── Extension Entry ─────────────────────────────────────────────────────────

/**
 * Read one parent session path without requiring a persistent session manager.
 * In-memory or custom hosts may omit an accessor or reject the lookup; the
 * child backend can still use its temporary-storage fallback in that case.
 */
function getParentSessionPath(
  ctx: Pick<ExtensionContext, "sessionManager">,
  accessor: "getSessionDir" | "getSessionFile",
): string | undefined {
  try {
    return ctx.sessionManager?.[accessor]?.();
  } catch {
    return undefined;
  }
}

export default function (pi: ExtensionAPI) {
  const tracker = new SubagentTracker();
  const deliveries = new BackgroundDeliveries();
  let deliverySequence = 0;
  let tuiManager: SubagentTuiManager;

  const reportBrokerDiagnostic = (message: string, owner?: { instanceId: string }): void => {
    const instance = owner ? tracker.get(owner.instanceId) : undefined;
    if (instance) {
      // Diagnostics are deliberately concise and contain no request text or
      // tool arguments, so they are safe to retain with normal runtime warnings.
      instance.warnings.push(message);
      instance.summary.warnings = [...instance.warnings];
    }
    if (tuiManager.isActive) tuiManager.requestRender();
  };

  // One execution backend per extension runtime. Herdr detection happens once
  // (see selectBackendKind): inside a Herdr workspace subagents spawn as real
  // pi sessions in new panes; otherwise the original RPC runner is used. All
  // session-scoped state (watchers, panes, processes) is disposed through
  // manager.resetSession on shutdown/switch, so nothing is re-created here.
  const manager = new SubagentTaskManager({
    tracker,
    backend: createBackend(),
    maxConcurrent: MAX_CONCURRENT,
    onSettled: (task) => pi.appendEntry(ENDED_TASK_ENTRY, task),
    createBroker: () =>
      new ChildExtensionUIBroker({
        onDiagnostic: reportBrokerDiagnostic,
        onPendingCountChange(instanceId, count) {
          const instance = tracker.get(instanceId);
          if (!instance) return;
          instance.pendingUIRequestCount = count;
          if (tuiManager.isActive) tuiManager.requestRender();
        },
      }),
    createPresenter: (uiContext, owner) =>
      new ExtensionUIDialogPresenter(uiContext, {
        isInspectorActive: () => tuiManager.isActive,
        isInspectorOverlayFocused: () => tuiManager.isOverlayFocusedVisible,
        focusInspectorOverlayForDialog: () => tuiManager.focusInspectorOverlayForDialog(),
        onDiagnostic: (message) => reportBrokerDiagnostic(message, owner),
      }),
  });

  // Inspector x (pause) and X (kill). Through the manager, not
  // control.abort() directly: the manager's signal is what marks the result
  // "cancelled by the parent" instead of "failed", and manager.cancel also
  // cancels the child's pending dialogs. The status is NOT set to aborted
  // here: the task is still working until the backend confirms that it
  // paused or died, and the inspector must not claim otherwise.
  tuiManager = new SubagentTuiManager(tracker, (instance, mode) => {
    if (instance.status === "running" || instance.status === "queued") {
      manager.cancel([instance.id], mode);
    } else if (mode === "kill") {
      // A settled task may still have an idle pane open (completed or
      // paused): X closes it and its nested subagents.
      void manager.closeIdle(instance.id).then((outcome) => {
        if (outcome.kind === "failed") instance.warnings.push(`Kill failed: ${outcome.error}`);
        if (outcome.kind === "busy") instance.warnings.push(`Not killed: ${outcome.activeTaskId} of the same conversation is running`);
        instance.summary.warnings = [...instance.warnings];
        tuiManager.requestRender();
      });
    }
    tuiManager.requestRender();
  });

  // The inspector observes every task, whichever call started it, so it
  // subscribes to the manager directly rather than to a tool call's updates.
  const inspectorRefresh = new Throttle(() => {
    if (tuiManager.isActive) tuiManager.requestRender();
  });
  manager.onChange((change) => {
    if (change.urgency === "immediate") inspectorRefresh.immediate();
    else inspectorRefresh.throttled();
  });

  // Mark final tool results as real tool failures when execute recorded an overall failure.
  // Pi runtime only treats thrown errors or tool_result patches as actual isError results.
  pi.on("tool_result", async (event) => {
    // Waiting and continuation return the same results as an initial call,
    // so all three use the same failure boundary.
    if (!["subagent", "subagent_continue", "subagent_wait"].includes(event.toolName)) return;
    const details = event.details as PersistedSubagentToolDetails | undefined;
    if (!details?.overallFailed) return;
    return { isError: true };
  });

  // ─── Session Lifecycle ───────────────────────────────────────────────────

  const disposeSessionRuntime = async (ctx: ExtensionContext) => {
    if (tuiManager.isActive) tuiManager.exit();
    const lostIds = deliveries.undeliveredIds();
    const lost = manager.wait(lostIds);
    // Before resetSession: killing the tasks settles their results as
    // aborted, and those must not start a turn in a session that closes.
    deliveries.reset();
    await manager.resetSession();
    // The model was promised these results. They stay in the history, for when the
    // session is opened again; otherwise it would wait for tasks that are gone.
    const results = (await lost).map((summary, index) => ({ taskId: lostIds[index], summary }));
    if (results.length > 0) pushBackgroundResults(results, getParentSessionPath(ctx, "getSessionFile"), false);
  };

  pi.on("session_shutdown", async (_event, ctx) => {
    await disposeSessionRuntime(ctx);
  });

  pi.on("session_before_switch", async (_event, ctx) => {
    await disposeSessionRuntime(ctx);
  });

  pi.on("session_start", (_event, ctx) => {
    // All entries, not the current branch: in one process task ids are also known
    // on every branch, and an id of another branch must not be given out again.
    const ended = ctx.sessionManager.getEntries()
      .filter((entry) => entry.type === "custom" && entry.customType === ENDED_TASK_ENTRY)
      .map((entry) => (entry as { data?: unknown }).data as SavedTask);
    if (ended.length === 0) return;
    manager.restore(ended, {
      parentSessionDir: getParentSessionPath(ctx, "getSessionDir"),
      parentSessionFile: getParentSessionPath(ctx, "getSessionFile"),
      childExtensionPaths: buildToolResolutionOptions(pi).childExtensionPaths,
    });
  });

  // ─── TUI Shortcuts / Commands ────────────────────────────────────────────

  const openInspector = async (ctx: any) => {
    if (!tuiManager.isAvailable) {
      if (ctx?.hasUI) ctx.ui.notify("Subagent inspector is unavailable in this mode.", "warning");
      return;
    }
    if (!tuiManager.canActivate()) {
      if (tracker.instances.size === 0 && ctx?.hasUI) {
        ctx.ui.notify("No subagent tasks are available to inspect yet.", "info");
      }
      return;
    }
    await tuiManager.enter(ctx);
  };

  /**
   * Menu for keep_subagent_panes_open. Labels map 1:1 to the JSON values so
   * the menu and a hand-edited settings file always mean the same thing.
   * The current value is marked so the user sees what is active.
   */
  const PANE_CLOSE_LABELS: Record<PaneClosePolicy, string> = {
    close_on_success: "Close on success",
    close_on_success_and_failure: "Close on success and failure (default)",
    never_close: "Never close",
  };

  const openPaneCloseSettings = async (ctx: any) => {
    if (!ctx?.hasUI) return;
    const current = getPaneClosePolicy();
    const entries = (Object.keys(PANE_CLOSE_LABELS) as PaneClosePolicy[]).map((policy) => ({
      policy,
      label: `${PANE_CLOSE_LABELS[policy]}${policy === current ? "  ✓" : ""}`,
    }));
    const choice = await ctx.ui.select(
      "Herdr subagent panes after the subagent finishes (paused panes always stay open)",
      entries.map((entry) => entry.label),
    );
    const picked = entries.find((entry) => entry.label === choice)?.policy;
    if (!picked || picked === current) return;
    try {
      setPaneClosePolicy(picked);
      ctx.ui.notify(`Subagent panes: ${PANE_CLOSE_LABELS[picked]}`, "info");
    } catch (error) {
      // Most likely a malformed settings file; it is not overwritten.
      ctx.ui.notify(`Could not save subagent settings: ${error instanceof Error ? error.message : String(error)}`, "error");
    }
  };

  pi.registerShortcut("ctrl+down", {
    description: "Open subagent inspector",
    handler: async (ctx) => {
      await openInspector(ctx);
    },
  });

  pi.registerShortcut("ctrl+up", {
    description: "Close subagent inspector",
    handler: async (_ctx) => {
      if (tuiManager.isActive) tuiManager.exit();
    },
  });

  if (typeof pi.registerCommand === "function") {
    pi.registerCommand("subagents", {
      description: "Open the subagent inspector",
      handler: async (_args, ctx) => {
        await openInspector(ctx);
      },
    });

    pi.registerCommand("subagents-settings", {
      description: "Choose when finished Herdr subagent panes close",
      handler: async (_args, ctx) => {
        await openPaneCloseSettings(ctx);
      },
    });
  }

  // ─── Background results ──────────────────────────────────────────────────

  /**
   * Push the results of one async call to the parent. An idle parent starts
   * a new turn with it (triggerTurn).
   *
   * A busy parent gets it as "steer": after its current tool calls, before
   * its next model request. Running tools are not interrupted. NOT
   * "followUp": that holds the message until the parent's whole run ends,
   * which can be hours. Meanwhile the model cannot see the result, so it
   * pulled the same result with subagent_wait, and the queued copy then
   * arrived as a confusing duplicate when the run ended.
   */
  const pushBackgroundResults = (results: BackgroundResult[], sessionFile: string | undefined, triggerTurn = true): void => {
    const deliveryId = `delivery-${++deliverySequence}`;
    const taskIds = results.map((r) => r.taskId);
    const built = buildMultiTaskToolResult(results.map((r) => r.summary), {
      toolCallId: deliveryId,
      sessionFile,
      deliveryId,
      taskIds,
    });
    const text = `Background subagent results (${taskIds.join(", ")}):\n\n${built.content[0].text}`;
    try {
      const sent: unknown = pi.sendMessage(
        {
          customType: BACKGROUND_RESULT_MESSAGE,
          content: text,
          display: true,
          details: { ...built.details, taskIds, deliveryId } satisfies PersistedSubagentToolDetails,
        },
        triggerTurn ? { triggerTurn, deliverAs: "steer" } : { triggerTurn },
      );
      // The declared type is void, but the runtime returns a promise; do not
      // let a late rejection become an unhandled rejection.
      if (sent instanceof Promise) sent.catch(() => {});
    } catch {
      // Stale pi (session replaced between settle and push). The generation
      // guard in BackgroundDeliveries should prevent this; nothing to do.
    }
  };

  if (typeof pi.registerMessageRenderer === "function") {
    pi.registerMessageRenderer<PersistedSubagentToolDetails>(BACKGROUND_RESULT_MESSAGE, (message, options, theme) => {
      // The message has no call card above it, so the result card carries
      // the label itself.
      return renderResult(
        { content: message.content, details: message.details },
        { expanded: options.expanded, title: "Background results" },
        theme,
        options,
      );
    });
  }

  /** Shared delivery path: continuation has exactly the same async, wait and abort semantics. */
  async function deliverTasks(
    toolCallId: string,
    taskIds: string[],
    asyncRequested: boolean,
    signal: AbortSignal | undefined,
    onUpdate: Parameters<ToolDefinition["execute"]>[3],
    ctx: ExtensionContext,
  ) {
    const runAsync = asyncRequested && asyncAvailable(ctx);
    const sessionFile = getParentSessionPath(ctx, "getSessionFile");
    if (runAsync) {
      // Tasks now belong to the session, not to this call: the tool
      // signal is NOT connected to cancel (the call ends right away).
      deliveries.track(taskIds, manager.wait(taskIds), (results) => pushBackgroundResults(results, sessionFile));
      const listing = taskIds.map((id) => `${id} (${tracker.get(id)?.agent})`).join(", ");
      return {
        content: [{
          type: "text" as const,
          text: `Started ${taskIds.length} subagent task(s) in the background: ${listing}.\n` +
            `The results will arrive as one message when all of them have finished. Continue with other work. ` +
            `Use subagent_status, subagent_steer, subagent_wait or subagent_cancel with these ids if needed.`,
        }],
        details: {
          mode: "tasks",
          taskCount: taskIds.length,
          summaries: [],
          taskIds,
          background: true,
        } as PersistedSubagentToolDetails,
      };
    }

    // Live tool row: show this call's tasks, throttled like the inspector.
    // The row is hidden behind the inspector overlay, so skip it while the
    // inspector is open.
    const invocationIds = new Set(taskIds);
    const rowRefresh = new Throttle(() => {
      if (!onUpdate || tuiManager.isActive) return;
      onUpdate(liveToolUpdate(tracker, taskIds));
    });
    const unsubscribe = manager.onChange((change) => {
      if (!invocationIds.has(change.taskId)) return;
      if (change.urgency === "immediate") rowRefresh.immediate();
      else rowRefresh.throttled();
    });
    rowRefresh.immediate();
    // The row redraws only on child events, so during a long tool call the
    // spinner in the RUN badge would freeze. This timer redraws the row so
    // the spinner keeps turning. It lives here, not in the renderer, because
    // this function has a clear end (the finally below) where it is stopped.
    const spinner = setInterval(() => rowRefresh.immediate(), SPINNER_MS);
    spinner.unref?.();

    // Blocking call: aborting the tool call (Escape) PAUSES its tasks. They
    // stop their turns (and, through the same path inside each child, their
    // own nested subagents), keep their work, and can be resumed with
    // subagent_continue. Killing would lose that work; leaving them running
    // would let them edit files while the parent changes direction.
    const cancelInvocation = () => manager.cancel(taskIds, "pause");
    signal?.addEventListener("abort", cancelInvocation, { once: true });
    if (signal?.aborted) cancelInvocation();

    let results: PersistedTaskSummary[];
    try {
      results = await manager.wait(taskIds);
    } finally {
      clearInterval(spinner);
      unsubscribe();
      signal?.removeEventListener("abort", cancelInvocation);
      rowRefresh.flush();
    }

    const result = buildToolResult(results, toolCallId, sessionFile);
    result.details.taskIds = taskIds;
    result.content[0].text += `\n\nTask ids: ${taskIds.join(", ")}. Use subagent_continue with the latest completed or paused id for a follow-up.`;
    if (asyncRequested) {
      // The model asked for async; tell it why it got results instead.
      result.content[0].text =
        "Note: async is not available in this mode (only the interactive TUI at the top level), so the tasks ran blocking.\n\n" +
        result.content[0].text;
    }
    return result;
  }

  // ─── Tool Registration ───────────────────────────────────────────────────

  pi.registerTool({
    name: "subagent",
    label: "Subagent",
    description:
      "Delegate tasks to specialized subagents with isolated context windows. Returns task IDs. After successful completion, use subagent_continue({ taskId, task, async? }) for follow-up requests to the same conversation only if it's beneficial to keep the subagent previous context. Use the latest successfully completed (or paused) ID. A paused task keeps its work: continue it instead of starting the same work again. Initial and follow-up requests support blocking or async delivery.",
    promptSnippet:
      "Delegate tasks to specialized subagents (explore, build, or custom) with isolated context",
    promptGuidelines: [
      `Use subagent proactively for: independent read-only research, broad codebase reconnaissance, high-volume command output that would clutter the main context, parallel multi-domain investigation where each branch can return a concise summary, and independent review or verification after implementation with the read-only explore agent.`,
      `Do not use subagent for: simple answers, quick targeted edits, latency-sensitive one-step work, tasks needing frequent user back-and-forth, or parallel implementation editing the same files (serialize write-heavy work instead). Do not spawn a build agent just to rename one symbol in a known file; edit it directly.`,
      `For follow-up work with the same agent, call subagent_continue with the latest successfully completed (or paused) task ID and the new request. The child keeps its conversation context, so do not reconstruct its earlier work in a fresh subagent prompt and only use this option when prior work might still be useful. Wait for completion before continuing; only one request per conversation can be active. Each follow-up returns a new task ID. Busy or uncertain live state reports an error. Set async on the continuation independently under the same async rules as the initial call.`,
      `Only set tasks[i].model when the user explicitly asks for a different model. If omitted, built-in agents use their configured default (or the bundled default), custom agents may use a model from their frontmatter, and the parent model is the final fallback.`,
      `Only set tasks[i].thinking when the user explicitly asks for a different thinking effort level. Values: "off", "minimal", "low", "medium", "high", "xhigh", "max". If omitted, built-in agents use their configured or bundled level; custom agents use the model's default.`,
      `subagent is BLOCKING by default (async omitted or false): the call waits and returns the results. Keep this default unless there is a clear reason for background work.`,
      `Set async: true only when (a) the user asks for background, parallel or async work, or (b) the user lists several pieces of work and some of them can run independently while you do the others yourself. Use discretion. When you are unsure whether the user wants work to continue in the background, ask the user before choosing async. Do not use async when your next step needs the results; use a blocking call instead.`,
      `After an async call, continue with your other work. The results arrive automatically as one message when all tasks of that call have finished (a new turn starts if you are idle). Do not poll subagent_status in a loop. Use subagent_wait only when you have no other useful work left and need the results; use subagent_status to report progress; use subagent_cancel for tasks that are no longer needed. Async is available only in the interactive TUI at the top level; elsewhere the call runs blocking.`,
      `When using subagent, provide highly detailed task descriptions so the agent can work autonomously. Specify what to return. Example: { "tasks": [{ "agent": "explore", "task": "Research auth-related source files. Report paths and open questions. Do not edit files." }, { "agent": "explore", "task": "Research auth-related tests. Report coverage gaps. Do not edit files." }] }`,
    ],
    parameters: SubagentParams,

    async execute(toolCallId, params, signal, onUpdate, ctx) {
      const tasks = params.tasks as TaskItem[];

      // Validate task count
      if (tasks.length > MAX_TOTAL_TASKS) {
        return failedToolResult(
          `Too many tasks (${tasks.length}). Maximum is ${MAX_TOTAL_TASKS}. Please reduce batch size.`,
          tasks.length,
        );
      }

      // Agents are looked up in each task's own folder (see
      // TaskStartContext.agentsFor), so a task with `cwd` in another worktree
      // uses that worktree's `.pi/agents/`.
      const agentsFor = (cwd: string) => discoverAgents(cwd).agents;
      const agentsForTask = (task: TaskItem) => agentsFor(resolveCwd(task, ctx.cwd).cwd);

      // When no task names a known agent, nothing can run: answer at once and
      // create no tasks. (Partially valid batches run; the manager fails the
      // unknown ones individually with the same message.)
      const unknownAgentErrors = tasks
        .map((task, index) => ({ task, index, agents: agentsForTask(task) }))
        .filter(({ task, agents }) => !findAgent(agents, task.agent))
        .map(({ task, index, agents }) => `Task ${index + 1}: Agent "${task.agent}" not found. Available agents:\n${formatAgentList(agents)}`);
      if (unknownAgentErrors.length === tasks.length) {
        return failedToolResult(unknownAgentErrors.join("\n\n"), tasks.length);
      }

      const availableModels = await ctx.modelRegistry.getAvailable();
      const taskIds = manager.start(tasks, {
        agentsFor,
        registry: createModelRegistry(availableModels, ctx.model),
        availableModels,
        // Parent active tool names, for inheritance.
        parentActiveToolNames: pi.getActiveTools(),
        // The settings file `packages` decides which extensions children load;
        // the agent's tool list decides which tools they may use. See
        // ToolResolutionOptions.
        toolResolutionOptions: buildToolResolutionOptions(pi),
        cwd: ctx.cwd,
        parentSessionDir: getParentSessionPath(ctx, "getSessionDir"),
        parentSessionFile: getParentSessionPath(ctx, "getSessionFile"),
        uiContext: ctx,
      });

      return deliverTasks(toolCallId, taskIds, params.async === true, signal, onUpdate, ctx);
    },

    // The tool draws its own card (see render.ts), so Pi must not put its
    // pending/success/error box around it.
    renderShell: "self",
    renderCall(args, theme, context) {
      return renderCall("subagent", args, theme, context);
    },
    renderResult(result, options, theme, context) {
      return renderResult(result, options, theme, context);
    },
  });

  pi.registerTool({
    name: "subagent_continue",
    label: "Continue subagent",
    description: "Send a follow-up to a completed subagent without losing its conversation. Reuses its idle open Herdr pane; otherwise restores saved context in a new child. Returns a new task id. Supports blocking and async delivery like subagent.",
    promptSnippet: "Send a follow-up to a completed subagent without losing its context",
    promptGuidelines: [
      "Use subagent_continue for follow-up work with a completed or paused child, not a fresh subagent with a summary of its earlier answer. Use the latest successfully completed or paused task id from that conversation.",
      "Do not continue a queued or running conversation. Wait for completion first. Async continuation follows the same availability and usage rules as async subagent calls.",
    ],
    parameters: SubagentContinueParams,
    async execute(toolCallId, params, signal, onUpdate, ctx) {
      let taskId: string;
      try {
        taskId = manager.continue(params.taskId, params.task, ctx);
      } catch (error) {
        // Validation errors create no tasks and must not schedule an async
        // notification. Only the manager owns continuation eligibility.
        return failedToolResult(error instanceof Error ? error.message : String(error), 1);
      }
      return deliverTasks(toolCallId, [taskId], params.async === true, signal, onUpdate, ctx);
    },
    renderShell: "self",
    renderCall(args, theme, context) {
      return renderCall("subagent_continue", args, theme, context);
    },
    renderResult(result, options, theme, context) {
      return renderResult(result, options, theme, context);
    },
  });

  pi.registerTool({
    name: "subagent_steer",
    label: "Steer subagent",
    description:
      "Say something to a subagent while it works, such as a correction, a new fact or a narrower goal. It goes on with the same task and reads the message after the tool calls it makes now. Returns at once; the answer is part of the task's result.",
    promptSnippet: "Send a message to a subagent while it works",
    promptGuidelines: [
      "Use subagent_steer when you learn something that a running background subagent must know, not to ask for progress. You can only call it while no blocking call waits, so start work you may want to steer with async: true. For a task that has ended use subagent_continue.",
    ],
    parameters: SubagentSteerParams,
    async execute(_toolCallId, params) {
      // It throws for a task that cannot be steered; Pi reports that as an error.
      const outcome = await manager.steer(params.taskId, params.message);
      const when = {
        starting: "soon after it starts",
        blocked: "after the user answered the dialog it shows",
        interrupted: "if the user, who stopped it in its pane, goes on there",
      };
      const text = outcome.kind === "sent"
        ? `Sent to ${params.taskId}, which reads it after the tool calls it makes now.`
        : outcome.kind === "held"
          ? `Kept for ${params.taskId}, which gets it ${when[outcome.why]}.`
          : `Not delivered to ${params.taskId} yet: ${outcome.error}. This is tried again when the subagent does something next.`;
      return {
        content: [{ type: "text" as const, text: `${text} If the task ends before that, its result says so.` }],
        details: snapshotDetails(tracker, [params.taskId], () => [], text),
      };
    },
    renderShell: "self",
    renderCall(args, theme, context) {
      return renderCall("subagent_steer", args, theme, context);
    },
    renderResult(result, options, theme, context) {
      return renderResult(result, options, theme, context);
    },
  });

  // ─── Monitoring tools for async calls ────────────────────────────────────

  /** Split ids into known tasks of this session and unknown ones. */
  const partitionIds = (ids: string[]) => ({
    known: ids.filter((id) => manager.has(id)),
    unknown: ids.filter((id) => !manager.has(id)),
  });

  const unknownIdsNote = (unknown: string[]) =>
    unknown.length > 0
      ? `\nUnknown task ids (never started, or from a previous session): ${unknown.join(", ")}`
      : "";

  /** What needs attention, for the cards. The text for the model says more. */
  const notesOf = (id: string) => {
    const instance = tracker.get(id);
    return instance ? statusNotes(instance, deliveries, manager.unreadCount(id)) : [];
  };

  pi.registerTool({
    name: "subagent_status",
    label: "Subagent status",
    description:
      "Report the status of subagent tasks of this session (queued, running, completed, error, aborted), without waiting and without their output.",
    promptSnippet: "Check the progress of background subagent tasks",
    parameters: SubagentStatusParams,
    async execute(_toolCallId, params) {
      const ids = params.ids ?? [...tracker.instances.keys()];
      const { known, unknown } = partitionIds(ids);
      const lines = known
        .map((id) => tracker.get(id))
        .filter((instance) => instance !== undefined)
        .map((instance) => formatStatusLine(instance, deliveries, manager.unreadCount(instance.id)));
      const text = (lines.length > 0 ? lines.join("\n") : "No subagent tasks in this session.") + unknownIdsNote(unknown);
      const details = snapshotDetails(tracker, known, notesOf, unknownIdsNote(unknown).trim());
      return { content: [{ type: "text" as const, text }], details };
    },
    renderShell: "self",
    renderCall(args, theme, context) {
      return renderCall("subagent_status", args, theme, context);
    },
    renderResult(result, options, theme, context) {
      return renderResult(result, options, theme, context);
    },
  });

  pi.registerTool({
    name: "subagent_wait",
    label: "Subagent wait",
    description:
      "Wait until background subagent tasks finish and return their results. Returns early on timeout with the finished results plus the status of the others, which keep running. Aborting this call stops the wait only, not the tasks.",
    promptSnippet: "Wait for background subagent results when no other work is left",
    parameters: SubagentWaitParams,
    async execute(toolCallId, params, signal, _onUpdate, ctx) {
      const ids = params.ids ?? deliveries.undeliveredIds();
      const { known, unknown } = partitionIds(ids);
      if (known.length === 0) {
        const text = (ids.length === 0 ? "No background subagent results are pending." : "No known task ids to wait for.") +
          unknownIdsNote(unknown);
        return { content: [{ type: "text" as const, text }], details: undefined };
      }

      // Collect results as they settle, then stop at the first of: all
      // settled, timeout, or abort of this tool call.
      const finished = new Map<string, PersistedTaskSummary>();
      const allSettled = Promise.all(
        known.map((id) => manager.wait([id]).then(([summary]) => void finished.set(id, summary))),
      );
      const timeoutSeconds = Math.min(params.timeoutSeconds ?? DEFAULT_WAIT_SECONDS, MAX_WAIT_SECONDS);
      let timer: ReturnType<typeof setTimeout> | undefined;
      let onAbort: (() => void) | undefined;
      const stop = new Promise<void>((resolve) => {
        timer = setTimeout(resolve, timeoutSeconds * 1000);
        onAbort = () => resolve();
        signal?.addEventListener("abort", onAbort, { once: true });
        if (signal?.aborted) resolve();
      });
      try {
        await Promise.race([allSettled, stop]);
      } finally {
        clearTimeout(timer);
        if (onAbort) signal?.removeEventListener("abort", onAbort);
      }

      // Snapshot now: a task that settles after this point is left for the
      // push (or a later wait), never reported twice.
      const doneIds = known.filter((id) => finished.has(id));
      const pendingIds = known.filter((id) => !finished.has(id));
      deliveries.markDelivered(doneIds);

      const parts: string[] = [];
      let details: PersistedSubagentToolDetails | SnapshotSubagentToolDetails | undefined;
      if (doneIds.length > 0) {
        const built = buildMultiTaskToolResult(doneIds.map((id) => finished.get(id)!), {
          toolCallId,
          sessionFile: getParentSessionPath(ctx, "getSessionFile"),
          taskIds: doneIds,
        });
        details = { ...built.details, taskIds: doneIds };
        parts.push(built.content[0].text);
      }
      if (pendingIds.length > 0) {
        const reason = signal?.aborted ? "Wait aborted" : `Timed out after ${timeoutSeconds}s`;
        const lines = pendingIds
          .map((id) => tracker.get(id))
          .filter((instance) => instance !== undefined)
          .map((instance) => formatStatusLine(instance, deliveries, manager.unreadCount(instance.id)));
        parts.push(`${reason}; still running (not cancelled):\n${lines.join("\n")}`);
        // The card shows the finished tasks as rows; this note goes under them.
        // Without any, the ones that still run are the rows.
        if (details) details.waitNote = parts[parts.length - 1];
        else details = snapshotDetails(tracker, pendingIds, notesOf, `${reason}; still running (not cancelled)${unknownIdsNote(unknown)}`);
      }
      const text = parts.join("\n\n---\n\n") + unknownIdsNote(unknown);
      return { content: [{ type: "text" as const, text }], details };
    },
    renderShell: "self",
    renderCall(args, theme, context) {
      return renderCall("subagent_wait", args, theme, context);
    },
    renderResult(result, options, theme, context) {
      return renderResult(result, options, theme, context);
    },
  });

  pi.registerTool({
    name: "subagent_cancel",
    label: "Subagent cancel",
    description:
      "Stop queued or running subagent tasks. Default: pause (the subagent stops its turn, keeps its work, and can be resumed with subagent_continue). With kill: true, end it and its nested subagents; kill also closes an idle subagent that is still open. Results are reported the usual way: in the pushed message of their async call, or by subagent_wait.",
    promptSnippet: "Pause (default) or kill subagent tasks",
    parameters: SubagentCancelParams,
    async execute(_toolCallId, params) {
      const { known, unknown } = partitionIds(params.ids);
      const mode = params.kill === true ? "kill" : "pause";
      const active = known.filter((id) => {
        const status = tracker.get(id)?.status;
        return status === "queued" || status === "running";
      });
      manager.cancel(active, mode);
      const alreadyDone = known.filter((id) => !active.includes(id));
      const lines: string[] = [];
      const notes = new Map<string, string>();
      if (active.length > 0) {
        for (const id of active) {
          // A queued task has ended already, and its badge says so.
          if (tracker.get(id)?.status === "running") notes.set(id, `${mode} requested`);
        }
        lines.push(mode === "kill"
          ? `Kill requested: ${active.join(", ")}`
          : `Pause requested: ${active.join(", ")}. Their results say whether they paused; resume a paused task with subagent_continue.`);
      }
      if (mode === "kill" && alreadyDone.length > 0) {
        // Settled tasks: the child may still be open and idle. Wait for the
        // close, so the answer says whether it is really gone.
        const outcomes = await Promise.all(alreadyDone.map(async (id) => ({ id, outcome: await manager.closeIdle(id) })));
        for (const { id, outcome } of outcomes) {
          const said = outcome.kind === "closed" ? "killed (its idle subagent and nested subagents are closed)"
            : outcome.kind === "failed" ? `kill FAILED, it may still be open: ${outcome.error}`
            : outcome.kind === "busy" ? `not killed, ${outcome.activeTaskId} of the same conversation is running (cancel that one)`
            : "already finished, nothing alive to kill";
          lines.push(`${id}: ${said}`);
          notes.set(id, said);
        }
      } else if (alreadyDone.length > 0) {
        for (const id of alreadyDone) notes.set(id, "already finished");
        lines.push(`Already finished (nothing to cancel): ${alreadyDone.join(", ")}`);
      }
      const text = (lines.length > 0 ? lines.join("\n") : "Nothing to cancel.") + unknownIdsNote(unknown);
      const details = snapshotDetails(tracker, known, (id) => notes.has(id) ? [notes.get(id)!] : [], unknownIdsNote(unknown).trim());
      return { content: [{ type: "text" as const, text }], details };
    },
    renderShell: "self",
    renderCall(args, theme, context) {
      return renderCall("subagent_cancel", args, theme, context);
    },
    renderResult(result, options, theme, context) {
      return renderResult(result, options, theme, context);
    },
  });
}

/** One line per task for status reports: id, agent, state, activity, task preview. */
function formatStatusLine(instance: RuntimeSubagentInstance, deliveries: BackgroundDeliveries, unread: number): string {
  const parts = [`${instance.id} [${instance.agent}] ${instance.status}`];
  const toolCalls = instance.summary.toolCalls.length;
  if (toolCalls > 0) parts.push(`${toolCalls} tool call(s)`);
  parts.push(...statusNotes(instance, deliveries, unread));
  if (deliveries.isBackground(instance.id) && !deliveries.undeliveredIds().includes(instance.id)) parts.push("result delivered");
  const preview = instance.task.length > 60 ? `${instance.task.slice(0, 60)}...` : instance.task;
  return `${parts.join(" · ")} — "${preview}"`;
}

/** The parts of a status that ask for attention. */
function statusNotes(instance: RuntimeSubagentInstance, deliveries: BackgroundDeliveries, unread: number): string[] {
  const notes: string[] = [];
  if (unread > 0) notes.push(`${unread} message(s) not read ${instance.status === "queued" || instance.status === "running" ? "yet" : "before it ended"}`);
  if (instance.pendingUIRequestCount > 0) notes.push("waiting for a user dialog");
  if (deliveries.isBackground(instance.id) && deliveries.undeliveredIds().includes(instance.id)) notes.push("result not delivered yet");
  return notes;
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

function failedToolResult(text: string, taskCount: number) {
  return {
    content: [{ type: "text" as const, text }],
    details: {
      mode: "tasks",
      taskCount,
      summaries: [],
      overallFailed: true,
    } as PersistedSubagentToolDetails,
  };
}

/** Snapshot of the given tasks as a partial (live) tool result. */
function liveToolUpdate(tracker: SubagentTracker, taskIds: string[]) {
  const instances = taskIds.map((id) => tracker.get(id)).filter((i) => i !== undefined);
  const doneCount = instances.filter(
    (i) => i.status === "completed" || i.status === "error" || i.status === "aborted",
  ).length;
  const runningCount = instances.filter((i) => i.status === "running").length;
  // contextWindow lives on the instance (resolved once at spawn); the row
  // needs it beside the usage to draw the context bar.
  const liveSummaries: LiveTaskSummary[] = instances.map((i) => ({ ...i.summary, contextWindow: i.contextWindow }));
  return {
    content: [
      { type: "text" as const, text: `Tasks: ${doneCount}/${taskIds.length} done, ${runningCount} running...` },
    ],
    details: {
      mode: "tasks",
      live: true,
      taskCount: taskIds.length,
      summaries: liveSummaries,
    } as LiveSubagentToolDetails,
  };
}

/** Characters of a task text in a snapshot: enough to know which task it is. */
const SNAPSHOT_TASK_CHARS = 200;

/** How the given tasks are now, for a card that does not change later. Undefined without tasks: the card then shows the text. */
function snapshotDetails(
  tracker: SubagentTracker,
  taskIds: string[],
  notes: (id: string) => string[],
  waitNote?: string,
): SnapshotSubagentToolDetails | undefined {
  const instances = taskIds.map((id) => tracker.get(id)).filter((i) => i !== undefined);
  if (instances.length === 0) return undefined;
  const summaries = instances.map((instance) => {
    const { latestOutput: _answer, ...summary } = instance.summary;
    const task = summary.task.length > SNAPSHOT_TASK_CHARS ? `${summary.task.slice(0, SNAPSHOT_TASK_CHARS)}…` : summary.task;
    // Copied, for the originals change while the tasks go on.
    return {
      ...summary, task, notes: notes(instance.id), contextWindow: instance.contextWindow,
      usage: { ...summary.usage }, warnings: [...summary.warnings], toolCalls: summary.toolCalls.slice(-1),
    };
  });
  return { mode: "snapshot", taskCount: summaries.length, summaries, ...(waitNote ? { waitNote } : {}) };
}

/** Final tool result for a set of terminal task summaries. */
function buildToolResult(results: PersistedTaskSummary[], toolCallId: string, sessionFile: string | undefined) {
  const successCount = results.filter((r) => !isTaskFailed(r)).length;

  // Single-task: lean output
  if (results.length === 1) return buildSingleTaskToolResult(results[0], successCount === 0);

  // Keep the large-text recovery pointer beside the preview, while preserving
  // complete output strings in details for session-log extraction.
  return buildMultiTaskToolResult(results, { toolCallId, sessionFile });
}

/**
 * Model resolution adapter over the parent's available models, built from
 * documented public APIs. Resolves only against currently available models.
 */
function createModelRegistry(
  availableModels: ReadonlyArray<{ provider: string; id: string }>,
  parentModel: { provider?: string; id?: string } | undefined,
): ModelRegistry {
  return {
    resolve(modelStr: string) {
      if (modelStr.includes("/")) {
        const [provider, ...rest] = modelStr.split("/");
        const id = rest.join("/");
        // Try exact provider/id match first
        const found = availableModels.find((m) => m.provider === provider && m.id === id);
        if (found) return { provider: found.provider, id: found.id };

        // Fallback: the specified provider (e.g. "openai", "anthropic") may not exist
        // as an actual provider if the user has a proxy provider (e.g. "github-copilot")
        // that serves those models. Try matching by model id alone.
        const byId = availableModels.filter((m) => m.id === id);
        if (byId.length === 1) {
          return { provider: byId[0].provider, id: byId[0].id };
        }
        return undefined;
      }

      // For bare model ids, prefer the parent provider when it offers that model.
      const parentProvider = parentModel?.provider;
      if (parentProvider) {
        const providerMatch = availableModels.find((m) => m.provider === parentProvider && m.id === modelStr);
        if (providerMatch) {
          return { provider: providerMatch.provider, id: providerMatch.id };
        }
      }

      // Otherwise require a unique available bare-id match across providers.
      const matches = availableModels.filter((m) => m.id === modelStr);
      if (matches.length === 1) {
        return { provider: matches[0].provider, id: matches[0].id };
      }
      return undefined;
    },
    getParentModel() {
      if (parentModel?.provider && parentModel?.id) {
        return { provider: parentModel.provider, id: parentModel.id };
      }
      return undefined;
    },
  };
}
