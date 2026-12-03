/**
 * Delete one session file, the same way Pi's own /resume picker does.
 *
 * Why copy Pi's behaviour: users expect `d` here to do what Ctrl+D does in
 * /resume. Pi tries the `trash` CLI first (the file can be restored) and
 * only then removes the file for good. Pi does not export its helper, so it
 * is repeated here.
 *
 * Only the `.jsonl` file is removed. Subagent histories in `pi-subagent-*`
 * directories stay; the browser shows them as roots when their parent is
 * gone. Deleting them as well would remove work the user did not select.
 */
import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { unlink } from "node:fs/promises";

export type DeleteResult = { ok: true; method: "trash" | "unlink" } | { ok: false; error: string };

export async function deleteSessionFile(file: string): Promise<DeleteResult> {
  // "--" stops a path that starts with "-" from being read as an option.
  const trash = spawnSync("trash", file.startsWith("-") ? ["--", file] : [file], { encoding: "utf8" });
  // Some trash tools exit non-zero but still move the file; trust the disk.
  if (trash.status === 0 || !existsSync(file)) return { ok: true, method: "trash" };
  try {
    await unlink(file);
    return { ok: true, method: "unlink" };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}
