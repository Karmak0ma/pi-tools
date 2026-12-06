/**
 * Short session titles from the first prompt, made by a small model.
 */
import type { ExtensionContext } from "@earendil-works/pi-coding-agent";

/** Long prompts do not make better titles; cap what we send to save tokens. */
const PROMPT_INPUT_MAX = 4_000;
export const TITLE_MAX = 60;

export function buildTitlePrompt(prompt: string): string {
  return [
    "Write a title for a coding-assistant session that starts with the request below.",
    "Rules: 3 to 7 words, one line, no quotes, no trailing period, plain text, sentence case.",
    "Describe the task, not the user. Reply with the title only.",
    "",
    "<request>",
    prompt.slice(0, PROMPT_INPUT_MAX),
    "</request>",
  ].join("\n");
}

/**
 * Models sometimes add quotes, a "Title:" prefix, Markdown or extra lines.
 * Keep the first non-empty line and remove that noise. Returns undefined when
 * nothing useful is left.
 */
export function cleanTitle(raw: string): string | undefined {
  const line = raw
    .split("\n")
    .map((l) => l.trim())
    .find(Boolean);
  if (!line) return undefined;
  // Order matters: drop Markdown emphasis first, so `**Title:**` becomes
  // `Title:` and the prefix rule can match it.
  let t = line
    .replace(/[*`]+/g, "")
    .replace(/^[#>\-\s]+/, "")
    .replace(/^title\s*:\s*/i, "")
    .replace(/^["'“”‘’]+|["'“”‘’]+$/g, "")
    .replace(/[.。]+$/, "")
    .trim();
  if (!t) return undefined;
  if (t.length > TITLE_MAX) t = `${t.slice(0, TITLE_MAX - 1).trimEnd()}…`;
  return t;
}

/**
 * Ask the configured model for a title. Throws with a clear message when the
 * model is missing or has no auth, so the caller can report it once.
 */
export async function generateTitle(ctx: ExtensionContext, modelRef: string, prompt: string): Promise<string | undefined> {
  const slash = modelRef.indexOf("/");
  const provider = modelRef.slice(0, slash);
  const modelId = modelRef.slice(slash + 1);
  const model = ctx.modelRegistry.find(provider, modelId);
  if (!model) throw new Error(`title model ${modelRef} not found`);
  if (!ctx.modelRegistry.hasConfiguredAuth(model)) throw new Error(`no auth configured for title model ${modelRef}`);
  const response = await ctx.modelRegistry.complete(
    model,
    { messages: [{ role: "user", content: [{ type: "text", text: buildTitlePrompt(prompt) }], timestamp: Date.now() }] },
    // A title needs no reasoning and must not pollute any prompt cache.
    { cacheRetention: "none" },
  );
  const text = response.content
    .filter((c): c is { type: "text"; text: string } => c.type === "text")
    .map((c) => c.text)
    .join("\n");
  return cleanTitle(text);
}
