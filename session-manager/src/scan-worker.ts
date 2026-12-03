/**
 * Worker thread that scans session files and answers full-text searches.
 *
 * Why a worker: parsing thousands of JSONL files (some are many MB) blocks
 * the JavaScript thread. In the main thread that would freeze Pi's UI. Here
 * only this thread waits.
 *
 * Why the worker keeps the body text: the search text of all sessions can be
 * tens of MB. Sending it to the main thread would copy it and keep it in Pi's
 * memory. The main thread only gets light metadata and asks the worker which
 * sessions match a query.
 *
 * Runs with Node's built-in TypeScript type stripping (no Pi loader here), so
 * this file and scan.ts must use only erasable TypeScript syntax.
 *
 * Protocol (worker -> main):
 *   { type: "batch", metas: SessionMeta[] }   new or changed sessions
 *   { type: "removed", paths: string[] }       files that no longer exist
 *   { type: "progress", done, total }
 *   { type: "done" }
 *   { type: "searchResult", id, paths }
 * Protocol (main -> worker):
 *   { type: "search", id, query }
 */
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import path from "node:path";
import { parentPort, workerData } from "node:worker_threads";
import {
  findSessionFiles,
  resolveParent,
  scanSessionFile,
  type FileStamp,
  type ScannedSession,
  type SessionMeta,
} from "./scan.ts";

interface CacheEntry extends ScannedSession {
  mtimeMs: number;
  size: number;
}

/** Bump when SessionMeta or the search text format changes, to force a rescan. */
const CACHE_VERSION = 1;
const CONCURRENCY = 8;
const BATCH_MS = 150;

const { sessionsDir, cacheFile } = workerData as { sessionsDir: string; cacheFile: string };
const port = parentPort!;
const cache = new Map<string, CacheEntry>();
let cacheDirty = false;

let finished = false;
let closeRequested = false;

port.on("message", (msg: { type: string; id: number; query: string }) => {
  if (msg.type === "search") port.postMessage({ type: "searchResult", id: msg.id, paths: search(msg.query) });
  // The UI closed. Do not stop a scan halfway: finish it and save the cache,
  // so the next open is fast. The main thread unref()s this worker, so it
  // never keeps Pi alive on exit.
  if (msg.type === "close") {
    closeRequested = true;
    if (finished) process.exit(0);
  }
});

/**
 * Every whitespace-separated term must appear in the body text. Plain
 * substring matching on purpose: fuzzy matching on long text matches almost
 * anything and makes the result useless. Titles get fuzzy matching in the UI.
 */
function search(query: string): string[] {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (terms.length === 0) return [];
  const out: string[] = [];
  for (const [p, entry] of cache) {
    if (terms.every((t) => entry.searchText.includes(t))) out.push(p);
  }
  return out;
}

async function loadCache(): Promise<void> {
  try {
    const raw = JSON.parse(await readFile(cacheFile, "utf8"));
    if (raw?.version !== CACHE_VERSION || typeof raw.entries !== "object") return;
    for (const [p, e] of Object.entries(raw.entries as Record<string, CacheEntry>)) cache.set(p, e);
  } catch {
    // Missing or corrupt cache: a full scan rebuilds it.
  }
}

async function saveCache(): Promise<void> {
  if (!cacheDirty) return;
  await mkdir(path.dirname(cacheFile), { recursive: true });
  // Write then rename, so a crash never leaves a half-written cache.
  const tmp = `${cacheFile}.${process.pid}.tmp`;
  await writeFile(tmp, JSON.stringify({ version: CACHE_VERSION, entries: Object.fromEntries(cache) }), { mode: 0o600 });
  await rename(tmp, cacheFile);
}

async function run(): Promise<void> {
  await loadCache();
  // First paint from the cache: the list shows at once, before the walk.
  if (cache.size > 0) port.postMessage({ type: "batch", metas: [...cache.values()].map((e) => e.meta) });

  const files = await findSessionFiles(sessionsDir);
  const seen = new Set(files.map((f) => f.path));
  const removed = [...cache.keys()].filter((p) => !seen.has(p));
  for (const p of removed) cache.delete(p);
  if (removed.length) {
    cacheDirty = true;
    port.postMessage({ type: "removed", paths: removed });
  }

  // Changed means mtime or size differs. Size matters because the UI restores
  // the mtime after a rename, to keep "last activity" honest.
  const changed = files
    .filter((f) => {
      const c = cache.get(f.path);
      return !c || c.mtimeMs !== f.mtimeMs || c.size !== f.size;
    })
    // Newest first, so the sessions the user most likely wants appear first.
    .sort((a, b) => b.mtimeMs - a.mtimeMs);

  const dirSessions = new Map<string, Promise<string[]>>();
  let pending: SessionMeta[] = [];
  let lastFlush = Date.now();
  let done = 0;
  const flush = () => {
    if (pending.length) port.postMessage({ type: "batch", metas: pending });
    port.postMessage({ type: "progress", done, total: changed.length });
    pending = [];
    lastFlush = Date.now();
  };

  let next = 0;
  async function lane(): Promise<void> {
    while (next < changed.length) {
      const stamp: FileStamp = changed[next++];
      const scanned = await scanSessionFile(stamp);
      done++;
      if (!scanned) continue;
      scanned.meta.parentPath = await resolveParent(stamp.path, scanned.meta.parentPath, dirSessions);
      cache.set(stamp.path, { ...scanned, mtimeMs: stamp.mtimeMs, size: stamp.size });
      cacheDirty = true;
      pending.push(scanned.meta);
      if (Date.now() - lastFlush > BATCH_MS) flush();
    }
  }
  await Promise.all(Array.from({ length: CONCURRENCY }, lane));
  flush();
  port.postMessage({ type: "done" });
  await saveCache();
}

run()
  .catch((error) => {
    port.postMessage({ type: "error", message: error instanceof Error ? error.message : String(error) });
  })
  .finally(() => {
    finished = true;
    if (closeRequested) process.exit(0);
  });
