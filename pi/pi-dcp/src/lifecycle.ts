import type { ExtensionAPI, ExtensionContext, ContextEvent, BeforeAgentStartEvent, CacheWarmingDecisionEvent, SessionStartEvent, SessionBeforeCompactEvent, AgentSettledEvent, SessionEntry } from "@earendil-works/pi-coding-agent";
import type { AgentMessage } from "@earendil-works/pi-agent-core";
import { checkContextCapabilities } from "./capabilities.ts";
import { isEnabledForModel } from "./config/models.ts";
import { loadConfig } from "./config/load.ts";
import { reconstructFromBranch } from "./state/reconstruct.ts";
import { projectSessionManager } from "./identity/project.ts";
import { buildProtocolUnits } from "./identity/protocol.ts";
import { hashJson } from "./util/hash.ts";
import { transformOutgoingContext } from "./transform/pipeline.ts";
import { evaluateNudge, gateContextNudgeOnEligibility, type NudgeDecision } from "./transform/metadata.ts";
import { deliverPendingNudge } from "./prompts/nudge.ts";
import { stripEchoedLabels } from "./transform/echo.ts";
import { evaluateSettledStrategies } from "./strategies/settle.ts";
import { createEnvelope, isOperationEnvelope, OPERATION_CUSTOM_TYPE, type OpEnvelope } from "./state/operations.ts";
import { reduceEnvelope, markAvailability, requestLayout, type ReducedState } from "./state/reducer.ts";
import { clearBaselines, disableRuntime, emptyContextStats, invalidateSnapshot, isManualMode, publishBaseline, resetSemanticNudges, runtimeSessionIdentity, setDcpToolActive, type DcpRuntime } from "./runtime.ts";
import { modelKey } from "./identity/snapshot.ts";
import { buildSystemGuidance, DCP_SYSTEM_SECTION } from "./prompts/defaults.ts";
import { estimatePotentialSavings, evaluateSemanticNudge, midTaskNudgeDue, reachesSavingsShare } from "./transform/semantic-nudge.ts";
import { persistMissingSavingsBestEffort, persistSavingsBestEffort } from "./stats.ts";
import { bindCompressionProvenance } from "./compression/tool.ts";
import { stripLeakedLabelTags } from "./ui/strip-labels.ts";
import { estimateTokens } from "./tokens/estimate.ts";
import type { ReasonCode } from "./observability/logger.ts";

export const VERSION = "0.2.0";

export function registerLifecycle(pi: ExtensionAPI, runtime: DcpRuntime): void {
  runtime.pi = pi;
  pi.on("session_start", async (event, ctx) => { await onSessionStart(event, ctx, runtime, pi); });
  pi.on("session_before_tree", () => { runtime.mutationBlocked = true; invalidateSnapshot(runtime); });
  pi.on("session_before_fork", () => { runtime.mutationBlocked = true; invalidateSnapshot(runtime); });
  pi.on("session_before_switch", () => { runtime.mutationBlocked = true; invalidateSnapshot(runtime); });
  pi.on("session_tree", async (_event, ctx) => { await rebase(ctx, runtime, pi); });
  pi.on("session_compact", async (_event, ctx) => { await rebase(ctx, runtime, pi); });
  pi.on("session_before_compact", (event: SessionBeforeCompactEvent, ctx) => {
    // Pi counts persisted history, not DCP's smaller outgoing request. Let DCP
    // own routine context pressure only while it can safely serve this model.
    // Check live policy here, not at model_select: config or health may change
    // between a model switch and the host's compaction decision.
    const cancelThreshold = event.reason === "threshold"
      && runtime.valid && !runtime.mutationBlocked
      && !!ctx.model && isEnabledForModel(runtime.config, ctx.model);
    // Even a cancelled attempt invalidates request aliases and pending nudges.
    // Manual intent and overflow recovery must always reach native compaction;
    // unknown reasons/models also fall through rather than block host recovery.
    invalidateSnapshot(runtime);
    return cancelThreshold ? { cancel: true } : undefined;
  });
  pi.on("session_shutdown", () => { runtime.valid = false; clearBaselines(runtime); runtime.pendingManual = undefined; runtime.mutationBlocked = true; });
  pi.on("model_select", (event) => {
    invalidateSnapshot(runtime);
    // Invalidate old aliases even when switching back to an enabled model.
    // The next context request must publish its own fresh authorization.
    setConfiguredCompressionTool(runtime, runtime.valid && isEnabledForModel(runtime.config, event.model));
  });
  // Ordinary turns append a new baseline leaf; they do not invalidate the
  // retained baseline for a tool call already in flight.
  pi.on("turn_start", (_event, ctx) => {
    runtime.turnCount++;
    observeLatestUserTurn(latestUserEntryId(ctx), runtime);
    runtime.semanticIterationsSinceUserTurn++;
    runtime.semanticIterationsSinceNudge++;
    if (lastAssistantContainsCompress(ctx)) runtime.pendingNudge = undefined;
  });
  pi.on("before_agent_start", async (event, ctx) => {
    await clearStaleMutationBlock(ctx, runtime, pi);
    return beforeAgentStart(event, ctx, runtime);
  });
  pi.on("context", async (event: ContextEvent, ctx) => transformContext(event, ctx, runtime));
  pi.on("cache_warming_decision", (event, ctx) => decideCacheWarming(event, runtime, ctx));
  // Strip label tags the model wrote into its own reply, before that reply is
  // persisted and becomes context. An echoed tag is indistinguishable from a
  // real label on the next request and is usually wrong (see transform/echo.ts),
  // so leaving it in place can steer a later compress range onto the wrong
  // units. Returning undefined leaves the finalized message untouched.
  pi.on("message_end", (event, ctx) => {
    if (!isEnabledForModel(runtime.config, ctx.model)) return undefined;
    const cleaned = stripEchoedLabels(event.message);
    return cleaned ? { message: cleaned } : undefined;
  });
  // Capture the host's direct tool-call event because the producing assistant
  // entry may not yet be visible in SessionManager.
  pi.on("tool_call", async (event, ctx) => {
    if (event.toolName === "compress") await bindCompressionProvenance(event.toolCallId, ctx, runtime);
  });
  pi.on("agent_settled", async (_event: AgentSettledEvent, ctx) => { await onSettled(ctx, runtime, pi); });
  // Display-only safety net: strips any pi-dcp label tag the model imitated
  // into its own reply (see src/ui/strip-labels.ts). Feature-detected because
  // registerMarkdownTransformer is not part of checkFactoryCapabilities' hard
  // requirements - its absence must never disable the rest of the extension.
  if (typeof pi.registerMarkdownTransformer === "function") {
    pi.registerMarkdownTransformer((markdown) => stripLeakedLabelTags(markdown));
  }
}

