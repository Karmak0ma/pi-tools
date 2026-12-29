/**
 * Shared types for the subagents extension
 */

// ─── Constants ───────────────────────────────────────────────────────────────

export const MAX_TOTAL_TASKS = 8;
export const MAX_CONCURRENT = 4;

/**
 * Maximum number of subagent-vflo generations below a top-level pi session.
 *
 * Declaring `subagent` in an agent's tools: now reaches the child's --tools
 * allowlist, so an agent can dispatch subagents of its own —
 * including one named like itself, and every agent file is visible to every
 * child because discovery scans the same user/project directories. Without a
 * bound, a self-dispatching agent could fork pi processes until the machine
 * grinds. Depth 0 is the top-level session; each child carries depth+1 via
 * the NESTING_DEPTH_ENV marker that runChild writes into the child env, so
 * runaway recursion self-terminates at the spawn boundary. Three levels allow
 * two orchestrator layers (phase orchestrator → wp-owner → specialists), which
 * the project-orchestrator workflow needs when the top-level session delegates
 * whole phases. Deeper self-dispatch chains are still refused.
 */
export const MAX_NESTING_DEPTH = 3;

// ─── Agent Types ─────────────────────────────────────────────────────────────

export type AgentSource = "builtin" | "user" | "project";

export type BuiltinAgentName = "explore" | "build";

/**
 * Settings-file overrides for one built-in agent (`default_agents.<name>`).
 * Each field is optional; an omitted field keeps the bundled value.
 */
export interface BuiltinAgentDefaults {
  model?: string;
  thinking?: ThinkingLevel;
  /**
   * Replaces the bundled fallback tool list. Checked like an agent file's
   * `tools:` list: a tool the child cannot have stops the spawn with an error.
   */
  tools?: string[];
}
export type BuiltinAgentSettings = Partial<Record<BuiltinAgentName, BuiltinAgentDefaults>>;

export interface AgentConfig {
  name: string;
  description: string;
  tools?: string[];
  model?: string;
  thinking?: ThinkingLevel;
  systemPrompt: string;
  source: AgentSource;
  filePath?: string;
}

// ─── Thinking Levels ─────────────────────────────────────────────────────────

/**
 * `max` is a Pi-level value, but individual models may not support it. Keep it
 * in the shared setting schema; Pi clamps a valid effort to the chosen model's
 * supported levels when the child starts.
 */
export const THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"] as const;
export type ThinkingLevel = (typeof THINKING_LEVELS)[number];

// ─── Task Types ──────────────────────────────────────────────────────────────

export interface TaskItem {
  agent: string;
  task: string;
  model?: string;
  cwd?: string;
  thinking?: ThinkingLevel;
}

// ─── Usage Types ─────────────────────────────────────────────────────────────

export interface TaskUsage {
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
  cost: number;
  contextTokens: number;
  turns: number;
}

export function emptyUsage(): TaskUsage {
  return { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0, contextTokens: 0, turns: 0 };
}

/**
 * Clear one pending Node timer and return the value to store back into the
 * owning field. Guard-and-clear lives here once because several components
 * own exactly one cancellable timer each. clearTimeout and clearInterval are
 * interchangeable in Node (both clear entries from the same timer list).
 */
export function clearPendingTimer(timer: NodeJS.Timeout | undefined): undefined {
  if (timer) clearTimeout(timer);
  return undefined;
}

/**
 * Return the context size reported for an assistant response.
 *
 * Providers normally populate `totalTokens`, but the component-level fields
 * are the safest fallback for providers that omit it. Keeping this fallback
 * in one place also ensures live and final usage display the same number.
 */
export function contextTokensFromUsage(usage: {
  totalTokens?: number;
  input?: number;
  output?: number;
  cacheRead?: number;
  cacheWrite?: number;
}): number {
  return usage.totalTokens ||
    (usage.input || 0) +
      (usage.output || 0) +
      (usage.cacheRead || 0) +
      (usage.cacheWrite || 0);
}

// ─── Task Status ─────────────────────────────────────────────────────────────

export type TaskStatus = "queued" | "running" | "completed" | "error" | "aborted";

// ─── Cancel modes ────────────────────────────────────────────────────────────

/**
 * How a parent stops a subagent.
 *
 * pause  Interrupt the current turn, as a user pressing Escape in the child
 *        would. The child stays alive and idle (Herdr: its pane stays open)
 *        with its whole history, and the task can be resumed with
 *        subagent_continue. A nested subagent that the child was waiting on
 *        is paused the same way, one level at a time (the child's own
 *        blocking tool call is aborted by the Escape). This is the default,
 *        because a stopped parent must not lose its children's work.
 * kill   End the child process and every descendant subagent (Herdr: close
 *        the whole pane tree). Nothing stays alive; only the files already
 *        written and the session history on disk remain.
 *
 * A pause that does not take effect in time escalates to kill: a cancelled
 * child must never keep working unobserved (the original incident).
 */
export type CancelMode = "pause" | "kill";

/**
 * The reason object a parent passes to AbortController.abort(). The mode
 * travels with the abort signal because every backend already listens to
 * that signal; a separate channel could race with it.
 */
export class SubagentCancelReason {
  constructor(readonly mode: CancelMode) {}
}

/**
 * Mode of an aborted signal. An abort without our reason (a plain
 * controller.abort() from code that predates pause) means kill: when the
 * intent is unknown, stopping everything is the safe choice.
 */
export function cancelModeOf(signal: AbortSignal | undefined): CancelMode {
  const reason = signal?.reason;
  return reason instanceof SubagentCancelReason ? reason.mode : "kill";
}

