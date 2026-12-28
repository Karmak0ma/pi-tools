/**
 * The pre_agent hook behind `/dcp`. Vibe runs it for every message the user
 * sends, so it loads nothing until it knows the message is for it.
 *
 * A command's answer is shown and its message withheld from the model. Only
 * `/dcp compress` goes on to the model, as the request it stands for.
 *
 * `hide_message` is not used: Vibe would hide the answer with the message.
 */
import { text } from "node:stream/consumers";

const input = JSON.parse(await text(process.stdin));
const command = /^\s*\/dcp(?:\s+([\s\S]*))?$/.exec(input.prompt ?? "");
if (command) {
  const answer = await ask(input.session_id, command[1] ?? "");
  process.stdout.write(JSON.stringify(answer.prompt
    ? { hook_specific_output: { prompt: answer.prompt } }
    : { decision: "deny", reason: answer.text || "Done.", system_message: answer.text || "Done." }));
}

async function ask(sessionId: string, args: string): Promise<{ text: string; prompt?: string }> {
  const { readFile } = await import("node:fs/promises");
  const { connect } = await import("node:net");
  const { sessionPointer } = await import("./paths.ts");
  const notRunning = { text: "pi-dcp has not seen this session yet. Send a message first, then use /dcp." };
  try {
    const socket = connect(await readFile(sessionPointer(sessionId), "utf8"));
    // Not end(): the server would see the connection close and could drop the answer.
    socket.write(`${JSON.stringify({ session_id: sessionId, args })}\n`);
    return JSON.parse(await text(socket)) ?? notRunning;
  } catch {
    return notRunning;
  }
}
