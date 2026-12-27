/**
 * Materialize a private writable session for one follow-up. Pi owns the JSONL
 * format, branching, compaction and context edits; use its session manager
 * rather than rebuilding conversation messages ourselves.
 */
import * as fs from "node:fs/promises";
import * as path from "node:path";
import { SessionManager } from "@earendil-works/pi-coding-agent";

/**
 * The history of an ended task: the first `bytes` bytes of a child transcript.
 *
 * A position is enough, because Pi only appends to a transcript. Later input in
 * a still-open pane lands after it. Ended tasks used to keep a full copy
 * (`task-N.continuation`) instead, which doubled the disk use of every child.
 * Parent sessions from that time still name such a copy: it has no `bytes`,
 * and the whole file is the history.
 */
export interface HistoryPoint {
  sessionFile: string;
  bytes?: number;
}

export async function forkChildHistory(source: HistoryPoint, cwd: string, sessionDir: string) {
  if (source.bytes === undefined) return fork(source.sessionFile, cwd, sessionDir);

  const history = (await fs.readFile(source.sessionFile)).subarray(0, source.bytes);
  // Pi rewrites a transcript in one case: a newer Pi migrates an old format
  // when it opens the file. The position is then meaningless. Refuse, because
  // a wrong cut would silently give the child a different conversation.
  if (history.length < source.bytes || history.at(-1) !== 0x0a) {
    throw new Error(`Child history changed since the task ended: ${source.sessionFile}`);
  }
  // forkFrom can only read a whole file, so the prefix needs one for a moment.
  // Do not fork the transcript itself even when the prefix is all of it: Pi
  // records the source in the new header, and session-manager reads a .jsonl
  // source as the parent, which would hide the real parent session.
  const prefixFile = path.join(sessionDir, "history.continuation");
  try {
    await fs.writeFile(prefixFile, history, { mode: 0o600 });
    return await fork(prefixFile, cwd, sessionDir);
  } finally {
    await fs.rm(prefixFile, { force: true });
  }
}

async function fork(source: string, cwd: string, sessionDir: string) {
  // forkFrom reads only an existing valid session. In contrast, --session
  // alone can create an empty session for a missing path and silently lose
  // the promised context. Every request gets its own writer and session id.
  const manager = SessionManager.forkFrom(source, cwd, sessionDir);
  const sessionFile = manager.getSessionFile()!;
  const historyBytes = (await fs.stat(sessionFile)).size;
  return { sessionFile, historyBytes };
}
