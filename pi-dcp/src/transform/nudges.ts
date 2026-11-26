import type { AgentMessage } from "@earendil-works/pi-agent-core";
import type { ProjectedMessage } from "../identity/types.ts";
import { isOperationEnvelope, OPERATION_CUSTOM_TYPE } from "../state/operations.ts";

/**
 * Re-insert every delivered nudge at the place it was first sent.
 *
 * Why. A reply's signed reasoning is bound to the exact history before it. The
 * reply to a nudged request saw the nudge, so every later request must show the
 * same nudge at the same place, or the provider drops that reasoning. See the
 * NudgeDelivered comment in state/operations.ts.
 *
 * Placement. The lifecycle appends the `nudge.delivered` entry just before the
 * request that first carries the nudge. On that request and every later one, the
 * nudge follows the last provider-visible message that precedes the entry on the
 * branch. One rule for the first request and all later ones means the bytes are
 * equal by construction, and replay after a reload equals live.
 *
 * A nudge whose anchor message is covered by an active block disappears with it:
 * the compression already changed history from the block start on, so the nudge
 * adds no new change point. A nudge before any visible message is skipped.
 *
 * `byProjectedIndex` is changed in place. `emitted[i]` is the output message for
 * projected index i, or undefined when the message is not sent (system barriers).
 */
export function insertDeliveredNudges(
  byProjectedIndex: AgentMessage[][],
  projected: readonly ProjectedMessage[],
  emitted: readonly (AgentMessage | undefined)[],
  branch: readonly { id: string; type?: string; customType?: string; data?: unknown }[],
): void {
  const projectedIndexByEntry = new Map<string, number>();
  projected.forEach((item, index) => { if (emitted[index]) projectedIndexByEntry.set(item.key.entryId, index); });
  let anchor: number | undefined;
  // One nudge per key, even if a key was ever recorded twice.
  const placed = new Set<string>();
  for (const entry of branch) {
    const index = projectedIndexByEntry.get(entry.id);
    if (index !== undefined) {
      anchor = index;
      continue;
    }
    if (entry.type !== "custom" || entry.customType !== OPERATION_CUSTOM_TYPE || !isOperationEnvelope(entry.data)) continue;
    const operation = entry.data.operation;
    if (operation.type !== "nudge.delivered" || anchor === undefined || placed.has(operation.nudgeKey)) continue;
    placed.add(operation.nudgeKey);
    const slot = byProjectedIndex[anchor];
    // Covered by a block: the slot is empty or holds the summary instead of the message.
    if (!slot || !slot.includes(emitted[anchor]!)) continue;
    slot.push(nudgeMessage(operation.text));
  }
}

/**
 * The wire form of a nudge. Pi's convertToLlm maps the custom role to a user
 * message. Every field is fixed so the same text always gives the same bytes.
 */
export function nudgeMessage(text: string): AgentMessage {
  return {
    role: "custom",
    customType: "pi-dcp.v2.nudge",
    display: false,
    timestamp: 0,
    content: text,
  } as AgentMessage;
}