async function onSessionStart(event: SessionStartEvent, ctx: ExtensionContext, runtime: DcpRuntime, pi: ExtensionAPI): Promise<void> {
  runtime.lastOutgoingContext = undefined;
  // Raw-send notices describe one session. Without this reset a notice queued
  // in the old session, or a "resumed" notice, would land in the new one.
  runtime.fallbackReason = undefined;
  runtime.pendingFallbackNotice = undefined;
  // Counters describe one session; a switch or reload starts a new count.
  runtime.contextStats = emptyContextStats();
  const capability = checkContextCapabilities(ctx);
  if (!capability.ok) {
    disableRuntime(runtime, "capability_missing");
    try { setDcpToolActive(pi, false); } catch { /* capability failure can include active-tool APIs */ }
    ctx.ui?.notify?.(`pi-dcp disabled: Pi 0.87.x is required; missing ${capability.missing.join(", ")}.`, "error");
    return;
  }
  const loaded = await loadConfig(ctx.cwd, ctx.isProjectTrusted());
  runtime.config = loaded.config;
  runtime.configPaths = loaded.paths;
  runtime.sessionId = ctx.sessionManager.getSessionId();
  runtime.sessionFile = ctx.sessionManager.getSessionFile();
  runtime.branchLeafId = ctx.sessionManager.getLeafId();
  const rebuilt = reconstructFromBranch(ctx.sessionManager.getBranch());
  runtime.reduced = rebuilt.state;
  await persistBranchSavings(ctx.sessionManager.getBranch(), runtime);
  if (rebuilt.legacyIgnored) runtime.logger.diagnostic({ reason: "legacy_state_ignored", counts: { entries: rebuilt.legacyOperationEntries } });
  const initialProjection = projectSessionManager(ctx.sessionManager);
  resetSemanticNudges(runtime);
  if (initialProjection.ok) {
    const initialIndex = buildProtocolUnits(initialProjection.messages);
    if ("units" in initialIndex) {
      runtime.reduced = reconcileAvailability(runtime.reduced, initialIndex, initialProjection.unprojectedEntryIds);
      runtime.lastSeenUserUnitKey = latestUserUnitKey(initialIndex);
    }
  }
  runtime.generation++;
  clearBaselines(runtime);
  runtime.lastSettledSuffixHash = undefined;
  runtime.lastNudgeTurn = undefined;
  runtime.lastNudgeEvaluation = undefined;
  runtime.pendingManual = undefined;
  runtime.promptSectionsUnavailable = false;
  runtime.promptSectionsRecoveryAllowed = false;
  runtime.mutationBlocked = false;
  runtime.valid = !runtime.reduced.corruptReason && runtime.config.enabled && !runtime.warnedReasonCodes.has("tool_collision");
  runtime.lastReadiness = runtime.valid
    ? { ready: false, reason: "state_invalidated", generation: runtime.generation }
    : { ready: false, reason: "extension_disabled", generation: runtime.generation };
  // Registering the tool (index.ts) is necessary but not sufficient: the host
  // only auto-activates a genuinely new tool name on its registry rebuild, so
  // a name that was ever deactivated (e.g. a prior `deny`/invalid session)
  // stays inactive across `/reload` unless explicitly re-added here.
  setConfiguredCompressionTool(runtime, runtime.valid && isEnabledForModel(runtime.config, ctx.model));
  if (loaded.error) runtime.logger.diagnostic({ reason: "config_layer_invalid" });
  void event;
}

