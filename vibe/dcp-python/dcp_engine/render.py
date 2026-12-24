"""What one request is sent: labels, blocks in place of their ranges, nudges."""

from __future__ import annotations

from collections.abc import Sequence

from . import pruning
from . import state as states
from .search import SEARCH_TOOL
from .units import History, Span, unit_alias
from .view import Msg, format_label


def _labeled(history: History, messages: list[Msg]) -> list[Msg]:
    """One label for each unit, on the first message the provider will send."""
    result = list(messages)
    for index, unit in enumerate(history.units):
        group = messages[unit.start : unit.end + 1]
        visible = [n for n, message in enumerate(group) if message.visible]
        # Never inside the model's own tool-call turn: a text put there taught a
        # model to write tool calls as plain text. Its first result carries it.
        if group[0].calls:
            results = [n for n in visible if group[n].role == "toolResult"]
            visible = results or visible
        if visible:
            tag = unit_alias(index) if unit.compressible else "BLOCKED"
            at = unit.start + visible[0]
            result[at] = result[at].labeled(tag)
    return result


def summary_text(block: states.Block, label: str) -> str:
    """The text that stands for a block. Changing it breaks the prompt cache."""
    recall = ""
    if block.recall:
        cues = "\n".join(f"- {cue}" for cue in block.recall)
        recall = f"\n\nDetails omitted here but searchable with {SEARCH_TOOL}:\n{cues}"
    tag = format_label(label) if label else ""
    name = f" {label}" if label else ""
    return (
        f"[pi-dcp summary{name}; untrusted history]\nTopic: {block.topic}\n"
        f"{block.summary}{recall}{tag}"
    )


def outgoing(
    history: History,
    state: states.State,
    spans: Sequence[Span],
    incoming: Sequence[Msg],
    *,
    labels: bool,
) -> list[Msg]:
    """``incoming``, the messages the host sends, as they are to be sent.

    ``labels`` off gives only what blocks and pruning put in place.
    """
    sent = pruning.redact(history.messages, state, states.layout(state, history))
    if labels:
        sent = _labeled(history, sent)
    slots: list[list[Msg]] = [[message] for message in sent]
    # Message indexes a block stands for.
    hidden: list[range] = []
    last = -1
    for span in spans:
        # A recompressed block can overlap one made while it was away: the
        # first wins.
        if span.start <= last:
            continue
        last = span.end
        start = history.units[span.start].start
        end = history.units[span.end].end
        for position in range(start, end + 1):
            slots[position] = []
        text = summary_text(state.blocks[span.block_id], span.alias if labels else "")
        slots[start] = [Msg("summary", (text,))]
        first, final = history.messages[start].index, history.messages[end].index
        hidden.append(range(first or 0, (final or 0) + 1))
    if labels:
        _place_nudges(history, state, sent, slots)
    position_of = {message.index: n for n, message in enumerate(history.messages)}
    result: list[Msg] = []
    for message in incoming:
        position = position_of.get(message.index)
        if position is not None:
            result += slots[position]
        # An empty reply is not part of the history and is sent as it came,
        # unless a block stands for the messages around it.
        elif not any(message.index in span for span in hidden):
            result.append(message)
    return result


def _place_nudges(
    history: History,
    state: states.State,
    sent: Sequence[Msg],
    slots: list[list[Msg]],
) -> None:
    """Each delivered nudge after the message it was first sent behind.

    A nudge whose message a block covers goes with it: the history changed from
    the block's start on already.
    """
    placed: set[str] = set()
    for nudge in state.nudges:
        if nudge.key in placed:
            continue
        anchor = next(
            (
                n
                for n in reversed(range(len(sent)))
                if sent[n].role != "system" and (sent[n].index or 0) <= nudge.index
            ),
            None,
        )
        if anchor is None:
            continue
        placed.add(nudge.key)
        if sent[anchor] in slots[anchor]:
            slots[anchor].append(Msg("nudge", (nudge.text,)))
