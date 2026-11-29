/**
 * Keeps the Herdr view full-screen on a subagent when the zoomed subagent's
 * pane is closed.
 *
 * WHY this exists: every spawn zooms the new child pane (see
 * spawnSubagentInHerdr). Herdr clears the zoom when the zoomed pane closes
 * (verified live on 0.9.5: the tab goes back to the multi-pane split and
 * focus moves to the tab's first pane). A user who closes finished subagents
 * one by one (ctrl+d twice) then lands in the split view after each close
 * instead of the next subagent.
 *
 * WHY a separate watcher and not the child monitor: the monitor stops
 * polling when the task settles, but the pane stays open for the user (the
 * "always-open" policy). The pane is closed long after the monitor is gone,
 * so only a watcher that outlives monitors can see it.
 *
 * WHY polling: Herdr has a socket event stream, but speaking its raw
 * protocol costs far more code than one cheap `pane list` call per tick.
 * The price is that the split view can flash for up to one interval before
 * the handoff zooms the next pane.
 *
 * Scope: only panes spawned by THIS Pi process are tracked and eligible as
 * handoff targets. Panes of other processes (a grandchild's children) are
 * handled by their own process's watcher. When no tracked sibling is left,
 * the handoff does nothing and Herdr's default layout applies.
 */

import type { HerdrClient } from "./herdr.js";

/** Short on purpose: this is the visible flash time when a pane closes. */
const DEFAULT_INTERVAL_MS = 500;

interface TrackedPane {
  /** Unknown until the first poll sees the pane; needed to pick same-tab siblings. */
  tabId: string | undefined;
  /** Was this pane the full-screen pane at the last poll? */
  zoomed: boolean;
}

export class ZoomHandoff {
  private readonly tracked = new Map<string, TrackedPane>();
  /** Herdr's pane order at the last poll; gives the "next pane" after a close. */
  private lastOrder: string[] = [];
  private timer: ReturnType<typeof setInterval> | undefined;
  private tickInFlight = false;

  constructor(
    private readonly cli: HerdrClient,
    private readonly intervalMs = DEFAULT_INTERVAL_MS,
  ) {}

  /**
   * Start watching a pane. `zoomed` is true for a freshly spawned child: the
   * spawn just zoomed it, and a startup failure may close it before the first
   * poll could observe the zoom.
   */
  track(paneId: string, zoomed = true): void {
    this.tracked.set(paneId, { tabId: undefined, zoomed });
    if (this.timer) return;
    this.timer = setInterval(() => void this.tick(), this.intervalMs);
    // Unref'd: a watcher must never keep the parent process alive.
    this.timer.unref?.();
  }

  /** One poll. Public so tests can drive it without timers. */
  async tick(): Promise<void> {
    if (this.tickInFlight) return;
    this.tickInFlight = true;
    try {
      await this.poll();
    } catch {
      // A failed poll (server restart, transient CLI error) must not kill the
      // watcher or surface anywhere: this feature is cosmetic. Next tick retries.
    } finally {
      this.tickInFlight = false;
    }
  }

  private async poll(): Promise<void> {
    const panes = await this.cli.paneList();
    const live = new Map(panes.map((pane) => [pane.paneId, pane]));
    const previousOrder = this.lastOrder;
    this.lastOrder = panes.map((pane) => pane.paneId);

    const closedWhileZoomed: Array<{ paneId: string; tabId: string | undefined }> = [];
    for (const [paneId, state] of [...this.tracked]) {
      const pane = live.get(paneId);
      if (!pane) {
        this.tracked.delete(paneId);
        if (state.zoomed) closedWhileZoomed.push({ paneId, tabId: state.tabId });
        continue;
      }
      state.tabId = pane.tabId;
      // Zoom always focuses the zoomed pane, so only the focused pane can be
      // the zoomed one. This skips the extra layout call for all other panes.
      if (!pane.focused) {
        state.zoomed = false;
        continue;
      }
      try {
        state.zoomed = await this.cli.paneIsZoomed(paneId);
      } catch {
        // Keep the old belief: the pane was just listed, so this is transient.
      }
    }

    for (const closed of closedWhileZoomed) {
      await this.handOff(closed, previousOrder, live);
    }

    if (this.tracked.size === 0 && this.timer) {
      clearInterval(this.timer);
      this.timer = undefined;
    }
  }

  /** Zoom the next tracked pane of the same tab, in Herdr's pane order. */
  private async handOff(
    closed: { paneId: string; tabId: string | undefined },
    previousOrder: string[],
    live: Map<string, { paneId: string; tabId: string }>,
  ): Promise<void> {
    // Without the tab we cannot tell a sibling from an unrelated pane.
    if (!closed.tabId) return;

    // Start after the closed pane's old position and wrap around, so closing
    // the second of three panes shows the third, and closing the last shows
    // the first.
    const start = previousOrder.indexOf(closed.paneId);
    const rotated = start < 0
      ? this.lastOrder
      : [...previousOrder.slice(start + 1), ...previousOrder.slice(0, start)];

    for (const paneId of rotated) {
      const state = this.tracked.get(paneId);
      if (!state || live.get(paneId)?.tabId !== closed.tabId) continue;
      try {
        await this.cli.paneZoom(paneId);
        state.zoomed = true;
        return;
      } catch {
        // The candidate may have closed since the poll; try the next one.
      }
    }
  }
}

/**
 * One watcher per Herdr client, shared by every spawn and resume that uses it,
 * so a single timer serves all panes of a Pi process.
 */
const watchers = new WeakMap<HerdrClient, ZoomHandoff>();

export function zoomHandoffFor(cli: HerdrClient): ZoomHandoff {
  let watcher = watchers.get(cli);
  if (!watcher) {
    watcher = new ZoomHandoff(cli);
    watchers.set(cli, watcher);
  }
  return watcher;
}
