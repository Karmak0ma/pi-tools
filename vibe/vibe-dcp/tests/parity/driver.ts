/**
 * The original side of the differential test: vibe-dcp-mcp's Session, which runs
 * pi-dcp unchanged, driven by JSON lines.
 *
 * pi-dcp reads its settings and writes its statistics below
 * PI_CODING_AGENT_DIR, and reads the variable each time. Each request names its
 * own folder, so that one process serves every scenario without a leak between
 * them.
 */
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";

// Before the import, as server.ts does: nothing may touch the user's real folder.
process.env.PI_CODING_AGENT_DIR = mkdtempSync(join(tmpdir(), "dcp-parity-"));
const { Session } = await import("../../../vibe-dcp-mcp/src/session.ts");

const sessions = new Map<string, InstanceType<typeof Session>>();

async function answer(command: any): Promise<unknown> {
  if (command.home) process.env.PI_CODING_AGENT_DIR = command.home;
  switch (command.op) {
    case "transform": {
      const { session, answer } = await Session.transform(command.home, sessions.get(command.key), command.request);
      sessions.set(command.key, session);
      return answer;
    }
    case "callTool":
      return { text: await sessions.get(command.key)!.callTool(command.name, command.callId, command.params) };
    case "run":
      return await sessions.get(command.key)!.run(command.args);
    case "restart":
      sessions.delete(command.key);
      return {};
    case "tools":
      return Session.tools().map((tool: any) => ({ name: tool.name, description: tool.description, parameters: tool.parameters }));
    default:
      throw new Error(`unknown op: ${command.op}`);
  }
}

// One at a time and in order, as server.ts does.
let queue: Promise<unknown> = Promise.resolve();
createInterface({ input: process.stdin }).on("line", (line) => {
  queue = queue.then(async () => {
    try {
      process.stdout.write(`${JSON.stringify({ ok: await answer(JSON.parse(line)) })}\n`);
    } catch (error) {
      process.stdout.write(`${JSON.stringify({ error: String((error as Error)?.stack ?? error) })}\n`);
    }
  });
});