async function rebase(ctx: ExtensionContext, runtime: DcpRuntime, pi: ExtensionAPI): Promise<void> {
  if (!runtime.valid) return;
  await runtime.mutex.runExclusive(() => {
    const identity = runtimeSessionIdentity(ctx);
    runtime.sessionId = identity.sessionId;
    runtime.sessionFile = identity.sessionFile;
    runtime.branchLeafId = identity.leafId;
    const rebuilt = reconstructFromBranch(ctx.sessionManager.getBranch());
    const projection = projectSessionManager(ctx.sessionManager);
    const index = projection.ok ? buildProtocolUnits(projection.messages) : { ok: false as const, reason: "projection_unsupported" as const };
    runtime.reduced = "units" in index ? reconcileAvailability(rebuilt.state, index, projection.ok ? projection.unprojectedEntryIds : undefined) : rebuilt.state;
    runtime.index = "units" in index ? index : undefined;
    clearBaselines(runtime);
    runtime.lastSettledSuffixHash = undefined;
    runtime.lastNudgeTurn = undefined;
    runtime.lastNudgeEvaluation = undefined;
    resetSemanticNudges(runtime);
    runtime.lastSeenUserUnitKey = "units" in index ? latestUserUnitKey(index) : undefined;
    runtime.generation++;
    runtime.mutationBlocked = false;
    if (runtime.reduced.corruptReason) {
      runtime.valid = false;
      runtime.lastReadiness = { ready: false, reason: "state_invalidated", generation: runtime.generation };
      setConfiguredCompressionTool(runtime, false);
    }
  });
}

/**
 * Clear a mutation block that no session replacement will ever clear.
 *
 * `session_before_tree/fork/switch` set the block, and only the matching
 * completion event (`session_start`, `session_tree`, `session_compact`)
 * clears it. Pi emits the "before" event and can then fail without a
 * completion event: in Pi 1.6.1 `fork()` emits `session_before_fork` before it
 * opens the session file, and a failed open throws; a cancelled tree summary
 * returns without `session_tree`. On 2026-11-29 a failed `/fork` left the
 * block on, and every request went out uncompressed until a 1M-token request
 * overflowed the model.
 *
 * A new agent run cannot start while a replacement is still running, so a
 * block seen here is stale. A rebase rebuilds DCP state from the session
 * manager Pi actually kept, which is correct whether or not the operation
 * partly happened. An invalid runtime is left alone: shutdown also sets the
 * block, and rebase refuses to revive an invalid runtime by design.
 */
async function clearStaleMutationBlock(ctx: ExtensionContext, runtime: DcpRuntime, pi: ExtensionAPI): Promise<void> {
  if (!runtime.mutationBlocked || !runtime.valid) return;
  runtime.logger.diagnostic({ reason: "mutation_block_stale" });
  try {
    await rebase(ctx, runtime, pi);
  } catch {
    // Fail closed: the block stays and the next request is announced raw.
  }
}

function beforeAgentStart(event: BeforeAgentStartEvent, ctx: ExtensionContext, runtime: DcpRuntime): undefined {
  if (!isEnabledForModel(runtime.config, ctx.model)) {
    if (event.systemPromptOptions?.sections) delete event.systemPromptOptions.sections[DCP_SYSTEM_SECTION];
    runtime.pendingNudge = undefined;
    setConfiguredCompressionTool(runtime, false);
    return undefined;
  }
  // Pi 0.87 owns the rendered system prompt and persists named sections as
  // system-message patches. Mutate the normalized options in place so Pi can
  // diff this section against the replayed transcript. Returning a complete
  // `systemPrompt` would force Pi to install an opaque prompt projection and
  // discard the cache-preserving section diff for this run.
  const sections = event.systemPromptOptions?.sections;
  if (!sections) {
    handleMissingPromptSections(runtime);
    return undefined;
  }

  recoverPromptSections(runtime);

  // `runtime.valid` is false only for a disabled/unavailable extension state,
  // not for a transient snapshot or projection fallback. Keep stable guidance
  // through transient failures; removing and re-adding it would flap the
  // system prefix and make every recovery request miss the provider cache.
  if (!runtime.valid || !runtime.config.enabled) {
    delete sections[DCP_SYSTEM_SECTION];
    return undefined;
  }

  // The guidance carries the compression selection rules, including the
  // turn-relative ones, so no per-request message has to restate them. It is
  // built only from config, not live usage, aliases, timestamps, generations,
  // or nudge state. An unchanged config therefore produces identical bytes.
  const guidance = buildSystemGuidance(runtime.config);
  let sectionPublished = false;
  try {
    sections[DCP_SYSTEM_SECTION] = guidance;
    sectionPublished = sections[DCP_SYSTEM_SECTION] === guidance;
  } catch { /* a frozen/proxy host object is an unsupported capability */ }
  if (!sectionPublished) {
    handleMissingPromptSections(runtime);
    return undefined;
  }

  // Nudges are messages in context, never system prompt text: a byte that
  // changes in the system channel would invalidate the whole conversation
  // cache (see prompts/nudge.ts).
  return undefined;
}

/**
 * Disable DCP once when a host cannot provide structured prompt sections.
 *
 * The state is intentionally recoverable. Pi 0.87 normally supplies this
 * shape, but a malformed event must not cause a permanent session kill-switch
 * if a later event restores the capability.
 */
function handleMissingPromptSections(runtime: DcpRuntime): void {
  if (runtime.promptSectionsUnavailable) return;
  runtime.promptSectionsUnavailable = true;
  runtime.promptSectionsRecoveryAllowed = runtime.valid && !runtime.mutationBlocked;
  disableRuntime(runtime, "capability_missing");
  runtime.pendingNudge = undefined;
  setConfiguredCompressionTool(runtime, false);
}

