"""Pruning of tool calls: which to prune, and how a pruned call is sent.

Automatic decisions are stored when a turn has ended and are applied later (see
``state.outgoing``). A sweep is the user's explicit request and applies at once.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

from . import protected
from . import state as states
from .compression import redact_summaries
from .config import Config
from .jscompat import dumps, length
from .units import History
from .view import Call, Msg

CLEARED = "[Old tool result content cleared by pi-dcp]"
_QUESTION_CLEARED = "[Question input cleared by pi-dcp]"
_QUESTION_TOOL = "ask_user_question"


@dataclass(frozen=True, slots=True)
class Record:
    call: Call
    unit: int
    result: Msg | None


def records(history: History) -> list[Record]:
    found: list[Record] = []
    for index, unit in enumerate(history.units):
        messages = history.messages[unit.start : unit.end + 1]
        results = {m.call_id: m for m in messages if m.role == "toolResult"}
        caller = next((m for m in messages if m.role == "assistant"), None)
        if caller:
            found.extend(Record(c, index, results.get(c.id)) for c in caller.calls)
    return found


def output_tokens(result: Msg) -> int:
    # Never zero: a decision of zero means "already counted by another one".
    return max(1, result.tokens)


def _is_question(call: Call) -> bool:
    """Whether the input has the shape that is safe to clear."""
    if call.name != _QUESTION_TOOL:
        return False
    questions = call.args.get("questions")
    if not isinstance(questions, list):
        return False
    return all(_question_shape(q) for q in cast("list[object]", questions))


def _strings(value: object, *keys: str) -> bool:
    if not isinstance(value, Mapping):
        return False
    item = cast("Mapping[str, object]", value)
    return all(isinstance(item.get(key), str) for key in keys)


def _question_shape(question: object) -> bool:
    if not _strings(question, "header", "question"):
        return False
    options = cast("Mapping[str, object]", question).get("options")
    return isinstance(options, list) and all(
        _strings(option, "label", "description")
        for option in cast("list[object]", options)
    )


def redact(
    messages: Sequence[Msg], state: states.State, where: states.Layout
) -> list[Msg]:
    """``messages`` with the pruning that is in effect applied."""
    result: list[Msg] = []
    for message in messages:
        if message.role == "toolResult":
            if states.outgoing(state, message.call_id, where)[0]:
                message = replace(message, texts=(CLEARED,))
        elif message.calls:
            calls = tuple(_redact_call(call, state, where) for call in message.calls)
            message = replace(message, calls=calls)
        result.append(message)
    return result


def _redact_call(call: Call, state: states.State, where: states.Layout) -> Call:
    args = call.args
    if states.outgoing(state, call.id, where)[1] and _is_question(call):
        args = {**args, "questions": _QUESTION_CLEARED}
    if call.name == "compress" and call.id in state.compress_calls:
        args = redact_summaries(args)
    return call if args is call.args else replace(call, args=args)


def _decision(call_id: str, kind: str, tokens: int) -> dict[str, Any]:
    return {"toolCallId": call_id, "kind": kind, "estimatedTokens": tokens}


def _duplicates(
    history: History, config: Config, cwd: str
) -> list[tuple[Record, dict[str, Any]]]:
    users = [i for i, unit in enumerate(history.units) if unit.role == "user"]
    recent: int | None = None
    if config.turn_protection_enabled and users:
        recent = users[max(0, len(users) - config.turn_protection_turns)]
    candidates = [
        record
        for record in records(history)
        if record.result
        and not record.result.is_error
        and not protected.protected_from_pruning(
            record.call.name,
            record.call.args,
            config.deduplication_protected_tools,
            config.protected_file_patterns,
            cwd,
        )
        and not (recent is not None and recent <= record.unit <= users[-1])
    ]
    keys = [
        (record.call.name, dumps(record.call.args, sort_keys=True))
        for record in candidates
    ]
    newest = dict(zip(keys, candidates, strict=True))
    return [
        (
            record,
            _decision(record.call.id, "dedup-output", output_tokens(record.result)),
        )
        for key, record in zip(keys, candidates, strict=True)
        if newest[key] is not record and record.result
    ]


def settle(
    history: History, state: states.State, config: Config, cwd: str
) -> list[dict[str, Any]]:
    """The automatic decisions for a conversation whose turn has ended."""
    found = _duplicates(history, config, cwd) if config.deduplication_enabled else []
    for record in records(history):
        prune = state.prunes.get(record.call.id)
        if (
            record.result
            and _is_question(record.call)
            and not (prune and prune.question)
        ):
            tokens = max(1, math.ceil(length(dumps(record.call.args)) / 4))
            found.append((record, _decision(record.call.id, "question-input", tokens)))
    # The current turn is left to /dcp sweep: a claim there would wait for a
    # compression that may never come, and its savings are counted now. A call
    # that a block covers is gone already and would be counted twice.
    current = history.latest_user
    covered = states.covered_calls(state)
    kept: list[tuple[int, str, dict[str, Any]]] = []
    for record, decision in found:
        if record.unit > current or record.call.id in covered:
            continue
        prune = state.prunes.get(record.call.id)
        if decision["kind"] == "dedup-output" and prune and prune.output:
            continue
        kept.append((record.unit, decision["kind"], decision))
    kept.sort(key=lambda item: (item[0], item[1]))
    return [decision for _, _, decision in kept]


def sweep(
    history: History,
    state: states.State,
    config: Config,
    cwd: str,
    limit: int | None,
) -> list[dict[str, Any]]:
    """The outputs of the current turn that /dcp sweep prunes now."""
    current = history.latest_user
    eligible = [
        record
        for record in records(history)
        if record.unit > current
        and record.result
        and not record.result.is_error
        and not protected.protected_from_pruning(
            record.call.name,
            record.call.args,
            config.command_protected_tools,
            config.protected_file_patterns,
            cwd,
        )
    ]
    if limit is not None:
        eligible = eligible[-limit:]
    where = states.layout(state, history)
    decisions: list[dict[str, Any]] = []
    for record in eligible:
        if not record.result or states.outgoing(state, record.call.id, where)[0]:
            continue
        prune = state.prunes.get(record.call.id)
        # A claim that still waits was counted when it was made.
        tokens = 0 if prune and prune.output else output_tokens(record.result)
        decisions.append(_decision(record.call.id, "sweep-output", tokens))
    return decisions
