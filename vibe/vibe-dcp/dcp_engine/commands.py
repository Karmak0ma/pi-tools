"""What the user types after /dcp.

Commands act on the conversation as the last request showed it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from . import config as configs
from . import pruning, stats
from .engine import Core
from .jscompat import dumps
from .prompts import compress_request

VERSION = "0.2.0"
# (subcommand, argument hint, description)
COMMANDS: list[tuple[str, str, str]] = [
    ("menu", "", "show pi-dcp settings"),
    ("set", "<name> <value>", "change a setting"),
    ("status", "", "show status and configuration"),
    ("debug", "", "show nudge troubleshooting details"),
    ("context", "", "show context usage"),
    ("stats", "", "show compression statistics"),
    ("sweep", "[N]", "prune eligible completed tool outputs"),
    ("manual", "[on|off]", "toggle manual mode"),
    ("compress", "[focus]", "request model-authored compression"),
    ("decompress", "[N|bNNNN]", "restore a compressed block"),
    ("recompress", "[N|bNNNN]", "reapply a compressed block"),
    ("reload", "", "reload settings and state"),
    ("help", "", "show status and help"),
]
_USAGE = (
    "Usage: /dcp [menu|status|debug|context|stats|sweep [N]|manual [on|off]|"
    "compress [focus]|decompress [N|bNNNN]|recompress [N|bNNNN]|reload]"
)
# These change what a request is sent, so they need a model that pi-dcp serves.
_CHANGES = ("sweep", "manual", "decompress", "recompress", "compress")


@dataclass(frozen=True, slots=True)
class CommandAnswer:
    # Shown to the user.
    text: str
    # Sent to the model as the user's message.
    prompt: str | None = None


def run(core: Core, args: str) -> CommandAnswer:
    name, *rest = args.split() or ["menu"]
    if core.request is None:
        return CommandAnswer("/dcp works once the session has had a first message.")
    if name == "menu":
        return CommandAnswer(_menu(core))
    if name == "set":
        return CommandAnswer(_set(core, rest[0] if rest else "", " ".join(rest[1:])))
    if name in ("help", "status"):
        return CommandAnswer(_status(core))
    if name == "debug":
        return CommandAnswer(_debug(core))
    runtime = core.runtime
    if not runtime.config.commands_enabled:
        return CommandAnswer(
            "pi-dcp commands are disabled. Open /dcp to re-enable them in settings, "
            "or edit the personal settings file."
        )
    if name in _CHANGES and not core.model_enabled():
        return CommandAnswer(
            "pi-dcp is disabled for this model or globally. Edit the DCP "
            "configuration to enable it."
        )
    argument = " ".join(rest)
    if name == "compress":
        return _compress(core, argument)
    handlers: dict[str, Callable[[], str]] = {
        "context": lambda: _context(core),
        "stats": lambda: stats.report(core.state().savings, core.ledger.read()[0]),
        "sweep": lambda: _sweep(core, argument),
        "manual": lambda: _manual(core, argument),
        "decompress": lambda: _activation(core, argument, restore=True),
        "recompress": lambda: _activation(core, argument, restore=False),
        "reload": lambda: _reload(core),
    }
    handler = handlers.get(name)
    return CommandAnswer(handler() if handler else _USAGE)


def status_line(core: Core) -> str:
    if core.request is None:
        return "DCP 0 blocks, 0 saved"
    state = core.state()
    count = len(state.active_blocks())
    saved = sum(tokens for _, tokens in state.savings.values())
    short = str(saved) if saved < 1000 else f"{round(saved / 1000)}k"
    return f"DCP {count} block{'' if count == 1 else 's'}, {short} saved"


def _menu(core: Core) -> str:
    config = configs.load(core.settings.load())
    return "\n".join(
        [
            "pi-dcp settings. Change one with /dcp set <name> <value>.",
            *(f"{name} = {dumps(value)}" for name, value in configs.listed(config)),
            f"Stored in {core.settings.location}.",
        ]
    )


def _set(core: Core, key: str, raw: str) -> str:
    config = configs.load(core.settings.load())
    known = dict(configs.listed(config))
    if key not in known or not raw:
        return "Usage: /dcp set <name> <value>. /dcp shows the names."
    value: object = raw
    if isinstance(known[key], list):
        items = (item.strip() for item in raw.split(","))
        value = [] if raw == "none" else [item for item in items if item]
    elif not isinstance(known[key], str):
        try:
            value = json.loads(raw, parse_constant=str)
        except ValueError:
            pass  # The check of the setting names the problem.
    patch = configs.nest(key, value)
    try:
        configs.apply(config, patch)
    except configs.SettingsError as error:
        return f"Not saved: {error}"
    try:
        # As the next start reads it.
        configs.apply(configs.Config(), configs.merged(core.settings.load(), patch))
    except configs.SettingsError as error:
        return f"Not saved: correct {core.settings.location} first: {error}"
    core.settings.save(patch)
    core.session_start()
    return f"{key} = {dumps(value)}, saved to {core.settings.location}."


def _status(core: Core) -> str:
    runtime = core.runtime
    enabled = runtime.valid and core.model_enabled()
    reasons = f" ({', '.join(runtime.warned)})" if runtime.warned else ""
    location = core.settings.location
    return (
        f"pi-dcp {'enabled' if enabled else 'disabled'}{reasons}; permission "
        f"{runtime.config.permission}; manual "
        f"{'on' if core.manual() else 'off'}; config "
        f"{location if runtime.configured else 'defaults'}; settings {location}."
        f"{_problems(core)}"
    )


def _problems(core: Core) -> str:
    problems = core.runtime.config_problems
    return f" Invalid settings left out: {'; '.join(problems)}." if problems else ""


def _manual(core: Core, argument: str) -> str:
    current = core.manual()
    if argument not in ("", "on", "off"):
        return "Usage: /dcp manual [on|off]"
    enabled = argument == "on" if argument else not current
    if enabled == current:
        return f"pi-dcp manual mode is already {'on' if enabled else 'off'}."
    core.set_manual(enabled)
    return f"pi-dcp manual mode {'enabled' if enabled else 'disabled'}."


def _reload(core: Core) -> str:
    core.session_start()
    return f"pi-dcp reloaded its settings and state.{_problems(core)}"


def _compress(core: Core, focus: str) -> CommandAnswer:
    unready = core.runtime.unready
    if unready and unready != "state_invalidated":
        return CommandAnswer(
            f"pi-dcp: compression unavailable: {unready}. No aliases were published."
        )
    return CommandAnswer("", compress_request(focus))


def _sweep(core: Core, argument: str) -> str:
    if argument and (not re.fullmatch(r"[0-9]+", argument) or int(argument) < 1):
        return "Usage: /dcp sweep [positive integer]"
    history = core.history()
    if history is None:
        return ""
    decisions = pruning.sweep(
        history,
        core.state(),
        core.runtime.config,
        core.project,
        int(argument) if argument else None,
    )
    if not decisions:
        return "pi-dcp sweep found no eligible completed tools."
    operation = {"type": "tools.pruned", "decisions": decisions}
    core.append(operation, core.session_id, "sweep", decisions)
    core.runtime.generation += 1
    core.runtime.snapshot = None
    return f"pi-dcp swept {len(decisions)} tool output(s)."


def _activation(core: Core, target: str, *, restore: bool) -> str:
    """decompress (``restore``) and recompress: N or bNNNN, or list the choices."""
    runtime = core.runtime
    state = core.state()
    spans = runtime.snapshot.spans if runtime.snapshot else ()
    aliases = {span.block_id: span.alias for span in spans}
    # Shown blocks in label order, then the rest as they were made.
    ordered = sorted(state.blocks.values(), key=lambda b: aliases.get(b.id, "c"))
    available = [
        block
        for block in ordered
        if block.available and (block.active if restore else block.user_decompressed)
    ]
    verb = "decompress" if restore else "recompress"
    if not target:
        listing = ", ".join(
            f"{aliases.get(block.id) or f'b{n:04d}'}:{block.topic}"
            for n, block in enumerate(available, 1)
        )
        heading = "Active" if restore else "Eligible recompression"
        return f"{heading} blocks: {listing or 'none'}"
    number = None
    chosen = None
    if re.fullmatch(r"b[0-9]{4}", target):
        number = int(target[1:])
        chosen = next((b for b in available if aliases.get(b.id) == target), None)
    else:
        try:
            value = float(target)
            number = int(value) if value.is_integer() else None
        except (ValueError, OverflowError):
            pass
    if chosen is None and number is not None and 1 <= number <= len(available):
        chosen = available[number - 1]
    if chosen is None:
        return (
            "Unknown block target. Refresh /dcp context and use a current block "
            "number or bNNNN."
        )
    operation = {
        "type": "blocks.activation.changed",
        "blockIds": [chosen.id],
        "active": not restore,
    }
    # No key: a second decompress of one block is not a repeat of the first.
    core.append(operation)
    runtime.generation += 1
    runtime.snapshot = None
    return f"pi-dcp {verb}ed {chosen.topic}."


def _show(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _context(core: Core) -> str:
    runtime = core.runtime
    tokens, _ = core.usage()
    last = runtime.last_transform
    estimate = last.estimated_tokens if last else None
    evaluation = runtime.evaluation
    nudge = "not evaluated"
    if evaluation:
        chosen = f" ({evaluation.kind}:{evaluation.band})" if evaluation.band else ""
        sent = runtime.last_nudge_turn
        nudge = (
            f"{evaluation.reason}{chosen}; potential savings {evaluation.potential}; "
            f"last sent turn {'never' if sent is None else sent}"
        )
    ready = "ready" if runtime.unready is None else f"unavailable ({runtime.unready})"
    total = tokens if tokens is not None else estimate
    return (
        f"pi-dcp context: {_show(total)} tokens "
        f"({'reported' if tokens is not None else 'heuristic'}); "
        f"{len(core.state().active_blocks())} active block(s), savings "
        f"{_show(last.savings_tokens if last else None)}, changed prefix "
        f"{_show(last.changed_prefix if last else None)}, confidence "
        f"{last.confidence if last else 'heuristic'}; raw requests "
        f"{sum(runtime.raw_requests.values())}/{runtime.requests}; nudge {nudge}. "
        f"compression: {ready}."
    )


def _debug(core: Core) -> str:
    runtime = core.runtime
    tokens, window = core.usage()
    last = runtime.last_transform
    evaluation = runtime.evaluation

    def turns(value: int | None) -> str:
        return "∞" if value is None else str(value)

    if evaluation:
        chosen = (
            f"; selected={evaluation.kind}:{evaluation.band}" if evaluation.band else ""
        )
        counters = evaluation.counters
        inputs = (
            f"nudge inputs: tokens={_show(evaluation.tokens)}; "
            f"window={evaluation.window}; thresholds={evaluation.low}/"
            f"{evaluation.high}/{evaluation.critical} tokens; "
            f"turnsSince={turns(evaluation.turns_since_nudge)}; "
            f"alreadyThisTurn={'true' if evaluation.already else 'false'}; "
            f"potentialSavings={evaluation.potential}; semanticTurns="
            f"{turns(counters.user_turns_since_compression if counters else None)}; "
            f"iterations="
            f"{turns(counters.iterations_since_user_turn if counters else None)}"
        )
        nudge = f"nudge: {evaluation.reason}{chosen}"
    else:
        inputs = "nudge inputs: unavailable"
        nudge = "nudge: no context transform recorded"
    reasons = ", ".join(f"{k}={v}" for k, v in runtime.raw_requests.items()) or "none"
    raw = runtime.last_raw
    at = f"; last={raw[0]} at turn {raw[1]}" if raw else ""
    sent = runtime.last_nudge_turn
    changed = "unknown" if last is None else "true" if last.changed else "false"
    ready = "ready" if runtime.unready is None else f"unavailable ({runtime.unready})"
    return "\n".join(
        [
            f"pi-dcp debug: runtime={'valid' if runtime.valid else 'disabled'}; "
            f"turn={runtime.turn_count}",
            f"usage: {_show(tokens)} / {window} tokens "
            f"({'reported' if tokens is not None else 'unavailable'})",
            f"last transform: {(last.reason if last else None) or 'ok'}; "
            f"changed={changed}; savings="
            f"{_show(last.savings_tokens if last else None)}",
            nudge,
            inputs,
            f"raw requests: {sum(runtime.raw_requests.values())} of "
            f"{runtime.requests}{at}; by reason: {reasons}",
            f"nudge delivery: lastSentTurn={'never' if sent is None else sent}",
            f"runtime version:       {VERSION}",
            f"active model:          {runtime.last_model or 'none yet'}",
            f"compression readiness: {ready}",
            f"compress tool exposed: {'yes' if runtime.tools_active else 'no'}",
        ]
    )
