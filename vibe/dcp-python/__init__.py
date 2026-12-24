"""DCP as a Python extension of Vibe (``~/.vibe/extensions/dcp``).

``dcp_engine`` has the rules. This file only passes Vibe's events, tools and
command to it. It needs a Vibe with Python extensions (``vibe.extensions``).
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from vibe.extensions import (
    Block,
    Command,
    CommandResult,
    ContextEvent,
    EditMessages,
    ExtensionAPI,
    SessionContext,
    SessionStartEvent,
    Tool,
    ToolCallEvent,
    ToolError,
    ToolInvocation,
)

from . import dcp_engine as dcp

try:
    from . import cards
except ImportError:
    cards = None  # A Vibe from before cards shows the calls itself.


class _Settings:
    """The user's changes to the defaults, in a JSON file."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.location = str(path)

    def load(self) -> Mapping[str, Any]:
        """Nothing for a broken file: the defaults are better than no DCP at all."""
        try:
            return self._read()
        except ValueError:
            return {}

    def problem(self) -> str | None:
        try:
            self._read()
        except ValueError as error:
            return f"dcp uses its default settings: {error}"
        return None

    def _read(self) -> Mapping[str, Any]:
        try:
            document = json.loads(self._path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as error:
            raise ValueError(f"{self._path} is not valid JSON: {error}") from error
        if not isinstance(document, dict):
            raise ValueError(f"{self._path} is not a JSON object")
        return document

    def save(self, patch: Mapping[str, Any]) -> None:
        # Not `load`: a save over a broken file would lose what the user wrote.
        document = _merged(self._read(), patch)
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Another session may read it now, and must not find half a file.
        temporary = self._path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(document, indent=2) + "\n", "utf-8")
        temporary.replace(self._path)


def _merged(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in patch.items():
        old = result.get(key)
        both = isinstance(old, Mapping) and isinstance(value, Mapping)
        result[key] = _merged(old, value) if both else value
    return result


def extension(vibe: ExtensionAPI) -> None:
    settings = _Settings(vibe.data_dir / "settings.json")

    def turn(session: SessionContext) -> threading.RLock:
        """Vibe runs tools and commands at the same time; the engine takes one call."""
        return session.state.setdefault("turn", threading.RLock())

    def engine(session: SessionContext) -> dcp.Dcp:
        if "engine" not in session.state:
            session.state["engine"] = dcp.Dcp(
                session_id=session.session_id,
                # Vibe's log is the same class as dcp_engine's, from its own copy.
                log=session.entries,  # pyright: ignore[reportArgumentType]
                settings=settings,
                stats_path=vibe.data_dir / "stats.jsonl",
                project=str(session.cwd),
                # Vibe shows the model a tool as <extension>__<name>.
                tool_prefix=f"{vibe.name}__",
            )
        return session.state["engine"]

    @vibe.on("session_start")
    def check(event: SessionStartEvent, session: SessionContext) -> None:
        if problem := settings.problem():
            session.notify(problem)

    @vibe.on("context")
    def context(event: ContextEvent, session: SessionContext) -> EditMessages:
        with turn(session):
            return edits(event, session)

    def edits(event: ContextEvent, session: SessionContext) -> EditMessages:
        if event.purpose == "compaction":
            # The summary is made of what the agent was working with.
            return EditMessages(engine(session).project_for_compaction(event.messages))
        answer = engine(session).transform(
            dcp.ContextRequest(
                messages=event.messages,
                turn_id=event.turn_id,
                model=event.model,
                provider=event.provider,
                context_window=event.context_window,
                context_tokens=event.context_tokens,
            )
        )
        for notice in answer.notices:
            session.notify(notice)
        session.state["manages"] = answer.manages
        return EditMessages(answer.edits, hold_compaction=answer.manages)

    @vibe.on("tool_call")
    def guard(event: ToolCallEvent, session: SessionContext) -> Block | None:
        """Vibe's own tool to compact would take away what the blocks are made of.

        ``hold_compaction`` only stops the automatic one. ``/compact`` stays: that is
        the user's decision, not the model's.
        """
        name = event.name.rsplit(".", 1)[-1]
        if name != "compact_context" or not session.state.get("manages"):
            return None
        return Block(
            f"DCP manages the context of this session. Use {vibe.name}__compress on"
            " the finished parts. If the user wants Vibe's own compaction of the whole"
            " history, tell them to type /compact"
        )

    def allowed(session: SessionContext) -> bool:
        return session.ui.confirm(
            "Allow this DCP compression?",
            detail="Summaries by the model take the place of the parts it chose in what"
            " it is sent. The history itself stays as it is.",
        ).result()

    def tool(name: str) -> Callable[[ToolInvocation, SessionContext], str]:
        def run(call: ToolInvocation, session: SessionContext) -> str:
            with turn(session):
                asks = engine(session).asks_before(name)
            # Not in the turn: a command must not wait for this answer.
            if asks and not allowed(session):
                raise ToolError("The user did not allow this compression.")
            try:
                with turn(session):
                    answer = engine(session).call_tool(
                        name, call.call_id, call.arguments, approved=asks
                    )
                    # Only of a call that worked: Vibe shows best why one did not.
                    if cards is not None:
                        card = (
                            cards.compressing(
                                call.arguments, engine(session).take_receipt()
                            )
                            if name == "compress"
                            else cards.searching(call.arguments)
                        )
                        session.ui.show_call(call.call_id, card)
                    return answer
            except dcp.ToolError as error:
                raise ToolError(str(error)) from error

        return run

    for spec in dcp.tool_specs():
        vibe.register_tool(
            Tool(spec.name, spec.description, spec.input_schema, tool(spec.name))
        )

    def command(args: str, session: SessionContext) -> CommandResult:
        with turn(session):
            try:
                answer = engine(session).command(args)
            except ValueError as error:
                return CommandResult(text=f"Not done: {error}")
        return CommandResult(text=answer.text, prompt=answer.prompt)

    hint = "[" + "|".join(name for name, _, _ in dcp.COMMANDS) + "]"
    vibe.register_command(
        Command("dcp", "Compress and prune the context", command, argument_hint=hint)
    )
