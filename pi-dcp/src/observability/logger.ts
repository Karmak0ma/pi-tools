import { appendFileSync, chmodSync, mkdirSync, renameSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { hashJson } from "../util/hash.ts";

export type ReasonCode =
  | "capability_missing" | "config_layer_invalid" | "state_schema_unknown" | "state_conflict"
  | "projection_unsupported" | "join_ambiguous" | "protocol_invalid" | "snapshot_missing"
  | "snapshot_stale" | "snapshot_mismatch" | "range_invalid" | "range_overlap"
  | "content_protected" | "single_block_rewrite" | "block_partial" | "nesting_limit_exceeded" | "summary_invalid"
  | "permission_denied" | "permission_unavailable" | "manual_nonce_required" | "tool_collision"
  | "append_best_effort" | "provider_adapter_unsupported" | "startup_error"
  | "legacy_state_ignored" | "baseline_unavailable" | "alias_overflow" | "previous_extension_changed_context"
  | "compression_unavailable" | "state_invalidated"
  | "cache_warming_generation_changed" | "cache_warming_availability_changed" | "cache_warming_mutation_blocked"
  // A request left DCP uncompressed; `detail` names why (see lifecycle.ts noteRawSend).
  | "raw_context_sent"
  // A raw request larger than the context window was stopped (lifecycle.ts blockOversizedRawSend).
  | "raw_context_blocked"
  // A mutation block outlived its tree/fork/switch and was cleared at agent start.
  | "mutation_block_stale";

export interface Diagnostic {
  reason: ReasonCode;
  counts?: Record<string, number>;
  durationMs?: number;
  confidence?: "reported" | "heuristic";
  /**
   * A DCP-owned reason or stage code, never user or model text. It narrows a
   * generic reason such as `raw_context_sent` to the cause behind it.
   */
  detail?: string;
}

export interface Logger {
  diagnostic(diagnostic: Diagnostic): void;
}

export function createLogger(extensionVersion: string, sink: (line: string) => void = () => undefined): Logger {
  return {
    diagnostic(diagnostic) {
      const safe = {
        // Wall-clock time lets a diagnostic be matched to session entries,
        // which carry ISO timestamps too.
        ts: new Date().toISOString(),
        extensionVersion,
        reason: diagnostic.reason,
        counts: diagnostic.counts,
        durationMs: diagnostic.durationMs,
        confidence: diagnostic.confidence,
        detail: diagnostic.detail,
      };
      sink(JSON.stringify(safe));
    },
  };
}

/** The diagnostics log sits next to the savings ledger (see stats.ts statsPath). */
export function diagnosticsPath(env: NodeJS.ProcessEnv = process.env): string {
  const agentDir = env.PI_CODING_AGENT_DIR || join(homedir(), ".pi", "agent");
  return join(agentDir, "dcp_diagnostics.jsonl");
}

/**
 * Append diagnostics to a JSONL file.
 *
 * Why a file: before this sink existed, diagnostics went nowhere. The
 * 2026-11-29 incident (a stale mutation block sent a 1M-token raw request)
 * left no record, so its cause had to be rebuilt from the session file.
 *
 * The writes are synchronous because `Logger.diagnostic` is synchronous and is
 * called from inside the request path; diagnostics are rare (reason changes,
 * not every request), so the cost is small. Every failure is swallowed: a
 * broken log must never break the turn it describes.
 *
 * The file rotates to `<path>.1` once it passes `maxBytes`, so it stays
 * bounded without a cleanup job. One old copy is enough for a post-mortem.
 */
export function createFileSink(path: string, maxBytes = 1_000_000): (line: string) => void {
  return (line) => {
    try {
      mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
      try {
        if (statSync(path).size > maxBytes) renameSync(path, `${path}.1`);
      } catch { /* no file yet */ }
      appendFileSync(path, `${line}\n`, { encoding: "utf8", mode: 0o600 });
      // `mode` applies only when the file is created; keep an existing
      // file private as well, like the savings ledger does.
      chmodSync(path, 0o600);
    } catch { /* diagnostics are best effort */ }
  };
}

export function safeSessionHash(sessionId: string): string { return hashJson(["session", sessionId]); }
export function safeBranchHash(branchId: string | null): string { return hashJson(["branch", branchId]); }
