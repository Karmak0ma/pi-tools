/**
 * Keeps the Herdr view full-screen on a subagent when the zoomed subagent's
 * pane is closed.
 *
 * WHY this exists: the user often zooms a subagent pane to watch it. (Spawns
 * do NOT zoom: zoom also focuses, and a spawn must not steal focus; see
 * spawnSubagentInHerdr.) Herdr clears the zoom when the zoomed pane closes
 * (verified live on 0.9.5: the tab goes back to the multi-pane split and
 * focus moves to the tab's first pane). A user who closes finished subagents
 * one by one (ctrl+d twice) then lands in the split view after each close
 * instead of the next subagent.
 *
 * WHY a separate watcher and not the child monitor: the monitor stops
 * polling when the task settles, but the pane stays open for the user (the
 * default "never_close" policy). The pane is closed long after the monitor is gone,
 * so only a watcher that outlives monitors can see it.
 *
 * WHY the watcher considers ALL subagent panes, not only the ones this Pi
 * process spawned: nested agents (orchestrator -> owner -> specialist) live
 * in one tab but are spawned by different Pi processes. A process that only
 * tracked its own children missed every close of a pane spawned by another
 * process, and also missed panes whose spawning Pi had already exited.
 * Subagent panes are recognized by their session file, which always lives
 * in a `pi-subagent-*` directory. Several processes may react to the same
 * close; that is harmless because they pick the same target from the same
 * pane order and `pane zoom --on` is idempotent.
 *
 * WHY a pane is remembered once seen: after the user exits Pi (first
 * ctrl+d) the pane is a plain shell with no session file. It is still a
 * subagent pane the user wants to close and be handed off from.
 *
 * WHY polling: Herdr has a socket event stream, but speaking its raw
 * protocol costs far more code than one cheap `pane list` call per tick.
 * The price is that the split view can flash for up to one interval before
 * the handoff zooms the next pane.
 */

import type { HerdrClient } from "./herdr.js";

/** Short on purpose: this is the visible flash time when a pane closes. */
const DEFAULT_INTERVAL_MS = 500;

/** Same marker as runner.ts createSubagentSessionDir. */
const SUBAGENT_DIR_MARKER = "pi-subagent-";

function isSubagentSession(sessionFile: string | undefined): boolean {
  return !!sessionFile && sessionFile.includes(`/${SUBAGENT_DIR_MARKER}`);
}

interface KnownPane {
  tabId: string;
  /** Was this pane the full-screen pane at the last poll? */
  zoomed: boolean;
}

export class ZoomHandoff {
  private readonly known = new Map<string, KnownPane>();
  /** Panes spawned by this process before the first poll could see them. */
  private readonly pendingSpawns = new Set<string>();
  /** Herdr's pane order at the last poll; gives the "next pane" after a close. */
  private lastOrder: string[] = [];
  private timer: ReturnType<typeof setInterval> | undefined;
  private tickInFlight = false;

  constructor(
    private readonly cli: HerdrClient,
    private readonly intervalMs = DEFAULT_INTERVAL_MS,
  ) {}

  /**
   * Make sure the watcher runs, and remember a freshly spawned pane. It has
   * no session file yet, so the poll could not recognize it as a subagent
   * pane otherwise.
   */
  track(paneId: string): void {
    this.pendingSpawns.add(paneId);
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

    // Learn subagent panes, whichever process spawned them.
    for (const pane of panes) {
      const spawnedHere = this.pendingSpawns.delete(pane.paneId);
      if (!spawnedHere && !isSubagentSession(pane.sessionFile)) continue;
      const entry = this.known.get(pane.paneId);
      if (entry) entry.tabId = pane.tabId;
      // Start as not zoomed: spawns no longer zoom, so a new pane is zoomed
      // only if the user zoomed it. The focus check below finds that out.
      else this.known.set(pane.paneId, { tabId: pane.tabId, zoomed: false });
    }

    // A spawn that vanished before the first poll has no known tab, so no
    // handoff is possible; just stop remembering it.
    for (const paneId of [...this.pendingSpawns]) {
      if (!live.has(paneId)) this.pendingSpawns.delete(paneId);
    }

    const closedWhileZoomed: Array<{ paneId: string; tabId: string }> = [];
    for (const [paneId, state] of [...this.known]) {
      const pane = live.get(paneId);
      if (!pane) {
        this.known.delete(paneId);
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

    // Nothing left to watch: stop. The next spawn (or a nested process's
    // spawn) starts a watcher again.
    if (this.known.size === 0 && this.pendingSpawns.size === 0 && this.timer) {
      clearInterval(this.timer);
      this.timer = undefined;
    }
  }

  /** Zoom the next known subagent pane of the same tab, in Herdr's pane order. */
  private async handOff(
    closed: { paneId: string; tabId: string },
    previousOrder: string[],
    live: Map<string, { paneId: string; tabId: string }>,
  ): Promise<void> {
    // Start after the closed pane's old position and wrap around, so closing
    // the second of three panes shows the third, and closing the last shows
    // the first.
    const start = previousOrder.indexOf(closed.paneId);
    const rotated = start < 0
      ? this.lastOrder
      : [...previousOrder.slice(start + 1), ...previousOrder.slice(0, start)];

    for (const paneId of rotated) {
      const state = this.known.get(paneId);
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
