/**
 * The /sm screen: folders | session list | preview.
 *
 * Layout and keys follow the Vibe session screen the user asked for
 * (~/screenshots/sc_vibe.png), minus live status dots and "gone folders",
 * which Pi has no data for.
 *
 * Rendering rules from Pi's TUI docs that shape this file:
 * - every line must fit the width (use truncateToWidth / visibleWidth);
 * - never write to the terminal directly; call tui.requestRender();
 * - styles reset after each line, so style each line on its own.
 */
import { getMarkdownTheme, type Theme } from "@earendil-works/pi-coding-agent";
import {
  Input,
  Key,
  Markdown,
  matchesKey,
  truncateToWidth,
  visibleWidth,
  type KeybindingsManager,
  type TUI,
} from "@earendil-works/pi-tui";
import type { Catalog } from "./catalog.ts";
import { loadConversation, type Block } from "./conversation.ts";
import { loadPreview } from "./preview.ts";
import type { SessionMeta } from "./scan.ts";
import type { SessionStore } from "./store.ts";
import {
  buildFolders,
  buildRows,
  formatTokens,
  oneLine,
  timeAgo,
  type Filters,
  type Folder,
  type Row,
} from "./view-model.ts";
import type { DeleteResult } from "./delete.ts";

export type PickerResult = { action: "open"; path: string } | { action: "new" } | undefined;

export interface PickerDeps {
  catalog: Catalog;
  store: SessionStore;
  currentCwd: string;
  currentSessionFile?: string;
  /** Write the new name to the session; the UI already updated the index. */
  renameSession(meta: SessionMeta, name: string): Promise<void>;
  /** Remove the session file (trash first). The UI updates catalog and index. */
  deleteSession(meta: SessionMeta): Promise<DeleteResult>;
}

/** "preview" = the right pane shows the whole conversation and takes the arrow keys. */
type Focus = "folders" | "list" | "preview";
type Mode = "normal" | "search" | "rename";

interface PreviewEntry {
  /** File mtime the text belongs to; a newer mtime means reload. */
  modified: number;
  text?: string;
  loading: boolean;
  error?: string;
}

const HEADER_ROWS = 4;
const FOOTER_ROWS = 2;
/** Below this width the preview is hidden: three panes would be unreadable. */
const MIN_PREVIEW_WIDTH = 100;
const PREVIEW_DEBOUNCE_MS = 60;
const SEARCH_DEBOUNCE_MS = 100;

/** Pad or cut a styled string to exactly `width` visible columns. */
function fit(text: string, width: number): string {
  if (width <= 0) return "";
  const cut = truncateToWidth(text, width, "…");
  return cut + " ".repeat(Math.max(0, width - visibleWidth(cut)));
}

