import { describe, expect, it, vi } from "vitest";
import { buildSessionProjection } from "@earendil-works/pi-coding-agent";
import { registerLifecycle } from "../../src/lifecycle.ts";
import { createRuntime } from "../../src/runtime.ts";

/**
 * Regression for the 2026-11-29 incident: a `/fork` failed inside Pi after
 * `session_before_fork` had fired. Pi never sent `session_start`, so DCP's
 * `mutationBlocked` flag stayed on and every later request went out
 * uncompressed with no notice until a 1M-token request overflowed the model.
 *
 * Two guarantees are tested here:
 * - a block left behind by an unfinished session replacement clears itself at
 *   the next agent start;
 * - every uncompressed send is announced in the transcript, whatever the cause.
 */
function setup() {
  const handlers = new Map<string, (event: any, ctx: any) => any>();
  const pi = {
    on: (name: string, handler: any) => handlers.set(name, handler),
    getActiveTools: () => [],
    setActiveTools: vi.fn(),
    appendEntry: vi.fn(),
    sendMessage: vi.fn(),
  } as any;
  const runtime = createRuntime(pi);
  runtime.sessionId = "raw-visibility";
  runtime.logger = { diagnostic: vi.fn() };
  registerLifecycle(pi, runtime);
  const messages = [
    { role: "user", content: "first", timestamp: 1 },
    { role: "assistant", content: [{ type: "text", text: "done" }], provider: "test", model: "model", api: "test", stopReason: "stop", timestamp: 2 },
    { role: "user", content: "latest", timestamp: 3 },
  ] as any[];
  const entries = messages.map((message, index) => ({ type: "message", id: `entry-${index + 1}`, parentId: index ? `entry-${index}` : null, timestamp: new Date(index + 1).toISOString(), message }));
  const ctx = {
    cwd: "/tmp",
    ui: { notify: vi.fn() },
    model: { provider: "test", id: "model", api: "test", contextWindow: 10_000 },
    getContextUsage: () => ({ tokens: null, contextWindow: 10_000 }),
    sessionManager: {
      buildSessionProjection: () => buildSessionProjection(entries as any, "entry-3"),
      buildContextEntries: () => entries,
      getBranch: () => entries,
      getLeafId: () => "entry-3",
      getSessionId: () => "raw-visibility",
      getSessionFile: () => undefined,
    },
  } as any;
  const fire = (name: string, event: any = {}) => handlers.get(name)!(event, ctx);
  const send = () => fire("context", { messages });
  const notices = () => pi.sendMessage.mock.calls
    .map(([message]: any[]) => message)
    .filter((message: any) => message.customType === "pi-dcp.v2.notification")
    .map((message: any) => message.content as string);
  return { runtime, pi, ctx, fire, send, notices };
}

