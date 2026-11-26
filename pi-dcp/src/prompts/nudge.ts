import { type DcpRuntime } from "../runtime.ts";
import { createEnvelope, OPERATION_CUSTOM_TYPE } from "../state/operations.ts";
import { reduceEnvelope } from "../state/reducer.ts";
import { hashJson } from "../util/hash.ts";
import { stableNudgeText, type NudgeKind, type NudgeType } from "../transform/metadata.ts";

/** Marker every nudge message starts with. */
export const NUDGE_PREFIX = "[pi-dcp nudge]";

/**
 * Deliver the pending nudge, if any, by recording a `nudge.delivered` entry. The
 * transform that runs next places the nudge after the last visible message, and
 * every later request keeps it there (see transform/nudges.ts). Returns whether
 * a nudge was recorded.
 *
 * Why the entry is appended before the transform. The transform's baseline
 * records the session leaf, and the compress tool accepts a call only when the
 * calling assistant message's parent is that leaf (compression/tool.ts). The
 * entry must therefore already be the leaf when the baseline is taken, or a
 * compress call made in answer to the nudge would fail.
 *
 * Why a nudge stays in history. See NudgeDelivered in state/operations.ts: the
 * reply reasons with the nudge in its history, so removing the nudge later makes
 * the provider drop that reasoning.
 *
 * Why a nudge is a message and not system prompt text. Anthropic prompt caching
 * is a prefix hierarchy (tools, then system, then messages), so a byte that
 * changes in the system channel invalidates the cache for the whole
 * conversation. A message appended at the tail only extends the prefix.
 *
 * Readiness gate. The nudge is recorded only when the previous transform was
 * ready. A pending nudge never survives a failed or invalidated transform: it
 * is cleared either way and re-derived from settled state.
 */
export function deliverPendingNudge(runtime: DcpRuntime): boolean {
  const pending = runtime.pendingNudge;
  runtime.pendingNudge = undefined;
  if (!pending || !runtime.lastReadiness?.ready || !runtime.pi) return false;
  const text = `${NUDGE_PREFIX} ${stableNudgeText(pending.band as NudgeType, (pending.kind || "context") as NudgeKind)}`;
  const envelope = createEnvelope({ type: "nudge.delivered", nudgeKey: pending.nudgeKey, text }, runtime.sessionId, "0.2.0", hashJson(["nudge-delivered", pending.nudgeKey]));
  runtime.pi.appendEntry(OPERATION_CUSTOM_TYPE, envelope);
  runtime.reduced = reduceEnvelope(runtime.reduced, envelope);
  return true;
}
