"""The durable state: stored operations and what they add up to.

Nothing is kept but the operations. The state is computed from the entries of
the current conversation each time, so a rewind, a fork or a restart needs no
code of its own.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from . import stats
from .entry_log import Entry
from .units import History, Span, block_alias


@dataclass(slots=True)
class Block:
    id: str
    run_id: str
    # Its place among the operations: a pruning claim made before it can take
    # effect through it.
    operation: int
    topic: str
    summary: str
    authored: str
    summary_tokens: int
    savings_tokens: int
    # Every message the block stands for, the merged blocks' included.
    ids: frozenset[str]
    call_ids: frozenset[str]
    # The neighbours when it was made; None at an end of the history.
    before: str | None
    after: str | None
    consumed: tuple[str, ...]
    depth: int
    recall: tuple[str, ...]
    active: bool = True
    available: bool = True
    user_decompressed: bool = False


@dataclass(slots=True)
class Claim:
    """A decision to prune one field of one tool call."""

    operation: int
    tokens: int
    # A sweep applies at once; every other claim waits for a compression.
    immediate: bool = False


@dataclass(slots=True)
class Prune:
    output: Claim | None = None
    question: Claim | None = None


@dataclass(frozen=True, slots=True)
class Nudge:
    # The message the entry follows.
    index: int
    key: str
    text: str


@dataclass(slots=True)
class State:
    blocks: dict[str, Block] = field(default_factory=dict[str, Block])
    runs: list[list[str]] = field(default_factory=list[list[str]])
    prunes: dict[str, Prune] = field(default_factory=dict[str, Prune])
    # Calls of compress that made blocks. Their summaries are in the blocks.
    compress_calls: set[str] = field(default_factory=set[str])
    nudges: list[Nudge] = field(default_factory=list[Nudge])
    nudge_keys: set[str] = field(default_factory=set[str])
    # The user's last choice; None when there is none and the setting decides.
    manual: bool | None = None
    savings: stats.Totals = field(default_factory=stats.empty)
    operations: int = 0

    def active_blocks(self) -> list[Block]:
        return [b for b in self.blocks.values() if b.active and b.available]


def reduce(entries: Iterable[Entry]) -> State:
    state = State()
    keys: set[str] = set()
    for entry in entries:
        key = entry.data["key"]
        # An operation counts once for each request key.
        if key in keys:
            continue
        keys.add(key)
        operation = entry.data["op"]
        _apply(state, operation, entry.index)
        state.operations += 1
    return state


def _apply(state: State, operation: Any, index: int) -> None:
    match operation["type"]:
        case "compression.created":
            _create(state, operation)
        case "tools.pruned":
            for decision in operation["decisions"]:
                prune = state.prunes.setdefault(decision["toolCallId"], Prune())
                claim = Claim(state.operations, decision["estimatedTokens"])
                if decision["kind"] == "question-input":
                    prune.question = prune.question or claim
                elif decision["kind"] == "sweep-output":
                    # A sweep switches on a claim that still waits, and keeps
                    # the operation that already counted its tokens.
                    prune.output = prune.output or claim
                    prune.output.immediate = True
                else:
                    prune.output = prune.output or claim
            stats.add(state.savings, stats.savings_of(operation))
        case "blocks.activation.changed":
            _activate(state, operation["blockIds"], operation["active"])
        case "manual.changed":
            state.manual = operation["enabled"]
        case "nudge.requested":
            state.nudge_keys.add(operation["nudgeKey"])
        case "nudge.delivered":
            state.nudges.append(Nudge(index, operation["nudgeKey"], operation["text"]))
        case _:
            pass


def _create(state: State, operation: Any) -> None:
    ids: list[str] = []
    for data in operation["blocks"]:
        coverage = data["coverage"]
        state.blocks[data["blockId"]] = Block(
            id=data["blockId"],
            run_id=operation["runId"],
            operation=state.operations,
            topic=data["topic"],
            summary=data["summary"],
            authored=data["authoredSummary"],
            summary_tokens=data["estimatedSummaryTokens"],
            savings_tokens=data["estimatedSavingsTokens"],
            ids=frozenset(coverage["effectiveEntryIds"]),
            call_ids=frozenset(coverage["effectiveToolCallIds"]),
            before=data["anchor"]["beforeEntryId"],
            after=data["anchor"]["afterEntryId"],
            consumed=tuple(data["consumedBlockIds"]),
            depth=data["nestedDepth"],
            recall=tuple(data["recall"]),
        )
        ids.append(data["blockId"])
    for block_id in ids:
        for child in state.blocks[block_id].consumed:
            if child in state.blocks:
                state.blocks[child].active = False
    state.runs.append(ids)
    state.compress_calls.add(operation["toolCallId"])
    stats.add(state.savings, stats.savings_of(operation))


def _activate(state: State, ids: Iterable[str], active: bool) -> None:
    for block_id in ids:
        block = state.blocks.get(block_id)
        if block is None:
            continue
        block.active = active
        block.user_decompressed = not active
        _descendants(state, block, activate=not active)


def _descendants(state: State, block: Block, *, activate: bool) -> None:
    """A restored block shows its children again; a reapplied one hides them."""
    for child_id in block.consumed:
        child = state.blocks.get(child_id)
        if child is None:
            continue
        if not activate:
            child.active = False
        elif child.available and not child.user_decompressed:
            child.active = True
        else:
            continue
        _descendants(state, child, activate=activate)


def reconcile(state: State, history: History) -> State:
    """Switch off the blocks that the conversation can no longer hold."""
    present = set(history.ids)
    # Empty replies are not units, and an anchor that names one is open.
    unit_of = {i: n for n, unit in enumerate(history.units) for i in unit.ids}
    latest_user = history.latest_user
    for block in state.blocks.values():
        covered = [unit_of[i] for i in block.ids if i in unit_of]
        available = block.ids <= present
        available = available and all(
            anchor is None or anchor in present
            for anchor in (block.before, block.after)
        )
        if covered:
            first, last = min(covered), max(covered)
            before = history.units[first - 1].ids[-1] if first else None
            after = (
                history.units[last + 1].ids[0]
                if last + 1 < len(history.units)
                else None
            )
            available = available and block.before in (None, before)
            available = available and block.after in (None, after)
        # A block may not hide the live user turn or a protected message.
        available = available and not any(
            n == latest_user or not history.units[n].compressible for n in covered
        )
        block.available = available
        if not available:
            block.active = False
    return state


def spans(state: State, history: History) -> list[Span]:
    """The visible blocks in label order: by the first unit each one covers."""
    found: list[tuple[int, int, str]] = []
    for block in state.active_blocks():
        span = history.span(block.ids)
        if span:
            found.append((*span, block.id))
    # A recompressed block can start where a newer one does; pi-dcp orders the two
    # by their random ids. The wider one first hides less by chance.
    found.sort(key=lambda item: (item[0], -item[1]))
    return [
        Span(block_id, start, end, block_alias(ordinal))
        for ordinal, (start, end, block_id) in enumerate(found, 1)
    ]


@dataclass(frozen=True, slots=True)
class Layout:
    """Where calls and block ranges begin, as message positions."""

    calls: dict[str, int]
    blocks: dict[str, int]


def layout(state: State, history: History) -> Layout:
    calls = {call_id: unit.start for unit in history.units for call_id in unit.call_ids}
    position = {item: n for n, item in enumerate(history.ids)}
    blocks: dict[str, int] = {}
    for block in state.blocks.values():
        found = [position[i] for i in block.ids if i in position]
        if found:
            blocks[block.id] = min(found)
    return Layout(calls, blocks)


def outgoing(
    state: State, call_id: str, where: Layout
) -> tuple[Claim | None, Claim | None]:
    """The claims on a call that change the request now: output and question.

    A provider binds its signed reasoning to the exact history before it. So a
    claim may only change bytes at or after the point where a compression made
    after it already changes them.
    """
    prune = state.prunes.get(call_id)
    if prune is None:
        return None, None
    position = where.calls.get(call_id)

    def effective(claim: Claim | None) -> Claim | None:
        if claim is None or claim.immediate:
            return claim
        if position is None:
            return None
        start = min(
            (
                where.blocks[b.id]
                for b in state.blocks.values()
                if b.operation > claim.operation and b.id in where.blocks
            ),
            default=math.inf,
        )
        return claim if position >= start else None

    return effective(prune.output), effective(prune.question)


def covered_calls(state: State) -> Collection[str]:
    return {call for block in state.active_blocks() for call in block.call_ids}
