/**
 * Main-thread side of the session scan: owns the worker and the light
 * metadata map that the UI reads. See scan-worker.ts for why the heavy work
 * happens in a worker.
 */
import { Worker } from "node:worker_threads";
import type { SessionMeta } from "./scan.ts";

export interface CatalogStatus {
  scanning: boolean;
  done: number;
  total: number;
  error?: string;
}

export class Catalog {
  readonly metas = new Map<string, SessionMeta>();
  status: CatalogStatus = { scanning: true, done: 0, total: 0 };
  /** Bumped on every change, so the UI knows when to rebuild its rows. */
  version = 0;
  private worker: Worker;
  private searchId = 0;
  private searches = new Map<number, (paths: Set<string>) => void>();

  private readonly onChange: () => void;

  constructor(opts: { sessionsDir: string; cacheFile: string }, onChange: () => void) {
    this.onChange = onChange;
    // Node runs the .ts worker with its built-in type stripping.
    this.worker = new Worker(new URL("./scan-worker.ts", import.meta.url), { workerData: opts });
    this.worker.on("message", (msg) => this.onMessage(msg));
    this.worker.on("error", (error) => {
      this.status = { ...this.status, scanning: false, error: error.message };
      this.changed();
    });
  }

  /** Paths whose body text contains every query term. */
  searchBody(query: string): Promise<Set<string>> {
    const id = ++this.searchId;
    return new Promise((resolve) => {
      this.searches.set(id, resolve);
      this.worker.postMessage({ type: "search", id, query });
    });
  }

  /** Reflect a rename at once; the worker sees it on the next scan (size changed). */
  setName(path: string, name: string): void {
    const meta = this.metas.get(path);
    if (meta) {
      this.metas.set(path, { ...meta, name });
      this.changed();
    }
  }

  /** Drop a deleted session at once; the worker also drops it on its next scan. */
  remove(path: string): void {
    if (this.metas.delete(path)) this.changed();
  }

  close(): void {
    // Let a running scan finish and save its cache; unref so Pi can still exit.
    this.worker.postMessage({ type: "close" });
    this.worker.unref();
    for (const resolve of this.searches.values()) resolve(new Set());
    this.searches.clear();
  }

  private onMessage(msg: any): void {
    switch (msg.type) {
      case "batch":
        for (const m of msg.metas as SessionMeta[]) this.metas.set(m.path, m);
        break;
      case "removed":
        for (const p of msg.paths as string[]) this.metas.delete(p);
        break;
      case "progress":
        this.status = { ...this.status, done: msg.done, total: msg.total };
        break;
      case "done":
        this.status = { ...this.status, scanning: false };
        break;
      case "error":
        this.status = { ...this.status, scanning: false, error: msg.message };
        break;
      case "searchResult": {
        const resolve = this.searches.get(msg.id);
        this.searches.delete(msg.id);
        resolve?.(new Set(msg.paths));
        return; // The caller updates the UI.
      }
    }
    this.changed();
  }

  private changed(): void {
    this.version++;
    this.onChange();
  }
}
