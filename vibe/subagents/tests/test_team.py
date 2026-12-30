"""How tasks run, stop and hand over their results, without Herdr and Vibe.

``herdr_vibe.py`` has the same in real panes. Here are the cases it cannot provoke.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
import json
from pathlib import Path
import time
import tomllib
from types import SimpleNamespace
from typing import Any

import pytest
import subagents
from subagents import parent
from subagents.agents import Agent, load_agents, project_folder, with_defaults
from subagents import child as child_side
from subagents.child import _allowed, register_child
from subagents.herdr import Herdr, HerdrError
from subagents.parent import Child, Refused, Task, Team
from vibe.extensions import Block, ToolCallEvent, ToolError, ToolInvocation

_AGENT = Agent("explore", "Reads", "Read.")


class _Herdr:
    def __init__(self) -> None:
        self.panes: set[str] = set()
        self.folders: dict[str, str] = {}
        self.scripts: list[str] = []
        self.shown = ""
        self._count = 0
        self.answers, self.runs = asyncio.Event(), asyncio.Event()
        self.answers.set()
        self.runs.set()

    async def open(self, beside: list[str], cwd: str) -> str:
        self._count += 1
        self.panes.add(pane := f"p{self._count}")
        self.folders[pane] = cwd
        # The pane is there before Herdr's answer is.
        await self.answers.wait()
        return pane

    async def name(self, pane: str, label: str) -> None:
        pass

    async def run(self, pane: str, command: str) -> None:
        await self.runs.wait()
        moves, _, runs = command.partition("; ")
        self.folders[pane] = moves.removeprefix("cd ")
        script = Path(runs.removeprefix("sh "))
        self.scripts.append(script.read_text())
        script.unlink()

    async def exists(self, pane: str) -> bool:
        return pane in self.panes

    async def panes_in(self, folder: str) -> list[str]:
        return [pane for pane in self.panes if self.folders[pane] == folder]

    async def close(self, pane: str) -> None:
        self.panes.discard(pane)

    async def screen(self, pane: str) -> str:
        return self.shown

    async def waits_for_user(self, pane: str) -> bool:
        return False


class _World:
    """A parent session, and the test in the place of its subagents."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: list[str] = []
        self.trust = "trusted"
        self.herdr = _Herdr()
        self.statuses: list[str | None] = []
        self.cards: dict[str, Any] = {}
        self.session: Any = SimpleNamespace(
            ui=SimpleNamespace(
                set_status=self.statuses.append, show_call=self.cards.__setitem__
            ),
            session_id="parent",
            shared={},
            interactive=True,
            cwd=path,
            approval_policy="ask",
            model="switched-to",
            folder_trust=lambda folder: self.trust,
            send=self.send,
        )
        self.depth = 0
        self.woken: list[bool] = []
        # Of a Vibe that tells whether a message arrived; None for an older one.
        self.taken: list[Future[None]] | None = None
        self.team = self.restarted()

    def send(self, text: str, wake: bool) -> Future[None] | None:
        self.sent.append(text)
        self.woken.append(wake)
        if self.taken is None:
            return None
        self.taken.append(taken := Future())
        return taken

    def restarted(self) -> Team:
        data = self.path / "data"
        self.team = Team(self.session, self.herdr, data, self.depth)  # type: ignore[arg-type]
        self.team.resume()
        return self.team

    def start(self, prompt: str, batch: str | None = "batch") -> Task:
        return self.team.start(_AGENT, prompt, self.path, batch)

    def child(self, task: Task) -> Child:
        return self.team._tasks[task.id][0]

    def tell(self, task: Task, event: str, **facts: Any) -> None:
        line = json.dumps({"event": event, "task": task.id, **facts})
        with (self.child(task).folder / "events.jsonl").open("a") as file:
            file.write(line + "\n")

    def settle(self, task: Task, outcome: str = "completed") -> None:
        self.tell(task, "working")
        text = f"{task.prompt} is done"
        self.tell(task, "settled", outcome=outcome, text=text, error=None)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(parent, "POLL_S", 0.005)
    monkeypatch.setattr(parent, "_PANE_CHECK_S", 0.01)
    monkeypatch.setattr(parent, "_PAUSE_S", 0.2)
    monkeypatch.setattr(parent, "_STOP_S", 0.05)

    async def make() -> _World:
        return _World(tmp_path)

    return asyncio.run(make())


async def _until(check: Callable[[], Any]) -> None:
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


def test_results_reach_the_model_once(world: _World) -> None:
    async def story() -> None:
        tasks = [world.start(f"job {number}") for number in range(5)]
        await _until(lambda: len(world.herdr.panes) == 4)
        assert tasks[4].state == "queued"

        # A call that waits for one of them takes that result out of the message.
        waiting = asyncio.create_task(world.team.wait(tasks[:1], 5))
        # One whose time runs out leaves its result to the message.
        await world.team.wait(tasks[1:2], 0.02)
        for task in tasks:
            await _until(lambda task=task: task.state == "running")
            world.settle(task)
            await _until(lambda task=task: task.ended)
        await waiting
        await _until(lambda: world.sent)

        assert len(world.sent) == 1
        assert "job 0 is done" not in world.sent[0]
        assert all(f"job {number} is done" in world.sent[0] for number in range(1, 5))
        assert world.team.undelivered == [] and world.herdr.panes == set()
        world.restarted()
        assert len(world.sent) == 1
        assert "5 subagents" in world.statuses and world.statuses[-1] is None

    asyncio.run(story())


def test_a_message_waits_for_a_call_that_is_cancelled(world: _World) -> None:
    async def story() -> None:
        first, second = world.start("one"), world.start("two")
        waiting = asyncio.create_task(world.team.wait([first, second], None))
        await _until(lambda: first.state == "running")
        world.settle(first)
        await _until(lambda: first.ended)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        assert world.sent == []
        world.settle(second)
        await _until(lambda: world.sent)
        assert "one is done" in world.sent[0] and "two is done" in world.sent[0]

    asyncio.run(story())


