/**
 * The MCP server Vibe starts. It offers pi-dcp's tools to the model and
 * `transform_context` to Vibe, and answers the /dcp hook on a socket.
 *
 * MCP over stdio is one JSON-RPC message a line, and this server needs four
 * methods of it, so it has no MCP library.
 */
import { chmodSync, lstatSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { home, sessionPointer, socketDirectory } from "./paths.ts";
import type { Session as OpenSession, TransformRequest } from "./session.ts";

// pi-dcp keeps its settings, statistics and log in Pi's folder. Set before it loads.
process.env.PI_CODING_AGENT_DIR = home;
const { Session } = await import("./session.ts");

const CONTEXT_TOOL = "transform_context";
/** A process serves every session, subagents too. A dropped one is read again from its file. */
const MAX_SESSIONS = 32;
const sessions = new Map<string, OpenSession>();
const socketPath = join(socketDirectory, `${process.pid}.sock`);

const tools = [
  { name: CONTEXT_TOOL, description: "Edits what the model is sent. Called by Vibe.", inputSchema: { type: "object" } },
  ...Session.tools().map((tool) => ({ name: tool.name, description: tool.description, inputSchema: tool.parameters })),
];

async function transform(request: TransformRequest): Promise<object> {
  const { session, answer } = await Session.transform(home, sessions.get(request.session_id), request);
  if (!sessions.has(request.session_id)) {
    const pointer = sessionPointer(request.session_id);
    mkdirSync(dirname(pointer), { recursive: true, mode: 0o700 });
    writeFileSync(pointer, socketPath, { mode: 0o600 });
  }
  // Put last, so that the first of the map is the one unused the longest.
  sessions.delete(request.session_id);
  sessions.set(request.session_id, session);
  if (sessions.size > MAX_SESSIONS) {
    const oldest = sessions.keys().next().value!;
    sessions.delete(oldest);
    rmSync(sessionPointer(oldest), { force: true });
  }
  return answer;
}

async function callTool(params: { name: string; arguments?: object; _meta?: Record<string, string> }): Promise<object> {
  if (params.name === CONTEXT_TOOL) {
    const answer = await transform(params.arguments as TransformRequest);
    return { content: [], structuredContent: answer };
  }
  const session = sessions.get(params._meta?.["ai.mistral/session_id"] ?? "");
  const callId = params._meta?.["ai.mistral/tool_call_id"];
  const text = session && callId
    ? await session.callTool(params.name, callId, params.arguments ?? {})
    : `Not available: set context_tool = "${CONTEXT_TOOL}" for this server in Vibe's config.toml.`;
  return { content: [{ type: "text", text }] };
}

async function answer(method: string, params: any): Promise<object | undefined> {
  switch (method) {
    case "initialize":
      return { protocolVersion: params.protocolVersion, capabilities: { tools: {} }, serverInfo: { name: "vibe-dcp-mcp", version: "0.1.0" } };
    case "ping": return {};
    case "tools/list": return { tools };
    case "tools/call": return callTool(params);
    default: return undefined;
  }
}

/** One at a time, in order: a command must not run in the middle of a request. */
let queue: Promise<unknown> = Promise.resolve();
function inOrder<T>(work: () => Promise<T>): Promise<T> {
  const result = queue.then(work);
  queue = result.catch(() => undefined);
  return result;
}

function reason(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function listen(): void {
  mkdirSync(socketDirectory, { recursive: true, mode: 0o700 });
  // In a shared temporary folder someone else could have made it first.
  if (lstatSync(socketDirectory).uid !== (process.getuid?.() ?? 0)) throw new Error(`${socketDirectory} belongs to another user`);
  chmodSync(socketDirectory, 0o700);
  rmSync(socketPath, { force: true });
  createServer((socket) => {
    createInterface({ input: socket }).once("line", (line) => {
      void inOrder(async () => {
        const { session_id: id, args } = JSON.parse(line);
        const session = sessions.get(id);
        return session ? session.run(args) : undefined;
      }).catch((error) => ({ text: `/dcp failed: ${reason(error)}` })).then((result) => socket.end(JSON.stringify(result ?? null)));
    });
    socket.on("error", () => undefined);
  }).listen(socketPath);
}

function close(): void {
  for (const id of sessions.keys()) rmSync(sessionPointer(id), { force: true });
  rmSync(socketPath, { force: true });
  process.exit(0);
}

try { listen(); } catch (error) {
  // Without the socket only /dcp is lost.
  console.error(`vibe-dcp-mcp: /dcp will not work: ${reason(error)}`);
}
process.on("SIGTERM", close);
process.on("SIGINT", close);

createInterface({ input: process.stdin }).on("line", (line) => {
  if (!line.trim()) return;
  const { id, method, params } = JSON.parse(line);
  // A notification has no id and wants no answer.
  if (id === undefined) return;
  void inOrder(() => answer(method, params))
    .then((result) => result === undefined ? { error: { code: -32601, message: `Method not found: ${method}` } } : { result })
    .catch((error) => method === "tools/call"
      ? { result: { content: [{ type: "text", text: reason(error) }], isError: true } }
      : { error: { code: -32603, message: reason(error) } })
    .then((outcome) => process.stdout.write(`${JSON.stringify({ jsonrpc: "2.0", id, ...outcome })}\n`));
}).on("close", () => { void queue.then(close); });
