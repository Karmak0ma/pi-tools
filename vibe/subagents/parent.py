"""The side of this extension that starts subagents and waits for them.

A :class:`Child` is one subagent, with one Vibe session and at most one pane. A
:class:`Task` is one request to it. A follow-up is a new task for the same child.

Everything is saved in the child's folder before it counts, so that a restart of
Vibe or a ``/reload`` goes on where it was: :class:`Team` reads the folders again.

All of this runs on Vibe's event loop. Between two awaits nothing else happens, and
that is what keeps the states consistent; there are no locks for them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterable, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import time
from typing import Any, Literal
import uuid

from vibe.extensions import SessionContext

from .agents import Agent
from .child import DEPTH_VARIABLE, FOLDER_VARIABLE, POLL_S, TASK_VARIABLE
from .herdr import Herdr, HerdrError

try:
    from . import cards
except ImportError:
    cards = None  # A Vibe from before cards shows the calls itself.

type State = Literal["queued", "running", "completed", "paused", "failed", "killed"]
type Stop = Literal["pause", "kill"]

MAX_AT_ONCE = 4
_PANE_CHECK_S = 2.0
_REDRAW_S = 1.0
# How long a paused child may take to end its turn before it is killed.
_PAUSE_S = 10.0
# How long the Vibe of a closed pane may take to save its session and end.
_EXIT_S = 10.0
# How long a turn may take to stop before its pane is closed all the same.
_STOP_S = 3.0
# The kernel limits one argument of a command to 128 KiB.
MAX_TASK_BYTES = 100_000
# Of one result, when a call has several. The whole text is in a file.
_PREVIEW_CHARS = 12_000

_KEEP_PANES_OPEN = "keep_subagent_panes_open"
_CLOSES_AFTER: dict[object, tuple[State, ...]] = {
    "never_close": (),
    "close_on_success": ("completed",),
    "close_on_success_and_failure": ("completed", "failed"),
}


class Refused(Exception):
    """A request that cannot be done; the model reads why."""


@dataclass(slots=True)
class Task:
    id: str
    prompt: str
    state: State = "queued"
    # The answer, or why there is none.
    text: str = ""
    # The async call that started it, whose results arrive as one message.
    batch: str | None = None
    # Whether the model has the result.
    delivered: bool = False
    started_at: float | None = None
    ended_at: float | None = None
    # The tool call that started it, whose card shows it.
    call: str | None = None

    @property
    def ended(self) -> bool:
        return self.state not in ("queued", "running")


@dataclass(slots=True)
class Child:
    folder: Path
    session_id: str
    agent: str
    instructions: str
    # Whether it may start subagents of its own.
    subagents: bool
    # Flags for a new session, which keeps them, and for every start.
    first_options: list[str]
    options: list[str]
    tools: list[str] | None
    approval_policy: str
    trusted: bool
    cwd: str
    pane: str | None = None
    tasks: list[Task] = field(default_factory=list)

    @classmethod
    def load(cls, folder: Path) -> Child | None:
        try:
            facts = json.loads((folder / "child.json").read_text(encoding="utf-8"))
            facts["tasks"] = [Task(**task) for task in facts["tasks"]]
            return cls(folder=folder, **facts)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def events(self) -> list[dict[str, Any]]:
        """What it told so far; see ``child.py``."""
        try:
            text = (self.folder / "events.jsonl").read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        # The last line may still be in the making.
        lines = text[: text.rfind("\n") + 1].splitlines()
        return [json.loads(line) for line in lines]

    @property
    def has_session(self) -> bool:
        """Whether it got as far as a session that can be resumed."""
        return any(event["event"] == "working" for event in self.events())

    @property
    def progress(self) -> dict[str, Any]:
        """What it said last of what it does, or nothing."""
        try:
            text = (self.folder / "progress.json").read_text(encoding="utf-8")
            return json.loads(text)
        except (OSError, ValueError):
            return {}

    def save(self) -> None:
        facts = asdict(self)
        del facts["folder"]
        _write(self.folder / "child.json", json.dumps(facts, indent=1))


@dataclass(slots=True)
class _Work:
    """What this process knows about a task it runs, and need not save."""

    ended: asyncio.Event = field(default_factory=asyncio.Event)
    stop: Stop | None = None
    # Its turn was stopped in its own pane. The user may go on there.
    interrupted: bool = False
    # Calls of subagent_wait that will hand over the result.
    waiters: int = 0


class Team:
    """The subagents of one session."""

    def __init__(
        self, session: SessionContext, herdr: Herdr, data_dir: Path, depth: int
    ) -> None:
        self._session = session
        self._herdr = herdr
        self._data_dir = data_dir
        self._depth = depth
        self._folder = data_dir / "children" / session.session_id
        self._slots = asyncio.Semaphore(MAX_AT_ONCE)
        self._jobs: set[asyncio.Task[None]] = set()
        self._work: dict[str, _Work] = {}
        self._children = _load_children(self._folder)
        self._tasks = {t.id: (c, t) for c in self._children for t in c.tasks}
        # Calls whose cards follow their tasks.
        self._drawn: set[str] = set()

    def resume(self) -> None:
        """Go on with what an earlier process left unfinished."""
        for child, task in self._sorted():
            if not task.ended:
                self._begin(child, task)
                if task.call is not None:
                    calls = [each for each in self.all if each.call == task.call]
                    self.show_card(task.call, calls)
        for batch in {task.batch for _, task in self._sorted()}:
            self._deliver(batch)

    async def stop(self) -> None:
        """Let go of the subagents, which work on in their panes.

        For a reload, whose new version takes them over. After a crash it is the same.
        """
        for job in self._jobs:
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)

    async def kill_all(self) -> None:
        """End what still runs, because the user closed the session.

        Nobody would be there to read the results or to stop the cost. Paused
        subagents cost nothing and keep their panes.
        """
        await self.stop()
        running = [(child, task) for child, task in self._sorted() if not task.ended]
        # Saved first: Vibe may not wait until the last pane is closed. No results are
        # sent, for the session is gone. A background task reports when it resumes.
        for child, task in running:
            task.state = "killed"
            task.text = "It was killed when the session closed. Its saved work remains."
            task.ended_at = time.time()
            child.save()
        for call in {task.call for _, task in running if task.call}:
            self._draw(call, [task for task in self.all if task.call == call])
        await asyncio.gather(
            *(self._close(child) for child, _ in running), return_exceptions=True
        )

    def show_as_card(self, call_id: str, tasks: Sequence[Task]) -> None:
        """:meth:`show_card` for the call that started them: after a restart too."""
        for task in tasks:
            task.call = call_id
            self._tasks[task.id][0].save()
        self.show_card(call_id, tasks)

    def show_card(self, call_id: str, tasks: Sequence[Task]) -> None:
        """Show ``tasks`` for this tool call until they have ended, also when the call
        itself ends before."""
        if cards is None or call_id in self._drawn:
            return
        self._drawn.add(call_id)

        async def follow() -> None:
            while True:
                self._draw(call_id, tasks)
                if all(task.ended for task in tasks):
                    self._drawn.discard(call_id)
                    return
                await asyncio.sleep(_REDRAW_S)

        self._spawn(follow())

    def _draw(self, call_id: str, tasks: Sequence[Task]) -> None:
        if cards is None:
            return
        rows = [(self._tasks[task.id][0], task) for task in tasks]
        self._session.ui.show_call(call_id, cards.card(rows))

    # What the tools do

    def start(self, agent: Agent, prompt: str, cwd: Path, batch: str | None) -> Task:
        """Start a new subagent."""
        # The parent's model may be one it was only switched to.
        model = agent.model or self._session.model
        chosen = {"--model": model, "--thinking": agent.thinking}
        session_id = str(uuid.uuid4())
        child = Child(
            folder=self._folder / session_id,
            session_id=session_id,
            agent=agent.name,
            instructions=agent.instructions,
            subagents=agent.subagents,
            first_options=[f"{name}={v}" for name, v in chosen.items() if v],
            options=[f"--disabled-tools={tool}" for tool in agent.disabled_tools],
            tools=None if agent.tools is None else list(agent.tools),
            approval_policy=self._session.approval_policy,
            trusted=self._trusts(cwd),
            cwd=str(cwd),
        )
        # The prompts and answers are as private as Vibe's own sessions.
        self._data_dir.mkdir(parents=True, exist_ok=True)
        for folder in (self._folder.parent, self._folder, child.folder):
            folder.mkdir(mode=0o700, exist_ok=True)
        self._children.append(child)
        return self._add(child, prompt, batch)

    async def follow_up(self, task_id: str, prompt: str, batch: str | None) -> Task:
        """Give the subagent of an ended task its next request."""
        child, task = self._find(task_id)
        if await self._user_works_in(child):
            raise Refused(f"the user is working with {task_id} in its pane; ask them")
        latest = child.tasks[-1]
        if not latest.ended:
            raise Refused(f"{latest.id} of the same subagent is still {latest.state}")
        if latest is not task:
            raise Refused(f"{task_id} was continued; use its latest task, {latest.id}")
        if not child.has_session:
            raise Refused(f"{task_id} never started; use subagent for a new one")
        # The policy can have changed, and a paused child must not keep more rights.
        child.approval_policy = self._session.approval_policy
        child.trusted = self._trusts(Path(child.cwd))
        return self._add(child, prompt, batch)

    def _trusts(self, cwd: Path) -> bool:
        return self._session.folder_trust(cwd) == "trusted"

    async def wait(self, tasks: Sequence[Task], timeout_s: float | None) -> None:
        """Until all have ended, or the time is up."""
        works = [self._work[task.id] for task in tasks if not task.ended]
        for work in works:
            work.waiters += 1
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(timeout_s):
                    for work in works:
                        await work.ended.wait()
            # Nothing runs between the end of the wait and this.
            self._hand_over(task for task in tasks if task.ended)
        finally:
            for work in works:
                work.waiters -= 1
            # Results that waited for this call and that it does not hand over.
            for batch in {task.batch for task in tasks}:
                self._deliver(batch)

    def pause_abandoned(self, tasks: Sequence[Task]) -> None:
        """Pause the tasks of a call the user interrupted.

        The model got no answer from that call, so it learns here what it started.
        """
        for task in tasks:
            self.request_stop(task, "pause")

        async def tell() -> None:
            for task in tasks:
                await self._work[task.id].ended.wait()
            self._hand_over(tasks)
            text = "The user interrupted the call that waited for these subagents.\n\n"
            self._send(text + self.results(tasks), wake=False)

        self._spawn(tell())

    def request_stop(self, task: Task, stop: Stop) -> None:
        child, _ = self._tasks[task.id]
        if task.ended:
            return
        if task.state == "queued":
            self._end(child, task, "killed", "It was stopped before it started.")
            return
        work = self._work[task.id]
        # A kill can follow a pause, not the other way round.
        if work.stop != "kill":
            work.stop = stop

    async def close_idle(self, task: Task) -> str:
        """Kill a subagent that is at rest, and say what came of it."""
        child, _ = self._tasks[task.id]
        if not child.tasks[-1].ended:
            return f"{child.tasks[-1].id} of the same subagent runs; cancel that one"
        if child.pane is None:
            return "already ended, nothing to kill"
        try:
            await self._close(child)
        except HerdrError as error:
            return f"NOT killed, its pane may still be open: {error}"
        return "killed"

    def find(self, ids: Iterable[str]) -> list[Task]:
        return [self._find(task_id)[1] for task_id in ids]

    @property
    def all(self) -> list[Task]:
        return [task for _, task in self._sorted()]

    @property
    def undelivered(self) -> list[Task]:
        return [task for task in self.all if task.batch and not task.delivered]

    def results(self, tasks: Sequence[Task]) -> str:
        parts = []
        for task in tasks:
            child, _ = self._tasks[task.id]
            text = task.text
            if len(tasks) > 1 and len(text) > _PREVIEW_CHARS:
                path = child.folder / f"{task.id}.txt"
                _write(path, text)
                text = f"{text[:_PREVIEW_CHARS]}\n[cut; the whole text is in {path}]"
            parts.append(f"## {task.id} [{child.agent}] {task.state}\n\n{text}")
        return "\n\n".join(parts)

    async def status(self, tasks: Sequence[Task], *, panes: bool = False) -> str:
        return "\n".join([await self._status(task, panes=panes) for task in tasks])

    async def _status(self, task: Task, *, panes: bool) -> str:
        child, _ = self._tasks[task.id]
        parts = [f"{task.id} [{child.agent}] {task.state}"]
        if task.state == "running":
            minutes = int((time.time() - (task.started_at or time.time())) / 60)
            parts.append(f"for {minutes} min")
            if self._work[task.id].interrupted:
                parts.append("the user stopped it in its pane and may go on there")
            elif child.pane and await self._herdr.waits_for_user(child.pane):
                parts.append("waits for the user in its pane")
        if task.ended and task.batch and not task.delivered:
            parts.append("result not delivered yet")
        if panes and child.pane and task is child.tasks[-1]:
            parts.append(f"pane {child.pane}")
        return f"{' · '.join(parts)}: {_title(task)}"

    # One task, from the queue to its end

    def _add(self, child: Child, prompt: str, batch: str | None) -> Task:
        number = 1 + max((_number(task_id) for task_id in self._tasks), default=0)
        task = Task(f"task-{number}", prompt, batch=batch)
        child.tasks.append(task)
        self._tasks[task.id] = (child, task)
        child.save()
        self._begin(child, task)
        return task

    def _show(self) -> None:
        """Say in the bottom line how many are at work: background ones are easy to
        forget, and closing the session kills them. A sidebar can list them."""
        count = sum(not task.ended for _, task in self._tasks.values())
        text = f"{count} subagent{'s' if count > 1 else ''}" if count else None
        self._session.ui.set_status(text)
        # Those this process has worked on: open ones first, then the newest.
        tasks = [self._tasks[task_id] for task_id in reversed(self._work)]
        # A Vibe older than ``session.shared`` has no sidebar either.
        shared = getattr(self._session, "shared", {})
        shared["subagents"] = [
            {"agent": child.agent, "task": _title(task), "state": task.state}
            for child, task in sorted(tasks, key=lambda each: each[1].ended)
        ]

    def _begin(self, child: Child, task: Task) -> None:
        self._work[task.id] = _Work()
        self._show()
        self._spawn(self._run(child, task))

    async def _run(self, child: Child, task: Task) -> None:
        async with self._slots:
            if task.ended:
                return  # It was stopped in the queue.
            try:
                if task.state == "queued":
                    task.state, task.started_at = "running", time.time()
                    child.save()
                    self._show()
                    await self._open(child, task)
                state, text = await self._follow(child, task)
                # One that came too late would stop the user's next turn there.
                (child.folder / "interrupt").unlink(missing_ok=True)
                if state in _CLOSES_AFTER[self._keep_open()]:
                    # Before the result is out: a follow-up needs the pane gone.
                    await self._close(child)
            except Exception as error:
                # Whatever it is: a task without an end would be waited for forever.
                state, text = "failed", f"{type(error).__name__}: {error}"
        self._end(child, task, state, text)

    async def _open(self, child: Child, task: Task) -> None:
        # A paused child sits in its old pane. A new Vibe on the same session takes
        # the request as one from the user, like the first; a message to the old one
        # would be held back when the user pressed Esc there.
        await self._close(child)
        (child.folder / "interrupt").unlink(missing_ok=True)
        _write(child.folder / "prompt.txt", _as_prompt(task.prompt))
        _write(child.folder / "run.sh", self._script(child, task))
        siblings = [c.pane for c in self._children if c.pane]
        child.pane = await self._herdr.open(
            siblings, child.cwd, f"{task.id} {child.agent}"
        )
        child.save()
        run = shlex.quote(str(child.folder / "run.sh"))
        await self._herdr.run(child.pane, f"sh {run}")

    def _script(self, child: Child, task: Task) -> str:
        """Starts Vibe, and reports when it is gone.

        A script and not a command typed into the pane: that would depend on the
        user's shell and stay in its history. The pane has the environment of the
        Herdr server; what the parent must share is set here.
        """
        variables = {
            FOLDER_VARIABLE: str(child.folder),
            TASK_VARIABLE: task.id,
            DEPTH_VARIABLE: str(self._depth + 1),
            # Nobody may look at the pane, and the parent waits for it.
            "VIBE_NO_TRUST_PROMPT": "1",
        }
        for name in ("PATH", "VIBE_HOME", *_names(self._settings(), "environment")):
            if name in os.environ:
                variables[name] = os.environ[name]
        resumes = child.has_session
        session = "--resume" if resumes else "--session-id"
        arguments = [
            _vibe(),
            f"{session}={child.session_id}",
            f"--approval-policy={child.approval_policy}",
            *(["--trust"] if child.trusted else []),
            *(() if resumes else child.first_options),
            *child.options,
        ]
        exited = json.dumps({"event": "exited", "task": task.id})
        folder = shlex.quote(str(child.folder))
        return "\n".join(
            [
                # It can hold keys from `environment`.
                f"rm -f {folder}/run.sh",
                *(f"export {name}={shlex.quote(v)}" for name, v in variables.items()),
                f"cd {shlex.quote(child.cwd)} &&",
                # After `--` a prompt that is a command's name is still a prompt.
                f'{shlex.join(arguments)} -- "$(cat {folder}/prompt.txt)"',
                f"echo {shlex.quote(exited)} >> {folder}/events.jsonl",
                "",
            ]
        )

    async def _follow(self, child: Child, task: Task) -> tuple[State, str]:
        work = self._work[task.id]
        next_check = time.monotonic() + _PANE_CHECK_S
        pause_ends: float | None = None
        seen = 0
        gone = False
        while True:
            exited = False
            events = [e for e in child.events() if e["task"] == task.id]
            for event in events[seen:]:
                match event["event"]:
                    case "working":
                        work.interrupted = False
                    case "settled" if event["outcome"] == "completed":
                        return "completed", event["text"] or "(it gave no answer)"
                    case "settled" if event["outcome"] == "failed":
                        return "failed", _joined(event["error"], event["text"])
                    case "settled":
                        # Not the end: the user can go on in the pane.
                        work.interrupted = True
                    case "exited":
                        exited = True
            seen = len(events)
            if work.stop == "kill":
                await self._close(child)
                return "killed", "It was killed. Its saved work can be continued."
            if work.stop == "pause":
                if work.interrupted:
                    return "paused", "It was paused and keeps its work. Continue it."
                if pause_ends is None:
                    pause_ends = time.monotonic() + _PAUSE_S
                    (child.folder / "interrupt").touch()
                elif time.monotonic() > pause_ends:
                    await self._close(child)
                    text = f"It did not pause within {_PAUSE_S:.0f} s and was killed."
                    return "killed", text
            if exited:
                screen = await self._herdr.screen(child.pane) if child.pane else ""
                return "failed", _joined("Its Vibe ended.", screen[-2000:])
            if gone:
                return "failed", "Its pane was closed."
            if time.monotonic() > next_check:
                gone = child.pane is None or not await self._herdr.exists(child.pane)
                if gone:
                    continue  # One more look: it may have ended well just before.
                next_check = time.monotonic() + _PANE_CHECK_S
            await asyncio.sleep(POLL_S)

    def _end(self, child: Child, task: Task, state: State, text: str) -> None:
        task.state, task.text, task.ended_at = state, text, time.time()
        child.save()
        self._work[task.id].ended.set()
        self._show()
        self._deliver(task.batch)

    # Results of background tasks

    def _deliver(self, batch: str | None) -> None:
        """Send the model the results of an async call, once all are there."""
        if batch is None:
            return
        tasks = [task for task in self.all if task.batch == batch]
        for task in tasks:
            work = self._work.get(task.id)
            # A call of subagent_wait takes them, or comes back here when it ends.
            if not task.ended or (work is not None and work.waiters):
                return
        tasks = [task for task in tasks if not task.delivered]
        text = f"Background subagents have ended.\n\n{self.results(tasks)}"
        if tasks and self._send(text):
            self._hand_over(tasks)

    def _hand_over(self, tasks: Iterable[Task]) -> None:
        for task in tasks:
            if not task.delivered:
                task.delivered = True
                self._tasks[task.id][0].save()

    def _send(self, text: str, *, wake: bool = True) -> bool:
        try:
            self._session.send(text, wake=wake)
        except RuntimeError:
            return False  # The session closed. It gets the results when it resumes.
        return True

    # Panes

    async def _close(self, child: Child) -> None:
        """Close its pane and those of all below it.

        From the top: one that is still there would answer to the end of the one
        below it, and could start another.
        """
        if child.pane is not None:
            started = [e["pid"] for e in child.events() if e["event"] == "started"]
            is_open = await self._herdr.exists(child.pane)
            if is_open:
                await self._stop_turn(child)
            await self._herdr.close(child.pane)
            child.pane = None
            child.save()
            if is_open and started:
                await _gone(started[-1])
        # Theirs to save, not ours: only the panes are closed.
        for below in _load_children(self._folder.parent / child.session_id):
            await self._close_below(below)

    async def _close_below(self, child: Child) -> None:
        if child.pane is not None and await self._herdr.exists(child.pane):
            await self._stop_turn(child)
            await self._herdr.close(child.pane)
        for below in _load_children(self._folder.parent / child.session_id):
            await self._close_below(below)

    async def _stop_turn(self, child: Child) -> None:
        """Interrupt what runs there. Closing a pane does not end a shell command."""
        deadline = time.monotonic() + _STOP_S
        while (events := child.events()) and events[-1]["event"] == "working":
            if time.monotonic() > deadline:
                return
            (child.folder / "interrupt").touch()
            await asyncio.sleep(POLL_S)

    async def _user_works_in(self, child: Child) -> bool:
        """Whether a turn runs there that this parent did not ask for."""
        if child.pane is None or not child.tasks[-1].ended:
            return False
        events = child.events()
        working = bool(events) and events[-1]["event"] == "working"
        return working and await self._herdr.exists(child.pane)

    # Odds and ends

    def _find(self, task_id: str) -> tuple[Child, Task]:
        if task_id not in self._tasks:
            raise Refused(f"there is no {task_id} in this session")
        return self._tasks[task_id]

    def _sorted(self) -> list[tuple[Child, Task]]:
        return sorted(self._tasks.values(), key=lambda pair: _number(pair[1].id))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        job = asyncio.create_task(work)
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    def _settings(self) -> dict[str, Any]:
        """Read each time, so that a change needs no reload."""
        try:
            text = (self._data_dir / "settings.json").read_text(encoding="utf-8")
            settings = json.loads(text)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            # A pane closed by mistake is gone, one left open is not.
            return {_KEEP_PANES_OPEN: "never_close"}
        return settings if isinstance(settings, dict) else {}

    def _keep_open(self) -> str:
        value = self._settings().get(_KEEP_PANES_OPEN, "close_on_success_and_failure")
        return value if value in _CLOSES_AFTER else "never_close"


def _load_children(folder: Path) -> list[Child]:
    loaded = [Child.load(path) for path in folder.glob("*")]
    return [child for child in loaded if child is not None]


async def _gone(pid: int) -> None:
    """Wait for a process to end, for it still saves its session."""
    deadline = time.monotonic() + _EXIT_S
    with suppress(ProcessLookupError):
        while time.monotonic() < deadline:
            os.kill(pid, 0)
            await asyncio.sleep(0.05)


def _write(path: Path, text: str) -> None:
    """At once or not at all, and for the user only."""
    draft = path.with_name(f".{path.name}")
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    draft.replace(path)


def _vibe() -> str:
    """The Vibe this process belongs to, which need not be the one in PATH."""
    own = Path(sys.executable).with_name("vibe")
    return str(own) if own.exists() else shutil.which("vibe") or "vibe"


def _as_prompt(text: str) -> str:
    # Vibe would take these for a slash command and a shell command.
    return f"Task: {text}" if text.lstrip().startswith(("/", "!")) else text


def _names(settings: dict[str, Any], name: str) -> list[str]:
    value = settings.get(name)
    return [str(each) for each in value] if isinstance(value, list) else []


def _title(task: Task) -> str:
    return task.prompt.strip().splitlines()[0][:60]


def _number(task_id: str) -> int:
    return int(task_id.removeprefix("task-"))


def _joined(*parts: str | None) -> str:
    return "\n\n".join(part for part in parts if part)