def test_stopping(world: _World) -> None:
    async def story() -> None:
        # Stopped by the user in its pane, it is not over. It ends when they go on.
        resumed = world.start("resumed")
        await _until(lambda: resumed.state == "running")
        world.settle(resumed, "interrupted")
        await asyncio.sleep(0.05)
        assert resumed.state == "running"
        world.settle(resumed)
        await _until(lambda: resumed.state == "completed")

        # Stopped there, it needs no order any more. A paused one keeps its pane.
        paused = world.start("paused")
        await _until(lambda: paused.state == "running")
        world.settle(paused, "interrupted")
        world.team.request_stop(paused, "pause")
        await _until(lambda: paused.state == "paused")
        assert len(world.herdr.panes) == 1
        assert not (world.child(paused).folder / "interrupt").exists()

        # One that does not obey is killed.
        deaf = world.start("deaf")
        await _until(lambda: deaf.state == "running")
        world.team.request_stop(deaf, "pause")
        await _until(lambda: deaf.state == "killed")
        assert len(world.herdr.panes) == 1

    asyncio.run(story())


def test_one_that_never_starts_fails_with_what_its_pane_shows(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parent, "_START_S", 0.1)
    # The pane is closed all the same: a slow one would work with nobody to wait for it.
    (world.path / "data").mkdir(exist_ok=True)
    settings = world.path / "data/settings.json"
    settings.write_text('{"keep_subagent_panes_open": "never_close"}')

    async def story() -> None:
        world.herdr.shown = "Failed to initialize: no such thing"
        stuck, slow = world.start("stuck"), world.start("slow")
        await _until(lambda: len(world.herdr.scripts) == 2)
        assert "export VIBE_EXIT_ON_FAILURE=1" in world.herdr.scripts[0]
        world.tell(slow, "started", pid=0)
        await _until(lambda: stuck.ended)
        assert stuck.state == "failed"
        assert "did not start" in stuck.text and "no such thing" in stuck.text
        assert world.child(stuck).pane is None
        # One that started may take as long as it wants.
        await asyncio.sleep(0.2)
        assert slow.state == "running"
        world.settle(slow)
        await _until(lambda: slow.ended)
        assert slow.state == "completed"

    asyncio.run(story())


