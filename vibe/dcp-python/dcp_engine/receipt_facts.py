"""What one compression did, in numbers, for a host that draws it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from . import state as states
from .units import History

type Kind = Literal["system", "history", "summary"]

# A bar cannot show more parts, and a host may store these.
_MAX_PARTS = 120
_MAX_HISTORY = 24


@dataclass(frozen=True, slots=True)
class Receipt:
    # The how manieth compression of the session it is.
    number: int
    saved: int
    tools: int
    messages: int
    # Of all compressions of the session.
    session_saved: int
    # What the provider counted before it, and what the model can take.
    used_before: int | None
    window: int
    # What is sent from now on, in its order. Estimates, scaled to the count.
    parts: tuple[tuple[Kind, int], ...]
    # The savings of each compression, the oldest first.
    history: tuple[int, ...]


def build(
    operation: Mapping[str, Any],
    after: states.State,
    history: History,
    used_before: int | None,
    window: int,
) -> Receipt:
    blocks = operation["blocks"]
    saved = sum(block["estimatedSavingsTokens"] for block in blocks)
    left = max(0, (used_before or 0) - saved)
    runs = [
        sum(after.blocks[each].savings_tokens for each in run if each in after.blocks)
        for run in after.runs
    ]
    return Receipt(
        number=len(after.runs),
        saved=saved,
        tools=len({c for b in blocks for c in b["coverage"]["effectiveToolCallIds"]}),
        messages=len({i for b in blocks for i in b["coverage"]["effectiveEntryIds"]}),
        session_saved=after.savings["compression"][1],
        used_before=used_before,
        window=window,
        parts=_parts(after, history, left),
        history=tuple(runs[-_MAX_HISTORY:]),
    )


def _parts(
    state: states.State, history: History, total: int
) -> tuple[tuple[Kind, int], ...]:
    found: list[tuple[Kind, int]] = []

    def add(kind: Kind, tokens: int) -> None:
        # Blocks stay apart: their number is what the user can act on.
        if found and found[-1][0] == kind != "summary":
            found[-1] = (kind, found[-1][1] + tokens)
        elif tokens > 0:
            found.append((kind, tokens))

    starts = {span.start: span for span in states.spans(state, history)}
    index = 0
    while index < len(history.units):
        if span := starts.get(index):
            add("summary", state.blocks[span.block_id].summary_tokens)
            index = span.end + 1
            continue
        unit = history.units[index]
        tokens = sum(m.tokens for m in history.messages[unit.start : unit.end + 1])
        add("system" if unit.role == "system" else "history", tokens)
        index += 1
    estimated = sum(tokens for _, tokens in found)
    if not estimated or not total or len(found) > _MAX_PARTS:
        return ()
    return tuple((kind, round(tokens * total / estimated)) for kind, tokens in found)
