"""The compress call: check it, build the blocks, and say why it was refused.

A refusal names the reason and the labels that would be accepted, because the
model retries from that text alone.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from . import protected, view
from . import state as states
from .config import Config
from .jscompat import dumps, length, one_line, trim
from .units import (
    BLOCK_REASONS,
    MAX_NESTED_DEPTH,
    Eligibility,
    History,
    Span,
    compressible_ranges,
    is_single_block_rewrite,
    unit_alias,
)

DEFAULT_TOPIC = "Compressed context"
MAX_RECALL_CUES = 6
MAX_RECALL_CUE_CHARS = 250
_LABEL = re.compile(r"(m|b)[0-9]{4}")
_MAX_STORED_CHARS = 256 * 1024
_RECEIPT_TOPIC_CHARS = 120
_BAR = 32
_UNAVAILABLE = {
    "protocol_invalid": "Another extension modified the context; retry on the next "
    "request.",
    "alias_overflow": "Retry is unavailable because the session exceeded 9999 units.",
}


class ToolError(Exception):
    """A refused tool call. The text is for the model."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What the last request showed. Labels are only valid against it."""

    history: History
    spans: Sequence[Span]


@dataclass(slots=True)
class Refusal(Exception):
    reason: str
    stage: str = ""
    id: str = ""
    range_index: int | None = None
    hint: str = ""
    cause: str = ""
    # (unit label, range index, cause)
    blocked: list[tuple[str, int, str]] = field(
        default_factory=list[tuple[str, int, str]]
    )
    # (range index, requested, replacement ranges, starts or ends on a block)
    splits: list[tuple[int, str, list[str], bool]] = field(
        default_factory=list[tuple[int, str, list[str], bool]]
    )


def _text_within(value: object, maximum: int) -> bool:
    return isinstance(value, str) and 1 <= length(value) <= maximum


def valid_params(params: object) -> bool:
    if not isinstance(params, Mapping):
        return False
    call = cast("Mapping[str, Any]", params)
    if set(call) - {"topic", "content"}:
        return False
    if call.get("topic") is not None and not _text_within(call["topic"], 120):
        return False
    content = call.get("content")
    if not isinstance(content, list):
        return False
    ranges = cast("list[object]", content)
    return 1 <= len(ranges) <= 16 and all(_valid_range(item) for item in ranges)


