import type { AgentMessage } from "@earendil-works/pi-agent-core";
import { sameContent } from "../util/same-content.ts";
import { fingerprintMessage } from "./fingerprint.ts";
import type { ProjectedMessage, JoinResult } from "./types.ts";

/**
 * Fingerprint the `context` input once per request; the pipeline passes the
 * result to both the join and, on failure, the mismatch diagnostic.
 *
 * Pi structured-clones the input before extension handlers run, so these are
 * never the projection's objects. Most still have the content of one, in the
 * same order, and take its fingerprint. The others are hashed: extras, and
 * what an earlier handler changed.
 */
export function fingerprintIncoming(incoming: readonly AgentMessage[], expected: readonly ProjectedMessage[] = []): string[] {
  let next = 0;
  let positions: Map<string, number> | undefined;
  return incoming.map((message) => {
    const candidate = expected[next];
    if (candidate && sameContent(message, candidate.message)) {
      next++;
      return candidate.fingerprint;
    }
    const fingerprint = fingerprintMessage(message);
    // Go on behind the message it is, if any: some before it may be missing.
    positions ??= new Map(expected.map((item, index) => [item.fingerprint, index]));
    next = Math.max(next, (positions.get(fingerprint) ?? -1) + 1);
    return fingerprint;
  });
}

export function joinProjectedMessages(expected: readonly ProjectedMessage[], incoming: readonly AgentMessage[], incomingFingerprints: readonly string[] = fingerprintIncoming(incoming, expected)): JoinResult {
  // Duplicate fingerprints among `expected` are not preemptively rejected:
  // equal-fingerprint messages are content-identical by construction, so any
  // order-preserving pairing between them produces the same labeled output.
  // The search below still fails closed on genuine ambiguity (0 or >1
  // strictly-increasing solutions) — e.g. an inserted extra that duplicates
  // an expected fingerprint and creates a second valid mapping.
  const positions = positionsByFingerprint(incomingFingerprints);
  const none: number[] = [];
  const candidates = expected.map((item) => positions.get(item.fingerprint) ?? none);
  const solutions: number[][] = [];
  search(candidates, 0, -1, [], solutions, 2);
  if (solutions.length !== 1) return { ok: false, reason: "join_ambiguous" };
  const mapping = solutions[0];
  const seenCalls = new Set<string>();
  for (const message of incoming) if (message.role === "assistant") for (const part of message.content) if (part.type === "toolCall") { if (seenCalls.has(part.id)) return { ok: false, reason: "protocol_invalid" }; seenCalls.add(part.id); }
  return { ok: true, incomingByExpected: mapping };
}
export interface JoinMismatch {
  /** Session messages Pi projected but that did not reach DCP's `context` input unchanged. */
  missingExpected: number;
  /** Incoming messages that match no projected session message (other extensions' extras). */
  unexpectedIncoming: number;
}

/**
 * Count fingerprint differences between the projection and the incoming
 * context, as multisets. This is diagnostic only: it explains a raw fallback
 * to the user, and never influences whether the join is accepted.
 *
 * A nonzero `missingExpected` is the useful signal. DCP tolerates added
 * messages, but a session message that is absent from its input was changed or
 * removed before DCP saw it - usually by an earlier `context` handler.
 */
export function describeJoinMismatch(expected: readonly ProjectedMessage[], incoming: readonly AgentMessage[], incomingFingerprints: readonly string[] = fingerprintIncoming(incoming, expected)): JoinMismatch {
  const available = new Map<string, number>();
  for (const fingerprint of incomingFingerprints) available.set(fingerprint, (available.get(fingerprint) || 0) + 1);
  let missingExpected = 0;
  for (const item of expected) {
    const count = available.get(item.fingerprint) || 0;
    if (count > 0) available.set(item.fingerprint, count - 1);
    else missingExpected++;
  }
  let unexpectedIncoming = 0;
  for (const count of available.values()) unexpectedIncoming += count;
  return { missingExpected, unexpectedIncoming };
}

/**
 * Map each fingerprint to its incoming positions, in ascending order.
 *
 * Each list is exactly what a full scan of the input would return for that
 * fingerprint, so the join's search sees the same candidates as before. The
 * earlier per-message scan cost expected x incoming comparisons and array
 * allocations on every request (measured 35 ms of a real 1600-message
 * request, now under 2 ms). Lists are shared between expected messages with
 * the same fingerprint; the search only reads them.
 */
function positionsByFingerprint(fingerprints: readonly string[]): Map<string, number[]> {
  const positions = new Map<string, number[]>();
  fingerprints.forEach((fingerprint, index) => {
    const list = positions.get(fingerprint);
    if (list) list.push(index);
    else positions.set(fingerprint, [index]);
  });
  return positions;
}

function search(candidates: readonly number[][], position: number, previous: number, current: number[], solutions: number[][], limit: number): void {
  if (solutions.length >= limit) return;
  if (position === candidates.length) { solutions.push([...current]); return; }
  for (const candidate of candidates[position]) { if (candidate <= previous) continue; current.push(candidate); search(candidates, position + 1, candidate, current, solutions, limit); current.pop(); }
}
