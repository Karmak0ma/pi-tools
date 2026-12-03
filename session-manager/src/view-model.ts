/**
 * Pure list logic for the /sessions screen: titles, folders, filters,
 * search ranking, sorting and the parent/subagent tree. No I/O and no TUI,
 * so it is easy to test.
 */
import uFuzzy from "@leeoniya/ufuzzy";
import path from "node:path";
import type { SessionMeta } from "./scan.ts";
import type { SessionState } from "./store.ts";

export type SortMode = "activity" | "created";

export interface Filters {
  /** Selected folder (session cwd). undefined = All. */
  folder?: string;
  showArchived: boolean;
  showSubagents: boolean;
  sort: SortMode;
  query: string;
  /** Paths whose body text matches `query`, from the worker. undefined = not known yet. */
  bodyMatches?: Set<string>;
  /** Parent session paths whose subagents are unfolded. */
  expanded: Set<string>;
}

export interface Row {
  meta: SessionMeta;
  title: string;
  depth: number;
  childCount: number;
  expanded: boolean;
  archived: boolean;
}

export interface Folder {
  /** undefined for the "All" entry. */
  cwd?: string;
  label: string;
  count: number;
}

export type StateLookup = (id: string) => SessionState | undefined;

/** Collapse whitespace so a multi-line prompt fits in one row. */
export function oneLine(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

/**
 * Title rule agreed with the user:
 * - generated title and an existing name (for example a subagent `explore`):
 *   `explore - <title>`, so the agent role stays visible;
 * - otherwise the title, else the name, else the first prompt.
 * After a rename the name equals the title and shows once.
 */
export function displayTitle(meta: SessionMeta, state: SessionState | undefined): string {
  const title = state?.title;
  const name = meta.name ? oneLine(meta.name) : undefined;
  if (title && name && name !== title) return `${name} - ${title}`;
  return title ?? name ?? (oneLine(meta.firstPrompt) || "(no messages)");
}

function sortKey(meta: SessionMeta, sort: SortMode): number {
  return sort === "activity" ? meta.modified : meta.created;
}

/** Session passes the toggles (archived, subagents). Folder and query are separate. */
function passesToggles(meta: SessionMeta, f: Filters, lookup: StateLookup): boolean {
  if (!f.showSubagents && meta.isSubagent) return false;
  if (!f.showArchived && lookup(meta.id)?.archived) return false;
  return true;
}

const fuzzy = new uFuzzy({ intraMode: 1, intraIns: 1 });

/**
 * Sessions that match the query, best first: fuzzy title matches in uFuzzy's
 * rank order, then sessions that match only in their body text. Returns
 * undefined when there is no query.
 */
function rankByQuery(metas: SessionMeta[], titles: string[], f: Filters): SessionMeta[] | undefined {
  const query = f.query.trim();
  if (!query) return undefined;
  const ranked: SessionMeta[] = [];
  const taken = new Set<number>();
  // outOfOrder=1 lets "binary vibe" match "Vibe binary recompile".
  const [idxs, info, order] = fuzzy.search(titles, query, 1);
  if (idxs) {
    const ordered = info && order ? order.map((o) => info.idx[o]) : idxs;
    for (const i of ordered) {
      ranked.push(metas[i]);
      taken.add(i);
    }
  }
  const bodyOnly = metas.filter((m, i) => !taken.has(i) && f.bodyMatches?.has(m.path));
  bodyOnly.sort((a, b) => sortKey(b, f.sort) - sortKey(a, f.sort));
  return ranked.concat(bodyOnly);
}

/**
 * Rows to show in the session list.
 * - With a query: a flat ranked list (a tree would hide matching children).
 * - Without: roots sorted by the sort mode, each followed by its subagents
 *   when unfolded. A session whose parent is not visible becomes a root.
 */
export function buildRows(all: SessionMeta[], f: Filters, lookup: StateLookup): Row[] {
  const metas = all.filter((m) => passesToggles(m, f, lookup) && (f.folder === undefined || m.cwd === f.folder));
  const titles = metas.map((m) => displayTitle(m, lookup(m.id)));
  const titleOf = new Map(metas.map((m, i) => [m.path, titles[i]]));
  const row = (meta: SessionMeta, depth: number, childCount: number, expanded: boolean): Row => ({
    meta,
    title: titleOf.get(meta.path)!,
    depth,
    childCount,
    expanded,
    archived: !!lookup(meta.id)?.archived,
  });

  const ranked = rankByQuery(metas, titles, f);
  if (ranked) return ranked.map((m) => row(m, 0, 0, false));

  const visible = new Set(metas.map((m) => m.path));
  const children = new Map<string, SessionMeta[]>();
  const roots: SessionMeta[] = [];
  for (const m of metas) {
    if (m.parentPath && m.parentPath !== m.path && visible.has(m.parentPath)) {
      const list = children.get(m.parentPath) ?? [];
      list.push(m);
      children.set(m.parentPath, list);
    } else {
      roots.push(m);
    }
  }
  const bySort = (a: SessionMeta, b: SessionMeta) => sortKey(b, f.sort) - sortKey(a, f.sort);
  roots.sort(bySort);

  const rows: Row[] = [];
  // `seen` guards against parent cycles in corrupt or hand-edited headers.
  const seen = new Set<string>();
  const add = (m: SessionMeta, depth: number) => {
    if (seen.has(m.path)) return;
    seen.add(m.path);
    const kids = children.get(m.path) ?? [];
    const expanded = f.expanded.has(m.path);
    rows.push(row(m, depth, kids.length, expanded));
    if (!expanded) return;
    // Children in start order: it reads like the timeline of the parent's work.
    for (const k of [...kids].sort((a, b) => a.created - b.created)) add(k, depth + 1);
  };
  for (const r of roots) add(r, 0);
  return rows;
}

/**
 * Folder list: "All" first, then each session cwd, most recently active
 * first. Counts follow the toggles and the query, so the user sees where
 * matches are. Labels are the folder name, with parent parts added only
 * when two folders share a name.
 */
export function buildFolders(all: SessionMeta[], f: Filters, lookup: StateLookup): Folder[] {
  const counted = buildRows(all, { ...f, folder: undefined, expanded: new Set() }, lookup);
  // With no query, buildRows hides folded children; count every session instead.
  const metas = f.query.trim() ? counted.map((r) => r.meta) : all.filter((m) => passesToggles(m, f, lookup));
  const stats = new Map<string, { count: number; last: number }>();
  for (const m of metas) {
    const s = stats.get(m.cwd) ?? { count: 0, last: 0 };
    s.count++;
    s.last = Math.max(s.last, m.modified);
    stats.set(m.cwd, s);
  }
  const cwds = [...stats.keys()].sort((a, b) => stats.get(b)!.last - stats.get(a)!.last);
  const labels = folderLabels(cwds);
  return [
    { label: "All", count: metas.length },
    ...cwds.map((cwd) => ({ cwd, label: labels.get(cwd)!, count: stats.get(cwd)!.count })),
  ];
}

/** Shortest unique path suffix for each folder: `repos`, or `a/repos` and `b/repos`. */
export function folderLabels(cwds: string[]): Map<string, string> {
  const parts = new Map(cwds.map((c) => [c, c.split(path.sep).filter(Boolean)]));
  const labels = new Map<string, string>();
  for (const cwd of cwds) {
    const mine = parts.get(cwd)!;
    let n = 1;
    while (n < mine.length) {
      const suffix = mine.slice(-n).join("/");
      const clash = cwds.some((o) => o !== cwd && parts.get(o)!.slice(-n).join("/") === suffix);
      if (!clash) break;
      n++;
    }
    labels.set(cwd, mine.slice(-n).join("/") || "/");
  }
  return labels;
}

export function timeAgo(ms: number, now = Date.now()): string {
  const s = Math.max(0, Math.round((now - ms) / 1000));
  if (s < 60) return "now";
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  if (d < 7) return `${d}d ago`;
  if (d < 30) return `${Math.floor(d / 7)}w ago`;
  if (d < 365) return `${Math.floor(d / 30)}mo ago`;
  return `${Math.floor(d / 365)}y ago`;
}

export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${Math.round(n / 1_000)}k`;
  return String(n);
}