describe("raw send visibility", () => {
  it("clears a block left by a failed fork at the next agent start (regression: 2026-11-29)", async () => {
    const h = setup();
    // The fork announces itself and then fails: no session_start follows.
    await h.fire("session_before_fork");

    await h.send();
    expect(h.runtime.contextStats.rawByReason).toEqual({ mutation_blocked: 1 });
    await h.fire("agent_settled");
    expect(h.notices()).toHaveLength(1);
    expect(h.notices()[0]).toContain("mutation_blocked");

    // A new prompt cannot start while a replacement is still running, so the
    // block is stale here and must not outlive the failed operation.
    await h.fire("before_agent_start", { systemPromptOptions: { sections: {} } });
    expect(h.runtime.mutationBlocked).toBe(false);

    await h.send();
    expect(h.runtime.contextStats).toMatchObject({ requests: 2, rawRequests: 1 });
    await h.fire("agent_settled");
    expect(h.notices().at(-1)).toContain("resumed");
  });

  it("keeps the block after shutdown", async () => {
    const h = setup();
    await h.fire("session_shutdown");
    await h.fire("before_agent_start", { systemPromptOptions: { sections: {} } });
    expect(h.runtime.mutationBlocked).toBe(true);
  });

  it("announces a raw send from an invalid runtime once per reason", async () => {
    const h = setup();
    h.runtime.valid = false;
    h.runtime.lastReadiness = { ready: false, reason: "state_conflict", generation: h.runtime.generation };

    await h.send();
    await h.send();
    await h.fire("agent_settled");
    await h.send();
    await h.fire("agent_settled");

    expect(h.notices()).toHaveLength(1);
    expect(h.notices()[0]).toContain("state_conflict");
    expect(h.runtime.logger.diagnostic).toHaveBeenCalledWith(expect.objectContaining({ reason: "raw_context_sent", detail: "state_conflict" }));
  });

  it("announces a raw send for a model that DCP does not serve", async () => {
    const h = setup();
    h.runtime.config.disabledModels = ["test/model"];

    await h.send();
    await h.fire("agent_settled");

    expect(h.runtime.contextStats.rawByReason).toEqual({ model_disabled: 1 });
    expect(h.notices()).toHaveLength(1);
    expect(h.notices()[0]).toContain("model_disabled");
  });

  it("stops a raw request that cannot fit the context window and tells the user how to recover", async () => {
    const h = setup();
    h.ctx.abort = vi.fn();
    // Any real history is larger than a one-token window.
    h.ctx.model = { ...h.ctx.model, contextWindow: 1 };
    await h.fire("session_before_fork");

    const result = await h.send();

    // Abort, not a thrown error: Pi catches handler errors and sends anyway.
    expect(h.ctx.abort).toHaveBeenCalledTimes(1);
    // Even if a provider ignored the aborted signal, the oversized history
    // must not leave the machine.
    expect(result.messages).toHaveLength(1);
    expect(h.runtime.logger.diagnostic).toHaveBeenCalledWith(expect.objectContaining({ reason: "raw_context_blocked", detail: "mutation_blocked" }));
    await h.fire("agent_settled");
    const notice = h.notices().at(-1)!;
    expect(notice).toContain("mutation_blocked");
    expect(notice).toContain("/reload");
    expect(notice).toContain("/compact");

    // Every blocked attempt explains itself again, not only the first.
    await h.send();
    await h.fire("agent_settled");
    expect(h.ctx.abort).toHaveBeenCalledTimes(2);
    expect(h.notices().filter((text: string) => text.includes("/compact"))).toHaveLength(2);
  });

  it("lets a raw request through when it fits, or when the model is excluded by configuration", async () => {
    const h = setup();
    h.ctx.abort = vi.fn();
    await h.fire("session_before_fork");
    expect((await h.send()).messages).toHaveLength(3);

    // Excluded models rely on Pi's own overflow recovery by design (README).
    const excluded = setup();
    excluded.ctx.abort = vi.fn();
    excluded.ctx.model = { ...excluded.ctx.model, contextWindow: 1 };
    excluded.runtime.config.disabledModels = ["test/model"];
    expect((await excluded.send()).messages).toHaveLength(3);

    expect(h.ctx.abort).not.toHaveBeenCalled();
    expect(excluded.ctx.abort).not.toHaveBeenCalled();
  });

  it("makes a settled state corruption visible instead of silently invalidating", async () => {
    const h = setup();
    // An operation the reducer rejects: settle must record why DCP stopped.
    const bad = { type: "custom", customType: "pi-dcp.v2.operation", id: "bad-op", parentId: "entry-3", timestamp: new Date(4).toISOString(), data: { schema: 999 } };
    h.ctx.sessionManager.getBranch = () => [...h.ctx.sessionManager.buildContextEntries(), bad];

    await h.fire("agent_settled");
    expect(h.runtime.valid).toBe(false);
    expect(h.runtime.lastReadiness?.reason).toBe("state_schema_unknown");

    await h.send();
    await h.fire("agent_settled");
    expect(h.notices().at(-1)).toContain("state_schema_unknown");
  });
});