def test_steering(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the code of the subagent at the other end, but not its Vibe."""
    monkeypatch.setattr(child_side, "POLL_S", 0.005)

    async def gone(pid: int, until: float) -> None:
        """The subagent's process is that of the test, which does not end."""

    monkeypatch.setattr(parent, "_gone", gone)
    handlers: dict[str, Any] = {}

    def on(event: str) -> Callable[[Any], Any]:
        return lambda handler: handlers.setdefault(event, handler)

    async def story() -> None:
        task = world.start("one")
        # Said in the queue already.
        assert "soon after it starts" in world.team.steer(task.id, "look left")
        await _until(lambda: task.state == "running")
        child = world.child(task)
        monkeypatch.setenv("VIBE_SUBAGENT_TASK", task.id)
        facts = json.loads((child.folder / "child.json").read_text())
        register_child(SimpleNamespace(on=on), child.folder, facts)  # type: ignore[arg-type]
        got: list[str] = []

        def send(text: str, wake: bool) -> None:
            assert not wake, "a turn of its own would come after the task's end"
            got.append(text)

        session = SimpleNamespace(session_id=child.session_id, state={}, send=send)

        async def model_call(*texts: str) -> None:
            messages = [{"index": 0, "role": "user", "text": text} for text in texts]
            event = SimpleNamespace(purpose="agent", messages=messages)
            await handlers["context"](event, session)

        await handlers["session_start"](None, session)
        await asyncio.sleep(0.03)
        assert got == [], "there is no turn to join yet"
        await model_call("one")
        await _until(lambda: got)
        assert "look left" in got[0]
        # Vibe has it, but the model does not.
        assert "1 message not read yet" in await world.team.status([task])
        await model_call("one", got[0])
        assert "not read yet" not in await world.team.status([task])

        # The same words again are another message. This one comes too late.
        assert "after the tool calls" in world.team.steer(task.id, "look left")
        await _until(lambda: len(got) == 2)
        await model_call("one", got[0])
        world.team.steer(task.id, "look right")
        await _until(lambda: len(got) == 3)
        await model_call("one", got[0], got[2])
        event = SimpleNamespace(outcome="completed", text="found it", error=None)
        await handlers["turn_settled"](event, session)
        await _until(lambda: task.ended)
        assert task.text.startswith("(It ended before it read")
        assert "found it" in task.text
        assert "look left" in task.text and "look right" not in task.text
        assert not list((child.folder / "messages").iterdir())
        await handlers["session_end"](None, session)

        with pytest.raises(Refused, match="already completed; use subagent_continue"):
            world.team.steer(task.id, "more")
        with pytest.raises(Refused, match="there is no task-9"):
            world.team.steer("task-9", "more")

    asyncio.run(story())


def test_steering_one_that_is_stopped(world: _World) -> None:
    async def story() -> None:
        task = world.start("one")
        await _until(lambda: task.state == "running")
        world.settle(task, "interrupted")
        await _until(lambda: world.team._work[task.id].interrupted)
        assert "if the user" in world.team.steer(task.id, "look left")
        world.team.request_stop(task, "pause")
        with pytest.raises(Refused, match="being stopped"):
            world.team.steer(task.id, "look right")
        await _until(lambda: task.ended)
        assert "look left" in task.text and "It was paused" in task.text

        # Closing the session takes messages back as well.
        other = world.start("two")
        await _until(lambda: other.state == "running")
        world.team.steer(other.id, "look up")
        await world.team.kill_all()
        assert "look up" in other.text and "session closed" in other.text

    asyncio.run(story())


def test_what_cannot_be_continued(world: _World) -> None:
    async def story() -> None:
        async def refused(task: Task) -> str:
            with pytest.raises(Refused) as caught:
                await world.team.follow_up(task.id, "more", None)
            return str(caught.value)

        first = world.start("first")
        assert "is still" in await refused(first)
        await _until(lambda: first.state == "running")
        world.settle(first, "interrupted")
        world.team.request_stop(first, "pause")
        await _until(lambda: first.ended)
        # The user goes on in the pane of a paused one.
        world.tell(first, "working")
        assert "the user is working" in await refused(first)
        world.settle(first)
        second = await world.team.follow_up(first.id, "more", None)
        await _until(lambda: second.state == "running")
        world.settle(second)
        await _until(lambda: second.ended)
        assert "use its latest task, task-2" in await refused(first)

        lost = world.start("lost")
        await _until(lambda: world.herdr.panes)
        world.herdr.panes.clear()
        await _until(lambda: lost.state == "failed")
        assert "never started" in await refused(lost)

    asyncio.run(story())


def test_a_subagent_gets_the_parents_trust_and_model(world: _World) -> None:
    async def story() -> None:
        world.start("first")
        await _until(lambda: len(world.herdr.scripts) == 1)
        # Without a yes from the user, the subagent must not turn it into one. It must
        # not ask either: in a pane nobody looks at that holds up the parent for ever.
        world.trust = "undecided"
        world.start("second")
        await _until(lambda: len(world.herdr.scripts) == 2)
        first, second = world.herdr.scripts
        assert " --trust " in first and " --trust " not in second
        assert "VIBE_NO_TRUST_PROMPT=1" in second
        assert "--model=switched-to" in first

    asyncio.run(story())


@pytest.mark.parametrize(
    ("settings", "kept"),
    [
        ('{"keep_subagent_panes_open": "close_on_success"}', {"failed"}),
        # A typo must not close a pane.
        ('{"keep_subagent_panes_open": "never"}', {"completed", "failed"}),
        ("not JSON", {"completed", "failed"}),
    ],
)
def test_which_panes_stay(world: _World, settings: str, kept: set[str]) -> None:
    async def story() -> None:
        tasks = {outcome: world.start(outcome) for outcome in ("completed", "failed")}
        (world.path / "data/settings.json").write_text(settings)
        for outcome, task in tasks.items():
            await _until(lambda task=task: task.state == "running")
            world.settle(task, outcome)
            await _until(lambda task=task: task.ended)
        assert {o for o, task in tasks.items() if world.child(task).pane} == kept

    asyncio.run(story())


def test_agent_files(tmp_path: Path) -> None:
    (tmp_path / "explore.md").write_text(
        "---\nname: explore\ndescription: Mine\nthinking: off\nsubagents: true\n"
        "tools: [read_file, 'web_*']\ndisabled_tools: [bash]\n---\n\nLook around.\n\n---\nAnd up.\n"
    )
    (tmp_path / "wrong.md").write_text(
        "---\nname: wrong\ndescription: x\ncolour: red\n---\nHi\n"
    )

    agents, problems = load_agents(tmp_path)

    assert agents["explore"] == Agent(
        name="explore",
        description="Mine",
        instructions="Look around.\n\n---\nAnd up.",
        thinking="off",
        subagents=True,
        tools=("read_file", "web_*"),
        disabled_tools=("bash",),
    )
    assert sorted(agents) == ["build", "explore"]
    assert problems == ["subagents: wrong.md is left out: unknown setting colour"]


def test_a_projects_agents_come_last(tmp_path: Path) -> None:
    own, project = tmp_path / "own", tmp_path / "project"
    (project / ".vibe/agents").mkdir(parents=True)
    (project / "deep/down").mkdir(parents=True)
    own.mkdir()
    for folder in (own, project / ".vibe/agents"):
        text = f"---\nname: critic\ndescription: {folder.name}\n---\nHi\n"
        (folder / "critic.md").write_text(text)

    found = project_folder(project / "deep/down")

    assert found == project and project_folder(own) is None
    agents, problems = load_agents(own, found / ".vibe/agents")
    assert agents["critic"].description == "agents" and problems == []


def test_explore_replaces_the_prompt_of_vibe(world: _World) -> None:
    # As in Vibe's home, where the data of an extension is two folders down.
    home = world.path / "home"
    (home / "extension-data").mkdir(parents=True)
    data = home / "extension-data/subagents"
    agents, _ = load_agents()

    async def scenario() -> tuple[Child, Child]:
        team = Team(world.session, world.herdr, data, 0)  # type: ignore[arg-type]
        tasks = [
            team.start(agents[name], "go", world.path, "batch")
            for name in ("explore", "build")
        ]
        explore, build = (team._tasks[task.id][0] for task in tasks)
        await _until(lambda: len(world.herdr.scripts) == 2)
        await team.stop()
        return explore, build

    explore, build = asyncio.run(scenario())
    # It must not get the text a second time, after Vibe's prompt.
    assert "--agent=subagent-explore" in explore.first_options
    assert explore.instructions == ""
    prompt = (home / "prompts/subagent-explore.md").read_text()
    assert prompt.strip() == agents["explore"].instructions
    profile = tomllib.loads((home / "agents/subagent-explore.toml").read_text())
    assert profile["system_prompt_id"] == "subagent-explore"
    assert build.instructions == agents["build"].instructions
    assert not any(option.startswith("--agent") for option in build.first_options)


def test_defaults_of_the_built_in_agents(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    built_in, _ = load_agents()
    assert with_defaults(built_in, settings) == built_in
    settings.write_text(
        '{"default_agents": {"explore": {"model": "small", "thinking": "low"},'
        ' "build": {"model": "large"}}}'
    )

    agents = with_defaults(built_in, settings)

    assert (agents["explore"].model, agents["explore"].thinking) == ("small", "low")
    assert (agents["build"].model, agents["build"].thinking) == ("large", None)
    assert agents["build"].subagents and agents["explore"].tools
    # A file of that name takes the place of the agent and of its defaults.
    (tmp_path / "build.md").write_text("---\nname: build\ndescription: x\n---\nHi\n")
    assert with_defaults(load_agents(tmp_path)[0], settings)["build"].model is None


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ("not JSON", "cannot be read"),
        ('{"default_agents": []}', "must be an object"),
        ('{"default_agents": {"biuld": {}}}', "no built-in agent biuld"),
        ('{"default_agents": {"build": {"modell": "x"}}}', "only model and thinking"),
        ('{"default_agents": {"build": {"model": ""}}}', "model must be a text"),
    ],
)
def test_a_wrong_default_is_told(tmp_path: Path, settings: str, problem: str) -> None:
    (tmp_path / "settings.json").write_text(settings)
    with pytest.raises(ValueError, match=problem):
        with_defaults(load_agents()[0], tmp_path / "settings.json")


