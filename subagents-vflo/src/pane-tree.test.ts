import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import type { HerdrClient } from "./herdr.js";
import { collectDescendantPanes, terminatePaneTree, writePaneMarker } from "./pane-tree.js";

const tempDirs: string[] = [];
afterEach(() => {
  for (const dir of tempDirs.splice(0)) fs.rmSync(dir, { recursive: true, force: true });
});

/** A task dir tree like the real one: root/<cwd-folder>/pi-subagent-X/<cwd-folder>/pi-subagent-Y. */
function makeTree(): { root: string; child: string; grandchild: string; sibling: string } {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "pane-tree-test-"));
  tempDirs.push(base);
  const root = path.join(base, "pi-subagent-root");
  const child = path.join(root, "--repo--", "pi-subagent-child");
  const grandchild = path.join(child, "--repo--", "pi-subagent-grand");
  // A sibling task of the same parent must never be part of root's tree.
  const sibling = path.join(base, "pi-subagent-sibling");
  for (const dir of [root, child, grandchild, sibling]) fs.mkdirSync(dir, { recursive: true });
  writePaneMarker(root, "p-root");
  writePaneMarker(child, "p-child");
  writePaneMarker(grandchild, "p-grand");
  writePaneMarker(sibling, "p-sibling");
  return { root, child, grandchild, sibling };
}

/** Herdr double: panes die on close unless listed in `stubborn`. */
function fakeCli(stubborn: string[] = [], onClose?: (paneId: string) => void) {
  const closeCalls: string[] = [];
  const alive = new Set(["p-root", "p-child", "p-grand", "p-sibling"]);
  const cli = {
    paneClose: async (paneId: string) => {
      closeCalls.push(paneId);
      onClose?.(paneId);
      if (!stubborn.includes(paneId)) alive.delete(paneId);
    },
    paneGet: async (paneId: string) => (alive.has(paneId) ? { state: "exists" as const } : { state: "gone" as const }),
  } as unknown as HerdrClient;
  return { cli, closeCalls, alive };
}

const FAST = { timeoutMs: 100, probeIntervalMs: 5 };

describe("collectDescendantPanes", () => {
  it("finds descendants at any depth, deepest first, excluding the root itself and siblings", () => {
    const { root } = makeTree();
    expect(collectDescendantPanes(root)).toEqual(["p-grand", "p-child"]);
  });

  it("does not follow symlinks out of the task tree", () => {
    const { root, sibling } = makeTree();
    fs.symlinkSync(sibling, path.join(root, "pi-subagent-link"));
    expect(collectDescendantPanes(root)).not.toContain("p-sibling");
  });
});

describe("terminatePaneTree", () => {
  it("closes the root first, then all descendants deepest first, and nothing else", async () => {
    const { root } = makeTree();
    const { cli, closeCalls, alive } = fakeCli();

    const result = await terminatePaneTree(cli, "p-root", root, FAST);

    expect(closeCalls).toEqual(["p-root", "p-grand", "p-child"]);
    expect(result.failed).toEqual([]);
    expect(alive.has("p-sibling")).toBe(true);
  });

  it("finds a descendant spawned while the root was dying", async () => {
    const { root, child } = makeTree();
    const late = path.join(child, "--repo--", "pi-subagent-late");
    fs.mkdirSync(late);
    fs.rmSync(path.join(child, "--repo--", "pi-subagent-late"), { recursive: true });
    // The late child appears only when the root close is issued.
    const { cli, closeCalls } = fakeCli([], (paneId) => {
      if (paneId !== "p-root") return;
      fs.mkdirSync(late);
      writePaneMarker(late, "p-late");
    });

    await terminatePaneTree(cli, "p-root", root, FAST);

    expect(closeCalls).toContain("p-late");
  });

  it("reports panes that stay alive instead of claiming success, and still closes the rest", async () => {
    const { root } = makeTree();
    const { cli, closeCalls } = fakeCli(["p-child"]);

    const result = await terminatePaneTree(cli, "p-root", root, FAST);

    expect(result.failed.map((f) => f.paneId)).toEqual(["p-child"]);
    expect(closeCalls).toContain("p-grand");
    // Escalation: the stubborn pane was closed repeatedly, not just once.
    expect(closeCalls.filter((id) => id === "p-child").length).toBeGreaterThan(1);
  });

  it("reports a pane whose close command fails and cannot be verified", async () => {
    const { root } = makeTree();
    const cli = {
      paneClose: async () => { throw new Error("herdr unreachable"); },
      paneGet: async () => { throw new Error("herdr unreachable"); },
    } as unknown as HerdrClient;

    const result = await terminatePaneTree(cli, "p-root", root, FAST);

    expect(result.closed).toEqual([]);
    expect(result.failed[0]?.paneId).toBe("p-root");
    expect(result.failed[0]?.reason).toContain("unreachable");
  });
});
