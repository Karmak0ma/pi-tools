/**
 * User state that belongs to this extension: generated titles and the
 * archived flag.
 *
 * Why a separate file and not entries in the session files: Pi uses a
 * session file's mtime as its "last activity". Writing a title or an archive
 * flag into thousands of old files would make them all look used "now".
 *
 * Keyed by session id (from the header), not by path, so a moved session
 * directory keeps its state.
 *
 * The file is small (a few hundred KB at most), so plain synchronous JSON is
 * fine. It is re-read before each write so two Pi processes do not drop each
 * other's changes (last writer still wins for the same session).
 */
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import path from "node:path";

export interface SessionState {
  /** Short title generated from the first prompt, or set by rename. */
  title?: string;
  archived?: boolean;
}

interface IndexFile {
  version: 1;
  sessions: Record<string, SessionState>;
}

export class SessionStore {
  private data: IndexFile;
  private readonly file: string;

  constructor(file: string) {
    this.file = file;
    this.data = this.read();
  }

  get(id: string): SessionState | undefined {
    return this.data.sessions[id];
  }

  /** Re-read from disk, to see titles written by other Pi processes. */
  reload(): void {
    this.data = this.read();
  }

  update(id: string, patch: SessionState): void {
    this.data = this.read();
    const next = { ...this.data.sessions[id], ...patch };
    // Do not keep empty records around.
    if (!next.title) delete next.title;
    if (!next.archived) delete next.archived;
    if (Object.keys(next).length === 0) delete this.data.sessions[id];
    else this.data.sessions[id] = next;
    this.write();
  }

  /** Forget a deleted session, so the index does not keep dead records. */
  remove(id: string): void {
    this.data = this.read();
    if (!(id in this.data.sessions)) return;
    delete this.data.sessions[id];
    this.write();
  }

  private read(): IndexFile {
    try {
      const raw = JSON.parse(readFileSync(this.file, "utf8"));
      if (raw?.version === 1 && raw.sessions && typeof raw.sessions === "object") return raw;
    } catch {
      // Missing or corrupt: start empty. Titles can be regenerated; archive
      // flags would be lost, which is why writes are atomic below.
    }
    return { version: 1, sessions: {} };
  }

  private write(): void {
    mkdirSync(path.dirname(this.file), { recursive: true });
    const tmp = `${this.file}.${process.pid}.tmp`;
    writeFileSync(tmp, JSON.stringify(this.data, null, 1), { mode: 0o600 });
    renameSync(tmp, this.file);
  }
}
