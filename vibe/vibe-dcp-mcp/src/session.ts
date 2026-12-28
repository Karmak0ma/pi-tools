/**
 * One Vibe session as Pi would present it to pi-dcp.
 *
 * Pi reports what happens in a session as events. Vibe only asks for edits
 * before each model call, so the events are worked out from what changed since
 * the last request. The end of a turn is the one that comes late: Pi reports it
 * when the agent stops, and here it is noticed when the next turn starts. Nothing
 * is sent to the model in between, so pi-dcp decides the same.
 */
import { randomUUID } from "node:crypto";
import { Branch, messageIds, rootOf, type Entry } from "./branch.ts";
import { estimateTokens, extension, loadConfig, settingsPatch, settingsPath, validateConfig, writeSettings, type PiMessage } from "./load-pi-dcp.ts";
import { toEdits, type Edit, type VibeMessage } from "./messages.ts";

export interface TransformRequest {
  session_id: string;
  turn_id: string | null;
  model: string;
  provider?: string | null;
  context_window: number | null;
  context_tokens?: number | null;
  cwd?: string | null;
  messages: VibeMessage[];
}
export interface TransformAnswer { edits: Edit[]; notices: string[] }
export interface CommandAnswer {
  /** Shown to the user. */
  text: string;
  /** Sent to the model in place of what the user typed. */
  prompt?: string;
}
interface Tool {
  name: string;
  description: string;
  parameters: object;
  promptSnippet?: string;
  promptGuidelines?: string[];
  execute(id: string, params: unknown, signal: undefined, update: undefined, ctx: object): Promise<{ content: { type: string; text: string }[] }>;
}
type Handler = (event: object, ctx: object) => unknown;

const NO_DIALOG = "Not available under Vibe";

export class Session {
  private readonly directory: string;
  private request: TransformRequest;
  private branch: Branch;
  private readonly tools = new Map<string, Tool>();
  private readonly handlers = new Map<string, Handler[]>();
  private command: ((args: string, ctx: object) => Promise<void>) | undefined;
  private activeTools: string[] = [];
  private sections: Record<string, string> = {};
  private notices: string[] = [];
  private userMessage: string | undefined;
  private reloadWanted = false;
  /** Manual mode before a compaction by Vibe, until it is restored after it. */
  private manualBefore: boolean | undefined;
  private runningCall: string | undefined;
  private turnId: string | null | undefined;

  private constructor(directory: string, request: TransformRequest, branch: Branch) {
    this.directory = directory;
    this.request = request;
    this.branch = branch;
    extension(this.api());
  }

  /** The tools pi-dcp offers the model, which do not depend on a session. */
  static tools(): Tool[] {
    const request = { session_id: "", turn_id: null, model: "", context_window: null, messages: [] };
    return [...new Session("", request, new Branch("", [])).tools.values()];
  }

  static async transform(directory: string, previous: Session | undefined, request: TransformRequest): Promise<{ session: Session; answer: TransformAnswer }> {
    const ids = messageIds(request.messages);
    let session = previous;
    if (!session || session.branch.root !== rootOf(ids)) {
      session = await Session.open(directory, request, ids);
      // Another beginning means Vibe compacted the conversation. The blocks went
      // with the messages, but manual mode is the user's choice and stays.
      session.manualBefore = await previous?.isManual();
    }
    return { session, answer: await session.next(request, ids) };
  }

  private static async open(directory: string, request: TransformRequest, ids: readonly string[]): Promise<Session> {
    const session = new Session(directory, request, new Branch(directory, ids));
    session.show(request.messages.slice(0, turnStart(request.messages)), ids);
    await session.emit("session_start", { reason: "startup" });
    return session;
  }

  private async next(request: TransformRequest, ids: readonly string[]): Promise<TransformAnswer> {
    const earlier = this.request;
    this.request = request;
    if (earlier.model !== request.model || earlier.provider !== request.provider) await this.emit("model_select", { model: this.model() });

    const isNewTurn = this.turnId === undefined || request.turn_id !== this.turnId;
    if (isNewTurn) {
      // What the ended turn left behind, before the new message is there.
      await this.showAndRebase(request.messages.slice(0, turnStart(request.messages)), ids);
      await this.emit("agent_settled");
    }
    await this.showAndRebase(request.messages, ids);
    if (this.manualBefore !== undefined) {
      // Not sooner: the entry it writes needs a message to be anchored to.
      const manual = this.manualBefore;
      this.manualBefore = undefined;
      if (manual !== await this.isManual()) await this.run(`manual ${manual ? "on" : "off"}`);
    }
    if (isNewTurn) {
      this.turnId = request.turn_id;
      this.sections = {};
      await this.emit("before_agent_start", { prompt: "", systemPromptOptions: { sections: this.sections } });
    }
    await this.emit("turn_start");

    const before = this.branch.entries.flatMap((entry) => entry.message && entry.message.role !== "system" ? [structuredClone(entry.message)] : []);
    const result = await this.emit("context", { messages: before }) as { messages: PiMessage[] } | undefined;
    const edits = toEdits(request.messages, before, result?.messages ?? before);
    const guidance = this.guidance();
    if (guidance && request.messages[0]?.role === "system") edits.push({ type: "append", index: 0, text: guidance });
    return { edits, notices: this.takeNotices() };
  }

