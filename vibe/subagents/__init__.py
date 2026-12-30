"""Subagents that run as a Vibe of their own, each in a Herdr pane.

For ``~/.vibe/extensions``; see ``README.md``. Outside Herdr it does nothing, and
Vibe's own subagents stay on.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import replace
import json
import os
from pathlib import Path
from typing import Any

from vibe.extensions import (
    Command,
    CommandResult,
    ExtensionAPI,
    SessionContext,
    SessionEndEvent,
    SessionStartEvent,
    Tool,
    ToolError,
    ToolInvocation,
)

from .agents import Agent, load_agents, project_folder, with_defaults
from .child import DEPTH_VARIABLE, FOLDER_VARIABLE, register_child
from .herdr import Herdr
from .parent import MAX_AT_ONCE, MAX_TASK_BYTES, Refused, Task, Team

_MAX_TASKS = 8
# Main session, and three levels below it.
_MAX_DEPTH = 3
_WAIT_S, _MAX_WAIT_S = 300, 1800

_ASYNC = (
    "Default false: the call waits and returns the results. true: it returns the task"
    " IDs at once, and the results arrive by themselves as one message when all tasks"
    " of the call have ended. Use true only when the user asks for work in the"
    " background, or when you have other work to do that does not need the results."
    " Only then can you steer them with subagent_steer."
)
_IDS = {"type": "array", "items": {"type": "string"}}


def extension(vibe: ExtensionAPI) -> None:
    herdr = Herdr.around()
    if herdr is None:
        return
    # Also for a subagent that may start none: Vibe's own would get around that.
    vibe.replaces_subagents = True
    depth = int(os.environ.get(DEPTH_VARIABLE, "0"))
    may_start = depth < _MAX_DEPTH
    child = None
    if folder := os.environ.get(FOLDER_VARIABLE):
        child = json.loads((Path(folder) / "child.json").read_text(encoding="utf-8"))
        register_child(vibe, Path(folder), child)
        may_start = may_start and child["subagents"]
    if may_start:
        _register_parent(vibe, herdr, depth, child)


def _team(session: SessionContext) -> Team:
    team = session.state.get("team")
    if team is None:
        raise Refused(
            "the subagents extension did not start in this session. Tell the user:"
            " /reload tries again, and Vibe's log has the reason"
        )
    return team


def _undecided(folders: Iterable[Path], session: SessionContext) -> str:
    """Tells what a subagent went without, for only the user can change that."""
    names = [str(f) for f in folders if session.folder_trust(f) == "undecided"]
    if not names:
        return ""
    return (
        f"(The user has not decided whether to trust {', '.join(sorted(names))}. The"
        " subagents there work without its AGENTS.md and other configuration. Tell the"
        " user: starting `vibe` there once asks them.)\n\n"
    )


def _register_parent(
    vibe: ExtensionAPI, herdr: Herdr, depth: int, own: Mapping[str, Any] | None
) -> None:
    own_agents = vibe.data_dir / "agents"
    agents, problems = load_agents(own_agents)

    def agents_for(cwd: Path, session: SessionContext) -> dict[str, Agent]:
        """Those of the project too, if the user trusts it: they are instructions
        from whoever wrote the repository."""
        project = project_folder(cwd)
        if project is None or session.folder_trust(project) != "trusted":
            return configured(agents)
        found, wrong = load_agents(own_agents, project / ".vibe/agents")
        for problem in wrong:
            if problem not in problems:
                session.notify(problem)
        return configured(found)

    def configured(found: dict[str, Agent]) -> dict[str, Agent]:
        # Read each time, so that a change needs no reload.
        settings = vibe.data_dir / "settings.json"
        try:
            return with_defaults(found, settings)
        except ValueError as error:
            raise Refused(f"the user has to correct {settings}: {error}") from error

    @vibe.on("session_start")
    async def start(event: SessionStartEvent, session: SessionContext) -> None:
        for problem in problems:
            session.notify(problem)
        team = Team(session, herdr, vibe.data_dir, depth, own)
        session.state["team"] = team
        team.resume()

    @vibe.on("session_end")
    async def end(event: SessionEndEvent, session: SessionContext) -> None:
        if team := session.state.get("team"):
            await (team.stop() if event.reason == "reload" else team.kill_all())

    async def finish(
        tasks: Sequence[Task], batch: str | None, wanted: bool, session: SessionContext
    ) -> str:
        """The answer of a call that started ``tasks``."""
        team = _team(session)
        if batch is not None:
            names = ", ".join(task.id for task in tasks)
            return (
                f"Started in the background: {names}. The results arrive by"
                " themselves; go on with other work or end your turn."
            )
        try:
            answer = await team.wait(tasks, None)
        except BaseException:
            # The user stopped the turn. Nobody else would stop the subagents.
            team.pause_abandoned(tasks)
            raise
        note = "(async works only in the main session of a terminal; this call waited.)\n\n"
        return (note if wanted else "") + answer

    def batch_of(call: ToolInvocation, team: Team) -> str | None:
        # A subagent that answers "started in the background" would lose the real
        # answer.
        return call.call_id if team.wakes and call.arguments.get("async") else None

    async def subagent(call: ToolInvocation, session: SessionContext) -> str:
        wanted = call.arguments.get("tasks")
        if not isinstance(wanted, list) or not 1 <= len(wanted) <= _MAX_TASKS:
            raise Refused(f"tasks must be a list of 1 to {_MAX_TASKS}")
        # All of them before the first one starts.
        checked = [_checked(each, agents_for, session) for each in wanted]
        team = _team(session)
        batch = batch_of(call, team)
        tasks = [team.start(*each, batch) for each in checked]
        team.show_as_card(call.call_id, tasks)
        answer = await finish(tasks, batch, bool(call.arguments.get("async")), session)
        return _undecided({folder for _, _, folder in checked}, session) + answer

    async def proceed(call: ToolInvocation, session: SessionContext) -> str:
        team = _team(session)
        batch = batch_of(call, team)
        prompt = _prompt(call.arguments.get("task"))
        task = await team.follow_up(str(call.arguments.get("taskId")), prompt, batch)
        team.show_as_card(call.call_id, [task])
        return await finish([task], batch, bool(call.arguments.get("async")), session)

    async def steer(call: ToolInvocation, session: SessionContext) -> str:
        message = _prompt(call.arguments.get("message"))
        task_id = str(call.arguments.get("taskId"))
        return _team(session).steer(task_id, message, call_id=call.call_id)

    async def status(call: ToolInvocation, session: SessionContext) -> str:
        team = _team(session)
        ids = call.arguments.get("ids")
        tasks = team.all if ids is None else team.find(ids)
        text = await team.status(tasks, call_id=call.call_id)
        return text or "There are no subagents in this session."

    async def wait(call: ToolInvocation, session: SessionContext) -> str:
        team = _team(session)
        ids = call.arguments.get("ids")
        tasks = team.undelivered if ids is None else team.find(ids)
        if not tasks:
            team.show_note(call.call_id, "no background results are due")
            return "No background results are due."
        team.show_card(call.call_id, tasks, "wait for ")
        limit = min(float(call.arguments.get("timeoutSeconds") or _WAIT_S), _MAX_WAIT_S)
        return await team.wait(tasks, limit)

    async def cancel(call: ToolInvocation, session: SessionContext) -> str:
        team = _team(session)
        kill = bool(call.arguments.get("kill"))
        tasks = team.find(call.arguments.get("ids") or [])
        lines = []
        # For the card, which shows by itself how a task ends that still runs.
        notes: list[list[str]] = []
        for task in tasks:
            if not task.ended:
                team.request_stop(task, "kill" if kill else "pause")
                lines.append(f"{task.id}: {'kill' if kill else 'pause'} requested")
                notes.append([])
                continue
            said = await team.close_idle(task) if kill else f"already {task.state}"
            lines.append(f"{task.id}: {said}")
            notes.append([said])
        if tasks:
            team.show_card(call.call_id, tasks, "kill " if kill else "pause ", notes)
        return "\n".join(lines) or "There is nothing to cancel."

    async def show(args: str, session: SessionContext) -> CommandResult:
        try:
            team = _team(session)
        except Refused as error:
            return CommandResult(str(error))
        text = await team.status(team.all, panes=True)
        lines = [*problems, *(text or "No subagents yet.").splitlines()]
        # Vibe shows it as Markdown, which would join plain lines.
        return CommandResult("\n".join(f"- {line}" for line in lines))

    def tool(
        name: str,
        run: Callable[[ToolInvocation, SessionContext], Awaitable[str]],
        description: str,
        required: Sequence[str] = (),
        **properties: Any,
    ) -> None:
        async def refusing(call: ToolInvocation, session: SessionContext) -> str:
            try:
                return await run(call, session)
            except Refused as error:
                raise ToolError(str(error)) from error

        schema = {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        }
        # They wait as long as a subagent works, which has no limit of its own.
        vibe.register_tool(Tool(name, description, schema, refusing, timeout_s=None))

    kinds = "\n".join(
        f"- {agent.name}: {agent.description}" for agent in agents.values()
    )
    text = {"type": "string", "minLength": 1}
    task = {
        "type": "object",
        "properties": {
            # Without the known names as the only values: a project can add some.
            "agent": text,
            "task": {**text, "description": "What to do and what to report, in full."},
            "cwd": {**text, "description": "Folder to work in. Default: yours."},
            "model": {
                **text,
                "description": "Only when the user asks for one. Default: the agent's"
                " own, or yours.",
            },
            "thinking": {
                **text,
                "description": "Only when the user asks: off, low, medium, high, xhigh"
                " or max.",
            },
        },
        "required": ["agent", "task"],
        "additionalProperties": False,
    }
    tool(
        "subagent",
        subagent,
        "Delegate tasks to subagents. Each works in a session of its own, which knows"
        " nothing of this conversation, and the user can watch it.\n\n"
        f"Agents:\n{kinds}\nA project can add its own; a wrong name lists them all.\n\n"
        "Good for independent research, broad searches, commands with much output, and"
        " a review of finished work. Do small and quick things yourself, and do not"
        " let two subagents edit the same files.\n"
        f"{MAX_AT_ONCE} run at a time, the others wait. A task that ended, or was"
        " paused, keeps its work: go on with subagent_continue.",
        ["tasks"],
        tasks={
            "type": "array",
            "items": task,
            "minItems": 1,
            "maxItems": _MAX_TASKS,
        },
        **{"async": {"type": "boolean", "description": _ASYNC}},
    )
    tool(
        "subagent_continue",
        proceed,
        "Give a subagent whose task has ended or was paused its next request. It"
        " remembers its work. Returns a new task ID; use the latest one of a subagent."
        " Use this and not a new subagent when the earlier work helps.",
        ["taskId", "task"],
        taskId=text,
        task=text,
        **{"async": {"type": "boolean", "description": _ASYNC}},
    )
    tool(
        "subagent_steer",
        steer,
        "Say something to a subagent while it works, such as a correction, a new fact"
        " or a narrower goal. It goes on with its task and reads the message after the"
        " tool calls it makes now. Returns at once; the answer is part of the task's"
        " result. For a task that has ended use subagent_continue.",
        ["taskId", "message"],
        taskId=text,
        message=text,
    )
    tool(
        "subagent_status",
        status,
        "The state of subagent tasks, without waiting and without their results. Do"
        " not call it in a loop.",
        ids={**_IDS, "description": "Default: all of this session."},
    )
    tool(
        "subagent_wait",
        wait,
        "Wait for background tasks and get their results, which then do not arrive as"
        " a message. Only when you have nothing else to do and need them. Returns early"
        " when the time is up; the tasks go on.",
        ids={**_IDS, "description": "Default: all whose results are due."},
        timeoutSeconds={
            "type": "number",
            "minimum": 1,
            "maximum": _MAX_WAIT_S,
            "description": f"Default {_WAIT_S}.",
        },
    )
    tool(
        "subagent_cancel",
        cancel,
        "Stop subagent tasks. By default they pause and keep their work and their"
        " pane. With kill, the subagent and all below it are closed, also when it is"
        " at rest. Both can be continued. The results say how it ended.",
        ["ids"],
        ids={**_IDS, "minItems": 1},
        kill={"type": "boolean"},
    )
    vibe.register_command(
        Command("subagents", "List the subagents of this session", show)
    )


def _checked(
    task: Any,
    agents_for: Callable[[Path, SessionContext], dict[str, Agent]],
    session: SessionContext,
) -> tuple[Agent, str, Path]:
    if not isinstance(task, dict):
        raise Refused("each task must be an object")
    folder = (session.cwd / str(task.get("cwd") or ".")).resolve()
    if not folder.is_dir():
        raise Refused(f"{folder} is not a folder")
    agents = agents_for(folder, session)
    agent = agents.get(str(task.get("agent")))
    if agent is None:
        raise Refused(
            f"there is no agent {task.get('agent')!r}; use {', '.join(agents)}"
        )
    agent = replace(
        agent,
        model=task.get("model") or agent.model,
        thinking=task.get("thinking") or agent.thinking,
    )
    _check_model(agent, bool(task.get("model")), session)
    return agent, _prompt(task.get("task")), folder


def _check_model(agent: Agent, asked: bool, session: SessionContext) -> None:
    """Refuse a model that Vibe does not have. ``asked``: the task named it.

    The subagent's Vibe would only show the error in its pane and stay open, and the
    parent would wait for it.
    """
    # A Vibe from before extensions could ask a model does not list them.
    known = [model.alias for model in getattr(session, "models", ())]
    if not agent.model or not known or agent.model in known:
        return
    names = ", ".join(sorted(known))
    if asked:
        raise Refused(
            f"there is no model {agent.model!r}; leave model out for the default, or"
            f" use one of: {names}"
        )
    raise Refused(
        f"the agent {agent.name} is set to the model {agent.model!r}, which does not"
        f" exist. Tell the user to correct that. Available: {names}"
    )


def _prompt(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        raise Refused("a task needs a text")
    if len(text.encode()) > MAX_TASK_BYTES:
        raise Refused("the task is too long; put the details in a file and name it")
    return text
