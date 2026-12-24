"""Protocol units, their labels, and which of them a compress range may name.

A unit is one message, or one assistant tool-call message with all its results.
Ranges are made of whole units, because a call without its result, or a result
without its call, is a request no provider accepts.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from .view import Msg

# A block that merges blocks is one level deeper than the deepest of them.
MAX_NESTED_DEPTH = 64


@dataclass(frozen=True, slots=True)
class Unit:
    # Positions in the history.
    start: int
    end: int
    ids: tuple[str, ...]
    call_ids: tuple[str, ...]
    role: str
    # All calls have their results, directly after them.
    settled: bool

    @property
    def compressible(self) -> bool:
        # A system message holds rules that a summary must not replace.
        return self.settled and self.role != "system"


@dataclass(frozen=True, slots=True)
class History:
    """The messages that are part of the conversation, in units."""

    messages: Sequence[Msg]
    # The name of each message, which stays the same from request to request.
    ids: Sequence[str]
    units: Sequence[Unit]

    @property
    def latest_user(self) -> int:
        """The newest user unit, or -1. What follows it is the current turn."""
        return max(
            (i for i, unit in enumerate(self.units) if unit.role == "user"), default=-1
        )

    def span(self, ids: Collection[str]) -> tuple[int, int] | None:
        """The first and last unit that hold one of the messages ``ids``.

        The one definition of where a block lies: ranges, the rendered summary,
        the block labels and the list of compressible ranges all use it.
        """
        found = [
            i
            for i, unit in enumerate(self.units)
            if any(item in ids for item in unit.ids)
        ]
        return (found[0], found[-1]) if found else None


def build(messages: Sequence[Msg], ids: Sequence[str]) -> History | None:
    """The units of ``messages``, or None when calls and results do not match."""
    calls: dict[str, tuple[int, str]] = {}
    results: dict[str, int] = {}
    for position, message in enumerate(messages):
        for call in message.calls:
            if call.id in calls:
                return None
            calls[call.id] = (position, call.name)
        if message.role == "toolResult":
            if message.call_id in results:
                return None
            results[message.call_id] = position
            caller = calls.get(message.call_id)
            if caller and caller[1] != message.name:
                return None
    units: list[Unit] = []
    unit_of: dict[int, int] = {}

    def add(start: int, end: int, settled: bool) -> None:
        items = messages[start : end + 1]
        call_ids = [call.id for item in items for call in item.calls]
        call_ids += [item.call_id for item in items if item.role == "toolResult"]
        unit_of.update(dict.fromkeys(range(start, end + 1), len(units)))
        units.append(
            Unit(
                start,
                end,
                tuple(ids[start : end + 1]),
                tuple(dict.fromkeys(call_ids)),
                messages[start].role,
                settled,
            )
        )

    position = 0
    while position < len(messages):
        message = messages[position]
        if message.calls:
            found = [results.get(call.id) for call in message.calls]
            ends = [item for item in found if item is not None and item > position]
            settled = len(ends) == len(found)
            end = max(ends) if settled else position
            contiguous = settled and all(
                item.role == "toolResult" for item in messages[position + 1 : end + 1]
            )
            add(position, end, contiguous)
        else:
            end = position
            settled = True
            if message.role == "toolResult":
                caller = calls.get(message.call_id)
                settled = caller is not None and caller[0] < position
            add(position, end, settled)
        position = end + 1
    for call_id, result in results.items():
        caller = calls.get(call_id)
        if (
            caller is None
            or result <= caller[0]
            or unit_of[caller[0]] != unit_of[result]
        ):
            return None
    return History(messages, ids, units)


def unit_alias(index: int) -> str:
    return f"m{index + 1:04d}"


def block_alias(ordinal: int) -> str:
    return f"b{ordinal:04d}"


@dataclass(frozen=True, slots=True)
class Eligibility:
    """The rules that move with the conversation.

    They are not written into the labels: a label that changed on an old message
    would break the provider's cache from that message on.
    """

    latest_user: int
    protected_start: int | None
    protect_user_messages: bool

    def reason(self, unit: Unit, index: int) -> str | None:
        """Why ``unit`` cannot be compressed, or None."""
        if not unit.compressible:
            return "protected_message" if unit.settled else "not_settled"
        if unit.role != "user":
            return None
        if self.protect_user_messages:
            return "protect_user_messages_enabled"
        if index == self.latest_user:
            return "live_user_turn"
        if self.protected_start is not None and index >= self.protected_start:
            return "recent_turn_window"
        return None


BLOCK_REASONS = {
    "not_settled": "is an unfinished tool exchange (a call without all its results)",
    "protected_message": (
        'is a protected message (system prompt, user shell "!" command, or pi-dcp '
        "summary) and can never be compressed"
    ),
    "live_user_turn": "is the current user turn, which always stays live",
    "recent_turn_window": (
        "is inside the protected recent-turns window (turnProtection)"
    ),
    "protect_user_messages_enabled": (
        "is a user message and protectUserMessages is enabled"
    ),
}


@dataclass(frozen=True, slots=True)
class Span:
    """An active block, where the request shows it."""

    block_id: str
    start: int
    end: int
    alias: str


def is_single_block_rewrite(
    history: History,
    covered: Collection[str],
    start: int,
    end: int,
    consumed: Sequence[str],
) -> bool:
    """Whether a range is one block and nothing else.

    Such a range only shortens a summary, and in live sessions shorter rewrites
    lost detail. ``covered`` are the messages the consumed blocks cover.
    """
    return len(consumed) == 1 and all(
        all(item in covered for item in history.units[i].ids)
        for i in range(start, end + 1)
    )


def compressible_ranges(
    history: History,
    spans: Sequence[Span],
    covered: Mapping[str, Collection[str]],
    eligibility: Eligibility,
    start: int,
    end: int,
) -> list[str]:
    """The runs a model may name now, written with the labels its request shows.

    A visible block is one step: the units inside it carry no label. A run that
    is one block alone is left out, because compress refuses it.
    """
    block_at = {span.start: span for span in spans}
    labels: list[str] = []
    run: tuple[int, int, str, str] | None = None

    def close() -> None:
        nonlocal run
        if run is None:
            return
        first, last, start_label, end_label = run
        run = None
        inside = [s.block_id for s in spans if s.start >= first and s.end <= last]
        if len(inside) == 1 and is_single_block_rewrite(
            history, covered[inside[0]], first, last, inside
        ):
            return
        labels.append(
            start_label if start_label == end_label else f"{start_label}-{end_label}"
        )

    index = start
    while index <= end:
        block = block_at.get(index)
        last = block.end if block else index
        if (block and last > end) or any(
            eligibility.reason(history.units[i], i) for i in range(index, last + 1)
        ):
            close()
        else:
            label = block.alias if block else None
            first = run[0] if run else index
            start_label = run[2] if run else label or unit_alias(index)
            run = (first, last, start_label, label or unit_alias(last))
        index = last + 1
    close()
    return labels
