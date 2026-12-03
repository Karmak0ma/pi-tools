import { describe, expect, it } from "vitest";
import type { SessionMeta } from "../src/scan.ts";
import type { SessionState } from "../src/store.ts";
import { cleanTitle } from "../src/title.ts";
import { buildFolders, buildRows, displayTitle, folderLabels, type Filters } from "../src/view-model.ts";

const meta = (p: Partial<SessionMeta> & { path: string }): SessionMeta => ({
  id: p.path,
  cwd: "/w/a",
  created: 0,
  modified: 0,
  size: 0,
  firstPrompt: `prompt ${p.path}`,
  tokensIn: 0,
  tokensOut: 0,
  messageCount: 1,
  isSubagent: false,
  ...p,
});
const filters = (f: Partial<Filters> = {}): Filters => ({
  showArchived: false,
  showSubagents: false,
  sort: "activity",
  query: "",
  expanded: new Set(),
  ...f,
});
const lookupFrom = (s: Record<string, SessionState>) => (id: string) => s[id];

describe("displayTitle", () => {
  it("keeps the agent name in front of a generated title, and falls back to name then prompt", () => {
    expect(displayTitle(meta({ path: "x", name: "explore" }), { title: "Map assets" })).toBe("explore - Map assets");
    expect(displayTitle(meta({ path: "x", name: "Same" }), { title: "Same" })).toBe("Same");
    expect(displayTitle(meta({ path: "x", name: "explore" }), undefined)).toBe("explore");
    expect(displayTitle(meta({ path: "x", firstPrompt: "long\n  prompt" }), undefined)).toBe("long prompt");
  });
});

describe("buildRows", () => {
  const parent = meta({ path: "p", modified: 10 });
  const child = meta({ path: "c", modified: 20, created: 5, isSubagent: true, parentPath: "p" });
  const orphanSub = meta({ path: "o", modified: 30, isSubagent: true });
  const archived = meta({ path: "z", modified: 40 });
  const other = meta({ path: "q", modified: 5, cwd: "/w/b" });
  const all = [parent, child, orphanSub, archived, other];
  const lookup = lookupFrom({ z: { archived: true } });
  const paths = (f: Filters) => buildRows(all, f, lookup).map((r) => r.meta.path);

  it("hides subagents and archived sessions unless toggled on", () => {
    expect(paths(filters())).toEqual(["p", "q"]);
    expect(paths(filters({ showArchived: true }))).toEqual(["z", "p", "q"]);
  });

  it("folds subagents under their parent; unfolding shows them indented", () => {
    const folded = buildRows(all, filters({ showSubagents: true }), lookup);
    expect(folded.map((r) => r.meta.path)).toEqual(["o", "p", "q"]);
    expect(folded[1].childCount).toBe(1);
    const open = buildRows(all, filters({ showSubagents: true, expanded: new Set(["p"]) }), lookup);
    expect(open.map((r) => [r.meta.path, r.depth])).toEqual([["o", 0], ["p", 0], ["c", 1], ["q", 0]]);
  });

  it("filters by folder and sorts by created when asked", () => {
    expect(paths(filters({ folder: "/w/b" }))).toEqual(["q"]);
    const byCreated = buildRows([meta({ path: "new", created: 9, modified: 1 }), meta({ path: "old", created: 1, modified: 9 })], filters({ sort: "created" }), lookup);
    expect(byCreated.map((r) => r.meta.path)).toEqual(["new", "old"]);
  });

  it("search: fuzzy title matches first, then body-only matches, as a flat list", () => {
    const s = [meta({ path: "t", name: "Vibe binary recompile", modified: 1 }), meta({ path: "b", modified: 9 }), meta({ path: "n", modified: 5 })];
    const rows = buildRows(s, filters({ query: "binary vibe", bodyMatches: new Set(["b"]) }), lookup);
    expect(rows.map((r) => r.meta.path)).toEqual(["t", "b"]);
  });
});

describe("folders", () => {
  it("adds parent parts only when names clash, and counts per folder", () => {
    const labels = folderLabels(["/x/repos", "/y/repos", "/x/pi-tools"]);
    expect([...labels.values()]).toEqual(["x/repos", "y/repos", "pi-tools"]);
    const f = buildFolders([meta({ path: "1", cwd: "/a" }), meta({ path: "2", cwd: "/a" })], filters(), () => undefined);
    expect(f.map((x) => [x.label, x.count])).toEqual([["All", 2], ["a", 2]]);
  });
});

describe("cleanTitle", () => {
  it("keeps one clean line from noisy model output", () => {
    expect(cleanTitle('\n**Title:** "Fix login bug."\nextra')).toBe("Fix login bug");
    expect(cleanTitle("   \n")).toBeUndefined();
    expect(cleanTitle("x".repeat(100))!.length).toBe(60);
  });
});
