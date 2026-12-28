"""An advisor for Mistral Vibe: the model asks another one for a second opinion.

The Vibe version of pi-advisor-flow. See ``README.md``.
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from pathlib import Path

from vibe.extensions import (
    Command,
    CommandResult,
    ContextEvent,
    ExtensionAPI,
    Model,
    ModelError,
    SessionContext,
    Tool,
    ToolError,
    ToolInvocation,
    ToolResultEvent,
)

from .cards import Consultation
from .conversation import Conversation
from .prompts import DESCRIPTION, SCHEMA, SYSTEM, advice, request
from .settings import Settings

_REDRAW_S = 0.5
_USAGE = "/advisor [review [focus] | status]"
_PRIVACY = (
    "Its provider gets the recent conversation, with what tools read and printed."
)
_CHARS = {"15,000": 15_000, "25,000": 25_000, "50,000": 50_000, "100,000": 100_000}
_ALL = "all of it"
_CALLS = ("3", "5", "10", "20")
_NO_LIMIT = "no limit"


def extension(vibe: ExtensionAPI) -> None:
    # Set by an extension that runs this Vibe as a subagent. Four of them would each
    # have an advisor of their own.
    if os.environ.get("VIBE_SUBAGENT_DEPTH", "0") not in ("", "0"):
        return
    path = vibe.data_dir / "settings.json"
    tool = f"{vibe.name}__ask"

    @vibe.on("context")
    async def sent(event: ContextEvent, session: SessionContext) -> None:
        if event.purpose == "agent":
            _conversation(session).sent(event.messages)

    @vibe.on("tool_result")
    async def answered(event: ToolResultEvent, session: SessionContext) -> None:
        if event.name != tool:
            _conversation(session).answered(
                event.name, event.arguments, event.text, event.failed
            )

    async def ask(call: ToolInvocation, session: SessionContext) -> str:
        return await _consult(call, session, Settings.load(path))

    async def command(args: str, session: SessionContext) -> CommandResult:
        action, _, focus = args.strip().partition(" ")
        settings = Settings.load(path)
        match action:
            case "":
                if not session.ui.available:
                    return CommandResult(_status(settings, session))
                await _change(path, session)
                return CommandResult(_status(Settings.load(path), session))
            case "status":
                return CommandResult(_status(settings, session))
            case "review":
                if problem := _unusable(settings, session):
                    return CommandResult(problem)
                about = f" Its question is: {focus.strip()}" if focus.strip() else ""
                return CommandResult(
                    prompt=f"Ask the advisor now with the tool {tool}, and then tell me "
                    f"what you make of its advice.{about}"
                )
        return CommandResult(f"Usage: {_USAGE}")

    # A tool cannot be taken back while Vibe runs: without a reload it refuses.
    if Settings.load(path).enabled:
        vibe.register_tool(Tool("ask", DESCRIPTION, SCHEMA, ask))
    vibe.register_command(
        Command(
            name="advisor",
            description="Choose the model that gives second opinions, or ask it for one",
            run=command,
            argument_hint="[review [focus] | status]",
        )
    )


def _conversation(session: SessionContext) -> Conversation:
    return session.state.setdefault("conversation", Conversation())


async def _consult(
    call: ToolInvocation, session: SessionContext, settings: Settings
) -> str:
    if session.is_subagent:
        raise ToolError("The advisor is for the main session. Go on without it.")
    if problem := _unusable(settings, session):
        raise ToolError(problem)
    calls = session.state["calls"] = session.state.get("calls", 0) + 1
    asked = Consultation(
        question=str(call.arguments.get("question") or "").strip(),
        draft=str(call.arguments.get("draft") or "").strip(),
        number=f"{calls}/{settings.max_calls}" if settings.max_calls else str(calls),
    )
    prompt = request(
        _conversation(session).text(settings.max_chars), asked.question, asked.draft
    )
    for model, thinking in _models(settings, session):
        try:
            text = await _ask(call.call_id, session, asked, prompt, model, thinking)
        except ModelError as error:
            asked.failed.append(str(error))
            asked.text = ""
        else:
            return text
    session.ui.show_call(call.call_id, asked.card())
    raise ToolError(
        f"The advisor did not answer. {'; '.join(asked.failed)}. Go on without it, and "
        "tell the user."
    )


async def _ask(
    call_id: str,
    session: SessionContext,
    asked: Consultation,
    prompt: str,
    model: str,
    thinking: str | None,
) -> str:
    asked.model, asked.thinking = model, thinking or ""
    session.ui.show_call(call_id, asked.card())
    drawn = time.monotonic()

    def write(text: str) -> None:
        nonlocal drawn
        asked.text = text
        if (now := time.monotonic()) - drawn >= _REDRAW_S:
            drawn = now
            session.ui.show_call(call_id, asked.card())

    reply = await session.complete(
        prompt, model=model, system=SYSTEM, thinking=thinking, on_text=write
    )
    if not reply.text.strip():
        raise ModelError(f"{model}: the answer was empty")
    asked.text, asked.reply = reply.text.strip(), reply
    session.ui.show_call(call_id, asked.card())
    return advice(model, asked.text, reply.complete)


def _models(
    settings: Settings, session: SessionContext
) -> Sequence[tuple[str, str | None]]:
    """The advisor and who answers in its place, without the model that asks."""
    chosen = [
        (settings.model, settings.thinking),
        (settings.fallback, settings.fallback_thinking),
    ]
    return [(m, thinking) for m, thinking in chosen if m and m != session.model]


def _unusable(settings: Settings, session: SessionContext) -> str | None:
    """Why the advisor cannot be asked now."""
    if not settings.enabled:
        return "The advisor is off. The user can turn it on with /advisor."
    if not settings.model:
        return "No advisor is chosen yet. The user can choose one with /advisor."
    if settings.model == session.model:
        return (
            f"The advisor is the model of this session, {session.model}, and would not "
            "give a second opinion. The user can choose another with /advisor."
        )
    if settings.max_calls and session.state.get("calls", 0) >= settings.max_calls:
        return (
            f"The advisor was asked {settings.max_calls} times in this session, which is "
            "the limit. The user can raise it with /advisor."
        )
    return None


def _status(settings: Settings, session: SessionContext) -> str:
    if settings.enabled and settings.model:
        lines = [f"Advisor: {_named(settings.model, settings.thinking)}"]
        if settings.fallback:
            other = _named(settings.fallback, settings.fallback_thinking)
            lines.append(f"if it does not answer: {other}")
        limit = settings.max_calls or _NO_LIMIT
        lines.append(
            f"asked in this session: {session.state.get('calls', 0)} of {limit}"
        )
        if settings.model == session.model:
            lines.append("it is the model of this session, so it is not asked")
        return " · ".join(lines)
    return "The advisor is off." if settings.model else "No advisor is chosen."


def _named(model: str | None, thinking: str | None) -> str:
    if model is None:
        return "none"
    return f"{model} · {thinking}" if thinking else model


async def _change(path: Path, session: SessionContext) -> None:
    """Ask what to change until the user presses Esc."""
    if Settings.load(path).model is None and not await _choose(path, session, "model"):
        return
    while True:
        settings = Settings.load(path)
        options = {
            f"Advisor: {_named(settings.model, settings.thinking)}": "model",
            f"If it fails: {_named(settings.fallback, settings.fallback_thinking)}": "fallback",
            f"Reads of the conversation: {_chars(settings.max_chars)}": "max_chars",
            f"Calls in a session: {settings.max_calls or _NO_LIMIT}": "max_calls",
            f"{'☑' if settings.enabled else '☐'} The model can ask it": "enabled",
        }
        chosen = await session.ui.select(
            "Advisor", list(options), detail=f"{_PRIVACY} Esc when you are done."
        )
        match options.get(chosen or ""):
            case "model" | "fallback" as which:
                await _choose(path, session, which)
            case "max_chars":
                answer = await session.ui.select(
                    "How many characters of the conversation does it read?",
                    [*_CHARS, _ALL],
                    detail="The newest ones. More cost more.",
                )
                if answer:
                    _save(path, max_chars=_CHARS.get(answer, 0))
            case "max_calls":
                answer = await session.ui.select(
                    "How often can the model ask it in a session?", [*_CALLS, _NO_LIMIT]
                )
                if answer:
                    _save(path, max_calls=0 if answer == _NO_LIMIT else int(answer))
            case "enabled":
                _save(path, enabled=not settings.enabled)
                session.notify("/reload shows the change to the model.")
            case _:
                return


async def _choose(path: Path, session: SessionContext, which: str) -> bool:
    """Let the user pick a model and how much it thinks. Whether they did."""
    models = {_label(model): model for model in session.models}
    nobody = ["none"] if which == "fallback" else []
    title = "Who gives second opinions?" if which == "model" else "Who answers instead?"
    name = await session.ui.select(title, [*nobody, *models], detail=_PRIVACY)
    if name is None:
        return False
    model = models.get(name)
    level = None
    if model is not None and len(model.thinking_levels) > 1:
        level = await session.ui.select(
            f"How much does {model.alias} think?", list(model.thinking_levels)
        )
        if level is None:
            return False
    level_name = "thinking" if which == "model" else "fallback_thinking"
    _save(path, **{which: None if model is None else model.alias, level_name: level})
    return True


def _label(model: Model) -> str:
    return (
        model.alias if model.name == model.alias else f"{model.alias}  ({model.name})"
    )


def _chars(count: int) -> str:
    return f"{count:,} characters" if count else _ALL


def _save(path: Path, **changes: object) -> None:
    settings = Settings.load(path)
    for name, value in changes.items():
        setattr(settings, name, value)
    settings.save(path)
