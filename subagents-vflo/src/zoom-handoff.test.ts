import { describe, expect, it } from "vitest";
import type { HerdrClient } from "./herdr.js";
import { ZoomHandoff } from "./zoom-handoff.js";

/** Minimal Herdr: a pane list in order plus which pane is zoomed. */
class FakeTabs {
  panes: Array<{ paneId: string; tabId: string }> = [];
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
}

function setup(ids: string[], zoomed: string) {
  const tabs = new FakeTabs();
  tabs.panes = ids.map((paneId) => ({ paneId, tabId: "t1" }));
  tabs.zoomed = zoomed;
  tabs.focused = zoomed;
  const handoff = new ZoomHandoff(tabs as unknown as HerdrClient, 60_000);
  for (const id of ids.slice(1)) handoff.track(id, id === zoomed);
  return { tabs, handoff };
}

describe("ZoomHandoff", () => {
  it("zooms the next subagent when the zoomed one closes", async () => {
    // p0 is the parent (not tracked); p1..p3 are subagents; p2 is zoomed.
    const { tabs, handoff } = setup(["p0", "p1", "p2", "p3"], "p2");
    await handoff.tick();
    tabs.close("p2");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p3");
  });

  it("wraps to the first subagent and never picks the parent", async () => {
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
    const list = tabs.paneList.bind(tabs);
    tabs.paneList = async () => { throw new Error("server_unavailable"); };
    await expect(handoff.tick()).resolves.toBeUndefined();
    tabs.paneList = list;
    await handoff.tick();
    tabs.close("p1");
    await handoff.tick();
    expect(tabs.zoomed).toBe("p2");
  });
});
