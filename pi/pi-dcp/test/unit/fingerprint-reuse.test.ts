import { describe, expect, it } from "vitest";
import type { AgentMessage } from "@earendil-works/pi-agent-core";
import { fingerprintMessage, fingerprintSessionMessage } from "../../src/identity/fingerprint.ts";
import { fingerprintIncoming } from "../../src/identity/join.ts";
import type { ProjectedMessage } from "../../src/identity/types.ts";
import { copyPlain, sameContent } from "../../src/util/same-content.ts";

const user = (content: string): AgentMessage => ({ role: "user", content, timestamp: 1 });
const result = (details: unknown): AgentMessage => ({ role: "toolResult", toolCallId: "c1", toolName: "bash", isError: false, content: [{ type: "text", text: "ok" }], details, timestamp: 1 }) as AgentMessage;

function project(messages: readonly AgentMessage[]): ProjectedMessage[] {
  return messages.map((message, index) => ({ key: { kind: "entry", entryId: `e${index}`, projection: 0 }, message, fingerprint: fingerprintMessage(message), toolCallIds: [] }));
}

describe("fingerprint reuse", () => {
  it("takes the projection's fingerprint for equal content", () => {
    // Marked, so that a computed fingerprint would show.
    const expected = project([user("a"), user("b"), user("b"), user("c")]).map((item, index) => ({ ...item, fingerprint: `known-${index}` }));
    expect(fingerprintIncoming(structuredClone(expected.map((item) => item.message)), expected)).toEqual(["known-0", "known-1", "known-2", "known-3"]);
  });

  it("gives the same fingerprints as hashing, whatever happened to the input", () => {
    const messages = [user("a"), result({ path: "x", lines: [1, 2] }), user("b"), user("b"), user("c")];
    const expected = project(messages);
    const [a, b, c, d, e] = structuredClone(messages) as [AgentMessage, AgentMessage, AgentMessage, AgentMessage, AgentMessage];
    const inputs = [[a, b, c, d, e], [user("extra"), a, b, user("extra"), c, d, e], [b, d, e], [a, user("changed"), c, d, e], [e, d, c, b, a], [a, a, b], []];
    for (const input of inputs) expect(fingerprintIncoming(input, expected)).toEqual(input.map(fingerprintMessage));
  });

  it("goes on after a changed and a missing message", () => {
    const messages = [user("a"), user("b"), user("c"), user("d"), user("e")];
    const expected = project(messages);
    expected[4] = { ...expected[4]!, fingerprint: "known" };
    expect(fingerprintIncoming([user("a"), user("changed"), user("d"), user("e")], expected).at(-1)).toBe("known");
  });

  it("hashes a session message again when it was changed in place", () => {
    const message = result({ lines: [1, 2] }) as any;
    const before = fingerprintSessionMessage(message);
    expect(fingerprintSessionMessage(message)).toBe(before);
    message.details.lines.push(3);
    expect(fingerprintSessionMessage(message)).toBe(fingerprintMessage(message));
    expect(fingerprintSessionMessage(message)).not.toBe(before);
  });
});

describe("sameContent", () => {
  it("compares plain data by content", () => {
    const value = { a: [1, "x", null, undefined], b: { c: true } };
    expect(sameContent(value, structuredClone(value))).toBe(true);
    expect(sameContent(value, value)).toBe(true);
    expect(sameContent(value, copyPlain(value))).toBe(true);
    for (const other of [{ ...value, b: { c: 1 } }, { a: value.a }, { ...value, d: undefined }, { ...value, a: [1, "x", null] }, null, "x"]) {
      expect(sameContent(value, other)).toBe(false);
      expect(sameContent(other, value)).toBe(false);
    }
  });

  it("leaves what a fingerprint treats specially to the fingerprint", () => {
    const shared = { x: 1 };
    const cycle: Record<string, unknown> = {};
    cycle.self = cycle;
    // The first three have other fingerprints than equal-looking plain data.
    for (const value of [{ a: shared, b: shared }, { at: new Date(0) }, { call: () => 1 }, cycle, { list: [, 1] }]) {
      expect(sameContent(value, value)).toBe(false);
      expect(sameContent(value, copyPlain(value))).toBe(false);
    }
  });
});