/** Restore DCP after a transient event-shape mismatch when state is safe. */
function recoverPromptSections(runtime: DcpRuntime): void {
  if (!runtime.promptSectionsUnavailable || !runtime.promptSectionsRecoveryAllowed) return;
  // Restore only the valid state that this capability check interrupted. The
  // mutation guard and reducer/tool checks prevent a later normalized event
  // from clearing an unrelated branch, shutdown, corruption, or collision
  // invalidation while the prompt shape was unavailable.
  const canRecover = runtime.config.enabled
    && !runtime.mutationBlocked
    && !runtime.reduced.corruptReason
    && !runtime.warnedReasonCodes.has("tool_collision");
  if (!canRecover) return;

  runtime.promptSectionsUnavailable = false;
  runtime.promptSectionsRecoveryAllowed = false;
  runtime.warnedReasonCodes.delete("capability_missing");
  runtime.valid = true;
  runtime.generation++;
  runtime.lastReadiness = { ready: false, reason: "state_invalidated", generation: runtime.generation };
  setConfiguredCompressionTool(runtime, true);
}

function setConfiguredCompressionTool(runtime: DcpRuntime, active: boolean): void {
  try {
    if (runtime.pi) setDcpToolActive(runtime.pi, active && runtime.config.compress.permission !== "deny");
  } catch { /* tool activation must never break the agent turn */ }
}

/**
 * Pi structured-clones the `context` messages for this request and DCP never
 * mutates them, so a raw request returns them unchanged in a new array. A deep
 * copy was once taken here on every request, including successful ones that
 * never used it.
 */
async function transformContext(event: ContextEvent, ctx: ExtensionContext, runtime: DcpRuntime): Promise<{ messages: AgentMessage[] }> {
  const fallback = [...event.messages];
  // Each early return below sends the full history. All of them are announced
  // through noteRawSend: on 2026-11-29 the mutation-block path sent a
  // 1M-token request with no toast, no saved notice and no log.
  if (!isEnabledForModel(runtime.config, ctx.model)) {
    // No aliases, summaries, pruning, or pending nudge may leak into this model.
    clearBaselines(runtime);
    runtime.pendingNudge = undefined;
    runtime.lastReadiness = { ready: false, reason: "extension_disabled", generation: runtime.generation };
    recordContextOutcome(runtime, "model_disabled");
    noteRawSend(runtime, ctx, "model_disabled", `pi-dcp is off for model ${ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "(none)"} by configuration.`);
    recordOutgoingContextState(runtime, ctx);
    return { messages: fallback };
  }
  // A raw request carries no nudge: only the transform can place one so that
  // later requests repeat it (see transform/nudges.ts).
  if (!runtime.valid) {
    runtime.pendingNudge = undefined;
    const reason = runtime.lastReadiness?.reason || "extension_disabled";
    recordContextOutcome(runtime, reason);
    noteRawSend(runtime, ctx, reason, fallbackHint(undefined));
    recordOutgoingContextState(runtime, ctx);
    return { messages: blockOversizedRawSend(runtime, ctx, fallback, reason) };
  }
  if (runtime.mutationBlocked) {
    runtime.lastReadiness = { ready: false, reason: "state_invalidated", generation: runtime.generation };
    runtime.pendingNudge = undefined;
    recordContextOutcome(runtime, "mutation_blocked");
    noteRawSend(runtime, ctx, "mutation_blocked", "A session tree, fork or switch started and did not finish. pi-dcp resumes at the next prompt.");
    recordOutgoingContextState(runtime, ctx);
    return { messages: blockOversizedRawSend(runtime, ctx, fallback, "mutation_blocked") };
  }
  return runtime.mutex.runExclusive(() => {
    evaluateMidTaskNudge(ctx, runtime);
    // Before the transform, so its baseline leaf is the new entry (see deliverPendingNudge).
    deliverPendingNudge(runtime);
    const result = transformOutgoingContext(event.messages, {
      ctx,
      sessionId: runtime.sessionId,
      generation: runtime.generation,
      state: runtime.reduced,
      config: runtime.config,
      turnCount: runtime.turnCount,
      branchIdentity: runtime.sessionId,
    });
    if (result.snapshot) {
      const baseline = publishBaseline(runtime, result.snapshot);
      runtime.index = baseline.index || result.index;
      runtime.reduced = result.state;
      runtime.branchLeafId = ctx.sessionManager.getLeafId();
      runtime.lastModel = modelKey(ctx.model, ctx.getContextUsage()?.contextWindow || 0);
      runtime.lastReadiness = { ready: true, adapterId: ctx.model?.api || "unknown", generation: runtime.generation };
      // Announce recovery as well. Without it a user who saw the failure notice
      // has no way to know the extension started working again.
      if (runtime.fallbackReason) {
        runtime.pendingFallbackNotice = `pi-dcp: context compression resumed (was disabled: ${runtime.fallbackReason}).`;
        runtime.fallbackReason = undefined;
      }
    } else {
      // A failed publication must not leave an unrelated authorization slot.
      clearBaselines(runtime);
      runtime.lastReadiness = { ready: false, reason: result.reason || "unknown", generation: runtime.generation };
      runtime.logger.diagnostic({ reason: result.reason || "unknown", confidence: result.confidence } as any);
      noteRawSend(runtime, ctx, result.reason || "unknown", fallbackHint(result.join));
    }
    runtime.lastTransform = {
      changed: result.changed,
      estimatedTokens: result.estimatedTokens ?? result.messages.length,
      savingsTokens: result.savingsTokens,
      changedPrefix: result.changedPrefix,
      confidence: result.confidence,
      reason: result.reason,
    };
    recordContextOutcome(runtime, result.reason, result.join);
    recordOutgoingContextState(runtime, ctx);
    // A failed transform returns the input unchanged, so it is a raw send too.
    if (!result.snapshot) return { messages: blockOversizedRawSend(runtime, ctx, result.messages, result.reason || "unknown") };
    return { messages: result.messages };
  });
}

