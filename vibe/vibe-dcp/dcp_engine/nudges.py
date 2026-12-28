"""When to ask the model to compress.

Three kinds of reason: the context is filling (bands by percentage), much
closed work has piled up over several user turns, or, during a task, a large
share of the context can go. A nudge that went out
stays in the history where it was: the reply to it reasoned with it, and a
provider drops that reasoning when the history before it changes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from . import protected, pruning, view
from . import state as states
from .compression import eligibility
from .config import Config, Limit
from .units import History

PREFIX = "[pi-dcp nudge]"

_DEFINITION = (
    "Select older, resolved conversation whose work is finished or no longer needed "
    "immediately. Keep active work, unresolved questions, exact details still needed, "
    "pending tool exchanges, and protected content out of the range. Use contiguous "
    "complete protocol units and write a faithful summary. Do not compress when the "
    "task is complete and only the final user-facing summary remains; deliver that "
    "summary first. Compression only pays off when more work will follow in this "
    "session."
)
_TEXTS = {
    "critical": "CRITICAL: context recovery is required. Finish the current atomic "
    "operation, then use pi-dcp compress before any other work. Compress all useful "
    "safe closed ranges available in one pass. Do not begin a new work phase first.",
    "imperative": "Use pi-dcp compress as your next tool call before beginning or "
    "continuing non-atomic work. Compress at least one useful older closed range. "
    "Continue without compression only if no safe closed range is visible.",
    "iteration": "A large part of the context can now be compressed. Before the "
    "next substantial step, use pi-dcp compress on the closed part "
    "of it, in ranges as large as possible. Continue without "
    "compression only if no safe closed range is visible, or if you"
    " are about to edit files you read in it.",
    "turn": "A substantial work boundary has been reached. Before starting the next "
    "substantial work unit, use pi-dcp compress for at least one useful older closed "
    "range. Continue without compression only if no safe closed range is visible.",
    "context": "Before starting the next substantial work unit, use pi-dcp compress "
    "for at least one useful older closed range. If the current work is still active, "
    "finish only that atomic operation first. Continue without compression only if "
    "no safe closed range is visible.",
}


def text(band: str, kind: str) -> str:
    key = band if band != "soft" else kind
    return f"{PREFIX} {_TEXTS[key]} {_DEFINITION}"


@dataclass(frozen=True, slots=True)
class Counters:
    """How long ago the last compression, user turn and nudge were."""

    user_turns_since_compression: int = 0
    iterations_since_user_turn: int = 0
    user_turns_since_nudge: int = 0
    iterations_since_nudge: int = 0


@dataclass(frozen=True, slots=True)
class Evaluation:
    reason: str
    tokens: int | None
    window: int
    low: int
    high: int
    critical: int
    # None: never nudged.
    turns_since_nudge: int | None
    already: bool
    # soft, imperative or critical; None for no nudge.
    band: str | None = None
    kind: str = "context"
    potential: int = 0
    counters: Counters | None = None


def _resolve(limit: Limit, window: int) -> int:
    if isinstance(limit, int):
        return limit
    return max(1, math.floor(window * int(limit[:-1]) / 100))


def _context(
    tokens: int | None,
    config: Config,
    window: int,
    model: str,
    turns_since: int | None,
    already: bool,
) -> Evaluation:
    high = config.model_max_limits.get(model, f"{config.max_context_percent}%")
    low = config.model_min_limits.get(model, f"{config.min_context_percent}%")
    base = Evaluation(
        "ready",
        tokens,
        window,
        _resolve(low, window),
        _resolve(high, window),
        _resolve(f"{config.critical_context_percent}%", window),
        turns_since,
        already,
    )
    if tokens is None:
        return replace(base, reason="usage_unavailable")
    if already:
        return replace(base, reason="already_nudged_this_turn")
    if tokens >= base.critical:
        return replace(base, band="critical")
    if tokens >= base.high:
        return replace(base, band="imperative")
    if tokens < base.low:
        return replace(base, reason="below_minimum")
    if turns_since is not None and turns_since < config.turns_between_nudges:
        return replace(base, reason="interval_not_elapsed")
    return replace(base, band="soft")


def potential_savings(
    history: History, state: states.State, config: Config, cwd: str
) -> int:
    """What a compression could save now, as an upper bound.

    A quarter is kept back for the summary that has to replace the source.
    Protected output stays, so it is not a saving either.
    """
    rules = eligibility(history, config)
    covered = {i for block in state.active_blocks() for i in block.ids}
    where = states.layout(state, history)
    source = kept = 0
    for index, unit in enumerate(history.units):
        if rules.reason(unit, index) or any(i in covered for i in unit.ids):
            continue
        messages = history.messages[unit.start : unit.end + 1]
        sent = pruning.redact(messages, state, where)
        source += view.estimate(sent)
        calls = {call.id: call for message in messages for call in message.calls}
        for message in sent:
            call = calls.get(message.call_id) if message.role == "toolResult" else None
            if call and (
                call.name in config.protected_tools
                or protected.matches_pattern(
                    call.args, config.protected_file_patterns, cwd
                )
            ):
                kept += message.tokens
    return max(0, math.floor(max(0, source - kept) * 0.75))


def evaluate(
    *,
    tokens: int | None,
    window: int,
    model: str,
    config: Config,
    turns_since_nudge: int | None,
    counters: Counters,
    potential: int,
) -> Evaluation:
    """Context pressure has priority over the reminders for piled-up work."""
    already = turns_since_nudge == 0
    context = _context(tokens, config, window, model, turns_since_nudge, already)
    if context.band:
        result = replace(context, potential=potential)
    else:
        kind = None
        if already:
            reason = "already_nudged_this_turn"
        elif potential < config.min_potential_savings_tokens:
            reason = "potential_savings_below_minimum"
        else:
            frequency = config.turn_nudge_frequency
            if (
                counters.user_turns_since_compression >= frequency
                and counters.user_turns_since_nudge >= frequency
            ):
                kind = "turn"
            reason = "ready" if kind else "semantic_interval_not_elapsed"
        result = replace(
            context,
            reason=reason,
            band="soft" if kind else None,
            kind=kind or "context",
            potential=potential,
            counters=counters,
        )
    # A nudge must not ask for what its own request does not offer. At the
    # critical band the pressure outranks that.
    if result.band and result.kind == "context" and result.band != "critical":
        if potential <= 0:
            return replace(result, band=None, reason="nothing_compressible")
    return result


def mid_task_due(config: Config, turns_since: int | None, counters: Counters) -> bool:
    """Whether a request may carry a mid-task nudge. Cheap: before the estimate.

    Not the first request of a user turn: only a finished tool step shows that
    the task goes on. The threshold spaces nudges, and never delays the first.
    """
    spaced = turns_since is None or turns_since >= config.iteration_nudge_threshold
    return spaced and counters.iterations_since_user_turn >= 2


def evaluate_mid_task(
    *,
    tokens: int,
    window: int,
    model: str,
    config: Config,
    turns_since_nudge: int | None,
    counters: Counters,
    potential: int,
) -> Evaluation | None:
    """A compression has to pay for caching the rest of the context again.

    So its share of the context decides whether it pays off, not its size.
    """
    share = config.min_potential_savings_percent
    if potential <= 0 or potential * 100 < tokens * share:
        return None
    return replace(
        _context(tokens, config, window, model, turns_since_nudge, False),
        reason="ready",
        band="soft",
        kind="iteration",
        potential=potential,
        counters=counters,
    )
