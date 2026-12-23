import { expect, it } from "vitest";
import { activationCommand } from "../../src/commands/blocks.ts";
import { manualCommand } from "../../src/commands/manual.ts";
import { defaults } from "../../src/config/defaults.ts";
import { createRuntime, isManualMode } from "../../src/runtime.ts";
import { createEnvelope, OPERATION_CUSTOM_TYPE } from "../../src/state/operations.ts";
import { reconstructFromBranch } from "../../src/state/reconstruct.ts";
import { reduceEnvelope } from "../../src/state/reducer.ts";

function session() {
  const branch: any[] = [];
  const pi = { appendEntry: (customType: string, data: unknown) => { branch.push({ type: "custom", customType, data }); } } as any;
  const runtime = createRuntime(pi);
  runtime.sessionId = "session-1";
  runtime.config = structuredClone(defaults) as any;
  const ctx = { ui: { notify: () => {} } } as any;
  // What every settle does: state comes from the branch alone.
  const replay = () => { runtime.reduced = reconstructFromBranch(branch).state; };
  return { pi, runtime, ctx, replay };
}

it("applies every manual command, also one that repeats an earlier one", async () => {
  const { pi, runtime, ctx, replay } = session();
  for (const [args, expected] of [["on", true], ["off", false], ["on", true], ["off", false]] as const) {
    await manualCommand(args, ctx, pi, runtime);
    expect(isManualMode(runtime)).toBe(expected);
    replay();
    expect(isManualMode(runtime)).toBe(expected);
  }
});

it("keeps the manualMode.enabled setting after a replay, until the user chooses", async () => {
  const { pi, runtime, ctx, replay } = session();
  runtime.config.manualMode.enabled = true;
  replay();
  expect(isManualMode(runtime)).toBe(true);
  // An operation that is not a choice of the user must not end the setting.
  pi.appendEntry(OPERATION_CUSTOM_TYPE, createEnvelope({ type: "tools.pruned", decisions: [] }, "session-1", "test"));
  replay();
  expect(isManualMode(runtime)).toBe(true);
  await manualCommand("off", ctx, pi, runtime);
  replay();
  expect(isManualMode(runtime)).toBe(false);
});

it("decompresses and recompresses one block more than once", async () => {
  const { pi, runtime, ctx, replay } = session();
  const created = createEnvelope({
    type: "compression.created", runId: "run", mode: "range", toolCallId: "call", snapshotHash: "hash",
    model: { provider: "p", id: "m", api: "a" },
    blocks: [{
      blockId: "block", ordinal: 0, topic: "topic", summary: "s", authoredSummary: "s", estimatedSummaryTokens: 1,
      coverage: { directEntryIds: ["e1"], effectiveEntryIds: ["e1"], directToolCallIds: [], effectiveToolCallIds: [] },
      anchor: {}, consumedBlockIds: [], nestedDepth: 0,
    }],
  }, "session-1", "test");
  pi.appendEntry(OPERATION_CUSTOM_TYPE, created);
  runtime.reduced = reduceEnvelope(runtime.reduced, created);
  for (const active of [false, true, false, true]) {
    await activationCommand("1", active, ctx, pi, runtime);
    expect(runtime.reduced.blocks.get("block")?.active).toBe(active);
    replay();
    expect(runtime.reduced.corruptReason).toBeUndefined();
    expect(runtime.reduced.blocks.get("block")?.active).toBe(active);
  }
});