/**
 * Announce an uncompressed request: a saved transcript notice (flushed at
 * `agent_settled`), a toast once per reason per process, and a diagnostic.
 *
 * It re-announces whenever the reason changes, not once per process. The
 * 2026-08-18 incident stayed invisible because the single toast had already
 * been consumed by an unrelated reason earlier in the run. It stays quiet
 * while the reason is unchanged so a long raw stretch does not flood the
 * transcript; `/dcp debug` has the per-request counts.
 */
function noteRawSend(runtime: DcpRuntime, ctx: ExtensionContext, reason: string, hint: string): void {
  if (runtime.fallbackReason === reason) return;
  runtime.fallbackReason = reason;
  runtime.pendingFallbackNotice = `pi-dcp: context compression disabled: ${reason}. Every request is now sent uncompressed. ${hint}`;
  runtime.logger.diagnostic({ reason: "raw_context_sent", detail: reason });
  if (!runtime.warnedReasonCodes.has(reason)) {
    runtime.warnedReasonCodes.add(reason);
    ctx.ui?.notify?.(`pi-dcp: context transform disabled: ${reason}`);
  }
}

/**
 * Stop a raw request that cannot fit the model's context window.
 *
 * Why: on 2026-11-29 pi-dcp could not compress, sent the full 1M-token
 * history, and the provider rejected it. Pi then ran its overflow compaction,
 * which replaces the history the model sees with one summary. The user wants
 * DCP's own summaries kept, so pi-dcp stops that request instead and tells the
 * user how to recover. An aborted request is not an overflow, so Pi starts no
 * compaction and no retry (agent-session.js overflow and retry checks), and
 * the session settles and accepts the next prompt.
 *
 * - Only DCP failure paths call this. A model excluded by configuration keeps
 *   Pi's native overflow recovery, as the README promises.
 * - The estimate counts message text only, not the system prompt and tool
 *   definitions, so it is low rather than high. A request is blocked only
 *   when even this low estimate does not fit: a false block is unlikely, and
 *   a request near the limit still goes to Pi as before.
 * - `ctx.abort()` is not awaited: Pi's abort waits for the run to go idle,
 *   and the run waits for this handler, so awaiting it would deadlock.
 * - Pi still calls the provider after this handler returns, with an aborted
 *   signal. Returning only the last message makes sure the oversized history
 *   is never sent, even by a provider that ignores the signal.
 * - Without a working `ctx.abort()` the request cannot be stopped, so it goes
 *   out raw: a truncated request would answer the user without their history.
 *
 * The notice repeats on every blocked request (unlike noteRawSend), because
 * each one is a prompt the user sent and saw fail.
 */
function blockOversizedRawSend(runtime: DcpRuntime, ctx: ExtensionContext, messages: AgentMessage[], reason: string): AgentMessage[] {
  const contextWindow = ctx.model?.contextWindow || ctx.getContextUsage?.()?.contextWindow || 0;
  if (!contextWindow || typeof ctx.abort !== "function") return messages;
  const estimatedTokens = estimateTokens(messages).total;
  if (estimatedTokens < contextWindow) return messages;

  // Abort first: if it fails, nothing is stopped, and a truncated list would
  // make the model answer without its history. The raw send then goes out
  // as before and Pi's overflow recovery handles it.
  try { ctx.abort(); } catch { return messages; }
  runtime.logger.diagnostic({ reason: "raw_context_blocked", detail: reason, counts: { estimatedTokens, contextWindow } });
  const notice = [
    `pi-dcp stopped this request. pi-dcp could not compress the context (reason: ${reason}),`,
    `and the uncompressed request is about ${estimatedTokens.toLocaleString("en-US")} tokens,`,
    `larger than the model's context window (${contextWindow.toLocaleString("en-US")} tokens).`,
    "Sending it would fail and start Pi's automatic compaction.",
    "To recover: 1. Run /reload, then send your message again. pi-dcp rebuilds its state and usually compresses again.",
    "2. If the request is stopped again, run /compact. Pi's own compaction replaces older history with one summary;",
    "the older entries stay in the session file and in /tree.",
  ].join(" ");
  runtime.pendingFallbackNotice = notice;
  try { ctx.ui?.notify?.(notice, "error"); } catch { /* the saved notice still reports it */ }
  return messages.slice(-1);
}