/**
 * Logical lifecycle of one delegated task.
 *
 * `TaskStatus` is retained as the small compatibility/UI status used by the
 * inspector and renderer. It cannot represent a live task whose current Pi
 * turn was interrupted, so runtime and result boundaries use this separate
 * state. In particular, `interrupted` is not terminal: the same child
 * process, session, pane, and parent-side request remain alive.
 */
export type SubagentLifecycleState =
  | "starting"
  | "running"
  | "waiting"
  | "interrupted"
  | "completed"
  | "failed"
  | "closed";

/**
 * Fields that can describe a task failure at either runtime or persistence
 * boundaries. Keeping this decision in one place prevents a transient child
 * error from being treated as success by one consumer and failure by another.
 */
export interface TaskFailureState {
  lifecycle?: SubagentLifecycleState;
  stopReason?: string;
  errorMessage?: string;
  failed?: boolean;
  status?: TaskStatus;
}

export function isTaskFailed(task: TaskFailureState): boolean {
  if (
    task.lifecycle === "interrupted" ||
    task.lifecycle === "starting" ||
    task.lifecycle === "running" ||
    task.lifecycle === "waiting"
  ) {
    return !!(
      task.errorMessage ||
      task.failed ||
      task.status === "error" ||
      task.status === "aborted" ||
      task.stopReason === "error"
    );
  }

  return !!(
    task.lifecycle === "failed" ||
    task.lifecycle === "closed" ||
    task.errorMessage ||
    task.failed ||
    task.status === "error" ||
    task.status === "aborted" ||
    task.stopReason === "error" ||
    // Compatibility for summaries produced before the lifecycle field was
    // introduced. New terminal results always carry `closed` or `failed`.
    task.stopReason === "aborted"
  );
}

// ─── Runtime Tracker Types ───────────────────────────────────────────────────

export interface LiveTaskSummary {
  id: string;
  agent: string;
  source: AgentSource;
  task: string;
  cwd: string;
  model?: string;
  warnings: string[];
  status: TaskStatus;
  lifecycle: SubagentLifecycleState;
  isPartial: boolean;
  stopReason?: string;
  errorMessage?: string;
  stderrPreview?: string;
  toolCalls: Array<{ name: string; argsPreview: string }>;
  latestOutput: string;
  usage: TaskUsage;
  /**
   * Context window of the child's model, in tokens. The tool row divides
   * `usage.contextTokens` by it to draw the context bar. Undefined when the
   * model is not in the parent's model registry; the bar is then hidden.
   */
  contextWindow?: number;
}

// ─── Persisted Details Types ─────────────────────────────────────────────────

export interface PersistedTaskSummary {
  agent: string;
  source: AgentSource;
  task: string;
  cwd: string;
  model?: string;
  warnings: string[];
  lifecycle: SubagentLifecycleState;
  stopReason?: string;
  errorMessage?: string;
  stderrPreview?: string;
  toolCalls: Array<{ name: string; argsPreview: string }>;
  finalOutput: string;
  usage: TaskUsage;
  /** Same as LiveTaskSummary.contextWindow. Absent in results stored before it existed. */
  contextWindow?: number;
  failed?: boolean;
  /**
   * True only when the parent aborted this task. A closed child or an
   * assistant turn with stopReason "aborted" is not enough to prove that.
   */
  cancelledByParent?: boolean;
  /**
   * True when the parent PAUSED this task (see CancelMode) and the child
   * stopped cleanly: its history is kept and subagent_continue accepts this
   * task id. Always set together with cancelledByParent.
   */
  pausedByParent?: boolean;
  /** Messages of subagent_steer that the child had not read when the task ended. */
  unreadMessages?: string[];
}

export interface LiveSubagentToolDetails {
  mode: "tasks";
  live: true;
  taskCount: number;
  summaries: LiveTaskSummary[];
}

export interface PersistedSubagentToolDetails {
  mode: "tasks";
  live?: false;
  taskCount: number;
  summaries: PersistedTaskSummary[];
  overallFailed?: boolean;
  /** Task ids in the same order as summaries (async calls, wait/push results). */
  taskIds?: string[];
  /** Set on a pushed background result; locates its custom_message entry in the session log. */
  deliveryId?: string;
  /** Set on an async call's immediate result: tasks were started, not finished. */
  background?: true;
  /**
   * subagent_wait only: the note about tasks that are still running when the
   * wait ended. Kept apart from `content` so the renderer can show it under
   * the finished tasks without parsing the model-facing text.
   */
  waitNote?: string;
}

/** A task as subagent_status, _steer, _cancel or a wait without results found it. */
export interface SnapshotTaskSummary extends Omit<LiveTaskSummary, "latestOutput"> {
  /** What the user should know of the task beside its state, such as unread messages. */
  notes: string[];
}

/**
 * Details of a call that only looks at tasks or tells them something. Its own
 * `mode`, so that nobody takes these for the results of the tasks. Pi stores
 * them for every call, so they hold what the card shows and no more.
 */
export interface SnapshotSubagentToolDetails {
  mode: "snapshot";
  taskCount: number;
  summaries: SnapshotTaskSummary[];
  /** Shown under the tasks. */
  waitNote?: string;
}

// ─── Resolution Types ────────────────────────────────────────────────────────

export interface ModelResolutionResult {
  model: string | undefined;
  warnings: string[];
}

export interface ToolResolutionResult {
  tools: string[];
  warnings: string[];
  error?: string;
}

export interface CwdResolutionResult {
  cwd: string;
  error?: string;
}
