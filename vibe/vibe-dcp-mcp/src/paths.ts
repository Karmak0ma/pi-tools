/** Where the server and the /dcp hook, two separate processes, find each other. */
import { createHash } from "node:crypto";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";

/** Settings, statistics and conversation state. Apart from Pi's, so each harness has its own. */
export const home = process.env.VIBE_DCP_DIR || join(homedir(), ".vibe", "dcp");

/** Not in `home`: a socket's path may have about 100 characters at most. */
export const socketDirectory = join(process.env.XDG_RUNTIME_DIR || tmpdir(), `vibe-dcp-mcp-${process.getuid?.() ?? 0}`);

/** Names the socket of the server that serves a session now. */
export function sessionPointer(sessionId: string): string {
  return join(home, "live", createHash("sha256").update(sessionId).digest("hex").slice(0, 32));
}