export function createSessionsComponent(
  tui: TUI,
  theme: Theme,
  keybindings: KeybindingsManager,
  done: (result: PickerResult) => void,
  deps: PickerDeps,
) {
  const { catalog, store } = deps;
  const filters: Filters = {
    folder: undefined,
    showArchived: false,
    showSubagents: false,
    sort: "activity",
    query: "",
    expanded: new Set(),
  };
  let focus: Focus = "list";
  let mode: Mode = "normal";
  let folderIndex = 0;
  let folderScroll = 0;
  let listIndex = 0;
  let listScroll = 0;
  /** Lines scrolled up from the bottom of the preview. 0 = show the end. */
  let previewScroll = 0;
  /** Body height of the last render; PgUp/PgDn move half of it. */
  let paneHeight = 20;
  /**
   * Whole conversation of the session in the focused preview. One slot
   * only, dropped when focus leaves the preview: the session file stays the
   * only copy (see conversation.ts).
   */
  let convo: { path: string; abort: AbortController; blocks?: Block[]; error?: string } | undefined;
  /** Rendered lines per block index, valid for one width. */
  let convoLines: { width: number; lines: Map<number, readonly string[]> } | undefined;
  let notice: { text: string; level: "info" | "error" } | undefined;
  /**
   * Path of the session waiting for a second `d`. A path and not a row
   * index: a background scan can reorder rows between the two presses.
   */
  let confirmingDelete: string | undefined;

  let rows: Row[] = [];
  let folders: Folder[] = [];
  /** Catalog version and filter key the rows were built for. */
  let builtFor = "";

  const input = new Input({ prompt: "" });
  let searchTimer: ReturnType<typeof setTimeout> | undefined;
  let searchSeq = 0;

  const previews = new Map<string, PreviewEntry>();
  const markdownCache = new Map<string, { width: number; lines: readonly string[] }>();
  let previewTimer: ReturnType<typeof setTimeout> | undefined;
  let disposed = false;

  const render = () => {
    if (!disposed) tui.requestRender();
  };

  // ---- data -------------------------------------------------------------

  function filterKey(): string {
    return [
      catalog.version,
      filters.folder ?? "",
      filters.showArchived,
      filters.showSubagents,
      filters.sort,
      filters.query,
      filters.bodyMatches?.size ?? -1,
      [...filters.expanded].join("|"),
    ].join("\u0000");
  }

  /** Rebuild rows and folders only when an input changed. Keeps the selection on the same session. */
  function refresh(force = false): void {
    const key = filterKey();
    if (!force && key === builtFor) return;
    builtFor = key;
    const lookup = (id: string) => store.get(id);
    const selectedPath = rows[listIndex]?.meta.path;
    const all = [...catalog.metas.values()];
    folders = buildFolders(all, filters, lookup);
    rows = buildRows(all, filters, lookup);
    const keep = selectedPath ? rows.findIndex((r) => r.meta.path === selectedPath) : -1;
    listIndex = keep >= 0 ? keep : Math.min(listIndex, Math.max(0, rows.length - 1));
    const fi = folders.findIndex((f) => f.cwd === filters.folder);
    if (focus === "list" || fi >= 0) folderIndex = Math.max(0, fi);
    schedulePreview();
  }

  function selected(): Row | undefined {
    return rows[listIndex];
  }

  function schedulePreview(): void {
    if (previewTimer) clearTimeout(previewTimer);
    // Debounce: holding an arrow key must not start a file read per row.
    previewTimer = setTimeout(() => void ensurePreview(selected()?.meta), PREVIEW_DEBOUNCE_MS);
  }

  async function ensurePreview(meta: SessionMeta | undefined): Promise<void> {
    if (!meta || disposed) return;
    const have = previews.get(meta.path);
    if (have && (have.loading || have.modified === meta.modified)) return;
    previews.set(meta.path, { modified: meta.modified, loading: true });
    try {
      const text = await loadPreview(meta.path);
      previews.set(meta.path, { modified: meta.modified, loading: false, text });
    } catch (error) {
      previews.set(meta.path, { modified: meta.modified, loading: false, error: String(error) });
    }
    markdownCache.delete(meta.path);
    render();
  }

  function runSearch(): void {
    if (searchTimer) clearTimeout(searchTimer);
    const query = input.getValue();
    filters.query = query;
    filters.bodyMatches = undefined;
    listIndex = 0;
    if (!query.trim()) return;
    // Title matches show at once; body matches follow from the worker.
    const seq = ++searchSeq;
    searchTimer = setTimeout(async () => {
      const matches = await catalog.searchBody(query);
      if (seq !== searchSeq || disposed) return; // A newer query replaced this one.
      filters.bodyMatches = matches;
      render();
    }, SEARCH_DEBOUNCE_MS);
  }

  // ---- actions ----------------------------------------------------------

  function moveList(delta: number): void {
    if (rows.length === 0) return;
    listIndex = Math.max(0, Math.min(rows.length - 1, listIndex + delta));
    previewScroll = 0;
    schedulePreview();
  }

  function moveFolder(delta: number): void {
    folderIndex = Math.max(0, Math.min(folders.length - 1, folderIndex + delta));
    // The list follows the folder cursor, so the user sees the result at once.
    filters.folder = folders[folderIndex]?.cwd;
    listIndex = 0;
    previewScroll = 0;
  }

  const halfPage = () => Math.max(1, Math.floor(paneHeight / 2));

  function focusPreview(): void {
    const row = selected();
    if (!row) return;
    focus = "preview";
    previewScroll = 0;
    closeConversation();
    const c: NonNullable<typeof convo> = { path: row.meta.path, abort: new AbortController() };
    convo = c;
    loadConversation(c.path, c.abort.signal).then(
      (blocks) => {
        c.blocks = blocks;
        if (convo === c) render();
      },
      (error) => {
        if (c.abort.signal.aborted) return; // The user left; not an error.
        c.error = String(error);
        if (convo === c) render();
      },
    );
  }

  function closeConversation(): void {
    convo?.abort.abort(); // Stops a read that is still streaming.
    convo = undefined;
    convoLines = undefined;
  }

  function leavePreview(): void {
    focus = "list";
    previewScroll = 0;
    closeConversation();
  }

  function openSelected(): void {
    const row = selected();
    if (row) done({ action: "open", path: row.meta.path });
  }

  function toggleArchive(): void {
    const row = selected();
    if (!row) return;
    const archived = !row.archived;
    store.update(row.meta.id, { archived });
    notice = { text: `${archived ? "Archived" : "Unarchived"}: ${row.title}`, level: "info" };
    builtFor = ""; // Store changes are not part of the catalog version.
  }

  function startDelete(): void {
    const row = selected();
    if (!row) return;
    // Same rule as Pi's picker: the open session's file is still in use.
    if (row.meta.path === deps.currentSessionFile) {
      notice = { text: "Cannot delete the current session", level: "error" };
      return;
    }
    confirmingDelete = row.meta.path;
  }

  async function commitDelete(path: string): Promise<void> {
    const meta = catalog.metas.get(path);
    if (!meta) return;
    const title = rows.find((r) => r.meta.path === path)?.title ?? oneLine(meta.firstPrompt);
    const result = await deps.deleteSession(meta);
    if (result.ok) {
      catalog.remove(path);
      store.remove(meta.id);
      previews.delete(path);
      markdownCache.delete(path);
      builtFor = "";
      const how = result.method === "trash" ? "Moved to trash" : "Deleted";
      notice = { text: `${how}: ${title}`, level: "info" };
    } else {
      notice = { text: `Delete failed: ${result.error}`, level: "error" };
    }
    render();
  }

  function toggleFold(): void {
    const row = selected();
    if (!row || row.childCount === 0) return;
    if (filters.expanded.has(row.meta.path)) filters.expanded.delete(row.meta.path);
    else filters.expanded.add(row.meta.path);
  }

  function toggleThisFolder(): void {
    filters.folder = filters.folder === deps.currentCwd ? undefined : deps.currentCwd;
    listIndex = 0;
  }

  function startRename(): void {
    const row = selected();
    if (!row) return;
    mode = "rename";
    input.setValue(store.get(row.meta.id)?.title ?? row.meta.name ?? oneLine(row.meta.firstPrompt).slice(0, 60));
    // setValue leaves the cursor at the start; move it to the end (Ctrl+E)
    // so typing appends and Ctrl+U clears, as in Pi's own editor.
    input.handleInput("\x05");
    input.focused = true;
  }

  async function commitRename(): Promise<void> {
    const row = selected();
    const name = oneLine(input.getValue());
    mode = "normal";
    input.focused = false;
    if (!row || !name) return;
    store.update(row.meta.id, { title: name });
    builtFor = "";
    try {
      await deps.renameSession(row.meta, name);
      catalog.setName(row.meta.path, name);
      notice = { text: `Renamed to: ${name}`, level: "info" };
    } catch (error) {
      notice = { text: `Rename saved in index only: ${String(error)}`, level: "error" };
    }
    render();
  }

  // ---- input ------------------------------------------------------------

  function handleInput(data: string): void {
    notice = undefined;
    if (confirmingDelete) {
      // Second `d` deletes. Any other key cancels and does nothing else, so
      // a stray key cannot open or change another session by accident.
      const path = confirmingDelete;
      confirmingDelete = undefined;
      if (data === "d") void commitDelete(path);
      else notice = { text: "Delete cancelled", level: "info" };
      return render();
    }
    if (mode === "search") return handleSearchInput(data);
    if (mode === "rename") return handleRenameInput(data);

    const up = keybindings.matches(data, "tui.select.up") || data === "k";
    const down = keybindings.matches(data, "tui.select.down") || data === "j";
    const pageUp = keybindings.matches(data, "tui.select.pageUp");
    const pageDown = keybindings.matches(data, "tui.select.pageDown");
    if (matchesKey(data, Key.ctrl("c"))) return done(undefined);
    if (focus === "preview") {
      // Arrows scroll the conversation here; only Enter opens the session.
      if (keybindings.matches(data, "tui.select.cancel") || matchesKey(data, Key.left) || data === "h") leavePreview();
      else if (keybindings.matches(data, "tui.select.confirm")) return openSelected();
      else if (up) previewScroll += 1;
      else if (down) previewScroll = Math.max(0, previewScroll - 1);
      else if (pageUp) previewScroll += halfPage();
      else if (pageDown) previewScroll = Math.max(0, previewScroll - halfPage());
      // previewScroll counts lines up from the end, so "top" is a huge value.
      // renderPreview clamps it to the real maximum. Going to the top renders
      // every block once; this is the only way to know where the top is.
      else if (data === "g") previewScroll = Number.MAX_SAFE_INTEGER;
      else if (data === "G") previewScroll = 0;
      else return;
      return render();
    }
    if (keybindings.matches(data, "tui.select.cancel")) {
      // Esc first clears an active search, then closes.
      if (filters.query) {
        input.setValue("");
        runSearch();
      } else return done(undefined);
    } else if (up || down) {
      if (focus === "folders") moveFolder(up ? -1 : 1);
      else moveList(up ? -1 : 1);
    } else if (pageUp || pageDown) {
      const delta = (pageUp ? -1 : 1) * halfPage();
      if (focus === "folders") moveFolder(delta);
      else moveList(delta);
    } else if (data === "g" || data === "G") {
      // Jump to the first or last entry of the focused pane. The move helpers
      // clamp, so a large delta is enough and keeps one code path.
      const delta = data === "g" ? -Number.MAX_SAFE_INTEGER : Number.MAX_SAFE_INTEGER;
      if (focus === "folders") moveFolder(delta);
      else moveList(delta);
    } else if (matchesKey(data, Key.left) || data === "h") {
      focus = "folders";
    } else if (matchesKey(data, Key.right) || data === "l") {
      if (focus === "folders") focus = "list";
      else focusPreview();
    } else if (keybindings.matches(data, "tui.select.confirm")) {
      if (focus === "folders") focus = "list";
      else return openSelected();
    } else if (data === "/") {
      mode = "search";
      focus = "list";
      input.setValue(filters.query);
      input.handleInput("\x05");
      input.focused = true;
    } else if (data === "a") toggleArchive();
    else if (data === "r") startRename();
    else if (data === "d") startDelete();
    else if (data === " ") toggleFold();
    else if (data === "n") return done({ action: "new" });
    else if (data === "s") filters.sort = filters.sort === "activity" ? "created" : "activity";
    else if (data === ".") filters.showArchived = !filters.showArchived;
    else if (data === "t") filters.showSubagents = !filters.showSubagents;
    else if (data === "c") toggleThisFolder();
    else return;
    render();
  }

  function handleSearchInput(data: string): void {
    if (keybindings.matches(data, "tui.select.cancel")) {
      input.setValue("");
      mode = "normal";
      input.focused = false;
      runSearch();
    } else if (matchesKey(data, Key.enter)) {
      mode = "normal";
      input.focused = false;
    } else if (matchesKey(data, Key.up) || matchesKey(data, Key.down)) {
      // Arrows move the list while typing, so the user need not leave search.
      moveList(matchesKey(data, Key.up) ? -1 : 1);
    } else if (keybindings.matches(data, "tui.select.pageUp") || keybindings.matches(data, "tui.select.pageDown")) {
      moveList((keybindings.matches(data, "tui.select.pageUp") ? -1 : 1) * halfPage());
    } else {
      const before = input.getValue();
      input.handleInput(data);
      if (input.getValue() !== before) runSearch();
    }
    render();
  }

  function handleRenameInput(data: string): void {
    if (keybindings.matches(data, "tui.select.cancel")) {
      mode = "normal";
      input.focused = false;
    } else if (matchesKey(data, Key.enter)) {
      void commitRename();
    } else {
      input.handleInput(data);
    }
    render();
  }

  // ---- render -----------------------------------------------------------

  const key = (k: string) => theme.fg("accent", k);
  const label = (on: boolean, text: string) => (on ? theme.fg("accent", text) : theme.fg("muted", text));

  function renderHeader(width: number): string[] {
    const s = catalog.status;
    const status = s.error
      ? theme.fg("error", `scan failed: ${s.error}`)
      : s.scanning
        ? theme.fg("dim", s.total ? `scanning ${s.done}/${s.total}` : "scanning…")
        : theme.fg("dim", `${catalog.metas.size} sessions`);
    const title = theme.bold("Sessions");
    const gap = Math.max(1, width - visibleWidth(title) - visibleWidth(status));
    let search: string;
    if (mode === "search") search = theme.fg("accent", "/ ") + (input.render(Math.max(1, width - 2))[0] ?? "");
    else if (filters.query) search = theme.fg("accent", `/ ${filters.query}`) + theme.fg("dim", "   (Esc clears)");
    else search = `${key("/")}  ${theme.fg("muted", "Search sessions")}`;
    const toggles = [
      `${key("s")} ${label(true, `sorted by ${filters.sort}`)}`,
      `${key(".")} ${label(filters.showArchived, "archived")}`,
      `${key("c")} ${label(filters.folder === deps.currentCwd, "this folder")}`,
      `${key("t")} ${label(filters.showSubagents, "subagents")}`,
    ].join("  ");
    return [title + " ".repeat(gap) + status, search, toggles, ""].map((l) => fit(l, width));
  }

  function renderFolders(width: number, height: number): string[] {
    // Keep the cursor inside the window.
    if (folderIndex < folderScroll) folderScroll = folderIndex;
    if (folderIndex >= folderScroll + height) folderScroll = folderIndex - height + 1;
    const out: string[] = [];
    for (let i = folderScroll; i < Math.min(folders.length, folderScroll + height); i++) {
      const f = folders[i];
      const active = f.cwd === filters.folder;
      const count = String(f.count);
      const marker = active ? theme.fg("accent", "› ") : "  ";
      const name = fit(active ? theme.fg("accent", f.label) : f.label, width - 2 - count.length - 1);
      let line = `${marker}${name} ${theme.fg("dim", count)}`;
      if (focus === "folders" && i === folderIndex) line = theme.bg("selectedBg", fit(line, width));
      out.push(fit(line, width));
    }
    return out;
  }

  function renderList(width: number, height: number): string[] {
    if (rows.length === 0) {
      const empty = catalog.status.scanning ? "Loading sessions…" : filters.query ? "No matches" : "No sessions";
      return [fit(theme.fg("dim", ` ${empty}`), width)];
    }
    if (listIndex < listScroll) listScroll = listIndex;
    if (listIndex >= listScroll + height) listScroll = listIndex - height + 1;
    const out: string[] = [];
    for (let i = listScroll; i < Math.min(rows.length, listScroll + height); i++) {
      const r = rows[i];
      const when = timeAgo(filters.sort === "activity" ? r.meta.modified : r.meta.created);
      const fold = r.childCount > 0 ? (r.expanded ? "▾" : "▸") : r.depth > 0 ? "└" : " ";
      const kids = r.childCount > 0 && !r.expanded ? theme.fg("dim", ` +${r.childCount}`) : "";
      const current = r.meta.path === deps.currentSessionFile ? theme.fg("accent", " (current)") : "";
      const prefix = `${"  ".repeat(r.depth)}${fold} `;
      const right = ` ${when}`;
      const titleWidth = width - visibleWidth(prefix) - visibleWidth(right);
      let title = r.title + kids + current;
      if (r.meta.path === confirmingDelete) title = theme.fg("error", `✗ ${r.title}`) + kids;
      else if (r.archived) title = theme.fg("dim", `⊘ ${r.title}`) + kids + current;
      else if (r.meta.isSubagent) title = theme.fg("muted", r.title) + kids + current;
      const isSel = i === listIndex;
      const head = `${prefix}${fit(title, titleWidth)}`;
      if (isSel && focus === "list") out.push(theme.bg("selectedBg", fit(head + right, width)));
      else if (isSel) out.push(theme.fg("accent", fit(head + right, width)));
      else out.push(fit(head + theme.fg("dim", right), width));
    }
    return out;
  }

  function previewBody(meta: SessionMeta, width: number): readonly string[] {
    const entry = previews.get(meta.path);
    if (!entry || entry.loading) return [theme.fg("dim", "Loading…")];
    if (entry.error) return [theme.fg("error", entry.error)];
    if (!entry.text) return [theme.fg("dim", "(no assistant reply)")];
    const cached = markdownCache.get(meta.path);
    if (cached && cached.width === width) return cached.lines;
    const lines = new Markdown(entry.text, 1, 0, getMarkdownTheme()).render(width);
    markdownCache.set(meta.path, { width, lines });
    return lines;
  }

  /** Lines of one conversation block, rendered once per width. */
  function blockLines(index: number, block: Block, width: number): readonly string[] {
    if (!convoLines || convoLines.width !== width) convoLines = { width, lines: new Map() };
    let lines = convoLines.lines.get(index);
    if (!lines) {
      if (block.kind === "tool") lines = [truncateToWidth(theme.fg("dim", `  → ${block.text}`), width)];
      else {
        const md = new Markdown(block.text, 1, 0, getMarkdownTheme()).render(width);
        lines = block.kind === "user" ? ["", theme.fg("accent", theme.bold(" › You")), ...md] : ["", ...md];
      }
      convoLines.lines.set(index, lines);
    }
    return lines;
  }

  /**
   * The last `need` lines (or more) of the conversation. Renders blocks from
   * the end only as far as the scroll position needs: Markdown for a long
   * session is slow, and most of it is never looked at.
   */
  function conversationTail(blocks: Block[], width: number, need: number): string[] {
    const parts: (readonly string[])[] = [];
    let count = 0;
    for (let i = blocks.length - 1; i >= 0 && count < need; i--) {
      const lines = blockLines(i, blocks[i], width);
      parts.push(lines);
      count += lines.length;
    }
    return parts.reverse().flat();
  }

  function conversationBody(width: number, need: number): readonly string[] {
    if (!convo) return [];
    if (convo.error) return [theme.fg("error", convo.error)];
    if (!convo.blocks) return [theme.fg("dim", "Loading conversation…")];
    if (convo.blocks.length === 0) return [theme.fg("dim", "(no messages)")];
    return conversationTail(convo.blocks, width, need);
  }

  function renderPreview(width: number, height: number): string[] {
    const row = selected();
    if (!row) return [];
    const m = row.meta;
    const field = (name: string, value: string) => fit(`${theme.fg("muted", name.padEnd(8))}${value}`, width);
    const head = [
      fit(theme.fg("accent", theme.bold(row.title)), width),
      "",
      field("First", oneLine(m.firstPrompt) || "-"),
      field("Folder", m.cwd),
      field("Model", m.model ?? "-"),
      field("Tokens", `${formatTokens(m.tokensIn)} in · ${formatTokens(m.tokensOut)} out`),
      field("Updated", `${new Date(m.modified).toLocaleString()} · ${m.messageCount} messages`),
      focus === "preview"
        ? theme.fg("accent", fit("── conversation ".padEnd(width, "─"), width))
        : theme.fg("borderMuted", "─".repeat(width)),
    ];
    const bodyHeight = Math.max(0, height - head.length);
    // The conversation is only read once the user moves into the pane (→).
    const body = focus === "preview" && convo?.path === m.path
      ? conversationBody(width, previewScroll + bodyHeight)
      : previewBody(m, width);
    // Show the end of the reply ("last snippet"); Shift+Up/Down scroll back.
    const maxScroll = Math.max(0, body.length - bodyHeight);
    previewScroll = Math.min(previewScroll, maxScroll);
    const end = body.length - previewScroll;
    const visible = body.slice(Math.max(0, end - bodyHeight), end).map((l) => fit(l, width));
    return [...head, ...visible];
  }

  function renderFooter(width: number): string[] {
    if (mode === "rename") {
      return [fit(`${theme.fg("accent", "Rename: ")}${input.render(Math.max(1, width - 8))[0] ?? ""}`, width), fit(theme.fg("dim", "Enter save · Esc cancel"), width)];
    }
    const keys = (focus === "preview" ? [
      [`↑↓/jk`, "scroll"],
      [`PgUp/PgDn`, "half page"],
      [`g/G`, "top/bottom"],
      [`Enter`, "open"],
      [`←/Esc`, "back to list"],
    ] : [
      [`↑↓/jk`, "navigate"],
      [`PgUp/PgDn`, "half page"],
      [`g/G`, "first/last"],
      [`→`, "read session"],
      [`Enter`, "open"],
      [`←`, "folders"],
      [`n`, "new"],
      [`/`, "search"],
      [`a`, "archive"],
      [`r`, "rename"],
      [`d`, "delete"],
      [`Space`, "fold"],
      [`Esc`, "close"],
    ])
      .map(([k, d]) => `${key(k)} ${theme.fg("muted", d)}`)
      .join("  ");
    const info = confirmingDelete
      ? theme.fg("error", "Delete this session? Press d again to delete, any other key cancels")
      : notice
      ? theme.fg(notice.level === "error" ? "error" : "success", notice.text)
      : theme.fg("dim", "▸ has subagents (Space) · ⊘ archived · subagents in grey");
    return [fit(keys, width), fit(info, width)];
  }

  return {
    // Fullscreen mode uses PgUp/PgDn to scroll Pi's own view unless the
    // focused component claims them (same as Pi's /resume picker).
    capturesViewportInput: true,
    get focused() {
      return input.focused;
    },
    // Pi sets this on the root component; only the Input needs it (IME cursor).
    set focused(value: boolean) {
      input.focused = value && mode !== "normal";
    },
    render(width: number): string[] {
      refresh();
      const height = Math.max(HEADER_ROWS + FOOTER_ROWS + 3, tui.terminal.rows);
      const bodyHeight = height - HEADER_ROWS - FOOTER_ROWS;
      paneHeight = bodyHeight;
      const sep = theme.fg("borderMuted", " │ ");
      const folderWidth = Math.min(28, Math.max(14, ...folders.map((f) => visibleWidth(f.label) + 6)));
      const rest = width - folderWidth - 3;
      const showPreview = width >= MIN_PREVIEW_WIDTH;
      const listWidth = showPreview ? Math.floor(rest * 0.5) : rest;
      const previewWidth = showPreview ? rest - listWidth - 3 : 0;

      const left = renderFolders(folderWidth, bodyHeight);
      const mid = renderList(listWidth, bodyHeight);
      const right = showPreview ? renderPreview(previewWidth, bodyHeight) : [];
      const body: string[] = [];
      for (let i = 0; i < bodyHeight; i++) {
        let line = fit(left[i] ?? "", folderWidth) + sep + fit(mid[i] ?? "", listWidth);
        if (showPreview) line += sep + fit(right[i] ?? "", previewWidth);
        body.push(truncateToWidth(line, width));
      }
      return [...renderHeader(width), ...body, ...renderFooter(width)];
    },
    handleInput,
    invalidate(): void {
      // Theme change: drop everything that holds ANSI colours.
      markdownCache.clear();
      convoLines = undefined;
      input.invalidate();
    },
    dispose(): void {
      disposed = true;
      closeConversation();
      if (previewTimer) clearTimeout(previewTimer);
      if (searchTimer) clearTimeout(searchTimer);
    },
  };
}
