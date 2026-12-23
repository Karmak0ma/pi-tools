import type { ExtensionCommandContext, ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { clearBaselines, isManualMode, type DcpRuntime } from "../runtime.ts";
import { createEnvelope, OPERATION_CUSTOM_TYPE } from "../state/operations.ts";
import { reduceEnvelope } from "../state/reducer.ts";
import { randomId } from "../util/hash.ts";

// Each command is its own operation, so its request key is random. A key made of
// the arguments would make a later "on" a duplicate of the first one, and the
// reducer drops duplicates.
export async function manualCommand(args: string, ctx: ExtensionCommandContext, pi: ExtensionAPI, runtime: DcpRuntime): Promise<void> { const value = args.trim(); let enabled: boolean; if (!value) enabled = !isManualMode(runtime); else if (value === "on") enabled = true; else if (value === "off") enabled = false; else { ctx.ui.notify("Usage: /dcp manual [on|off]", "error"); return; } if (enabled === isManualMode(runtime)) { ctx.ui.notify(`pi-dcp manual mode is already ${enabled ? "on" : "off"}.`, "info"); return; } await runtime.mutex.runExclusive(() => { const envelope = createEnvelope({ type: "manual.changed", enabled }, runtime.sessionId, "0.2.0", randomId()); pi.appendEntry(OPERATION_CUSTOM_TYPE, envelope); runtime.reduced = reduceEnvelope(runtime.reduced, envelope); runtime.generation++; clearBaselines(runtime); }); ctx.ui.notify(`pi-dcp manual mode ${enabled ? "enabled" : "disabled"}.`, "info"); }
