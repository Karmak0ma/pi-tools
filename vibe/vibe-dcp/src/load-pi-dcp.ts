/**
 * Loads pi-dcp's own source, with pi-stub.ts in place of Pi's packages.
 *
 * Nothing of pi-dcp is copied here. Both harnesses run the same files, so a fix
 * or a new feature there reaches Vibe without a second change.
 */
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith("@earendil-works/")) return { url: new URL("./pi-stub.ts", import.meta.url).href, shortCircuit: true };
    return next(specifier, context);
  },
});

const source = "../../../pi/pi-dcp/src";
const [{ default: piDcp }, echo, tokens, schema, settings, load] = await Promise.all([
  import(`${source}/index.ts`),
  import(`${source}/transform/echo.ts`),
  import(`${source}/tokens/estimate.ts`),
  import(`${source}/config/schema.ts`),
  import(`${source}/config/settings.ts`),
  import(`${source}/config/load.ts`),
]);

/** The extension's entry point: called with an ExtensionAPI, as Pi calls it. */
export const extension = piDcp as (pi: object) => void;
export const stripEchoedLabels = echo.stripEchoedLabels as (message: PiMessage) => PiMessage | undefined;
export const estimateTokens = tokens.estimateTokens as (messages: readonly PiMessage[]) => { total: number };
export const validateConfig = schema.validateConfig as (raw: unknown, base: object) => { value?: object; error?: string; warnings: string[] };
export const { settingsPath, settingsPatch, writeSettings } = settings as {
  settingsPath: () => string;
  settingsPatch: (config: object) => Record<string, unknown>;
  writeSettings: (config: object) => Promise<void>;
};
export const loadConfig = load.loadConfig as (cwd: string, trusted: boolean) => Promise<{ config: object }>;

/** The part of Pi's message shape this adapter builds and reads. */
export interface PiMessage {
  role: string;
  content: string | PiPart[];
  [field: string]: unknown;
}
export interface PiPart {
  type: string;
  text?: string;
  id?: string;
  name?: string;
  arguments?: unknown;
}
