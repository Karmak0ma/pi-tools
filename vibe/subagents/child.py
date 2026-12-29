"""The side of this extension that runs inside a subagent.

A subagent is a Vibe of its own in a pane. Its parent gave it a folder:

    child.json     who it is; written by the parent
    prompt.txt     the task it was started with
    events.jsonl   what the parent must know: started, working, settled; exited is
                   written by the shell script that ran Vibe
    progress.json  what it does right now, for the parent to show; not needed
    interrupt      there while the parent wants the turn stopped
    messages/      what the parent says while it works: <task>-<time>.txt, then .sent
                   when Vibe has it, and gone once a model call had it

Files rather than a socket: they outlast a restart of either side.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
from typing import Any

from vibe.extensions import (
    Block,
    ContextEvent,
    EditMessages,
    ExtensionAPI,
    SessionContext,
    SessionEndEvent,
    SessionStartEvent,
    ToolCallEvent,
    TurnSettledEvent,
)

FOLDER_VARIABLE = "VIBE_SUBAGENT_DIR"
TASK_VARIABLE = "VIBE_SUBAGENT_TASK"
# Known to Vibe as well: `disabled_in_subagents` counts where it is not 0.
DEPTH_VARIABLE = "VIBE_SUBAGENT_DEPTH"

POLL_S = 0.2

# These only wait, or run and find other tools, and each of those is checked too.
_ALWAYS_ALLOWED = ("wait", "sleep", "run_typescript", "search_tool_functions")


def register_child(vibe: ExtensionAPI, folder: Path, child: Mapping[str, Any]) -> None:
    """Report this subagent's turns to its parent, and obey it."""
    task = os.environ.get(TASK_VARIABLE, "")

    def is_it(session: SessionContext) -> bool:
        # A `vibe` that the subagent runs in its shell inherits the variables.
        return session.session_id == child["session_id"]

    def tell(event: str, **facts: Any) -> None:
        line = json.dumps({"event": event, "task": task, **facts}) + "\n"
        with (folder / "events.jsonl").open("a", encoding="utf-8") as file:
            file.write(line)

    def show(session: SessionContext, **facts: Any) -> None:
        """Say what it does now. Not in the events: those decide how a task goes on."""
        # A Vibe from before cards counts no tokens, and its parent shows none.
        usage = getattr(session, "usage", None)
        if usage is None:
            return
        progress = session.state.setdefault("progress", {"calls": 0})
        progress |= facts | {
            "task": task,
            "context_tokens": usage.context_tokens,
            "context_window": usage.context_window,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
        }
        draft = folder / ".progress.json"
        draft.write_text(json.dumps(progress), encoding="utf-8")
        draft.replace(folder / "progress.json")

    @vibe.on("session_start")
    async def start(event: SessionStartEvent, session: SessionContext) -> None:
        if is_it(session):
            tell("started", pid=os.getpid())
            session.state["obeying"] = asyncio.create_task(_obey(folder, task, session))

    @vibe.on("session_end")
    async def end(event: SessionEndEvent, session: SessionContext) -> None:
        if obeying := session.state.get("obeying"):
            obeying.cancel()

    @vibe.on("context")
    async def instruct(
        event: ContextEvent, session: SessionContext
    ) -> EditMessages | None:
        if not is_it(session):
            return None
        if event.purpose == "agent" and not session.state.get("working"):
            session.state["working"] = True
            tell("working")
        if event.purpose == "agent":
            show(session)
            _forget_read(folder, task, [m["text"] for m in event.messages])
        system = next((m for m in event.messages if m["role"] == "system"), None)
        if system is None or not child["instructions"]:
            return None
        text = f"\n\n{child['instructions']}"
        return EditMessages(
            [{"type": "append", "index": system["index"], "text": text}]
        )

    @vibe.on("tool_call")
    async def limit(event: ToolCallEvent, session: SessionContext) -> Block | None:
        # In every session here: a `vibe` the subagent starts must not do more.
        for tools in tool_lists(child):
            if not _allowed(event.name, tools):
                names = ", ".join(tools)
                return Block(f"This subagent may not use {event.name}, only: {names}")
        if is_it(session):
            calls = session.state.get("progress", {}).get("calls", 0) + 1
            show(session, calls=calls, doing=_described(event))
        return None

    @vibe.on("turn_settled")
    async def settled(event: TurnSettledEvent, session: SessionContext) -> None:
        if is_it(session):
            session.state["working"] = False
            # First: the parent shows the numbers it finds when the task ends.
            show(session)
            tell("settled", outcome=event.outcome, text=event.text, error=event.error)


def tool_lists(child: Mapping[str, Any]) -> list[list[str]]:
    """The lists that must each allow a call: its own, and those of all above it."""
    own = child["tools"]
    return [*child.get("outer_tools", ()), *([] if own is None else [own])]


def _described(event: ToolCallEvent) -> str:
    """A call in a few words, such as ``bash npm test``."""
    name = event.name.rpartition(".")[2]
    keys = ("command", "path", "file_path", "pattern", "query", "url")
    what = next((event.arguments[key] for key in keys if event.arguments.get(key)), "")
    return " ".join(f"{name} {what}".split())[:200]


def _allowed(name: str, tools: list[str]) -> bool:
    # Vibe names a tool with its group, as in `file_system.bash`; the model and the
    # user know it as `bash`.
    names = (name, name.rpartition(".")[2])
    patterns = (*_ALWAYS_ALLOWED, *tools)
    return any(fnmatchcase(each, pattern) for each in names for pattern in patterns)


def messages_for(folder: Path, task: str) -> list[Path]:
    """What the parent said during ``task`` and no model call had yet, oldest first."""
    return sorted((folder / "messages").glob(f"{task}-*"))


def _heading(message: Path) -> str:
    # The name makes it unique, so that it can be found in a model call.
    return f"[Message {message.stem} from the agent that gave you this task]"


def _forget_read(folder: Path, task: str, texts: Sequence[str]) -> None:
    for message in messages_for(folder, task):
        heading = _heading(message)
        if message.suffix == ".sent" and any(heading in text for text in texts):
            message.unlink(missing_ok=True)


def _pass_on(folder: Path, task: str, session: SessionContext) -> None:
    for message in messages_for(folder, task):
        if message.suffix != ".txt":
            continue
        try:
            text = message.read_text(encoding="utf-8")
            message.rename(message.with_suffix(".sent"))
        except FileNotFoundError:
            continue  # The task ended, and the parent took it back.
        # Not to wake it: if the turn ends right now, so does the task, and nobody
        # would wait for another turn.
        session.send(f"{_heading(message)}\n\n{text}", wake=False)


async def _obey(folder: Path, task: str, session: SessionContext) -> None:
    order = folder / "interrupt"
    while True:
        # An order that comes before the turn has started waits for it.
        if session.state.get("working") and order.exists():
            order.unlink(missing_ok=True)
            session.interrupt()
        elif session.state.get("working"):
            _pass_on(folder, task, session)
        await asyncio.sleep(POLL_S)