def _valid_range(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    item = cast("Mapping[str, Any]", value)
    if set(item) - {"startId", "endId", "summary", "topic", "recall"}:
        return False
    for key in ("startId", "endId"):
        ref = item.get(key)
        if not isinstance(ref, str) or not _LABEL.fullmatch(ref):
            return False
    if not _text_within(item.get("summary"), 100000):
        return False
    if item.get("topic") is not None and not _text_within(item["topic"], 120):
        return False
    recall = item.get("recall")
    if recall is None:
        return True
    if not isinstance(recall, list):
        return False
    cues = cast("list[object]", recall)
    return len(cues) <= MAX_RECALL_CUES and all(
        _text_within(cue, MAX_RECALL_CUE_CHARS) for cue in cues
    )


def _summary_valid(summary: str, maximum: int) -> bool:
    if not 1 <= length(summary) <= maximum:
        return False
    if any((c < " " and c not in "\n\r\t") or c == "\x7f" for c in summary):
        return False
    if "<|im_" in summary:
        return False
    # A model can copy the marker that old versions left in place of a summary.
    marker = (
        "[summary text removed by pi-dcp: it is delivered by the compressed block "
        "itself]"
    )
    return trim(summary) not in ("", marker)


@dataclass(frozen=True, slots=True)
class _Range:
    start: int
    end: int
    consumed: list[str]


def _resolve(
    snapshot: Snapshot, state: states.State, content: Sequence[Mapping[str, Any]]
) -> list[_Range]:
    history = snapshot.history
    units = {unit_alias(i): (i, i) for i in range(len(history.units))}
    blocks = {
        span.alias: (span.start, span.end)
        for span in snapshot.spans
        if (block := state.blocks.get(span.block_id))
        and block.active
        and block.available
    }
    bounds = units | blocks
    active = [(b.id, history.span(b.ids)) for b in state.active_blocks()]
    ranges: list[_Range] = []
    for index, item in enumerate(content):
        start_id, end_id = item["startId"], item["endId"]
        for ref in (start_id, end_id):
            if ref not in bounds:
                raise Refusal("range_invalid", id=ref, range_index=index)
        start, end = bounds[start_id][0], bounds[end_id][1]
        if start > end:
            raise Refusal("range_invalid", id=start_id, range_index=index)
        consumed: list[str] = []
        for block_id, span in active:
            if span is None or span[1] < start or span[0] > end:
                continue
            if span[0] < start or span[1] > end:
                raise Refusal("block_partial", id=block_id, range_index=index)
            consumed.append(block_id)
        ranges.append(_Range(start, end, consumed))
    order = sorted(range(len(ranges)), key=lambda i: ranges[i].start)
    for earlier, later in zip(order, order[1:], strict=False):
        if ranges[later].start <= ranges[earlier].end:
            raise Refusal("range_overlap", range_index=later)
    return ranges


def eligibility(history: History, config: Config) -> Eligibility:
    latest = history.latest_user
    protected_start = (
        max(0, latest - config.turn_protection_turns + 1)
        if config.turn_protection_enabled
        else None
    )
    return Eligibility(latest, protected_start, config.protect_user_messages)


def _check(
    snapshot: Snapshot,
    state: states.State,
    config: Config,
    content: Sequence[Mapping[str, Any]],
    ranges: Sequence[_Range],
) -> None:
    """Refuse walls first, then rewrites, so the model fixes them in that order."""
    history = snapshot.history
    rules = eligibility(history, config)
    covered = {b.id: b.ids for b in state.blocks.values()}
    refusal = Refusal("content_protected")
    for index, item in enumerate(ranges):
        before = len(refusal.blocked)
        for unit in range(item.start, item.end + 1):
            if cause := rules.reason(history.units[unit], unit):
                refusal.blocked.append((unit_alias(unit), index, cause))
        if len(refusal.blocked) > before:
            start_id, end_id = content[index]["startId"], content[index]["endId"]
            segments = compressible_ranges(
                history, snapshot.spans, covered, rules, item.start, item.end
            )
            on_block = start_id.startswith("b") or end_id.startswith("b")
            refusal.splits.append((index, f"{start_id}-{end_id}", segments, on_block))
    if refusal.blocked:
        refusal.id, refusal.range_index, refusal.cause = refusal.blocked[0]
        raise refusal
    for index, item in enumerate(ranges):
        if item.consumed and is_single_block_rewrite(
            history, covered[item.consumed[0]], item.start, item.end, item.consumed
        ):
            alias = next(
                (s.alias for s in snapshot.spans if s.block_id == item.consumed[0]), ""
            )
            raise Refusal("single_block_rewrite", id=alias, range_index=index)


def build(
    snapshot: Snapshot,
    state: states.State,
    config: Config,
    params: Mapping[str, Any],
    call_id: str,
    cwd: str,
) -> dict[str, Any]:
    """The operation that stores the blocks, or a :class:`Refusal`."""
    content: list[Mapping[str, Any]] = params["content"]
    topic = params.get("topic") or DEFAULT_TOPIC
    ranges = _resolve(snapshot, state, content)
    _check(snapshot, state, config, content, ranges)
    history = snapshot.history
    blocks: list[dict[str, Any]] = []
    for index, item in enumerate(ranges):
        authored: str = content[index]["summary"]
        if not _summary_valid(authored, config.summary_max_chars):
            hint = (
                "exceeds maxChars"
                if length(authored) > config.summary_max_chars
                else "summary contains invalid content"
            )
            raise Refusal("summary_invalid", range_index=index, hint=hint)
        children = [state.blocks[block_id] for block_id in item.consumed]
        depth = max((child.depth + 1 for child in children), default=0)
        if depth > MAX_NESTED_DEPTH:
            raise Refusal("nesting_limit_exceeded", range_index=index)
        units = history.units[item.start : item.end + 1]
        covered_calls = {call for child in children for call in child.call_ids}
        own = "".join(
            protected.sections(
                history.messages[unit.start : unit.end + 1],
                covered_calls,
                config.protected_tools,
                config.protected_file_patterns,
                cwd,
            )
            for unit in units
        )
        summary = protected.append(
            authored,
            [*(protected.extract(c.summary, c.authored) for c in children), own],
        )
        direct_ids = [i for unit in units for i in unit.ids]
        direct_calls = [c for unit in units for c in unit.call_ids]
        ids = list(dict.fromkeys(direct_ids + [i for c in children for i in c.ids]))
        calls = list(
            dict.fromkeys(direct_calls + [i for c in children for i in c.call_ids])
        )
        recall = list(
            dict.fromkeys(
                cue
                for raw in content[index].get("recall") or ()
                if (cue := one_line(raw))
            )
        )
        summary_tokens = max(1, math.ceil(length("\n".join([summary, *recall])) / 4))
        # A merged block's summary is counted once, not the history behind it.
        inherited = {i for child in children for i in child.ids}
        source_tokens = sum(child.summary_tokens for child in children) + view.estimate(
            [
                history.messages[n]
                for unit in units
                for n in range(unit.start, unit.end + 1)
                if history.ids[n] not in inherited
            ]
        )
        messages = [
            history.messages[n]
            for unit in units
            for n in range(unit.start, unit.end + 1)
        ]
        blocks.append(
            {
                "blockId": str(uuid.uuid4()),
                "ordinal": index,
                "topic": trim(content[index].get("topic") or "") or topic,
                "summary": summary,
                "authoredSummary": authored,
                "estimatedSummaryTokens": summary_tokens,
                "estimatedSourceTokens": source_tokens,
                "estimatedSavingsTokens": max(0, source_tokens - summary_tokens),
                "coverage": {
                    "directEntryIds": list(dict.fromkeys(direct_ids)),
                    "effectiveEntryIds": ids,
                    "directToolCallIds": list(dict.fromkeys(direct_calls)),
                    "effectiveToolCallIds": calls,
                },
                "anchor": {
                    "beforeEntryId": history.units[item.start - 1].ids[-1]
                    if item.start
                    else None,
                    "afterEntryId": history.units[item.end + 1].ids[0]
                    if item.end + 1 < len(history.units)
                    else None,
                },
                "consumedBlockIds": item.consumed,
                "nestedDepth": depth,
                "recall": recall,
                "creditedPruneTokens": _credited(
                    state, direct_calls, covered_calls, messages
                ),
            }
        )
    operation = {
        "type": "compression.created",
        "runId": str(uuid.uuid4()),
        "toolCallId": call_id,
        "blocks": blocks,
    }
    if len(json.dumps(operation, ensure_ascii=False)) > _MAX_STORED_CHARS:
        raise Refusal(
            "summary_invalid",
            hint="the stored operation exceeds 256 KiB; merge fewer blocks or "
            "shorten the summary",
        )
    return operation


def _credited(
    state: states.State,
    calls: Sequence[str],
    covered: set[str],
    messages: Sequence[view.Msg],
) -> int:
    """Tokens that pruning already counted for these calls.

    The block's estimate reads raw history and so holds them again. A claim
    counts at most the output's present size, so that an old number cannot turn
    a block that saves tokens into one that saves none.
    """
    sizes = {m.call_id: m.tokens for m in messages if m.role == "toolResult"}
    total = 0
    for call in dict.fromkeys(calls):
        prune = state.prunes.get(call)
        if prune is None or call in covered:
            continue
        if prune.output:
            total += min(prune.output.tokens, sizes.get(call, prune.output.tokens))
        if prune.question:
            total += prune.question.tokens
    return total


def _integer(value: int) -> str:
    return f"{max(0, value):,}"


def _round(value: float) -> int:
    # Math.round rounds halves up; Python's round does not.
    return math.floor(value + 0.5)


def receipt(
    config: Config,
    operation: Mapping[str, Any],
    totals: states.State,
    context_window: int,
) -> str:
    """The text of the compression receipt, or "" when notifications are off."""
    if config.prune_notification == "off":
        return ""
    blocks = operation["blocks"]
    saved = sum(block["estimatedSavingsTokens"] for block in blocks)
    if config.prune_notification != "detailed":
        return f"compressed ~{_integer(saved)} tokens"
    topics = "; ".join(dict.fromkeys(block["topic"] for block in blocks))
    if len(topics) > _RECEIPT_TOPIC_CHARS:
        topics = topics[: _RECEIPT_TOPIC_CHARS - 3] + "..."
    percent = _round(saved / context_window * 1000) / 10 if context_window > 0 else None
    if percent is None:
        bar, share = "[?]", "? reclaimed"
    else:
        reclaimed = min(_BAR, max(0, _round(_BAR * percent / 100)))
        bar = f"[{'█' * (_BAR - reclaimed)}{'░' * reclaimed}]"
        share = f"{_round(percent)}% reclaimed"
    calls = {c for b in blocks for c in b["coverage"]["effectiveToolCallIds"]}
    messages = {i for b in blocks for i in b["coverage"]["effectiveEntryIds"]}
    return "\n".join(
        [
            f"✓ Compression #{len(totals.runs)}  "
            f"{trim(topics) or 'compressed context'}",
            f"context  {bar}  {share}",
            f"this call {_integer(saved)} tokens from {_integer(len(calls))} tools / "
            f"{_integer(len(messages))} messages",
            f"session   {_integer(totals.savings['compression'][1])} "
            "tokens compressed total",
        ]
    )


def result_text(
    snapshot: Snapshot,
    state: states.State,
    operation: Mapping[str, Any],
    stats_text: str,
) -> str:
    """The tool result: the stored blocks, named as the next request shows them.

    Past calls are shown without their summaries, but never without this list,
    so the model can see that they were stored in full.
    """
    blocks = operation["blocks"]
    labels = {
        span.block_id: span.alias for span in states.spans(state, snapshot.history)
    }
    lines = [
        f"pi-dcp compressed {len(blocks)} range(s). Stored {len(blocks)} block(s) "
        "(labels apply from the next request):"
    ]
    for block in blocks:
        label = labels.get(block["blockId"])
        lines.append(
            f'- {label + " " if label else ""}"{one_line(block["topic"])}": '
            f"{length(block['summary']):,} chars"
        )
    if stats_text:
        lines.append(f"{stats_text}.")
    return "\n".join(lines)


def redact_summaries(args: Mapping[str, Any]) -> Mapping[str, Any]:
    """A successful call without its summaries, which its blocks already carry.

    The key is removed, not blanked: a model once copied a placeholder value
    into a real call and stored it as a summary.
    """
    content = args.get("content")
    if not isinstance(content, list):
        return args
    ranges: list[object] = []
    for item in cast("list[object]", content):
        if isinstance(item, Mapping):
            fields = cast("Mapping[str, Any]", item)
            if isinstance(fields.get("summary"), str):
                item = {k: v for k, v in fields.items() if k != "summary"}
        ranges.append(item)
    return {**args, "content": ranges}


def _diagnosis(refusal: Refusal) -> str:
    index = "unknown" if refusal.range_index is None else refusal.range_index
    match refusal.reason:
        case "compression_unavailable":
            return (
                f"{refusal.stage}. No aliases were published for the current request."
            )
        case "baseline_unavailable":
            return "No baseline could be recovered for this tool call."
        case "range_invalid":
            return f'"{refusal.id}" is not a current label.'
        case "range_overlap":
            return f"Range {index} overlaps an earlier range."
        case "block_partial":
            return f"Range {index} intersects block {refusal.id} partially."
        case "content_protected":
            if len(refusal.blocked) > 1:
                return (
                    f"{len(refusal.blocked)} units in the requested range(s) cannot "
                    "be compressed. Nothing was compressed."
                )
            return (
                f"Unit {refusal.id} {BLOCK_REASONS[refusal.cause]}. "
                "Nothing was compressed."
            )
        case "single_block_rewrite":
            return (
                f"Range {index} would rewrite block {refusal.id or 'unknown'} alone. "
                "Nothing was compressed."
            )
        case "nesting_limit_exceeded":
            return (
                f"Range {index} would create a block nested deeper than "
                f"{MAX_NESTED_DEPTH} levels."
            )
        case "summary_invalid":
            return "The summary is invalid."
        case "permission_denied":
            return "Compression permission is not available."
        case "protocol_version":
            return "The compression parameters do not match the current tool schema."
        case _:
            return "The operation could not be completed."


def error_text(
    refusal: Refusal,
    permission: str,
    inventory: Callable[[], list[str]],
) -> str:
    """What the model reads. ``inventory`` gives the lines that list its choices."""
    reason = refusal.reason
    stage = f" ({refusal.stage})" if refusal.stage else ""
    lines = [f"pi-dcp: {reason}{stage} — {_diagnosis(refusal)}"]
    if reason == "compression_unavailable":
        lines.append(
            _UNAVAILABLE.get(
                refusal.stage,
                "Retry on a later request after the context transform is ready.",
            )
        )
        return "\n".join(lines)
    if reason == "permission_denied":
        lines.append(
            f"Compression permission is {permission}; ask your operator to change it."
        )
        return "\n".join(lines)
    match reason:
        case "baseline_unavailable":
            lines.append(
                "Re-issue compress on the next turn, after the context transform "
                "publishes labels again."
            )
        case "range_invalid" | "range_overlap":
            lines.append(
                "Re-issue compress with ranges from this list (each item is "
                "startId-endId, or one label for a single unit)."
            )
        case "block_partial":
            lines.append("Select the whole block or none of it.")
        case "content_protected":
            lines += _blocked_lines(refusal)
        case "summary_invalid":
            lines.append(refusal.hint or "Fix the summary and retry.")
        case "single_block_rewrite":
            lines.append(
                f"Do not rewrite block {refusal.id or 'unknown'} alone. Merge it with "
                "neighbouring blocks or raw units in one range, or leave it unchanged. "
                "Re-issue compress with the corrected ranges."
            )
        case "nesting_limit_exceeded":
            lines.append(
                "Do not merge this range. Choose a range that leaves out the deeply "
                "merged block, or compress raw units only."
            )
        case _:
            lines.append(
                "Retry the request after correcting the reported problem; use only "
                "labels visible in the current context."
            )
            return "\n".join(lines)
    return "\n".join(lines + inventory())


def _blocked_lines(refusal: Refusal) -> list[str]:
    lines = ["Blocked units in your request:"]
    lines += [
        f"- {unit} (range {index}) {BLOCK_REASONS[cause]}."
        for unit, index, cause in refusal.blocked
    ]
    if any(split[3] for split in refusal.splits):
        lines.append(
            "The BLOCKED units lie between the selected blocks; they are visible in "
            "context, not inside blocks. Blocks on different sides of a wall cannot "
            "be merged into one range."
        )
    lines.append(
        "Retry now with the blocked units left out. Replace each rejected range with "
        "these ranges (one summary each; nothing else in the request changes):"
        if any(split[2] for split in refusal.splits)
        else "No rejected range can be split into a mergeable range. Remove the "
        "rejected ranges and re-issue compress with the other ranges, if any:"
    )
    for index, requested, segments, _ in refusal.splits:
        replacement = (
            ", ".join(segments)
            if segments
            else "no mergeable segment; remove this range and leave its blocks "
            "unchanged"
        )
        lines.append(f"- range {index} ({requested}) -> {replacement}")
    return lines


def inventory(snapshot: Snapshot, state: states.State, config: Config) -> list[str]:
    history = snapshot.history
    covered = {b.id: b.ids for b in state.blocks.values()}
    ranges = compressible_ranges(
        history,
        snapshot.spans,
        covered,
        eligibility(history, config),
        0,
        len(history.units) - 1,
    )
    blocks = [
        f"{span.alias} ({state.blocks[span.block_id].topic})"
        for span in snapshot.spans
        if span.block_id in state.blocks and state.blocks[span.block_id].active
    ]
    return [
        f"Compressible ranges right now: {', '.join(ranges) if ranges else 'none'}.",
        f"Active blocks: {', '.join(blocks) if blocks else 'none'}.",
    ]


def arguments_summary(args: Mapping[str, Any]) -> str:
    """What a search finds of a past compress call: its topics only.

    Its summaries are indexed with the blocks, where they can be hidden.
    """
    content = args.get("content")
    ranges = cast("list[object]", content) if isinstance(content, list) else []
    topics = [args.get("topic")]
    topics += [
        cast("Mapping[str, Any]", item).get("topic")
        for item in ranges
        if isinstance(item, Mapping)
    ]
    found = dict.fromkeys(t for t in topics if isinstance(t, str) and t)
    return dumps({"topic": "; ".join(found)})
