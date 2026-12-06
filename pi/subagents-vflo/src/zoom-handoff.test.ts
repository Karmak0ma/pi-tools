import { describe, expect, it } from "vitest";
import type { HerdrClient } from "./herdr.js";
import { ZoomHandoff } from "./zoom-handoff.js";

const SUB = "/sessions/pi-subagent-a/pi-subagent-b/s.jsonl";

/** Minimal Herdr: a pane list in order plus which pane is zoomed. */
class FakeTabs {
  panes: Array<{ paneId: string; tabId: string; sessionFile?: string }> = [];
  focused = "";
  zoomed = "";
  zoomCalls: string[] = [];

  async paneList() {
    return this.panes.map((p) => ({ ...p, focused: p.paneId === this.focused }));
  }
  async paneIsZoomed(paneId: string) {
    return this.zoomed === paneId && this.focused === paneId;
  }
  async paneZoom(paneId: string) {
    this.zoomCalls.push(paneId);
    if (!this.panes.some((p) => p.paneId === paneId)) throw new Error("pane_not_found");
    this.zoomed = paneId;
    this.focused = paneId;
  }
  /** Herdr's real behavior: closing the zoomed pane drops the zoom. */
  close(paneId: string) {
    this.panes = this.panes.filter((p) => p.paneId !== paneId);
    if (this.zoomed === paneId) {
      this.zoomed = "";
      this.focused = this.panes[0]?.paneId ?? "";
    }
  }
  /** The first ctrl+d: Pi exits, the pane stays as a shell without a session. */
  exitPi(paneId: string) {
    const pane = this.panes.find((p) => p.paneId === paneId)!;
    delete pane.sessionFile;
  }
}

/** p0 is the main (non-subagent) pane; the rest are subagents of any process. */
function setup(ids: string[], zoomed: string) {
  const tabs = new FakeTabs();
  tabs.panes = ids.map((paneId) => ({ paneId, tabId: "t1", ...(paneId === "p0" ? {} : { sessionFile: SUB }) }));
  tabs.zoomed = zoomed;
  tabs.focused = zoomed;
  const handoff = new ZoomHandoff(tabs as unknown as HerdrClient, 60_000);
  return { tabs, handoff };
}

describe("ZoomHandoff", () => {
  it("zooms the next subagent when the zoomed one closes", async () => {
    const { tabs, handoff } = setup(["p0", "p1", "p2", "p3"], "p2");
    await handoff.tick();
    tabs.close("p2");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p3");
  });

  it("hands off for panes this process never spawned", async () => {
    // Regression: nested agents are spawned by other Pi processes, and the
    // handoff must not depend on this process having called track().
    const { tabs, handoff } = setup(["p0", "p1", "p2"], "p1");
    handoff.track("p-unrelated");
    await handoff.tick();
    tabs.close("p1");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p2");
  });

  it("still hands off after Pi exited in the zoomed pane (shell only)", async () => {
    const { tabs, handoff } = setup(["p0", "p1", "p2"], "p1");
    await handoff.tick();
    tabs.exitPi("p1");
    await handoff.tick();
    tabs.close("p1");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p2");
  });

  it("wraps to the first subagent and never picks the main pane", async () => {
    const { tabs, handoff } = setup(["p0", "p1", "p2"], "p2");
    await handoff.tick();
    tabs.close("p2");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p1");
  });

  it("does nothing when the closed pane was not zoomed", async () => {
    // The user un-zoomed on purpose to see the split: do not force zoom back.
    const { tabs, handoff } = setup(["p0", "p1", "p2"], "");
    await handoff.tick();
    tabs.close("p2");
    await handoff.tick();
    expect(tabs.zoomCalls).toEqual([]);
  });

  it("does nothing when no other subagent is left", async () => {
    const { tabs, handoff } = setup(["p0", "p1"], "p1");
    await handoff.tick();
    tabs.close("p1");
    await handoff.tick();
    expect(tabs.zoomCalls).toEqual([]);
  });

  it("ignores subagents in other tabs", async () => {
    const { tabs, handoff } = setup(["p0", "p1", "p2"], "p1");
    tabs.panes[2].tabId = "t2";
    await handoff.tick();
    tabs.close("p1");
    await handoff.tick();
    expect(tabs.zoomCalls).toEqual([]);
  });

  it("keeps going when the first candidate closed at the same time", async () => {
    const { tabs, handoff } = setup(["p0", "p1", "p2", "p3"], "p1");
    await handoff.tick();
    tabs.close("p1");
    // p2 vanishes between the list and the zoom call.
    const list = tabs.paneList.bind(tabs);
    tabs.paneList = async () => {
      const result = await list();
      tabs.close("p2");
      return result;
    };
    await handoff.tick();
    expect(tabs.zoomed).toBe("p3");
  });

  it("survives a failing poll", async () => {
    const { tabs, handoff } = setup(["p0", "p1", "p2"], "p1");
    await handoff.tick();
    const list = tabs.paneList.bind(tabs);
    tabs.paneList = async () => { throw new Error("server_unavailable"); };
    await expect(handoff.tick()).resolves.toBeUndefined();
    tabs.paneList = list;
    tabs.close("p1");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p2");
  });
});