  async callTool(name: string, callId: string, params: unknown): Promise<string> {
    const tool = this.tools.get(name);
    if (!tool) throw new Error(`unknown tool: ${name}`);
    this.runningCall = callId;
    try {
      await this.emit("tool_call", { toolCallId: callId, toolName: name, input: params });
      const result = await tool.execute(callId, params, undefined, undefined, this.context());
      return result.content.map((part) => part.text).join("\n");
    } finally {
      this.runningCall = undefined;
    }
  }

  /** What the user typed after `/dcp`. */
  async run(args: string): Promise<CommandAnswer> {
    const [name = "menu", ...rest] = args.trim().split(/\s+/).filter(Boolean);
    // Pi draws these settings as a menu. Here they are lines to read and set.
    if (name === "menu") return { text: await this.settings() };
    if (name === "set") return { text: await this.set(rest[0], rest.slice(1).join(" ")) };
    const kept = this.takeNotices();
    this.userMessage = undefined;
    await this.command?.(args, this.context());
    const text = this.takeNotices().join("\n");
    this.notices = kept;
    if (this.reloadWanted) {
      this.reloadWanted = false;
      await this.reload();
      return { text: "pi-dcp reloaded its settings and state." };
    }
    return { text, prompt: this.userMessage };
  }

  private async reload(): Promise<void> {
    await this.emit("session_start", { reason: "reload" });
  }

  private async settings(): Promise<string> {
    const { config } = await this.config();
    const lines = flatten(settingsPatch(config)).map(([key, value]) => `${key} = ${JSON.stringify(value)}`);
    return ["pi-dcp settings. Change one with /dcp set <name> <value>.", ...lines, `Stored in ${settingsPath()}.`].join("\n");
  }

  private async set(key: string | undefined, raw: string): Promise<string> {
    const { config } = await this.config();
    const known = flatten(settingsPatch(config)).find(([name]) => name === key);
    if (!known || !raw) return "Usage: /dcp set <name> <value>. /dcp shows the names.";
    let value: unknown = raw;
    // Lists are typed as Pi's menu takes them: separated by commas, "none" for empty.
    if (Array.isArray(known[1])) value = raw === "none" ? [] : raw.split(",").map((item) => item.trim()).filter(Boolean);
    else if (typeof known[1] !== "string") try { value = JSON.parse(raw); } catch { /* validation names the problem */ }
    const nested = key!.split(".").reduceRight<unknown>((inner, name) => ({ [name]: inner }), value) as object;
    const result = validateConfig(nested, config);
    if (result.error || !result.value) return `Not saved: ${result.error}`;
    await writeSettings(result.value);
    await this.reload();
    return `${key} = ${JSON.stringify(value)}, saved to ${settingsPath()}.`;
  }

  private config() {
    return loadConfig(this.cwd(), false);
  }

  private async isManual(): Promise<boolean> {
    return (await this.run("status")).text.includes("manual on");
  }

  private show(messages: readonly VibeMessage[], ids: readonly string[]): boolean {
    return this.branch.show(messages, ids, this.model());
  }

  private async showAndRebase(messages: readonly VibeMessage[], ids: readonly string[]): Promise<void> {
    if (!this.show(messages, ids)) await this.emit("session_tree");
  }

  private async emit(type: string, fields: object = {}): Promise<unknown> {
    let result: unknown;
    for (const handler of this.handlers.get(type) ?? []) result = await handler({ type, ...fields }, this.context()) ?? result;
    return result;
  }

  private takeNotices(): string[] {
    return this.notices.splice(0);
  }