/** Count one `context` request; a defined reason means it was sent raw. */
function recordContextOutcome(runtime: DcpRuntime, rawReason: string | undefined, join?: { missingExpected: number; unexpectedIncoming: number }): void {
  const stats = runtime.contextStats;
  stats.requests++;
  if (join) stats.lastJoin = { ...join };
  if (rawReason === undefined) return;
  stats.rawRequests++;
  stats.rawByReason[rawReason] = (stats.rawByReason[rawReason] || 0) + 1;
  stats.lastRawReason = rawReason;
  stats.lastRawTurn = runtime.turnCount;
}

/**
 * Name the likely cause when session messages were missing from the context
 * DCP received. DCP cannot see which extension changed them, only that the
 * exact projected messages did not arrive, so the hint stays conditional.
 */
function fallbackHint(join: { missingExpected: number } | undefined): string {
  if (join && join.missingExpected > 0) {
    return `${join.missingExpected} session message(s) did not reach pi-dcp unchanged; another extension's context handler may have changed them. See /dcp debug.`;
  }
  return "Restarting the session usually clears this. See /dcp debug.";
}

function recordOutgoingContextState(runtime: DcpRuntime, ctx: ExtensionContext): void {
  // Cache warming replays the last request without running DCP's context hook.
  // Capture the exact DCP state associated with that request so an operation
  // appended later cannot make Pi mistake the old transformed prefix as current.
  runtime.lastOutgoingContext = {
    generation: runtime.generation,
    dcpEnabled: runtime.valid && isEnabledForModel(runtime.config, ctx.model) && !runtime.mutationBlocked,
  };
}

function decideCacheWarming(event: CacheWarmingDecisionEvent, runtime: DcpRuntime, ctx: ExtensionContext): { action: "stop" } | undefined {
  // Pi owns cache economics. Never override its stop decision, and do not stop
  // for nudges: a delivered nudge is history that the replay repeats unchanged.
  if (event.action !== "warm") return undefined;
  const previous = runtime.lastOutgoingContext;
  const dcpEnabled = runtime.valid && isEnabledForModel(runtime.config, ctx.model) && !runtime.mutationBlocked;
  const reason: Extract<ReasonCode, `cache_warming_${string}`> | undefined = runtime.mutationBlocked
    ? "cache_warming_mutation_blocked"
    : previous && previous.generation !== runtime.generation
      ? "cache_warming_generation_changed"
      : previous && previous.dcpEnabled !== dcpEnabled
        ? "cache_warming_availability_changed"
        : undefined;
  if (!reason) return undefined;

  runtime.logger.diagnostic({
    reason,
    counts: {
      previous_generation: previous?.generation ?? -1,
      current_generation: runtime.generation,
      previous_enabled: previous?.dcpEnabled ? 1 : 0,
      current_enabled: dcpEnabled ? 1 : 0,
    },
  });
  return { action: "stop" };
}

function reconcileAvailability(state: ReducedState, index: { units: { entryIds: string[]; role: string; compressible: boolean }[] }, unprojectedEntryIds: ReadonlySet<string> = new Set()): ReducedState {
  const available = new Set(index.units.flatMap((unit) => unit.entryIds));
  const anchors = new Map<string, { beforeEntryId?: string; afterEntryId?: string }>();
  for (const block of state.blocks.values()) {
    const indexes = index.units.map((unit, position) => block.coverage.effectiveEntryIds.some((id) => unit.entryIds.includes(id)) ? position : -1).filter((position) => position >= 0);
    if (indexes.length) anchors.set(block.blockId, {
      beforeEntryId: index.units[Math.min(...indexes) - 1]?.entryIds.at(-1),
      afterEntryId: index.units[Math.max(...indexes) + 1]?.entryIds[0],
    });
  }
  const next = markAvailability(state, available, anchors, unprojectedEntryIds);
  const latestUser = Math.max(-1, ...index.units.map((unit, position) => unit.role === "user" ? position : -1));
  for (const block of next.blocks.values()) {
    const indexes = index.units.map((unit, position) => block.coverage.effectiveEntryIds.some((id) => unit.entryIds.includes(id)) ? position : -1).filter((position) => position >= 0);
    if (indexes.some((position) => position === latestUser || !index.units[position].compressible)) { block.available = false; block.active = false; }
  }
  return next;
}

async function persistBranchSavings(entries: readonly SessionEntry[], runtime: DcpRuntime): Promise<void> {
  const envelopes: OpEnvelope[] = [];
  for (const entry of entries) {
    if (entry.type !== "custom" || entry.customType !== OPERATION_CUSTOM_TYPE) continue;
    if (isOperationEnvelope(entry.data)) envelopes.push(entry.data);
  }
  await persistMissingSavingsBestEffort(envelopes, runtime.logger);
}

/**
 * Write the pending fallback notice into the transcript. `agent_settled` is the
 * first safe moment: the agent is no longer streaming, so Pi appends the custom
 * message directly instead of queuing it, and no tool-call/tool-result pair can
 * be split. The entry is persisted, so the degradation is still diagnosable
 * from the session file long after the toast is gone.
 */
function flushFallbackNotice(runtime: DcpRuntime, pi: ExtensionAPI): void {
  const notice = runtime.pendingFallbackNotice;
  if (!notice) return;
  runtime.pendingFallbackNotice = undefined;
  try {
    pi.sendMessage({ customType: "pi-dcp.v2.notification", content: notice, display: true }, { triggerTurn: false });
  } catch { /* a warning must never break the turn it is warning about */ }
}

