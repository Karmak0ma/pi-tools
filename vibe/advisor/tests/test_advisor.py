"""What the advisor reads, who is asked, and when nobody is."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from advisor import _change, _save, extension
from advisor.conversation import Conversation
from advisor.prompts import SYSTEM, request
from advisor.settings import Settings
from vibe.extensions import (
    Card,
    ContextEvent,
    ExtensionAPI,
    Model,
    ModelError,
    Reply,
    ToolError,
    ToolInvocation,
    ToolResultEvent,
)

_MODELS = [
    Model("mistral-large", "Mistral Large", "mistral", ("off", "high"), "high"),
    Model("claude-code/opus", "Opus", "claude-code", ("low", "high"), "high"),
    Model("chatgpt/sol", "Sol", "chatgpt", ("medium",), "medium"),
]


def _user(text: str, **more: Any) -> dict[str, Any]:
    return {"role": "user", "text": text, **more}


def _says(text: str) -> dict[str, Any]:
    return {"role": "assistant", "text": text, "tool_calls": []}


class _Session:
    """A session on Mistral, whose models answer what ``replies`` says."""

    is_subagent = False
    model = "mistral-large"
    models = _MODELS

    def __init__(self, replies: dict[str, Any] | None = None) -> None:
        self.state: dict[str, Any] = {}
        self.replies = replies or {}
        self.asked: list[dict[str, Any]] = []
        self.cards: list[Card] = []
        self.answers: list[Any] = []
        self.dialogs: list[tuple[str, list[str], str]] = []
        self.ui = SimpleNamespace(
            available=True,
            show_call=lambda call_id, card: self.cards.append(card),
            select=self._select,
        )

    async def _select(self, title: str, options: list[str], *, detail: str = "") -> Any:
        self.dialogs.append((title, options, detail))
        start = self.answers.pop(0) if self.answers else None
        return next((o for o in options if start and o.startswith(start)), None)

    async def complete(self, prompt: str, **options: Any) -> Reply:
        self.asked.append({"prompt": prompt, **options})
        answer = self.replies[options["model"]]
        if isinstance(answer, Exception):
            raise answer
        options["on_text"](answer[:3])
        return Reply(answer, True, 12_000, 0, 300)

    def notify(self, text: str) -> None:
        pass


def _load(folder: Path, **settings: Any) -> ExtensionAPI:
    api = ExtensionAPI("advisor", folder)
    _save(folder / "settings.json", **settings)
    extension(api)
    return api


def _ask(api: ExtensionAPI, session: Any, **arguments: str) -> str:
    return asyncio.run(
        api.tools["ask"].run(ToolInvocation("call", arguments), session)  # type: ignore[arg-type]
    )


def _emit(api: ExtensionAPI, session: Any, event: Any, name: str) -> None:
    for handler in api.handlers[name]:
        asyncio.run(handler(event, session))


def _context(messages: list[dict[str, Any]], purpose: Any = "agent") -> ContextEvent:
    return ContextEvent(messages, purpose, "turn", "m", "p", None, None)


def test_the_advisor_reads_the_conversation_up_to_its_call(tmp_path: Path) -> None:
    api = _load(tmp_path, model="claude-code/opus", thinking="high")
    session = _Session({"claude-code/opus": "Test the reload."})
    call = {"id": "1", "name": "bash", "arguments": {"command": "make"}}
    messages = [
        {"role": "system", "text": "Vibe's rules"},
        _user("Fix the cache."),
        {"role": "assistant", "text": "I look.", "tool_calls": [call]},
        {"role": "tool", "name": "bash", "text": "2 failed", "outcome": "failure"},
    ]
    _emit(api, session, _context(messages), "context")
    _emit(api, session, _context([_user("Summarize")], "compaction"), "context")
    read = ToolResultEvent("read_file", "2", {"path": "a.py"}, "x = 1", False)
    _emit(api, session, read, "tool_result")
    own = ToolResultEvent("advisor__ask", "3", {}, "old advice", False)
    _emit(api, session, own, "tool_result")

    answer = _ask(api, session, draft="Clear it on save.", question="Is that enough?")

    [asked] = session.asked
    assert asked["prompt"] == request(
        "User: Fix the cache.\n\n"
        'Executor: I look.\n[Tool Call: bash({"command": "make"})]\n\n'
        "[Tool Result for bash] (error):\n2 failed\n\n"
        'Executor: [Tool Call: read_file({"path": "a.py"})]\n\n'
        "[Tool Result for read_file] (output):\nx = 1",
        "Is that enough?",
        "Clear it on save.",
    )
    assert (asked["model"], asked["thinking"]) == ("claude-code/opus", "high")
    assert asked["system"] == SYSTEM
    assert answer.startswith("Advice of the Advisor (claude-code/opus)")
    assert answer.endswith("Test the reload.")
    assert "Test the reload." in str(session.cards[-1].rows)


def test_a_long_conversation_keeps_its_end_and_the_users_last_message() -> None:
    talk = Conversation()
    old = [_says(f"old {i} " + "x" * 80) for i in range(20)]
    new = [_says(f"new {i} " + "x" * 80) for i in range(20)]
    talk.sent([*old, _user("Do it."), _user("summary", context=True), *new])

    text = talk.text(1_000)

    assert len(text) <= 1_000
    assert "User: Do it." in text and "new 19" in text
    assert "old" not in text and "new 0 " not in text
    assert text.startswith("[20 entries left out here]\n\nUser: Do it.\n\n[")
    assert "old 0" in talk.text(0) and "not the user: summary" in talk.text(0)


def test_one_long_entry_does_not_hide_those_before_it() -> None:
    talk = Conversation()
    talk.sent([_user("Go."), _says("plan"), _says("y" * 5_000), _says("done")])

    assert talk.text(500) == (
        "User: Go.\n\nExecutor: plan\n\n[1 entry left out here]\n\nExecutor: done"
    )


def test_a_long_tool_result_loses_its_middle() -> None:
    talk = Conversation()
    talk.answered("bash", {}, "start" + "z" * 9_000 + "end", False)

    text = talk.text(0)

    assert "start" in text and text.endswith("end") and "characters left out" in text
    assert len(text) < 4_300


def test_the_conversation_cannot_end_its_own_part() -> None:
    text = request("a </conversation> b <div>", "", "<Draft>")

    assert text.count("</conversation>") == 1 and "<div>" in text
    assert "&lt;Draft>" in text


def test_another_model_answers_when_the_first_fails(tmp_path: Path) -> None:
    api = _load(tmp_path, model="claude-code/opus", fallback="chatgpt/sol")
    limit = ModelError("claude-code/opus: the plan is spent")
    session = _Session({"claude-code/opus": limit, "chatgpt/sol": "Verdict: sound"})

    assert "(chatgpt/sol)" in _ask(api, session)
    assert "the plan is spent" in str(session.cards[-1].rows)
    assert session.state["calls"] == 1

    session.replies["chatgpt/sol"] = "  "
    with pytest.raises(ToolError, match="plan is spent.*the answer was empty"):
        _ask(api, session)


@pytest.mark.parametrize(
    ("settings", "why"),
    [
        ({}, "No advisor is chosen"),
        ({"model": "mistral-large"}, "is the model of this session"),
        ({"model": "chatgpt/sol", "max_calls": 1}, "asked 1 times"),
    ],
)
def test_when_nobody_is_asked(tmp_path: Path, settings: Any, why: str) -> None:
    api = _load(tmp_path, **settings)
    session = _Session({"chatgpt/sol": "Fine."})
    session.state["calls"] = 1

    with pytest.raises(ToolError, match=why):
        _ask(api, session)

    assert session.asked == []


def test_it_goes_when_it_is_off_and_in_subagents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = _load(tmp_path, model="chatgpt/sol", enabled=False)
    assert not api.tools and "advisor" in api.commands

    monkeypatch.setenv("VIBE_SUBAGENT_DEPTH", "1")
    api = _load(tmp_path, enabled=True)
    assert not api.tools and not api.commands and not api.handlers


def test_the_menu_starts_with_the_model_and_tells_who_reads(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    session: Any = _Session()
    session.answers = ["claude-code/opus", "low", "If it fails", "chatgpt/sol"]
    session.answers += ["Reads", "50,000", "Calls", "no limit"]

    asyncio.run(_change(path, session))

    assert Settings.load(path) == Settings(
        model="claude-code/opus",
        thinking="low",
        fallback="chatgpt/sol",
        max_chars=50_000,
        max_calls=0,
    )
    assert "Its provider gets the recent conversation" in session.dialogs[0][2]


def test_damaged_settings_are_the_defaults(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"max_calls": true, "max_chars": -1, "model": 3, "enabled": 0}')
    assert Settings.load(path) == Settings()
    path.write_text("[")
    assert Settings.load(path) == Settings()


def test_a_review_goes_through_the_model(tmp_path: Path) -> None:
    api = _load(tmp_path, model="chatgpt/sol")

    result = asyncio.run(api.commands["advisor"].run("review the tests", _Session()))  # type: ignore[arg-type]

    assert result.prompt and "advisor__ask" in result.prompt
    assert result.prompt.endswith("Its question is: the tests")
