/**
 * Pane-tree termination for Herdr-hosted subagents.
 *
 * WHY this exists: a Herdr child is a separate `pi` process in its OWN pane,
 * whose parent is the pane shell, not the parent pi. Nested subagents are
 * spawned by the child pi into further panes. Nothing in the process tree
 * links them to the top session, so "kill the child" never reached the
 * grandchildren, and merely detaching from a pane (the old abort) left the
 * whole tree working. The only reliable link is the filesystem: a child pi
 * stores its session under the `--session-dir` we gave it, and the
 * descendants it spawns create their `pi-subagent-*` directories below that
 * directory (see createSubagentSessionDir). Every Herdr spawn writes a
 * marker file with its pane id into its own session dir, so the set of panes
 * owned by one task is exactly the markers found in its directory subtree.
 * Nothing outside that subtree is ever touched.
 *
 * Termination uses `pane close`, which makes Herdr hang up the pane's
 * process (pi then shuts down gracefully on SIGHUP and its own session_shutdown
 * handler runs). The Herdr CLI offers no pid we could signal ourselves, so
 * escalation is "close again and verify" rather than SIGTERM/SIGKILL; a pane
 * that stays alive is reported as a termination failure, never as success.
 */

import * as fs from "node:fs";
import * as path from "node:path";
import type { HerdrClient } from "./herdr.js";

/** Marker file name inside a subagent session dir. Holds the pane id as plain text. */
export const PANE_MARKER_FILE = ".herdr-pane";

/** Directory prefix used by createSubagentSessionDir; only these can hold descendants. */
const SUBAGENT_DIR_PREFIX = "pi-subagent-";

/** Record which pane hosts the child that owns `sessionDir`. Best effort by design: see caller. */
export function writePaneMarker(sessionDir: string, paneId: string): void {
  fs.writeFileSync(path.join(sessionDir, PANE_MARKER_FILE), paneId, { mode: 0o600 });
}

function readPaneMarker(dir: string): string | undefined {
  try {
    const id = fs.readFileSync(path.join(dir, PANE_MARKER_FILE), "utf8").trim();
    return id || undefined;
  } catch {
    return undefined;
  }
}

/**
 * Panes of every descendant subagent below `sessionDir`, at any depth,
 * deepest first. Symlinks are not followed so a stray link cannot lead the
 * walk (and the later close) outside this task's own tree.
 */
export function collectDescendantPanes(sessionDir: string): string[] {
  const found: Array<{ paneId: string; depth: number }> = [];
  const walk = (dir: string, depth: number): void => {
    let entries: fs.Dirent[];
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (!entry.isDirectory()) continue; // isDirectory() is false for symlinks
      const child = path.join(dir, entry.name);
      const isSubagentRoot = entry.name.startsWith(SUBAGENT_DIR_PREFIX);
      if (isSubagentRoot) {
        const paneId = readPaneMarker(child);
        if (paneId) found.push({ paneId, depth });
      }
      walk(child, isSubagentRoot ? depth + 1 : depth);
    }
  };
  walk(sessionDir, 1);
  return found.sort((a, b) => b.depth - a.depth).map((f) => f.paneId);
}

export interface TerminateOptions {
  /** Total budget for close + verification across the whole tree. */
  timeoutMs: number;
  /** Delay between verification probes. */
  probeIntervalMs: number;
}

export interface TerminateResult {
  /** Panes confirmed gone. */
  closed: string[];
  /** Panes still alive (or unverifiable) when the budget ran out, with the reason. */
  failed: Array<{ paneId: string; reason: string }>;
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * Close one pane and wait until Herdr reports it gone. Closing is repeated on
 * every probe while the pane lingers (escalation), because a single close can
 * be swallowed while the child is busy shutting down.
 */
async function closeAndVerify(cli: HerdrClient, paneId: string, deadline: number, probeIntervalMs: number): Promise<string | undefined> {
  let lastReason = "pane still exists";
  for (;;) {
    try {
      await cli.paneClose(paneId);
    } catch (error) {
      lastReason = `close failed: ${error instanceof Error ? error.message : String(error)}`;
    }
    try {
      if ((await cli.paneGet(paneId)).state === "gone") return undefined;
      if (!lastReason.startsWith("close failed")) lastReason = "pane still exists after close";
    } catch (error) {
      lastReason = `could not verify: ${error instanceof Error ? error.message : String(error)}`;
    }
    if (Date.now() >= deadline) return lastReason;
    await sleep(probeIntervalMs);
  }
}

/**
 * Stop a subagent and every descendant subagent. Order matters:
 *  1. Root first: a live child pi may still spawn new nested panes, so it
 *     must die before we enumerate its descendants.
 *  2. Rescan until no unseen pane shows up (a spawn racing step 1 writes its
 *     marker before its child starts, so it is found on the next scan).
 *  3. Descendants deepest first, so a parent cannot respawn a child we just closed.
 * Never throws: failures are returned so the caller can report them.
 */
export async function terminatePaneTree(
  cli: HerdrClient,
  rootPaneId: string,
  sessionDir: string,
  options: TerminateOptions,
): Promise<TerminateResult> {
  const deadline = Date.now() + options.timeoutMs;
  const result: TerminateResult = { closed: [], failed: [] };
  const handled = new Set<string>();

  const terminate = async (paneId: string): Promise<void> => {
    handled.add(paneId);
    const reason = await closeAndVerify(cli, paneId, deadline, options.probeIntervalMs);
    if (reason === undefined) result.closed.push(paneId);
    else result.failed.push({ paneId, reason });
  };

  await terminate(rootPaneId);
  for (;;) {
    const pending = collectDescendantPanes(sessionDir).filter((id) => !handled.has(id));
    if (pending.length === 0) break;
    for (const paneId of pending) await terminate(paneId);
  }
  return result;
}