function latestUserEntryId(ctx: ExtensionContext | undefined): string | undefined {
  if (!ctx) return undefined;
  const entries = ctx.sessionManager.buildContextEntries();
  return [...entries].reverse().find((entry) => entry.type === "message" && entry.message.role === "user")?.id;
}

function latestUserUnitKey(index: { units: { role: string; entryIds: string[] }[] }): string | undefined {
  const unit = [...index.units].reverse().find((candidate) => candidate.role === "user");
  return unit?.entryIds.at(-1);
}

/** Observe a new user boundary without treating assistant/tool loop turns as user work. */
function observeLatestUserTurn(userKey: string | undefined, runtime: DcpRuntime): void {
  if (!userKey || userKey === runtime.lastSeenUserUnitKey) return;
  if (runtime.lastSeenUserUnitKey !== undefined) {
    runtime.semanticUserTurnsSinceCompression++;
    runtime.semanticUserTurnsSinceNudge++;
    runtime.semanticIterationsSinceUserTurn = 0;
  }
  runtime.lastSeenUserUnitKey = userKey;
}

function lastAssistantContainsCompress(ctx: ExtensionContext | undefined): boolean {
  if (!ctx) return false;
  const last = [...ctx.sessionManager.getBranch()].reverse().find((entry) => entry.type === "message" && entry.message.role === "assistant");
  if (!last || last.type !== "message" || last.message.role !== "assistant") return false;
  return last.message.content.some((part) => part.type === "toolCall" && part.name === "compress");
}

/**
 * Stop DCP when persisted state no longer reduces. This used to set only
 * `runtime.valid = false`, so the readiness reason stayed a neutral
 * `state_invalidated` and the raw sends that followed could not say why.
 * disableRuntime records the real reason; the next raw send announces it.
 */
function invalidateOnCorruption(runtime: DcpRuntime, reason: string): void {
  disableRuntime(runtime, reason);
  setConfiguredCompressionTool(runtime, false);
}

function automaticNudgesAllowed(runtime: DcpRuntime): boolean {
  return !!runtime.lastReadiness?.ready && runtime.config.compress.permission !== "deny" && !isManualMode(runtime);
}

/** Record a nudge for the next transform to deliver. A nudge saves nothing itself, so it has no savings record. */
function requestNudge(decision: NudgeDecision, ctx: ExtensionContext, runtime: DcpRuntime, pi: ExtensionAPI): void {
  const branchAnchor = ctx.sessionManager.getLeafId();
  const nudgeKey = hashJson([branchAnchor, decision.kind, decision.type, runtime.generation]);
  if (runtime.reduced.nudges.has(nudgeKey)) return;
  const envelope = createEnvelope({ type: "nudge.requested", nudgeKey, kind: decision.kind, band: decision.type, branchAnchor, configGeneration: runtime.generation }, runtime.sessionId, VERSION, hashJson(["nudge", nudgeKey]));
  pi.appendEntry(OPERATION_CUSTOM_TYPE, envelope);
  runtime.reduced = reduceEnvelope(runtime.reduced, envelope);
  runtime.pendingNudge = { band: decision.type, kind: decision.kind, nudgeKey };
  runtime.lastNudgeTurn = runtime.turnCount;
  runtime.semanticUserTurnsSinceNudge = 0;
  runtime.semanticIterationsSinceNudge = 0;
}

/**
 * Nudge during a long task, on the request itself: a nudge decided when the
 * agent settles often arrives when the work is already done.
 *
 * `runtime.index` is still that of the previous request. It is used on purpose:
 * it leaves out the newest tool output, which the model has not read yet.
 */
function evaluateMidTaskNudge(ctx: ExtensionContext, runtime: DcpRuntime): void {
  const index = runtime.index;
  if (!index || !runtime.pi || runtime.pendingNudge || !automaticNudgesAllowed(runtime)) return;
  const turnsSinceNudge = runtime.lastNudgeTurn === undefined ? Number.POSITIVE_INFINITY : runtime.turnCount - runtime.lastNudgeTurn;
  if (!midTaskNudgeDue(runtime.semanticIterationsSinceUserTurn, turnsSinceNudge, runtime.config)) return;
  const usage = ctx.getContextUsage();
  if (usage?.tokens == null) return;
  const potential = estimatePotentialSavings(index, runtime.reduced, runtime.config, ctx.cwd, requestLayout(ctx.sessionManager.getBranch(), index.units, runtime.reduced)).estimatedSavingsTokens;
  if (!reachesSavingsShare(potential, usage.tokens, runtime.config)) return;
  const decision: NudgeDecision = { kind: "iteration", type: "soft", force: "soft" };
  runtime.lastNudgeEvaluation = {
    ...evaluateNudge(usage.tokens, runtime.config, usage.contextWindow || ctx.model?.contextWindow || 0, turnsSinceNudge, false, ctx.model?.id),
    reason: "ready",
    decision,
    potentialSavingsTokens: potential,
    userTurnsSinceCompression: runtime.semanticUserTurnsSinceCompression,
    iterationsSinceUserTurn: runtime.semanticIterationsSinceUserTurn,
    userTurnsSinceNudge: runtime.semanticUserTurnsSinceNudge,
    iterationsSinceNudge: runtime.semanticIterationsSinceNudge,
  };
  requestNudge(decision, ctx, runtime, runtime.pi);
}