@pytest.mark.parametrize(
    ("asked", "options"),
    [
        ({}, ("--model=large", "--thinking=low")),
        ({"model": "other", "thinking": "high"}, ("--model=other", "--thinking=high")),
    ],
)
def test_the_tool_starts_with_the_default(
    world: _World, monkeypatch: pytest.MonkeyPatch, asked: dict[str, str], options: Any
) -> None:
    started, told = _start_builds(world, monkeypatch, [asked], ["large", "other"])
    assert "enough" in told
    assert (
        f"--model={started[0].model}",
        f"--thinking={started[0].thinking}",
    ) == options


@pytest.mark.parametrize(
    ("asked", "models", "problem"),
    [
        (
            {"model": "default"},
            ["small", "large"],
            "no model 'default'; leave model out for the default, or use one of:"
            " large, small",
        ),
        (
            {},
            ["small"],
            "agent build is set to the model 'large', which does not exist",
        ),
    ],
)
def test_an_unknown_model_is_refused_before_anything_starts(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    asked: dict[str, str],
    models: list[str],
    problem: str,
) -> None:
    good = {"model": "small"}
    started, told = _start_builds(world, monkeypatch, [good, asked], models)
    assert problem in told and started == []


def test_a_vibe_that_lists_no_models_starts_any(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, _ = _start_builds(world, monkeypatch, [{"model": "any"}], None)
    assert started[0].model == "any"


def _start_builds(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    asked: list[dict[str, str]],
    models: list[str] | None,
) -> tuple[list[Agent], str]:
    """Call the tool for a build with each of ``asked``, in a Vibe with ``models``.

    Returns the first agent that started, if any, and the error of the call.
    """
    tools: dict[str, Any] = {}
    vibe: Any = SimpleNamespace(
        data_dir=world.path / "data",
        on=lambda event: lambda handler: handler,
        register_tool=lambda tool: tools.setdefault(tool.name, tool),
        register_command=lambda command: None,
    )
    monkeypatch.delenv("VIBE_SUBAGENT_DIR", raising=False)
    monkeypatch.delenv("VIBE_SUBAGENT_DEPTH", raising=False)
    monkeypatch.setattr(Herdr, "around", lambda: world.herdr)
    subagents.extension(vibe)
    (world.path / "data").mkdir(exist_ok=True)
    # Written after the start: a change needs no reload.
    (world.path / "data/settings.json").write_text(
        '{"default_agents": {"build": {"model": "large", "thinking": "low"}}}'
    )
    started: list[Agent] = []

    def start(agent: Agent, *_: Any) -> None:
        started.append(agent)
        raise Refused("enough")

    team: Any = SimpleNamespace(wakes=False, start=start)
    session: Any = SimpleNamespace(
        state={"team": team}, cwd=world.path, folder_trust=lambda folder: "trusted"
    )
    if models is not None:
        session.models = [SimpleNamespace(alias=alias) for alias in models]
    tasks = [{"agent": "build", "task": "go", **each} for each in asked]
    with pytest.raises(ToolError) as refused:
        asyncio.run(
            tools["subagent"].run(ToolInvocation("call", {"tasks": tasks}), session)
        )
    return started, str(refused.value)


def test_a_list_of_tools_allows_only_those() -> None:
    tools = ["bash", "web_*"]
    allowed = ("file_system.bash", "web.web_fetch", "self.wait", "run_typescript")
    refused = ("file_system.edit", "extensions.subagents__subagent_wait", "mcp.x.bash2")

    assert all(_allowed(name, tools) for name in allowed)
    assert not any(_allowed(name, tools) for name in refused)


def test_a_card_follows_its_tasks_over_a_restart(world: _World) -> None:
    def shown() -> str:
        card = world.cards["call"]
        texts = [card.title, *(row.text for row in card.rows)]
        spans = [text if isinstance(text, list) else [text] for text in texts]
        lines = ["".join(getattr(s, "text", s) for s in line) for line in spans]
        return "\n".join(lines)

    async def story() -> None:
        task = world.start("Look at it")
        world.team.show_as_card("call", [task])
        await asyncio.sleep(0.05)
        assert "1 running" in shown() and "starting" in shown()

        facts = {"task": task.id, "calls": 2, "doing": "bash ls", "context_tokens": 5}
        facts |= {"context_window": 10, "input_tokens": 1500, "output_tokens": 20}
        (world.child(task).folder / "progress.json").write_text(json.dumps(facts))
        # A new process has nobody that made the call, but the tasks know it.
        await world.team.stop()
        world.cards.clear()
        world.restarted()
        await asyncio.sleep(0.05)
        assert "bash ls" in shown() and "50%" in shown()

        await world.team.kill_all()
        assert "1 killed" in shown()

    asyncio.run(story())


def _text(row: Any) -> str:
    spans = getattr(row, "text", row)
    spans = spans if isinstance(spans, list) else [spans]
    return "".join(getattr(span, "text", span) for span in spans)


def test_the_other_tools_have_cards(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools: dict[str, Any] = {}
    vibe: Any = SimpleNamespace(
        data_dir=world.path / "data",
        on=lambda event: lambda handler: handler,
        register_tool=lambda tool: tools.setdefault(tool.name, tool),
        register_command=lambda command: None,
    )
    monkeypatch.delenv("VIBE_SUBAGENT_DIR", raising=False)
    monkeypatch.delenv("VIBE_SUBAGENT_DEPTH", raising=False)
    monkeypatch.setattr(Herdr, "around", lambda: world.herdr)
    monkeypatch.setattr(parent, "_REDRAW_S", 0.01)
    subagents.extension(vibe)
    world.session.state = {"team": world.team}

    async def call(name: str, **arguments: Any) -> str:
        return await tools[name].run(ToolInvocation(name, arguments), world.session)

    def shown(name: str) -> str:
        card = world.cards[name]
        return "\n".join([_text(card.title), *map(_text, card.rows)])

    async def story() -> None:
        answer = await call("subagent_wait")
        assert answer == "No background results are due."
        assert shown("subagent_wait") == "[subagent] no background results are due"
        assert world.cards["subagent_wait"].background == "surface"

        done, busy = world.start("one"), world.start("two")
        await _until(lambda: busy.state == "running" and done.state == "running")
        await call("subagent_wait", timeoutSeconds=0.05)
        assert "wait for 2 subagents · 2 running" in shown("subagent_wait")
        world.settle(done)
        await _until(lambda: done.ended)

        long = "look left\n" + "x" * 400
        await call("subagent_steer", taskId=busy.id, message=long)
        steer = world.cards["subagent_steer"]
        assert "message to 1 subagent · 1 running" in shown("subagent_steer")
        assert "→ look left xxx" in shown("subagent_steer")
        assert "after the tool calls" in shown("subagent_steer")
        assert long not in shown("subagent_steer")
        assert long in [_text(row) for row in steer.expanded]

        world.tell(busy, "working")
        answer = await call("subagent_cancel", ids=[done.id, busy.id])
        assert answer == f"{done.id}: already completed\n{busy.id}: pause requested"
        await _until(lambda: "subagent_cancel" in world.cards)
        assert "pause 2 subagents · 1 running · 1 done" in shown("subagent_cancel")
        assert shown("subagent_cancel").count("! already completed") == 1
        # It goes on after the call, until the subagent has stopped.
        await _until(lambda: busy.ended)
        await _until(lambda: "running" not in shown("subagent_cancel"))
        assert " STOP " in shown("subagent_cancel")

    asyncio.run(story())


def test_the_status_has_a_card_of_that_moment(world: _World) -> None:
    async def story() -> None:
        done = world.start("one\nin detail")
        busy = world.start("two")
        await _until(lambda: busy.state == "running")
        world.settle(done)
        await _until(lambda: done.ended)
        world.team.steer(busy.id, "look left")

        answer = await world.team.status([done, busy], call_id="call")
        assert answer == await world.team.status([done, busy])
        card = world.cards["call"]
        assert card.background == "surface"
        title = "".join(getattr(span, "text", span) for span in card.title)
        assert title == "[subagent] status of 2 subagents · 1 running · 1 done"
        rows = [_text(row) for row in card.rows]
        assert " DONE " in rows[0] and "result not delivered yet" in rows[1]
        assert " RUN " in rows[2] and "1 message not read yet" in rows[-1]
        expanded = [_text(row) for row in card.expanded]
        assert any(row.strip() == "one" for row in expanded)
        assert not any("in detail" in row for row in expanded)

        # What happens later is not what the call told.
        world.settle(busy)
        await _until(lambda: busy.ended)
        assert world.cards["call"] is card

        await world.team.status([], call_id="none")
        assert world.cards["none"].rows == []

    asyncio.run(story())


def test_an_answer_outlives_a_pane_that_does_not_close(world: _World) -> None:
    async def fails(pane: str) -> None:
        raise HerdrError("timeout", "herdr did not answer")

    async def story() -> None:
        task = world.start("one")
        await _until(lambda: task.state == "running")
        world.herdr.close = fails  # type: ignore[method-assign]
        world.settle(task)
        await _until(lambda: task.ended)
        assert task.state == "completed" and "one is done" in task.text
        assert "may still be open: herdr did not answer" in task.text
        # Not forgotten: a follow-up or a kill tries again.
        assert world.child(task).pane == "p1"

    asyncio.run(story())


def _crash(team: Team) -> None:
    """The process is gone: nothing of it runs on, and it cleaned up nothing."""
    for job in team._jobs:
        job.cancel()


def test_a_call_that_waited_gets_its_result_after_a_crash(world: _World) -> None:
    async def story() -> None:
        ended, running = world.start("one", None), world.start("two", None)
        killed = world.start("three", None)
        world.team.show_as_card("call", [ended, running])
        await _until(lambda: len(world.herdr.scripts) == 3)
        world.settle(ended)
        await _until(lambda: ended.ended)
        world.tell(killed, "working")
        world.team.request_stop(killed, "kill")
        await _until(lambda: killed.ended)
        assert world.sent == []
        _crash(world.team)

        world.restarted()
        [running] = world.team.find([running.id])
        await asyncio.sleep(0.05)
        assert world.sent == []
        world.settle(running)
        await _until(lambda: world.sent)
        assert "one is done" in world.sent[0] and "two is done" in world.sent[0]
        _crash(world.team)
        world.restarted()
        await asyncio.sleep(0.05)
        # In one message, once, and without what older versions left as killed.
        assert len(world.sent) == 1 and world.woken == [True]
        assert "three" not in world.sent[0]

    asyncio.run(story())


def test_a_reload_ends_the_wait_and_the_message_brings_the_result(
    world: _World,
) -> None:
    async def story() -> None:
        old, task = world.team, world.start("one", None)
        call = asyncio.create_task(old.wait([task], None))
        await _until(lambda: world.herdr.scripts)
        await old.stop()
        answer = await asyncio.wait_for(call, 1)
        assert "reloaded" in answer and "will arrive by themselves" in answer
        assert "task-1" in answer
        # What is still under way with the old version must not touch the files.
        old.pause_abandoned([task])
        with pytest.raises(Refused):
            old.start(_AGENT, "late", world.path, None)

        world.restarted()
        world.settle(task)
        await _until(lambda: world.sent)
        assert "one is done" in world.sent[0]
        assert world.team.undelivered == []
        world.restarted()
        await asyncio.sleep(0.05)
        assert len(world.sent) == 1 and len(world.herdr.scripts) == 1

    asyncio.run(story())


def test_a_result_that_a_reload_overtook_is_not_lost(world: _World) -> None:
    async def story() -> None:
        old, task = world.team, world.start("one", None)
        call = asyncio.create_task(old.wait([task], None))
        await _until(lambda: world.herdr.scripts)
        world.settle(task)
        # It has ended, and the call did not get to run before the reload.
        old._end(world.child(task), task, "completed", "one is done")
        await old.stop()
        assert "one is done" not in await asyncio.wait_for(call, 1)
        world.restarted()
        await asyncio.sleep(0.05)
        assert len(world.sent) == 1 and "one is done" in world.sent[0]

    asyncio.run(story())


@pytest.mark.parametrize(("depth", "interactive"), [(1, True), (0, False)])
def test_a_session_that_cannot_be_woken_waits_again_after_a_reload(
    world: _World, depth: int, interactive: bool
) -> None:
    async def story() -> None:
        world.depth, world.session.interactive = depth, interactive
        world.restarted()
        task = world.start("one", None)
        call = asyncio.create_task(world.team.wait([task], None))
        await _until(lambda: world.herdr.scripts)
        await world.team.stop()
        assert "Call subagent_wait" in await asyncio.wait_for(call, 1)

        world.restarted()
        [task] = world.team.find([task.id])
        world.settle(task)
        await _until(lambda: task.ended)
        # No message: with the answer of subagent_wait it would come twice.
        assert world.sent == [] and world.team.undelivered == [task]
        assert "one is done" in await world.team.wait([task], 5)
        world.restarted()
        assert world.sent == [] and world.team.undelivered == []

        # After a crash nobody was told to wait. The message must not start a turn,
        # whose end would count as the answer of this session.
        lost = world.start("two", None)
        await _until(lambda: len(world.herdr.scripts) == 2)
        _crash(world.team)
        world.restarted()
        world.settle(lost)
        await _until(lambda: world.sent)
        assert "two is done" in world.sent[0] and world.woken == [False]

    asyncio.run(story())


def test_what_the_closed_session_killed_is_told_once(world: _World) -> None:
    async def story() -> None:
        task = world.start("one", None)
        call = asyncio.create_task(world.team.wait([task], None))
        await _until(lambda: world.herdr.scripts)
        await world.team.kill_all()
        answer = await asyncio.wait_for(call, 1)
        assert "session closed" in answer and "was killed" not in answer
        assert world.herdr.panes == set() and world.sent == []
        for _ in range(2):
            world.restarted()
            await asyncio.sleep(0.02)
        assert len(world.sent) == 1 and "task-1 [explore] killed" in world.sent[0]

    asyncio.run(story())


@pytest.mark.parametrize("held", ["answers", "runs"])
def test_a_stop_while_a_pane_opens(world: _World, held: str) -> None:
    async def story() -> None:
        getattr(world.herdr, held).clear()
        task = world.start("one")
        await _until(lambda: world.herdr.panes)
        await asyncio.sleep(0.02)
        stopping = asyncio.create_task(world.team.stop())
        await asyncio.sleep(0.02)
        getattr(world.herdr, held).set()
        await stopping
        assert world.herdr.scripts == []

        # The new version knows the pane, closes it and begins again.
        world.restarted()
        assert world.child(task).pane == "p1"
        await _until(lambda: world.herdr.scripts)
        assert world.herdr.panes == {"p2"}
        world.settle(task)
        await _until(lambda: world.sent)
        assert "one is done" in world.sent[0]

    asyncio.run(story())


def test_a_result_counts_once_vibe_took_it(world: _World) -> None:
    async def story() -> None:
        world.taken = []
        task = world.start("one")
        await _until(lambda: world.herdr.scripts)
        world.settle(task)
        await _until(lambda: world.taken)
        # On its way, for example until a compaction ends. Neither a call of
        # subagent_wait nor the version after a reload may give it a second time.
        assert not task.delivered and world.team.undelivered == []
        await world.team.stop()
        world.restarted()
        [task] = world.team.find([task.id])
        assert len(world.sent) == 1 and world.team.undelivered == []

        # The session closes first. Its next process sends it again.
        await world.team.kill_all()
        world.taken[0].set_exception(RuntimeError("closed"))
        assert not task.delivered
        world.session.shared = {}
        world.restarted()
        assert len(world.sent) == 2 and "one is done" in world.sent[1]
        world.taken[1].set_result(None)
        world.session.shared = {}
        world.restarted()
        assert len(world.sent) == 2
        assert all(each.delivered for each in world.team.all)

    asyncio.run(story())


def test_the_model_learns_what_an_interrupted_call_started(world: _World) -> None:
    async def story() -> None:
        world.taken = []
        task = world.start("one", None)
        await _until(lambda: task.state == "running")
        world.team.pause_abandoned([task])
        world.settle(task, "interrupted")
        await _until(lambda: world.sent)
        assert "The user interrupted the call" in world.sent[0]
        assert "task-1 [explore] paused" in world.sent[0] and world.woken == [False]
        assert not task.delivered
        world.taken[0].set_result(None)
        assert task.delivered

    asyncio.run(story())


def test_a_message_taken_during_a_reload_is_not_sent_again(world: _World) -> None:
    async def story() -> None:
        world.taken = []
        task = world.start("one")
        await _until(lambda: world.herdr.scripts)
        world.settle(task)
        await _until(lambda: world.taken)
        await world.team.stop()
        world.taken[0].set_result(None)
        world.restarted()
        assert len(world.sent) == 1 and world.team.all[0].delivered

    asyncio.run(story())


def test_a_pane_that_a_crash_left_without_its_id_is_closed(world: _World) -> None:
    async def story() -> None:
        world.herdr.answers.clear()
        task = world.start("one")
        await _until(lambda: world.herdr.panes)
        # Gone before Herdr's answer came. A real crash also ends the split.
        for job in asyncio.all_tasks() - {asyncio.current_task()}:
            job.cancel()
        await asyncio.sleep(0.01)
        assert world.child(task).pane is None and world.herdr.panes == {"p1"}

        world.herdr.answers.set()
        world.restarted()
        await _until(lambda: world.herdr.scripts)
        assert world.herdr.panes == {"p2"}
        # It moved on to the project, and does not pass for a lost one.
        assert world.herdr.folders["p2"] == str(world.path)

    asyncio.run(story())


def test_a_continued_task_that_never_started_is_opened_again(world: _World) -> None:
    async def story() -> None:
        first = world.start("first")
        await _until(lambda: world.herdr.scripts)
        world.settle(first, "interrupted")
        world.team.request_stop(first, "pause")
        await _until(lambda: first.ended)
        # The old pane is still there when Vibe crashes, and must not pass for the
        # pane of the new task.
        closing = asyncio.Event()

        async def hangs(pane: str) -> None:
            closing.set()
            await asyncio.Event().wait()

        close = world.herdr.close
        world.herdr.close = hangs  # type: ignore[method-assign]
        second = await world.team.follow_up(first.id, "second", "batch")
        await closing.wait()
        _crash(world.team)
        world.herdr.close = close  # type: ignore[method-assign]
        world.restarted()
        [second] = world.team.find([second.id])
        assert second.state == "running"
        await _until(lambda: len(world.herdr.scripts) == 2)
        world.settle(second)
        await _until(lambda: second.state == "completed")

    asyncio.run(story())


def test_results_wait_for_the_whole_answer(world: _World) -> None:
    async def story() -> None:
        ended, slow = world.start("one", "a"), world.start("two", "b")
        await _until(lambda: len(world.herdr.scripts) == 2)
        asked = asyncio.Event()

        async def hangs(pane: str) -> bool:
            asked.set()
            await asyncio.Event().wait()
            return False

        waits_for_user = world.herdr.waits_for_user
        world.herdr.waits_for_user = hangs  # type: ignore[method-assign]
        call = asyncio.create_task(world.team.wait([ended, slow], 0.1))
        world.settle(ended)
        await asked.wait()
        # The user presses Esc now.
        assert ended.ended and not ended.delivered
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert len(world.sent) == 1 and "one is done" in world.sent[0]

        world.herdr.waits_for_user = waits_for_user  # type: ignore[method-assign]
        answer = await world.team.wait([ended, slow], 0.02)
        assert "one is done" in answer and "Still at work after 0 s:" in answer

    asyncio.run(story())


def _limit(world: _World, facts: dict[str, Any], tool: str) -> Any:
    """What a subagent with this ``child.json`` answers to a call of ``tool``."""
    handlers: dict[str, Any] = {}

    def on(event: str) -> Callable[[Any], Any]:
        return lambda handler: handlers.setdefault(event, handler)

    register_child(SimpleNamespace(on=on), world.path, facts)  # type: ignore[arg-type]
    event = ToolCallEvent(name=tool, call_id="call", arguments={})
    session = SimpleNamespace(session_id="another", state={})
    return asyncio.run(handlers["tool_call"](event, session))


def test_limits_hold_for_all_below(world: _World) -> None:
    build = load_agents()[0]["build"]

    def below(team: Team, agent: Agent) -> dict[str, Any]:
        async def start() -> dict[str, Any]:
            task = team.start(agent, "go", world.path, None)
            return json.loads(
                (team._tasks[task.id][0].folder / "child.json").read_text()
            )

        return asyncio.run(start())

    def team_in(facts: dict[str, Any], depth: int) -> Team:
        world.session.session_id = facts["session_id"]
        return Team(world.session, world.herdr, world.path / "data", depth, facts)  # type: ignore[arg-type]

    reader = Agent(
        *("reader", "Reads", "Read."),
        subagents=True,
        tools=("read_file", "bash", "subagents__*"),
        disabled_tools=("todo",),
    )
    first = below(world.team, reader)
    assert "outer_tools" not in first
    builder = below(team_in(first, 1), build)
    assert builder["options"] == ["--disabled-tools=todo"]
    writer = Agent(
        *("writer", "Writes", "Write."),
        tools=("read_file", "write_file"),
        disabled_tools=("todo", "grep"),
    )
    last = below(team_in(builder, 2), writer)
    assert last["options"] == ["--disabled-tools=todo", "--disabled-tools=grep"]

    allowed = {
        (name, tool): _limit(world, facts, f"file_system.{tool}") is None
        for name, facts in {"reader": first, "build": builder, "writer": last}.items()
        for tool in ("read_file", "bash", "write_file")
    }
    assert allowed == {
        ("reader", "read_file"): True,
        ("reader", "bash"): True,
        ("reader", "write_file"): False,
        # It has no list of its own.
        ("build", "read_file"): True,
        ("build", "bash"): True,
        ("build", "write_file"): False,
        # Every list must allow the call.
        ("writer", "read_file"): True,
        ("writer", "bash"): False,
        ("writer", "write_file"): False,
    }
    refused = _limit(world, last, "file_system.write_file")
    assert isinstance(refused, Block) and "only: read_file, bash" in refused.reason


def test_a_continued_subagent_gets_the_limits_too(world: _World) -> None:
    async def story() -> None:
        # As an older version saved it: without what its parent may not do.
        task = world.start("first")
        await _until(lambda: world.herdr.scripts)
        world.settle(task)
        await _until(lambda: task.ended)
        own = {"options": ["--disabled-tools=bash"], "tools": ["read_file"]}
        data = world.path / "data"
        team = Team(world.session, world.herdr, data, 1, own)  # type: ignore[arg-type]
        again = await team.follow_up(task.id, "second", None)
        child = Child.load(team._tasks[again.id][0].folder)
        assert child is not None
        assert child.options == ["--disabled-tools=bash"]
        assert child.outer_tools == [["read_file"]]
        await team.stop()

    asyncio.run(story())


def test_closing_the_session_closes_all_panes_before_it_waits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []
    waited: list[tuple[int, list[str], float]] = []
    closing = [0, 0]

    async def close(pane: str) -> None:
        closing[0] += 1
        closing[1] = max(closing)
        await asyncio.sleep(0.02)
        closing[0] -= 1
        closed.append(pane)
        world.herdr.panes.discard(pane)

    async def gone(pid: int, until: float) -> None:
        waited.append((pid, list(closed), until - time.monotonic()))
        if pid == 1:
            # On its way out it starts one more.
            add("late", world.child(world.team.all[0]).session_id, 9)

    def add(name: str, above: str, pid: int) -> None:
        folder = world.path / "data/children" / above / name
        folder.mkdir(parents=True)
        facts = [name, "build", "", True, [], [], None, "ask", True, str(world.path)]
        Child(folder, *facts, pane=name).save()  # type: ignore[arg-type]
        event = {"event": "started", "task": "task-1", "pid": pid}
        (folder / "events.jsonl").write_text(json.dumps(event) + "\n")
        world.herdr.panes.add(name)

    async def story() -> None:
        tasks = [world.start("one"), world.start("two")]
        await _until(lambda: len(world.herdr.scripts) == 2)
        for number, task in enumerate(tasks, 1):
            world.tell(task, "started", pid=number)
            top = world.child(task).session_id
            add(f"middle{number}", top, 10 + number)
            add(f"low{number}", f"middle{number}", 20 + number)
        world.herdr.close = close  # type: ignore[method-assign]
        monkeypatch.setattr(parent, "_gone", gone)
        await world.team.kill_all()

    asyncio.run(story())
    levels = [set(closed[start : start + 2]) for start in (0, 2, 4)]
    assert levels == [{"p1", "p2"}, {"middle1", "middle2"}, {"low1", "low2"}]
    assert closing[1] == 2, "those of one level close together"
    assert sorted(pid for pid, _, _ in waited) == [1, 2, 11, 12, 21, 22]
    assert all(before == closed[:6] for _, before, _ in waited)
    # Vibe gives all of it 15 s.
    assert all(left <= 12 for _, _, left in waited)
    assert closed[6:] == ["late"]


def test_a_pane_that_does_not_close_does_not_keep_the_others_open(
    world: _World,
) -> None:
    async def story() -> None:
        tasks = [world.start("one"), world.start("two")]
        await _until(lambda: len(world.herdr.scripts) == 2)
        close = world.herdr.close

        async def fails(pane: str) -> None:
            if pane == "p1":
                raise HerdrError("timeout", "herdr did not answer")
            await close(pane)

        world.herdr.close = fails  # type: ignore[method-assign]
        await world.team.kill_all()
        assert world.herdr.panes == {"p1"}
        assert [world.child(task).pane for task in tasks] == ["p1", None]

    asyncio.run(story())


def test_the_tools_say_when_the_extension_did_not_start(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools: dict[str, Any] = {}
    commands: dict[str, Any] = {}
    vibe: Any = SimpleNamespace(
        data_dir=world.path / "none",
        on=lambda event: lambda handler: handler,
        register_tool=lambda tool: tools.setdefault(tool.name, tool),
        register_command=lambda command: commands.setdefault(command.name, command),
    )
    monkeypatch.delenv("VIBE_SUBAGENT_DIR", raising=False)
    monkeypatch.delenv("VIBE_SUBAGENT_DEPTH", raising=False)
    monkeypatch.setattr(Herdr, "around", lambda: world.herdr)
    subagents.extension(vibe)
    session: Any = SimpleNamespace(
        state={}, cwd=world.path, folder_trust=lambda folder: "untrusted"
    )
    arguments = {
        "subagent": {"tasks": [{"agent": "explore", "task": "go"}]},
        "subagent_continue": {"taskId": "task-1", "task": "go"},
        "subagent_steer": {"taskId": "task-1", "message": "go"},
    }
    assert len(tools) == 6
    for name, tool in tools.items():
        call = ToolInvocation("call", arguments.get(name, {}))
        with pytest.raises(ToolError, match="did not start"):
            asyncio.run(tool.run(call, session))
    shown = asyncio.run(commands["subagents"].run("", session))
    assert "did not start" in shown.text
