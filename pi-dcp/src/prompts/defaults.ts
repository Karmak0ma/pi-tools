import type { EffectiveConfig } from "../config/defaults.ts";

/**
 * The single structured prompt section owned by pi-dcp.
 *
 * Keep this key stable. Pi persists named system sections and diffs them by
 * key, so changing the key would create a second durable guidance section and
 * leave the old one in resumed sessions. The value is intentionally separate
 * from nudges, which are messages in the conversation (see transform/nudges.ts).
 */
export const DCP_SYSTEM_SECTION = "pi_dcp_context_compression";

/**
 * Configuration this module needs to describe selection rules accurately.
 * Deliberately narrow: the guidance must depend only on the settings that
 * actually change which units the model may select, so an unrelated config
 * change cannot rewrite the system prompt and evict the prompt cache.
 */
export type GuidanceConfig = Pick<EffectiveConfig, "turnProtection"> & {
  compress: Pick<EffectiveConfig["compress"], "protectUserMessages">;
};

/**
 * Rules for merging blocks. The compress description, the system guidance, and
 * the /dcp compress request all read these constants, so they cannot disagree.
 * They hold no config value and no session value: the cached system prompt must
 * stay byte-stable across turns.
 *
 * A range that includes a BLOCKED unit is refused as content_protected. The model
 * once read these walls as hidden inside blocks, so the rule states where they sit.
 */
export const WALL_RULES = [
  "BLOCKED units are walls. A range never crosses one, even to merge blocks. BLOCKED units lie between blocks, never inside one.",
  "System messages (written when instructions or tools change) and `!` shell commands are permanent walls. Merge only blocks that lie between the same walls.",
];

/**
 * Quality rules for a merged summary. The service refuses a single-block rewrite.
 * The rule states that up front, so the model does not spend a call on one.
 */
export const MERGE_QUALITY_RULES = [
  "Merge only a range that holds two or more blocks, or a block plus substantial raw units. Never rewrite one block alone; that call is rejected.",
  "For each phase, keep the goal, outcome, decisions with their main reasons, open issues, and key artifacts (commits, files, commands). Change the wording, not these facts; list dropped detail that future work may need in recall.",
  "Give each range its own topic that names its phase. Do not reuse one topic for different phases.",
];

/**
 * The turn-relative half of compression eligibility, stated as a rule.
 *
 * This is the single fact the model cannot read off the inline
 * <pi-dcp-message-id> tags. The tags carry the permanent half (a unit is
 * either a selectable mNNNN or a permanently BLOCKED one); the rules below
 * carry the moving half (which recent user turns are still live), because
 * baking that into a tag would rewrite a historical message's bytes on every
 * later turn and destroy prompt-cache prefix stability - see
 * transform/labels.ts and compression/eligibility.ts.
 *
 * It is a *rule*, not data. It is constant for a whole session, so it lives
 * here in the cached system prompt instead of being re-sent as a per-request
 * message. pi-dcp used to append a "[pi-dcp nudge]" line listing the
 * currently eligible labels to every single request; that line was a fresh
 * user turn on the wire (Pi's convertToLlm maps the "custom" role to "user"),
 * which is the turn a model is most likely to feel compelled to answer, and
 * it carried nothing the model could not derive from these two sentences.
 *
 * Kept in one function so SYSTEM_GUIDANCE and the compress tool description
 * cannot drift apart, and so both always match what
 * compression/eligibility.ts actually enforces.
 */
export function selectionRules(config: GuidanceConfig): string {
  const lines = [
    "- Select only whole protocol units, contiguous, by their mNNNN labels. A unit tagged BLOCKED can never be selected: it is an unfinished tool exchange or a protected message. If compress rejects a range, retry immediately with the replacement ranges the error lists.",
  ];
  if (config.compress.protectUserMessages) {
    // protectUserMessages makes every user unit ineligible, but labels.ts
    // still tags them mNNNN (BLOCKED reflects only permanent protocol
    // structure), so the model has to be told.
    lines.push("- No user turn can be selected at all: compress.protectUserMessages is enabled. Select only assistant tool-call units, and split ranges around every user turn.");
  } else if (config.turnProtection.enabled && config.turnProtection.turns > 0) {
    lines.push(`- The ${config.turnProtection.turns} most recent user turns are still live and can never be selected. Neither can any range that spans them.`);
  } else {
    lines.push("- The newest user turn is still live and can never be selected. Neither can any range that ends on it.");
  }
  lines.push("- Everything else that is labelled mNNNN is selectable. You do not need a list: derive it from the two rules above. The compress tool is the authority - if a range is wrong it is rejected, unchanged, with the exact labels you may use instead.");
  return lines.join("\n");
}