async function onSettled(ctx: ExtensionContext, runtime: DcpRuntime, pi: ExtensionAPI): Promise<void> {
  // Flush before the model check: a raw send to a model DCP does not serve
  // must be announced as well.
  flushFallbackNotice(runtime, pi);
  if (!isEnabledForModel(runtime.config, ctx.model)) return;
  if (!runtime.valid) return;
  await runtime.mutex.runExclusive(async () => {
    try {
      const rebuilt = reconstructFromBranch(ctx.sessionManager.getBranch());
      if (rebuilt.state.corruptReason) { invalidateOnCorruption(runtime, rebuilt.state.corruptReason); return; }
      const projection = projectSessionManager(ctx.sessionManager);
      if (!projection.ok) return;
      const index = buildProtocolUnits(projection.messages);
      if (!("units" in index)) return;
      runtime.reduced = reconcileAvailability(rebuilt.state, index, projection.unprojectedEntryIds);
      observeLatestUserTurn(latestUserUnitKey(index), runtime);

      // Automatic strategies are explicitly gated here. Manual mode no longer
      // makes evaluateSettledStrategies silently discard the configured flag.
      //
      // This mutation must run before nudge creation, so the nudge is tagged with
      // the generation that beforeAgentStart will see. A settled pruning claim does
      // not bump `runtime.generation`: it takes effect only at the next compression,
      // which bumps the generation itself. The request therefore stays byte-identical,
      // and Pi's cache warming may keep replaying the last one. decideCacheWarming
      // would stop it on a generation change. Baselines are still cleared.
      const strategiesAllowed = !(isManualMode(runtime) && !runtime.config.manualMode.automaticStrategies);
      const suffixHash = hashJson(index.entries.slice(-64).map((entry) => entry.fingerprint));
      if (strategiesAllowed && suffixHash !== runtime.lastSettledSuffixHash) {
        const decisions = evaluateSettledStrategies(index, runtime.reduced, {
          cwd: ctx.cwd,
          protectedTools: [...runtime.config.strategies.deduplication.protectedTools],
          protectedFilePatterns: runtime.config.protectedFilePatterns,
          turnProtection: runtime.config.turnProtection,
          deduplication: runtime.config.strategies.deduplication.enabled,
          automaticStrategiesAllowed: !isManualMode(runtime) || runtime.config.manualMode.automaticStrategies,
        });
        if (decisions.length) {
          const envelope = createEnvelope({ type: "tools.pruned", decisions }, runtime.sessionId, VERSION, hashJson([runtime.sessionId, "settled", suffixHash, decisions]));
          pi.appendEntry(OPERATION_CUSTOM_TYPE, envelope);
          await persistSavingsBestEffort(envelope, runtime.logger);
          runtime.reduced = reduceEnvelope(runtime.reduced, envelope);
          if (runtime.reduced.corruptReason) { invalidateOnCorruption(runtime, runtime.reduced.corruptReason); return; }
          clearBaselines(runtime);
        }
        runtime.lastSettledSuffixHash = suffixHash;
      }

      // Evaluate and persist the nudge only after any generation-changing
      // settled work has completed. This keeps configGeneration equal to the
      // generation that beforeAgentStart will use for delivery.
      const usage = ctx.getContextUsage();
      const contextEvaluation = evaluateNudge(usage?.tokens, runtime.config, usage?.contextWindow || ctx.model?.contextWindow || 0, runtime.lastNudgeTurn === undefined ? Number.POSITIVE_INFINITY : runtime.turnCount - runtime.lastNudgeTurn, runtime.lastNudgeTurn === runtime.turnCount, ctx.model?.id);
      // The nudge estimate must see the same claims the request sees, so it uses the same branch placement.
      const potential = estimatePotentialSavings(index, runtime.reduced, runtime.config, ctx.cwd, requestLayout(ctx.sessionManager.getBranch(), index.units, runtime.reduced));
      const semanticEvaluation = evaluateSemanticNudge({
        userTurnsSinceCompression: runtime.semanticUserTurnsSinceCompression,
        iterationsSinceUserTurn: runtime.semanticIterationsSinceUserTurn,
        userTurnsSinceNudge: runtime.semanticUserTurnsSinceNudge,
        iterationsSinceNudge: runtime.semanticIterationsSinceNudge,
      }, potential.estimatedSavingsTokens, runtime.config, runtime.lastNudgeTurn === runtime.turnCount);
      const evaluation = gateContextNudgeOnEligibility(contextEvaluation.decision
        ? { ...contextEvaluation, potentialSavingsTokens: potential.estimatedSavingsTokens }
        : { ...semanticEvaluation, tokens: usage?.tokens, contextWindow: usage?.contextWindow || ctx.model?.contextWindow || 0, modelId: ctx.model?.id, min: contextEvaluation.min, max: contextEvaluation.max, critical: contextEvaluation.critical, turnsSinceNudge: contextEvaluation.turnsSinceNudge, potentialSavingsTokens: potential.estimatedSavingsTokens }, potential.estimatedSavingsTokens);
      runtime.lastNudgeEvaluation = evaluation;
      if (evaluation.decision && automaticNudgesAllowed(runtime)) requestNudge(evaluation.decision, ctx, runtime, pi);
    } catch {
      // Fail closed: the next request remains raw and no stale baseline is used.
    }
  });
}
