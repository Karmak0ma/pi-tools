"""One session: when each rule runs.

pi-dcp acts on events of its host. Here the host only asks for edits before
each model call, so the events are worked out from what changed since the last
request. The end of a turn is noticed when the next turn starts. Nothing is sent
in between, so the decisions are the same.

Two kinds of state. What must survive is in the log, and is computed from it
each time. What only paces the nudges, and what the last request showed, lives
in this object and starts again after a restart, as in pi-dcp.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import compression, nudges, pruning, receipt_facts, render, search, stats, view
from . import config as configs
from . import state as states
from .compression import Refusal, Snapshot, ToolError
from .entry_log import EntryLog, Message, message_names
from .jscompat import dumps
from .prompts import SECTION, TOOL_RULES, guidance
from .receipt_facts import Receipt
from .units import History, build

# Labels are four digits.
_MAX_UNITS = 9999
_NO_TURN = object()
_SESSION_HINT = "Restarting the session usually clears this. See /dcp debug."


@dataclass(frozen=True, slots=True)
class ContextRequest:
    messages: Sequence[Message]
    turn_id: str | None
    model: str
    provider: str | None
    context_window: int | None
    context_tokens: int | None


@dataclass(frozen=True, slots=True)
class ContextAnswer:
    edits: list[dict[str, Any]]
    notices: list[str]
    # Whether the rules are at work on this request. The host should then not
    # summarize the history by itself: that takes away the messages the blocks and
    # the search are about.
    manages: bool = False


class SettingsStore(Protocol):
    location: str

    def load(self) -> Mapping[str, Any]: ...
    def save(self, patch: Mapping[str, Any]) -> None: ...


@dataclass(slots=True)
class LastTransform:
    """Figures for /dcp context and debug."""

    reason: str | None
    changed: bool
    estimated_tokens: int
    savings_tokens: int | None = None
    changed_prefix: int | None = None
    confidence: str = "heuristic"


@dataclass(slots=True)
class Runtime:
    """What a restart, or another beginning of the conversation, forgets."""

    config: configs.Config = field(default_factory=configs.Config)
    # Whether a settings layer was in use when the settings were read.
    configured: bool = False
    # What is wrong with the settings that were left out.
    config_problems: list[str] = field(default_factory=list[str])
    valid: bool = True
    # None while the labels of the last request are valid; else why not.
    unready: str | None = "extension_disabled"
    # What the labels of the last request point at; None after a change.
    snapshot: Snapshot | None = None
    tools_active: bool = True
    guidance: str = ""
    turn: object = _NO_TURN
    turn_count: int = 0
    generation: int = 0
    counters: nudges.Counters = field(default_factory=nudges.Counters)
    last_seen_user: str | None = None
    last_nudge_turn: int | None = None
    # (band, kind, key) of a nudge decided and not yet delivered.
    pending_nudge: tuple[str, str, str] | None = None
    evaluation: nudges.Evaluation | None = None
    settled_suffix: str | None = None
    last_model: str | None = None
    last_transform: LastTransform | None = None
    requests: int = 0
    raw_requests: dict[str, int] = field(default_factory=dict[str, int])
    last_raw: tuple[str, int] | None = None
    # Why requests go out uncompressed now, to announce a change once.
    fallback: str | None = None
    fallback_notice: str | None = None
    warned: dict[str, None] = field(default_factory=dict[str, None])
    notices: list[str] = field(default_factory=list[str])


class Core:
    def __init__(
        self,
        *,
        session_id: str,
        log: EntryLog,
        settings: SettingsStore,
        stats_path: Path | None = None,
        project: str = "",
        tool_prefix: str = "",
    ) -> None:
        self.session_id = session_id
        self.log = log
        self.settings = settings
        self.ledger = stats.Ledger(stats_path)
        # Where protected file patterns resolve relative paths.
        self.project = project
        # What the host puts before the names of the tools the model sees.
        self.tool_prefix = tool_prefix
        self.runtime = Runtime()
        self.request: ContextRequest | None = None
        self.shown: Sequence[Message] = ()
        self._history: History | None = None
        self._receipt: tuple[Receipt, str] | None = None
        self._search_index = search.IndexCache()
        # The first message of the conversation: another one is another beginning.
        self._root: str | None = None
        # What of the conversation and the entries this engine saw last, and the
        # user's manual mode then. The log cannot tell: a host may show it the next
        # request before this engine gets that request.
        self._known: set[str] = set()
        self._manual: bool | None = None

    # The request.

    def transform(self, request: ContextRequest) -> ContextAnswer:
        # The log names every message anyway; here only the first one is needed.
        first = next(
            (n for n, m in enumerate(request.messages) if m["role"] != "system"), None
        )
        root = (
            None if first is None else message_names(request.messages[: first + 1])[-1]
        )
        manual_before: bool | None = None
        if self.request is None or root != self._root:
            # The host compacted the conversation: the blocks went with the
            # messages, but manual mode is the user's choice and stays.
            if self.request is not None:
                manual_before = self._is_manual(self._manual)
            self._root = root
            self._open(request)
        earlier = self.request
        assert earlier is not None
        self.request = request
        runtime = self.runtime
        if (earlier.model, earlier.provider) != (request.model, request.provider):
            self._model_select()
        new_turn = runtime.turn is _NO_TURN or request.turn_id != runtime.turn
        if new_turn:
            # What the ended turn left behind, before its successor is there.
            self._show_and_rebase(request.messages[: _turn_start(request.messages)])
            self._settle()
        self._show_and_rebase(request.messages)
        # Not sooner: the entry needs a message to belong to.
        if manual_before is not None and manual_before != self.manual():
            if runtime.config.commands_enabled and self.model_enabled():
                self.set_manual(manual_before)
        if new_turn:
            runtime.turn = request.turn_id
            self._start_turn()
        self._turn_start()
        edits = self._context()
        if runtime.guidance and request.messages[0]["role"] == "system":
            edits.append({"type": "append", "index": 0, "text": self._guidance()})
        return ContextAnswer(edits, self.take_notices(), runtime.unready is None)

    def take_notices(self) -> list[str]:
        notices, self.runtime.notices = self.runtime.notices, []
        return notices

    def _open(self, request: ContextRequest) -> None:
        self.runtime = Runtime()
        self.request = request
        self._show(request.messages[: _turn_start(request.messages)])
        self.session_start()

    def _show(self, messages: Sequence[Message]) -> None:
        self.log.show(messages)
        self.shown = messages
        self._history = None
        entries = self.log.entries()
        self._known = {*self.log.names, *(entry.data["id"] for entry in entries)}
        self._manual = states.reduce(entries).manual

    def _show_and_rebase(self, messages: Sequence[Message]) -> None:
        before = self._known
        self._show(messages)
        if not before <= self._known:
            self._rebase()

    # What is known about the shown conversation.

    def history(self) -> History | None:
        """None when calls and results do not match: the request then stays raw."""
        if self._history is None:
            messages = [view.to_msg(m, i) for i, m in enumerate(self.shown)]
            kept = [
                (message, name)
                for message, name in zip(messages, self.log.names, strict=True)
                if not message.empty
            ]
            self._history = build([m for m, _ in kept], [n for _, n in kept])
        return self._history

    def state(self) -> states.State:
        state = states.reduce(self.log.entries())
        if (history := self.history()) is not None:
            states.reconcile(state, history)
        return state

    def manual(self) -> bool:
        """The user's ``/dcp manual`` choice, else the setting."""
        return self._is_manual(self.state().manual)

    def _is_manual(self, choice: bool | None) -> bool:
        return self.runtime.config.manual_mode_enabled if choice is None else choice

    def model_enabled(self) -> bool:
        config = self.runtime.config
        if self.request is None:
            return config.enabled
        model = f"{self.request.provider or 'unknown'}/{self.request.model}"
        return config.enabled and model not in config.disabled_models

    def usage(self) -> tuple[int | None, int]:
        """The provider's last count plus what came after the reply it covers."""
        assert self.request is not None
        window = self.request.context_window or 0
        tokens = self.request.context_tokens
        if tokens is None:
            return None, window
        replies = [n for n, m in enumerate(self.shown) if m["role"] == "assistant"]
        start = replies[-1] + 1 if replies else 0
        tail = [view.to_msg(m, i) for i, m in enumerate(self.shown[start:], start)]
        return tokens + view.estimate(tail), window

    def append(
        self,
        operation: Mapping[str, Any],
        *key: object,
        call_id: str | None = None,
    ) -> None:
        """Store an operation. Operations with an equal ``key`` count once.

        Without a key every operation counts.
        """
        entry_id = str(uuid.uuid4())
        digest = hashlib.sha256(
            dumps(list(key) or [entry_id]).encode("utf-8", "surrogatepass")
        ).hexdigest()
        data = {
            "id": entry_id,
            "session": self.session_id,
            "key": digest,
            "op": operation,
        }
        # A turn can end before there is any message to pin a decision to; the
        # decision is then dropped, as under vibe-dcp-mcp.
        if call_id is not None or self.log.names:
            self.log.append(data, call_id=call_id)
            self._known.add(entry_id)
        at = datetime.now(UTC).timestamp()
        self.ledger.record(entry_id, self.session_id, at, operation)

    def invalidate(self, reason: str = "state_invalidated") -> None:
        """Forget the labels of the last request: something changed under them."""
        self.runtime.generation += 1
        self.runtime.snapshot = None
        self.runtime.unready = reason
        self.runtime.pending_nudge = None

    # The events.

    def session_start(self) -> None:
        """Start, and /dcp reload."""
        runtime = self.runtime
        runtime.fallback = runtime.fallback_notice = None
        runtime.requests, runtime.raw_requests, runtime.last_raw = 0, {}, None
        patch = self.settings.load()
        runtime.config, runtime.config_problems = configs.read(patch)
        runtime.configured = bool(patch)
        entries = self.log.entries()
        # Statistics that a crash, or a removed ledger, lost.
        _, recorded = self.ledger.read()
        for entry in entries:
            if entry.data["id"] not in recorded:
                self.ledger.record(
                    entry.data["id"], entry.data["session"], entry.at, entry.data["op"]
                )
        runtime.counters = nudges.Counters()
        runtime.last_seen_user = self._latest_user()
        runtime.settled_suffix = None
        runtime.last_nudge_turn = None
        runtime.evaluation = None
        runtime.valid = runtime.config.enabled
        self.invalidate("state_invalidated" if runtime.valid else "extension_disabled")
        self._set_tools()

    def _set_tools(self) -> None:
        runtime = self.runtime
        runtime.tools_active = (
            runtime.valid
            and self.model_enabled()
            and runtime.config.permission != "deny"
        )

    def _model_select(self) -> None:
        self.invalidate()
        self._set_tools()

    def _rebase(self) -> None:
        """A rewind took something away that was shown before."""
        runtime = self.runtime
        if not runtime.valid:
            return
        # Readiness is left as it is, as pi-dcp leaves it.
        runtime.snapshot = None
        runtime.generation += 1
        runtime.settled_suffix = None
        runtime.last_nudge_turn = None
        runtime.evaluation = None
        runtime.pending_nudge = None
        runtime.counters = nudges.Counters()
        runtime.last_seen_user = self._latest_user()

    def _latest_user(self) -> str | None:
        history = self.history()
        if history is None or history.latest_user < 0:
            return None
        return history.units[history.latest_user].ids[-1]

    def _observe_user(self, name: str | None) -> None:
        runtime = self.runtime
        if name is None or name == runtime.last_seen_user:
            return
        if runtime.last_seen_user is not None:
            counters = runtime.counters
            runtime.counters = replace(
                counters,
                user_turns_since_compression=counters.user_turns_since_compression + 1,
                user_turns_since_nudge=counters.user_turns_since_nudge + 1,
                iterations_since_user_turn=0,
            )
        runtime.last_seen_user = name

    def _settle(self) -> None:
        """The last turn has ended: prune, and decide whether to nudge."""
        runtime = self.runtime
        if runtime.fallback_notice:
            runtime.notices.append(runtime.fallback_notice)
            runtime.fallback_notice = None
        if not self.model_enabled() or not runtime.valid:
            return
        history = self.history()
        if history is None:
            return
        state = self.state()
        self._observe_user(self._latest_user())
        config = runtime.config
        # Skipped when the recent history is what it was at the last turn's end.
        assert self.request is not None
        suffix = dumps(
            [
                [self.request.provider, self.request.model],
                [
                    [m.role, list(m.texts), m.call_id, m.is_error]
                    + [[c.id, c.name, c.args] for c in m.calls]
                    for m in history.messages[-64:]
                ],
            ]
        )
        if (
            not (self._is_manual(state.manual) and not config.automatic_strategies)
            and suffix != runtime.settled_suffix
        ):
            decisions = pruning.settle(history, state, config, self.project)
            if decisions:
                self.append(
                    {"type": "tools.pruned", "decisions": decisions},
                    self.session_id,
                    "settled",
                    suffix,
                    decisions,
                )
                runtime.snapshot = None
                state = self.state()
            runtime.settled_suffix = suffix
        self._evaluate_nudge(history, state)

    def _evaluate_nudge(self, history: History, state: states.State) -> None:
        runtime = self.runtime
        assert self.request is not None
        tokens, window = self.usage()
        evaluation = nudges.evaluate(
            tokens=tokens,
            window=window,
            model=self.request.model,
            config=runtime.config,
            turns_since_nudge=self._turns_since_nudge(),
            counters=runtime.counters,
            potential=nudges.potential_savings(
                history, state, runtime.config, self.project
            ),
        )
        runtime.evaluation = evaluation
        if evaluation.band and self._nudges_allowed(state):
            self._request_nudge(evaluation, state)

    def _evaluate_mid_task_nudge(self) -> None:
        """Nudge during a long task, on the request itself.

        A nudge decided when the turn ends often comes when the work is done.
        The snapshot is still that of the previous request. It is used on purpose:
        it leaves out the newest tool output, which the model has not read yet.
        """
        runtime = self.runtime
        assert self.request is not None
        since = self._turns_since_nudge()
        if (
            runtime.snapshot is None
            or runtime.pending_nudge is not None
            or not nudges.mid_task_due(runtime.config, since, runtime.counters)
        ):
            return
        state = self.state()
        tokens, window = self.usage()
        if tokens is None or not self._nudges_allowed(state):
            return
        evaluation = nudges.evaluate_mid_task(
            tokens=tokens,
            window=window,
            model=self.request.model,
            config=runtime.config,
            turns_since_nudge=since,
            counters=runtime.counters,
            potential=nudges.potential_savings(
                runtime.snapshot.history, state, runtime.config, self.project
            ),
        )
        if evaluation:
            runtime.evaluation = evaluation
            self._request_nudge(evaluation, state)

    def _turns_since_nudge(self) -> int | None:
        last = self.runtime.last_nudge_turn
        return None if last is None else self.runtime.turn_count - last

    def _nudges_allowed(self, state: states.State) -> bool:
        return (
            self.runtime.unready is None
            and self.runtime.config.permission != "deny"
            and not self._is_manual(state.manual)
        )

    def _request_nudge(
        self, evaluation: nudges.Evaluation, state: states.State
    ) -> None:
        runtime = self.runtime
        assert evaluation.band is not None
        leaf = [self.log.names[-1] if self.log.names else "", len(self.log.entries())]
        key = dumps([leaf, evaluation.kind, evaluation.band, runtime.generation])
        if key in state.nudge_keys:
            return
        self.append({"type": "nudge.requested", "nudgeKey": key}, "nudge", key)
        runtime.pending_nudge = (evaluation.band, evaluation.kind, key)
        runtime.last_nudge_turn = runtime.turn_count
        runtime.counters = replace(
            runtime.counters, user_turns_since_nudge=0, iterations_since_nudge=0
        )

    def _start_turn(self) -> None:
        """The guidance is fixed for the turn."""
        runtime = self.runtime
        runtime.guidance = ""
        if not self.model_enabled():
            runtime.pending_nudge = None
            runtime.tools_active = False
        elif runtime.valid:
            runtime.guidance = guidance(runtime.config)

    def _guidance(self) -> str:
        parts = [f"<{SECTION}>\n{self.runtime.guidance}\n</{SECTION}>"]
        if self.runtime.tools_active:
            rules = [f"- {rule}" for rule in TOOL_RULES]
            if self.tool_prefix:
                rules.insert(
                    0,
                    "The tools compress and search_compressed are in your tool list "
                    f"as {self.tool_prefix}<name>.",
                )
            parts.insert(0, "\n".join(rules))
        return "\n\n" + "\n\n".join(parts)

    def _turn_start(self) -> None:
        runtime = self.runtime
        runtime.turn_count += 1
        user = next(
            (
                self.log.names[n]
                for n in reversed(range(len(self.shown)))
                if self.shown[n]["role"] == "user" and not self.shown[n].get("context")
            ),
            None,
        )
        self._observe_user(user)
        counters = runtime.counters
        runtime.counters = replace(
            counters,
            iterations_since_user_turn=counters.iterations_since_user_turn + 1,
            iterations_since_nudge=counters.iterations_since_nudge + 1,
        )
        reply = next(
            (m for m in reversed(self.shown) if m["role"] == "assistant"), None
        )
        # The model is compressing already.
        if reply and any(
            view.tool_name(call["name"]) == "compress"
            for call in reply.get("tool_calls") or ()
        ):
            runtime.pending_nudge = None

    def _context(self) -> list[dict[str, Any]]:
        runtime = self.runtime
        request = self.request
        assert request is not None
        runtime.requests += 1
        incoming = [
            view.to_msg(m, i) for i, m in enumerate(self.shown) if m["role"] != "system"
        ]
        if not self.model_enabled():
            runtime.snapshot = None
            runtime.unready = "extension_disabled"
            runtime.pending_nudge = None
            model = f"{request.provider or 'unknown'}/{request.model}"
            return self._raw(
                incoming,
                "model_disabled",
                f"pi-dcp is off for model {model} by configuration.",
            )
        if not runtime.valid:
            runtime.pending_nudge = None
            reason = runtime.unready or "extension_disabled"
            return self._raw(incoming, reason, _SESSION_HINT)
        self._evaluate_mid_task_nudge()
        self._deliver_nudge()
        history = self.history()
        if history is None or len(history.units) > _MAX_UNITS:
            reason = "protocol_invalid" if history is None else "alias_overflow"
            runtime.snapshot = None
            runtime.unready = reason
            runtime.last_transform = LastTransform(reason, False, len(incoming))
            return self._raw(incoming, reason, _SESSION_HINT)
        state = self.state()
        spans = states.spans(state, history)
        output = render.outgoing(history, state, spans, incoming, labels=True)
        runtime.snapshot = Snapshot(history, spans)
        runtime.unready = None
        runtime.last_model = f"{request.provider or 'unknown'}/{request.model}"
        if runtime.fallback:
            runtime.fallback_notice = (
                "pi-dcp: context compression resumed "
                f"(was disabled: {runtime.fallback})."
            )
            runtime.fallback = None
        estimated = view.estimate(output)
        differing = (
            n
            for n, pair in enumerate(zip(incoming, output, strict=False))
            if pair[0] != pair[1]
        )
        same = -1 if len(incoming) == len(output) else min(len(incoming), len(output))
        runtime.last_transform = LastTransform(
            None,
            True,
            estimated,
            view.estimate(incoming) - estimated,
            next(differing, same),
            "reported" if request.context_tokens is not None else "heuristic",
        )
        return view.to_edits(self.shown, incoming, output)

    def _deliver_nudge(self) -> None:
        """A message at the tail, never prompt text: the prompt's cache stays."""
        runtime = self.runtime
        pending, runtime.pending_nudge = runtime.pending_nudge, None
        if pending is None or runtime.unready is not None:
            return
        band, kind, key = pending
        operation = {
            "type": "nudge.delivered",
            "nudgeKey": key,
            "text": nudges.text(band, kind),
        }
        self.append(operation, "nudge-delivered", key)

    def _raw(
        self, incoming: Sequence[view.Msg], reason: str, hint: str
    ) -> list[dict[str, Any]]:
        """Send the history uncompressed, and say so: it must never be silent."""
        runtime = self.runtime
        runtime.raw_requests[reason] = runtime.raw_requests.get(reason, 0) + 1
        runtime.last_raw = (reason, runtime.turn_count)
        if runtime.fallback != reason:
            runtime.fallback = reason
            runtime.fallback_notice = (
                f"pi-dcp: context compression disabled: {reason}. Every request is "
                f"now sent uncompressed. {hint}"
            )
            if reason not in runtime.warned:
                runtime.warned[reason] = None
                runtime.notices.append(f"pi-dcp: context transform disabled: {reason}")
        # Imitated labels are removed even so.
        return view.to_edits(self.shown, incoming, incoming)

    # The tools.

    def compress(
        self, call_id: str, params: Mapping[str, Any], *, approved: bool = False
    ) -> str:
        runtime = self.runtime
        config = runtime.config
        snapshot = runtime.snapshot
        state = self.state()
        try:
            if not compression.valid_params(params):
                raise Refusal("protocol_version", stage="v1_schema_rejected")
            if not self.model_enabled():
                raise Refusal("compression_unavailable", stage="extension_disabled")
            if not runtime.valid:
                raise Refusal(
                    "compression_unavailable",
                    stage=runtime.unready or "state_invalidated",
                )
            # "ask" without an answer too: going ahead would take it for granted.
            allowed = "allow", *(["ask"] if approved else [])
            if config.permission not in allowed:
                raise Refusal("permission_denied")
            if snapshot is None:
                raise Refusal(
                    "compression_unavailable",
                    stage=runtime.unready or "state_invalidated",
                )
            operation = compression.build(
                snapshot, state, config, params, call_id, self.project
            )
        except Refusal as refusal:
            raise ToolError(
                compression.error_text(
                    refusal,
                    config.permission,
                    lambda: (
                        compression.inventory(snapshot, state, config)
                        if snapshot
                        else []
                    ),
                )
            ) from None
        self.append(operation, call_id=call_id)
        runtime.counters = nudges.Counters()
        runtime.pending_nudge = None
        # A compression answers the pressure: no soft nudge right after it.
        runtime.last_nudge_turn = runtime.turn_count
        self.invalidate()
        after = self.state()
        assert self.request is not None
        notice = compression.receipt(
            config, operation, after, self.request.context_window or 0
        )
        if notice:
            runtime.notices.append(notice)
        used, window = self.usage()
        facts = receipt_facts.build(operation, after, snapshot.history, used, window)
        self._receipt = (facts, notice)
        return compression.result_text(snapshot, after, operation, notice)

    def take_receipt(self) -> Receipt | None:
        """The numbers of the last compression, for a host that shows them itself.

        The text for the user, which says the same, is then not among the notices.
        None when it was taken, and when the user wants no receipts.
        """
        found, self._receipt = self._receipt, None
        if found is None or not found[1]:
            return None
        if found[1] in self.runtime.notices:
            self.runtime.notices.remove(found[1])
        return found[0]

    def search(self, params: Mapping[str, Any]) -> str:
        runtime = self.runtime
        action = params.get("action")
        if action == "search":
            if not isinstance(params.get("query"), str):
                raise ToolError("action search requires query.")
            if params.get("source") is not None:
                raise ToolError("source is valid only with action read.")
        elif not isinstance(params.get("source"), str):
            raise ToolError(
                "action read requires source: an e:... or s:... ref from a search "
                "result."
            )
        elif any(params.get(k) is not None for k in ("query", "block", "limit")):
            raise ToolError(
                "query, block, and limit are valid only with action search."
            )
        history = self.history()
        if not runtime.valid or not self.model_enabled() or history is None:
            raise ToolError(
                "Compressed-context search is unavailable: pi-dcp is disabled, "
                "unhealthy, or excluded for this model."
            )

        def date(position: int) -> str:
            index = history.messages[position].index
            assert index is not None
            at = datetime.fromtimestamp(self.log.seen_at(index), UTC)
            return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")

        found = search.corpus(history.messages, history.ids, self.state(), date)
        offset = params.get("offset")
        offset = int(offset) if isinstance(offset, int | float) else 0
        if action != "search":
            ok, text = search.read(found, params["source"], offset)
            if not ok:
                raise ToolError(text)
            return text
        label = params.get("block")
        block_id = None
        if label is not None:
            spans = runtime.snapshot.spans if runtime.snapshot else ()
            block_id = next((s.block_id for s in spans if s.alias == label), None)
            if block_id is None:
                raise ToolError(
                    f"Block {label} is not visible in the latest context. Search "
                    "without block, or use a bNNNN label from the current context."
                )
        limit = params.get("limit")
        result = search.search(
            found,
            self._search_index,
            params["query"],
            block_id=block_id,
            label=label,
            offset=offset,
            limit=int(limit) if isinstance(limit, int | float) else None,
        )
        if result is None:
            raise ToolError(
                "The query has no searchable words. Use identifiers or words, or a "
                '"quoted phrase".'
            )
        return result

    def set_manual(self, enabled: bool) -> None:
        operation = {"type": "manual.changed", "enabled": enabled}
        # No key: each command counts, also one that repeats an earlier one.
        self.append(operation)
        self._manual = enabled
        self.runtime.generation += 1
        self.runtime.snapshot = None


def _turn_start(messages: Sequence[Message]) -> int:
    """Where the turn's own input starts: behind the last reply and its results."""
    return max(
        (
            n + 1
            for n, message in enumerate(messages)
            if message["role"] in ("assistant", "tool")
        ),
        default=0,
    )