export function buildSystemGuidance(config: GuidanceConfig): string {
  return `pi-dcp context management guidance.

Compression is model-authored through the compress tool. Compress older, closed work to keep this session focused; treat summaries as authoritative records, not deletions.

PROACTIVE COMPRESSION POLICY

Compression is part of normal task execution, not optional cleanup.

After you finish and verify a substantial research, design, implementation, debugging, or review phase:
1. Identify older work that is closed and no longer needed in raw form.
2. Compress at least one useful closed range before starting a different substantial phase.
3. Do not wait for the user to request compression or for context pressure.

Never compress to prepare the final answer: when the task is complete and only the final user-facing summary remains, deliver it first; compression only pays off when more work will follow in this session.

A pi-dcp nudge is an action request. Follow it at the next safe boundary. Continue without compression only when no safe closed range is visible. Never interrupt an active tool exchange or compress details needed for the next immediate edit, test, or decision.

COMPRESS WHEN
- Research concluded and findings are clear.
- Implementation finished and verified.
- Exploration exhausted and patterns understood.
- Dead-end noise can be discarded without waiting for a whole chapter to close.

DO NOT COMPRESS IF
- The session is ending: only the final user-facing summary remains.
- Raw context is still relevant and needed for edits or precise references.
- The target content is still actively in progress.
- You may need exact code, error messages, or file contents in the immediate next steps.

MERGE OLDER BLOCKS
When several older bNNNN blocks cover finished phases, merge adjacent ones into one higher-level summary: put them in one range, with any raw units between them, and write one new summary. Do not copy the child summaries; they remain stored.
${[...WALL_RULES, ...MERGE_QUALITY_RULES].map((rule) => `- ${rule}`).join("\n")}

COMPRESSED HISTORY IS SEARCHABLE
Summaries are not complete transcripts. The original messages behind a compressed block, and the summaries of blocks later merged into it, remain searchable with search_compressed. When you compress, write recall cues for useful details the summary leaves out. Search when you revisit or change a decision recorded in a compressed summary, need an exact command, error, number, or wording the summary omits, or a summary conflicts with current evidence. Do not search every turn, and do not guess omitted details.

Labels: every message in this conversation carries a local label attached to its content: <pi-dcp-message-id>mNNNN</pi-dcp-message-id> for a compressible protocol unit, <pi-dcp-message-id>bNNNN</pi-dcp-message-id> for an active compressed block, or <pi-dcp-message-id>BLOCKED</pi-dcp-message-id> for a unit that cannot be included. A protocol unit is one user turn, or one assistant tool-call message together with ALL of its tool results; always select whole units. Labels are stable: mNNNN names a fixed position and never moves to different content.

What you may select
${selectionRules(config)}

Copy labels from the visible context only. Never invent labels and never inspect the session file on disk. If no labels are visible, do not call compress.

These tags are read-only bookkeeping for you to reference when calling compress. Never write a <pi-dcp-message-id> tag yourself, in any reply: do not copy one, do not invent one, do not end a message with one. They are not part of the conversation and the person you are talking to must never see one.

Nudges: on rare turns pi-dcp adds a short message starting with "[pi-dcp nudge]". It is from this extension, never from the user. A nudge stays in the conversation where it was sent. Only a nudge with no reply of yours after it is a current request; an earlier nudge is history and needs no action. Follow a current nudge at the next safe boundary. Continue without compression only when no safe closed range is visible. Never reply to the nudge, quote it, summarize it, or ask the user about it.

Before compressing, ask yourself: is this section closed enough to become summary-only right now?`;
}
