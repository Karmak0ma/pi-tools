"""The whole extension in real Herdr panes, against Vibe's mock model server.

Run it inside Herdr, from a Vibe checkout with Python extensions. It opens a tab of
its own and leaves the focus alone:

    cd <vibe checkout>
    uv run --no-sync pytest -c pyproject.toml --rootdir . -p no:cacheprovider -s \
        -o timeout=600 <this file>

One long story, since each start of a Vibe takes seconds. ``call <tool> <arguments>``
as a prompt makes the mock model call that tool, in the parent and in a subagent.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any
import uuid

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import write_e2e_config
from tests.e2e.mock_server import StreamingMockServer

_ROOT = Path(__file__).resolve().parents[1]
_VIBE = Path.cwd() / ".venv/bin/vibe"
_EXPLORER = "You are a read-only exploration agent"

pytestmark = pytest.mark.skipif(
    os.environ.get("HERDR_ENV") != "1", reason="needs to run inside Herdr"
)


def _content(message: Any) -> str:
    content = message.get("content") or ""
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content)
    return str(content)


def _model(index: int, payload: Any) -> list[dict[str, object]]:
    last = payload["messages"][-1]
    text = _content(last)
    if last["role"] == "user" and "call " in text:
        name, _, rest = text[text.index("call ") + 5 :].partition(" ")
        arguments, _ = json.JSONDecoder().raw_decode(rest)
        return single_tool_call_chunks(
            call_id=f"call_{index}", tool_name=name, arguments=arguments
        )
    return assistant_text_chunks(f"Answer to: {text}")


def _herdr(*arguments: str) -> Any:
    done = subprocess.run(["herdr", *arguments], capture_output=True, text=True)
    try:
        return json.loads(done.stdout)
    except ValueError:
        return done.stdout


def _until[T](look: Callable[[], T], what: str, timeout: float = 60) -> T:
    deadline = time.monotonic() + timeout
    while not (found := look()):
        assert time.monotonic() < deadline, f"timed out: {what}"
        time.sleep(0.1)
    return found


class _Story:
    def __init__(self, tmp_path: Path, server: StreamingMockServer) -> None:
        self.server = server
        self.home = tmp_path / "home"
        self.work = tmp_path / "work"
        self.work.mkdir()
        write_e2e_config(self.home, server.api_base)
        with (self.home / "config.toml").open("a") as config:
            config.write(
                '\n[[models]]\nname = "other-model"\nprovider = "mock-provider"\n'
                'alias = "other"\n'
            )
        agents = self.work / ".vibe/agents"
        agents.mkdir(parents=True)
        (agents / "critic.md").write_text(
            "---\nname: critic\ndescription: Criticizes\n---\nYou criticize.\n"
        )
        (self.home / "extensions").mkdir()
        (self.home / "extensions/subagents").symlink_to(_ROOT)
        self.data = self.home / "extension-data/subagents"
        self.data.mkdir(parents=True)
        variables = {
            "VIBE_HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "MISTRAL_API_KEY": "fake",
            "UV_NO_SYNC": "1",
            "VIBE_TEST_DISABLE_KEYRING": "1",
            "VIBE_TEST_DISABLE_AUTO_TITLE": "1",
            "VIBE_TEST_DISABLE_MODEL_PROBE": "1",
        }
        settings = {"environment": list(variables)}
        (self.data / "settings.json").write_text(json.dumps(settings))
        env = [x for k, v in variables.items() for x in ("--env", f"{k}={v}")]
        created = _herdr(
            *("tab", "create", "--no-focus", "--cwd", str(self.work)),
            *("--label", "subagents test", *env),
        )["result"]
        self.tab = created["tab"]["tab_id"]
        self.pane = created["root_pane"]["pane_id"]
        self.session = str(uuid.uuid4())

    def vibe(self, arguments: str) -> None:
        flags = "--trust --approval-policy auto-approve"
        _herdr("pane", "run", self.pane, f"{_VIBE} {flags} {arguments}")

    def say(self, text: str) -> None:
        _herdr("pane", "send-text", self.pane, text)
        time.sleep(0.5)
        _herdr("pane", "send-keys", self.pane, "enter")

    def call(self, tool: str, **arguments: Any) -> None:
        self.say(f"call subagents__{tool} {json.dumps(arguments)}")

    def crash(self) -> None:
        """Kill the parent, which gets no chance to clean up."""
        panes = _herdr("pane", "process-info", "--pane", self.pane)["result"]
        pids = [panes["process_info"]["shell_pid"]]
        for pid in pids:
            # The server is the last of the line: shell, vibe, uv, server.
            found = subprocess.run(
                ["pgrep", "-P", str(pid)], capture_output=True, text=True
            )
            pids.extend(int(each) for each in found.stdout.split())
        # From the end: with its terminal gone first, the server would close the
        # session in good order.
        for pid in reversed(pids[1:]):
            os.kill(pid, signal.SIGKILL)

    def panes(self) -> list[str]:
        found = _herdr("pane", "list")["result"]["panes"]
        ids = [pane["pane_id"] for pane in found if pane["tab_id"] == self.tab]
        return [pane for pane in ids if pane != self.pane]

    def requests(self, *texts: str) -> list[Any]:
        """The model calls whose last message has all of ``texts``."""
        return [
            request
            for request in list(self.server.requests)
            if all(text in _content(request["messages"][-1]) for text in texts)
        ]

    def asked(self, *texts: str, timeout: float = 60) -> Any:
        return _until(
            lambda: self.requests(*texts), f"a request with {texts}", timeout
        )[-1]

    def given(self, prompt: str) -> Any:
        """The first model call of a subagent for ``prompt``."""

        def look() -> Any:
            for request in list(self.server.requests):
                if _content(request["messages"][-1]).strip() == prompt:
                    return request
            return None

        return _until(look, f"a subagent with {prompt!r}")

    def children(self) -> dict[str, Any]:
        """By the first prompt of each subagent, at any level."""
        files = (self.data / "children").glob("*/*/child.json")
        found = [json.loads(path.read_text()) for path in files]
        return {child["tasks"][0]["prompt"]: child for child in found}


@pytest.fixture
def story(tmp_path: Path) -> Iterator[_Story]:
    server = StreamingMockServer(chunk_factory=_model)
    server.start()
    story = _Story(tmp_path, server)
    try:
        yield story
    finally:
        if keep := os.environ.get("KEEP_STORY"):
            for pane in [story.pane, *story.panes()]:
                print(f"--- {pane}\n", _herdr("pane", "read", pane))
            shutil.copytree(story.data, keep, dirs_exist_ok=True)
        _herdr("tab", "close", story.tab)
        server.stop()


def _sleeps(seconds: int) -> str:
    return f'call bash {{"command": "sleep {seconds}"}}'


def _sleeping(seconds: int) -> bool:
    found = subprocess.run(["pgrep", "-fx", f"sleep {seconds}"], capture_output=True)
    return found.returncode == 0


def _writes(name: str) -> str:
    return f'call write_file {{"path": "{name}", "content": "x"}}'


def _tool_names(request: Any) -> set[str]:
    return {tool["function"]["name"] for tool in request["tools"]}


@pytest.mark.timeout(600)
def test_subagents_in_panes(story: _Story) -> None:
    story.vibe(f"--model other --session-id {story.session} 'hello'")
    story.asked("hello")

    # Its Vibe would show the error in a pane and stay there, with nobody to read it.
    wrong = {"agent": "explore", "task": "say never", "model": "default"}
    story.call("subagent", tasks=[wrong])
    refusal = _content(story.asked("there is no model 'default'")["messages"][-1])
    assert "other" in refusal
    assert story.panes() == [] and story.children() == {}

    # Only its own Vibe can find this one. It ends with the error, long before the time
    # to start is up.
    broken = story.work / "broken/.vibe/config.toml"
    broken.parent.mkdir(parents=True)
    broken.write_text("active_model = [\n")
    lost = {"agent": "explore", "task": "say lost", "cwd": "broken"}
    story.call("subagent", tasks=[lost])
    ended = story.asked("task-1 [explore] failed", "Invalid configuration", timeout=40)
    assert "did not start within" not in _content(ended["messages"][-1])
    assert story.panes() == []

    # Two at once, one with a subagent of its own. The call waits for all.
    deep = {"tasks": [{"agent": "explore", "task": "say deep"}], "async": True}
    nested = f"call subagents__subagent {json.dumps(deep)}"
    story.call(
        "subagent",
        tasks=[
            {"agent": "explore", "task": _writes("one.txt")},
            {"agent": "build", "task": nested},
        ],
    )
    story.asked(
        "task-2 [explore] completed", "may not use file_system.write_file", "say deep"
    )
    explorer, builder = story.given(_writes("one.txt")), story.given(nested)
    assert _EXPLORER in _content(explorer["messages"][0])
    assert "subagents__subagent" not in _tool_names(explorer)
    assert "subagents__subagent" in _tool_names(builder)
    assert "tools.agents" not in str(explorer)
    # Not the model of config.toml, but the one the parent was switched to.
    assert explorer["model"] == "other-model"
    assert story.panes() == []

    # In the background: the result starts a turn of the idle parent. The agent is one
    # of the project, which the user trusts.
    story.call(
        "subagent", tasks=[{"agent": "critic", "task": "say two"}], **{"async": True}
    )
    story.asked("Started in the background: task-4")
    story.asked("Background subagents have ended", "Answer to: say two")
    assert "You criticize." in _content(story.given("say two")["messages"][0])

    # Steered while a tool runs, it reads that after the tool and in the same turn.
    story.call(
        "subagent", tasks=[{"agent": "explore", "task": _sleeps(12)}], **{"async": True}
    )
    story.asked("Started in the background: task-5")
    story.given(_sleeps(12))
    _until(lambda: _sleeping(12), "the command runs")
    story.call("subagent_steer", taskId="task-5", message="look left")
    story.asked("Sent to task-5")
    assert _sleeping(12), "steering does not stop the tool"
    steered = story.asked(
        "Background subagents have ended", "task-5 [explore] completed"
    )
    result = _content(steered["messages"][-1])
    assert "Answer to: [Message task-5-" in result and "look left" in result
    assert "ended before it read" not in result

    # Paused, it keeps its pane. The next request has the work before it.
    story.call(
        "subagent", tasks=[{"agent": "explore", "task": _sleeps(61)}], **{"async": True}
    )
    story.asked("Started in the background: task-6")
    story.given(_sleeps(61))
    time.sleep(1)
    story.call("subagent_cancel", ids=["task-6"])
    story.asked("Background subagents have ended", "task-6 [explore] paused")
    assert len(story.panes()) == 1
    story.say("/subagents")
    listed = f"task-6 [explore] paused · pane {story.panes()[0]}"
    # Each on a line of its own, which can wrap.
    shown = lambda: " ".join(str(_herdr("pane", "read", story.pane)).split())  # noqa: E731
    _until(lambda: f"• {listed}" in shown(), listed)
    story.call("subagent_continue", taskId="task-6", task=_writes("two.txt"))
    story.asked("task-7 [explore] completed", "may not use file_system.write_file")
    resumed = story.given(_writes("two.txt"))
    assert "sleep 61" in str(resumed["messages"])
    assert _EXPLORER in _content(resumed["messages"][0])
    assert not list(story.work.glob("*.txt"))
    assert story.panes() == []

    # Esc in the parent pauses the subagent it waits for, and that one's own.
    deep = {"tasks": [{"agent": "explore", "task": _sleeps(62)}]}
    nested = f"call subagents__subagent {json.dumps(deep)}"
    story.call("subagent", tasks=[{"agent": "build", "task": nested}])
    _until(lambda: len(story.panes()) == 2, "two panes")
    story.given(_sleeps(62))
    time.sleep(1)
    _herdr("pane", "send-keys", story.pane, "esc")
    for prompt in (nested, _sleeps(62)):
        _until(
            lambda: story.children()[prompt]["tasks"][-1]["state"] == "paused",
            f"pause of {prompt}",
            20,
        )
    story.say("what now?")
    now = story.asked("what now?")
    assert "The user interrupted the call" in str(now["messages"])
    assert "task-8 [build] paused" in str(now["messages"])
    assert len(story.panes()) == 2
    story.call("subagent_cancel", ids=["task-8"], kill=True)
    story.asked("task-8: killed")
    assert story.panes() == []

    # The user closes the pane.
    story.call("subagent", tasks=[{"agent": "explore", "task": _sleeps(63)}])
    story.given(_sleeps(63))
    _herdr("pane", "close", _until(story.panes, "a pane")[0])
    story.asked("task-9 [explore] failed", "pane was closed")

    # Closing the parent ends what runs, and what that started.
    deep = {"tasks": [{"agent": "explore", "task": _sleeps(301)}]}
    nested = f"call subagents__subagent {json.dumps(deep)}"
    story.call(
        "subagent", tasks=[{"agent": "build", "task": nested}], **{"async": True}
    )
    story.given(_sleeps(301))
    _until(lambda: _sleeping(301), "the command runs")
    story.say("/exit")
    _until(lambda: story.panes() == [], "all panes are closed", 20)
    assert not _sleeping(301)
    story.vibe(f"--resume {story.session} 'once more'")
    story.asked("Background subagents have ended", "task-10 [build] killed")

    # The parent crashes while a subagent works, and gets the result when it is back.
    story.call(
        "subagent", tasks=[{"agent": "explore", "task": _sleeps(15)}], **{"async": True}
    )
    story.asked("Started in the background: task-11")
    story.given(_sleeps(15))
    story.crash()
    time.sleep(3)
    assert story.children()[_sleeps(15)]["tasks"][0]["state"] == "running"
    story.vibe(f"--resume {story.session} 'back again'")
    story.asked("Background subagents have ended", "task-11 [explore] completed")
    _until(lambda: story.panes() == [], "the last pane is closed")

    # Closing the parent's pane gives it no time to clean up: the same as a crash.
    story.call(
        "subagent", tasks=[{"agent": "explore", "task": _sleeps(65)}], **{"async": True}
    )
    story.given(_sleeps(65))
    _herdr("pane", "close", story.pane)
    time.sleep(8)
    assert len(story.panes()) == 1
    assert story.children()[_sleeps(65)]["tasks"][0]["state"] == "running"


@pytest.mark.timeout(300)
def test_trust_never_holds_up_a_subagent(story: _Story, tmp_path: Path) -> None:
    def git(*arguments: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        command = ["git", "-C", str(repository), *identity, *arguments]
        subprocess.run(command, check=True, capture_output=True)

    repository, worktree = tmp_path / "repository", tmp_path / "worktree"
    undecided, declined = tmp_path / "undecided", tmp_path / "declined"
    for folder in (repository, undecided, declined):
        folder.mkdir()
        (folder / "AGENTS.md").write_text(f"Rules of {folder.name}.\n")
    (story.home / "trusted_folders.toml").write_text(
        f'trusted = ["{repository}"]\nuntrusted = ["{declined}"]\n'
    )
    git("init")
    git("add", ".")
    git("commit", "-m", "first")
    git("worktree", "add", str(worktree))

    story.vibe(f"--session-id {story.session} 'hello'")
    story.asked("hello")
    story.call(
        "subagent",
        tasks=[
            {"agent": "explore", "task": f"say {folder.name}", "cwd": str(folder)}
            for folder in (worktree, undecided, declined)
        ],
    )
    answer = str(story.asked("Answer to: say declined", timeout=120)["messages"][-1])
    assert "Answer to: say worktree" in answer and "Answer to: say undecided" in answer
    assert f"has not decided whether to trust {undecided}." in answer
    assert "Rules of repository." in str(story.given("say worktree"))
    assert "Rules of" not in str(story.given("say undecided"))
    assert "Rules of" not in str(story.given("say declined"))