  /** What Pi would add to its system prompt for pi-dcp: the same text in every request. */
  private guidance(): string {
    const sections = Object.entries(this.sections).map(([name, text]) => `<${name}>\n${text}\n</${name}>`);
    if (!sections.length) return "";
    const active = [...this.tools.values()].filter((tool) => this.activeTools.includes(tool.name));
    return `\n\n${[
      ...(active.length ? [[
        `The tools ${active.map((tool) => tool.name).join(" and ")} are in your tool list as mcp_<server>__<name>.`,
        ...active.flatMap((tool) => tool.promptGuidelines ?? []).map((rule) => `- ${rule}`),
      ].join("\n")] : []),
      ...sections,
    ].join("\n\n")}`;
  }

  private cwd(): string {
    return this.request.cwd ?? process.cwd();
  }

  private model() {
    return { provider: this.request.provider ?? "unknown", id: this.request.model, api: "vibe", contextWindow: this.request.context_window ?? 0 };
  }

  /** The provider's last count, and an estimate of what came after the reply it covers. */
  private usage() {
    const tokens = this.request.context_tokens;
    if (tokens == null) return { tokens: null, contextWindow: this.model().contextWindow, percent: null };
    const messages = this.branch.entries.flatMap((entry) => entry.message ? [entry.message] : []);
    const lastReply = messages.findLastIndex((message) => message.role === "assistant");
    const total = tokens + estimateTokens(messages.slice(lastReply + 1)).total;
    const { contextWindow } = this.model();
    return { tokens: total, contextWindow, percent: contextWindow ? (total / contextWindow) * 100 : null };
  }

  /** Pi's ExtensionAPI, as far as pi-dcp uses it. */
  private api(): object {
    return {
      on: (event: string, handler: Handler) => { this.handlers.set(event, [...(this.handlers.get(event) ?? []), handler]); },
      registerTool: (tool: Tool) => { this.tools.set(tool.name, tool); this.activeTools.push(tool.name); },
      registerCommand: (_name: string, command: { handler: (args: string, ctx: object) => Promise<void> }) => { this.command = command.handler; },
      appendEntry: (customType: string, data: unknown) => { this.branch.append(customType, data, this.runningCall); },
      sendMessage: (message: { content: string }) => { this.notices.push(message.content); },
      sendUserMessage: (text: string) => { this.userMessage = text; },
      getActiveTools: () => [...this.activeTools],
      setActiveTools: (names: string[]) => { this.activeTools = names; },
      getAllTools: () => [...this.tools.values()],
    };
  }

  /**
   * Pi's ExtensionContext. It has no `abort`: pi-dcp then sends a request it
   * could not compress, and Vibe compacts if the provider refuses it.
   */
  private context(): object {
    const branch = this.branch;
    return {
      cwd: this.cwd(),
      mode: "rpc",
      model: this.model(),
      // For `compress.permission: ask`. Vibe has asked by then, by its own rules.
      hasUI: true,
      ui: {
        notify: (text: string) => { this.notices.push(text); },
        // Nobody can be asked, and "yes" would be an answer the user did not give.
        confirm: async () => false,
        select: async () => { throw new Error(NO_DIALOG); },
        input: async () => { throw new Error(NO_DIALOG); },
      },
      // Vibe does not tell a context tool whether the user trusts the folder.
      isProjectTrusted: () => false,
      isIdle: () => true,
      reload: async () => { this.reloadWanted = true; },
      getContextUsage: () => this.usage(),
      getSystemPrompt: () => this.request.messages[0]?.role === "system" ? this.request.messages[0].text : "",
      sessionManager: {
        getSessionId: () => this.request.session_id || randomUUID(),
        getSessionFile: () => this.directory,
        getLeafId: () => branch.leafId,
        getBranch: () => branch.entries,
        buildContextEntries: () => branch.entries,
        buildSessionProjection: () => project(branch.entries),
      },
    };
  }
}

function project(entries: readonly Entry[]): object {
  const projected = entries.map((entry) => ({ sourceEntry: entry, messages: entry.message ? [entry.message] : [] }));
  return { entries: projected, messages: projected.flatMap((entry) => entry.messages) };
}

/** Where the turn's own input starts: behind the last reply and its results. */
function turnStart(messages: readonly VibeMessage[]): number {
  return messages.findLastIndex((message) => message.role === "assistant" || message.role === "tool") + 1;
}

function flatten(value: Record<string, unknown>, prefix = ""): [string, unknown][] {
  return Object.entries(value).flatMap(([key, child]): [string, unknown][] =>
    child !== null && typeof child === "object" && !Array.isArray(child) ? flatten(child as Record<string, unknown>, `${prefix}${key}.`) : [[`${prefix}${key}`, child]]);
}
