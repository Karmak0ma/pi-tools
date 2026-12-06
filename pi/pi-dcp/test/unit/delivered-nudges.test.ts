import { describe, expect, it } from "vitest";
import type { AgentMessage } from "@earendil-works/pi-agent-core";
import { insertDeliveredNudges } from "../../src/transform/nudges.ts";
import { createEnvelope, OPERATION_CUSTOM_TYPE } from "../../src/state/operations.ts";

const message = (text: string) => ({ role: "user", content: text, timestamp: 0 }) as AgentMessage;
const delivered = (id: string, text: string) => ({ id, type: "custom", customType: OPERATION_CUSTOM_TYPE, data: createEnvelope({ type: "nudge.delivered", nudgeKey: id, text }, "s", "0.2.0") });

describe("insertDeliveredNudges", () => {
  const messages = [message("a"), message("b")];
  const projected = [{ key: { entryId: "e1" } }, { key: { entryId: "e2" } }] as any;

  it("places a nudge after the last visible message before its entry", () => {
    const slots = messages.map((m) => [m]);
    insertDeliveredNudges(slots, projected, messages, [{ id: "e1" }, delivered("n1", "N1"), { id: "e2" }]);
    expect(slots[0].map((m: any) => m.content)).toEqual(["a", "N1"]);
    expect(slots[1]).toHaveLength(1);
  });

  it("drops the nudge with its anchor when a block covers the anchor", () => {
    // Covered: the slot holds a block summary (or nothing) instead of the message.
    const slots = [[message("summary")], [messages[1]]];
    insertDeliveredNudges(slots, projected, messages, [{ id: "e1" }, delivered("n1", "N1"), { id: "e2" }]);
    expect(slots[0]).toHaveLength(1);
  });

  it("skips messages that are not sent, such as system barriers", () => {
    const slots = messages.map((m) => [m]);
    insertDeliveredNudges(slots, projected, [messages[0], undefined], [{ id: "e1" }, { id: "e2" }, delivered("n1", "N1")]);
    expect(slots[0].map((m: any) => m.content)).toEqual(["a", "N1"]);
  });
});
