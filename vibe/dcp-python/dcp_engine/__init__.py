"""pi-dcp's rules in Python: compression, pruning and nudges for a host.

A host gives messages and storage and gets edits. See INTERFACE.md.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import commands, render, view
from . import state as states
from .commands import COMMANDS, CommandAnswer
from .compression import ToolError
from .engine import ContextAnswer, ContextRequest, Core, SettingsStore
from .entry_log import Entry, EntryLog, Message, message_names
from .prompts import (
    COMPRESS_DESCRIPTION,
    COMPRESS_SCHEMA,
    SEARCH_DESCRIPTION,
    SEARCH_SCHEMA,
)
from .receipt_facts import Receipt
from .units import build

__all__ = [
    "COMMANDS",
    "CommandAnswer",
    "ContextAnswer",
    "ContextRequest",
    "Dcp",
    "Entry",
    "EntryLog",
    "Receipt",
    "SettingsStore",
    "ToolError",
    "ToolSpec",
    "tool_specs",
]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


def tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec("compress", COMPRESS_DESCRIPTION, COMPRESS_SCHEMA),
        ToolSpec("search_compressed", SEARCH_DESCRIPTION, SEARCH_SCHEMA),
    ]


class Dcp(Core):
    """One session. Its methods are never called at the same time."""

    def project_for_compaction(
        self, messages: Sequence[Message]
    ) -> list[dict[str, Any]]:
        """Only what blocks and pruning put in place. Decides and stores nothing."""
        converted = [view.to_msg(m, i) for i, m in enumerate(messages)]
        # Labels the model imitated are not this method's business.
        incoming = [
            view.Msg(m.role, (messages[i].get("text") or "",), i, m.calls)
            if m.role == "assistant"
            else m
            for i, m in enumerate(converted)
            if m.role != "system"
        ]
        names = message_names(messages)
        kept = [(m, n) for m, n in zip(converted, names, strict=True) if not m.empty]
        history = build([m for m, _ in kept], [n for _, n in kept])
        entries = self.log.view(messages)
        if self.request is not None:
            # A host may have shown the log this request. Commands still act on the
            # last one of the agent, also when the compaction fails.
            self.log.show(self.shown)
        if history is None:
            return []
        state = states.reconcile(states.reduce(entries), history)
        spans = states.spans(state, history)
        output = render.outgoing(history, state, spans, incoming, labels=False)
        return view.to_edits(messages, incoming, output)

    def asks_before(self, name: str) -> bool:
        """Whether the user wants to be asked before this tool runs."""
        asks = self.runtime.config.permission == "ask"
        return asks and view.tool_name(name) == "compress"

    def call_tool(
        self,
        name: str,
        call_id: str,
        arguments: Mapping[str, Any],
        *,
        approved: bool = False,
    ) -> str:
        """``approved`` says that the user was asked and agreed."""
        if self.request is None:
            raise ToolError("pi-dcp has not seen this conversation yet.")
        match view.tool_name(name):
            case "compress":
                return self.compress(call_id, arguments, approved=approved)
            case "search_compressed":
                return self.search(arguments)
            case _:
                raise ToolError(f"unknown tool: {name}")

    def command(self, args: str) -> CommandAnswer:
        return commands.run(self, args)

    def status_line(self) -> str:
        return commands.status_line(self)
