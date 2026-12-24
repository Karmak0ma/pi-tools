"""How tasks run, stop and hand over their results, without Herdr and Vibe.

``herdr_vibe.py`` has the same in real panes. Here are the cases it cannot provoke.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from subagents import parent
from subagents.agents import Agent, load_agents, project_folder
from subagents.child import _allowed
from subagents.parent import Child, Refused, Task, Team

_AGENT = Agent("explore", "Reads", "Read.")


class _Herdr:
    def __init__(self) -> None:
        self.panes: set[str] = set()
        self.scripts: list[str] = []
        self._count = 0

    async def open(self, beside: list[str], cwd: str, label: str) -> str:
        self._count += 1
        self.panes.add(pane := f"p{self._count}")
        return pane

    async def run(self, pane: str, command: str) -> None:
        self.scripts.append(Path(command.removeprefix("sh ")).read_text())

    async def exists(self, pane: str) -> bool:
        return pane in self.panes

    async def close(self, pane: str) -> None:
        self.panes.discard(pane)

    async def screen(self, pane: str) -> str:
        return ""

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
            cwd=path,
            approval_policy="ask",
            model="switched-to",
            folder_trust=lambda folder: self.trust,
            send=lambda text, wake: self.sent.append(text),
        )
        self.team = self.restarted()

    def restarted(self) -> Team:
        self.team = Team(self.session, self.herdr, self.path / "data", 0)  # type: ignore[arg-type]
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
