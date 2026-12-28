"""What is left of the Claude, ChatGPT and Copilot plans, in Mistral Vibe.

The Vibe version of ``pi/pi-usage-vflo``. See ``README.md``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from vibe.extensions import (
    Command,
    CommandResult,
    ExtensionAPI,
    Key,
    Line,
    PlanLimit,
    Row,
    SessionContext,
    SessionEndEvent,
    SessionStartEvent,
    Span,
    bar,
)

from .providers import PROVIDERS, Provider, provider_of
from .reports import FRESH_S, Answer, Reports, shared_file

# How soon a change of the model shows.
_LOOK_S = 1.0
# All Vibes see a report get old at the same time. The first to ask spares the others.
_SPREAD_S = 20.0
_LABEL = 26
_BAR = 24


def extension(vibe: ExtensionAPI) -> None:
    reports = Reports(shared_file(vibe.data_dir), vibe.data_dir)

    @vibe.on("session_start")
    async def start(event: SessionStartEvent, session: SessionContext) -> None:
        # Nobody sees a status line anywhere else.
        if session.is_subagent or not session.interactive:
            return
        session.state["task"] = asyncio.create_task(_keep_showing(session, reports))

    @vibe.on("session_end")
    async def end(event: SessionEndEvent, session: SessionContext) -> None:
        if task := session.state.get("task"):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def command(args: str, session: SessionContext) -> CommandResult:
        if args.strip():
            return CommandResult("Usage: /limits")
        if not session.ui.available:
            answers = await _all(reports)
            return CommandResult("\n".join(_plain(_overview(answers, time.time()))))
        await _browse(session, reports)
        return CommandResult()

    # Vibe has a /usage of its own, for the Mistral plan.
    vibe.register_command(
        Command(
            name="limits",
            description="Show what is left of your Claude, ChatGPT and Copilot plans",
            run=command,
        )
    )


async def _keep_showing(session: SessionContext, reports: Reports) -> None:
    """The plan of the current model in the status line, and for the sidebar."""
    shown: Provider | None = None
    answer: Answer | None = None
    due = 0.0
    while True:
        provider = provider_of(session.model)
        if provider != shown:
            shown, answer, due = provider, None, 0.0
            session.ui.set_status(None)
            session.shared.pop("usage", None)
        if provider and time.time() >= due:
            try:
                answer = await reports.get(provider)
                due = answer.next_at + random.uniform(0, _SPREAD_S)
            except Exception as error:
                # In a task nobody would hear of it.
                answer = Answer(None, 0.0, repr(error), 0.0)
                due = time.time() + FRESH_S
        # The user may have changed the model meanwhile.
        if provider and answer and provider_of(session.model) == provider:
            session.ui.set_status(status(provider, answer, time.time()))
            session.shared["usage"] = plan_limits(answer)
        await asyncio.sleep(_LOOK_S)


def status(provider: Provider, answer: Answer, now: float) -> str:
    """As in ``claude 5h 38% · wk 62%`` or ``copilot premium 67%``: what is left."""
    parts = [
        f"{_short_window(bucket)} {_left(bucket):.0f}%" for bucket in _main(answer)
    ]
    metrics = answer.report["metrics"] if answer.report else []
    if not parts and any(
        metric.get("id") == "quota" and metric["value"] == "unlimited"
        for metric in metrics
    ):
        parts = ["unlimited"]
    if not parts:
        return f"{provider.short} usage unavailable"
    old = f" ({_age(now - answer.captured_at)} old)" if answer.error else ""
    return f"{provider.short} {' · '.join(parts)}{old}"


def plan_limits(answer: Answer) -> list[PlanLimit]:
    """In the form Vibe has for its own plan, which the sidebar draws."""
    return [
        PlanLimit(
            {300: "5 hours", 10_080: "week"}.get(
                bucket.get("windowMinutes", 0), str(bucket["label"])
            ),
            100 - _left(bucket),
            datetime.fromtimestamp(bucket["resetsAt"], UTC).isoformat()
            if "resetsAt" in bucket
            else None,
        )
        for bucket in _main(answer)
    ]


def _main(answer: Answer) -> list[Mapping[str, Any]]:
    """The limits of the plan itself, without those of single models."""
    buckets = answer.report["buckets"] if answer.report else []
    groups = [bucket.get("groupId") for bucket in buckets]
    wanted = "codex" if "codex" in groups else groups[0] if groups else None
    return [bucket for bucket in buckets if bucket.get("groupId") == wanted]


async def _all(reports: Reports, *, force: bool = False) -> list[Answer]:
    asked = [reports.get(provider, force=force) for provider in PROVIDERS]
    return list(await asyncio.gather(*asked))


async def _browse(session: SessionContext, reports: Reports) -> None:
    with session.ui.screen("Plan limits") as screen:
        answers: list[Answer] = []
        async for event in screen:
            if event in (Key("escape"), Key("q", "q")):
                return
            refresh = event == Key("r", "r")
            if refresh or not answers:
                rows = _overview(answers, time.time()) if answers else []
                screen.show([*rows, _muted_line("Asking for your limits…")])
                answers = await _all(reports, force=refresh)
            screen.show(
                [*_overview(answers, time.time()), _muted_line("r refresh · Esc close")]
            )


def _overview(answers: Sequence[Answer], now: float) -> list[Row]:
    rows: list[Row] = []
    for provider, answer in zip(PROVIDERS, answers, strict=True):
        report = answer.report or {}
        plan = " · ".join(map(str, report.get("notes", ())))
        rows.append(Line([Span(provider.name, "bold accent"), _muted(f"  {plan}")]))
        group = None
        for bucket in report.get("buckets", ()):
            if bucket.get("groupId") != group:
                # The limits of the plan itself need no title.
                if group is not None:
                    rows.append(_muted_line(str(bucket.get("groupLabel", ""))))
                group = bucket.get("groupId")
            rows.append(_bucket_line(bucket, now))
        for metric in report.get("metrics", ()):
            rows.append(Line(f"{metric['label']:<{_LABEL}}{metric['value']}"))
        if answer.error:
            rows.append(Line(Span(answer.error, "warning")))
        if answer.report:
            rows.append(_muted_line(f"As of {_age(now - answer.captured_at)} ago"))
        rows.append("")
    return rows


def _bucket_line(bucket: Mapping[str, Any], now: float) -> Line:
    left = _left(bucket)
    color = "error" if left < 20 else "warning" if left < 40 else "success"
    reset = _reset(bucket["resetsAt"], now) if "resetsAt" in bucket else ""
    return Line(
        [
            f"{bucket['label']:<{_LABEL}}",
            *bar([(left / 100, color)], _BAR),
            Span(f" {left:3.0f}% left", color),
            _muted(f"  {reset}"),
        ]
    )


def _left(bucket: Mapping[str, Any]) -> float:
    return 100 - min(100.0, max(0.0, float(bucket["used"])))


def _short_window(bucket: Mapping[str, Any]) -> str:
    minutes = int(bucket.get("windowMinutes", 0))
    if minutes == 10_080:
        return "wk"
    for size, unit in ((1440, "d"), (60, "h"), (1, "m")):
        if minutes and minutes % size == 0:
            return f"{minutes // size}{unit}"
    return str(bucket["label"]).lower().removesuffix(" requests")


def _reset(at: float, now: float) -> str:
    """As in ``resets 14:30``, in the time of this computer."""
    if at <= now:
        return "reset pending"
    moment = datetime.fromtimestamp(at)
    today = moment.date() == datetime.fromtimestamp(now).date()
    return f"resets {moment:%H:%M}" if today else f"resets {moment:%a %d %b %H:%M}"


def _age(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h" if minutes < 1440 else f"{minutes // 1440}d"


def _muted(text: str) -> Span:
    return Span(text, "muted")


def _muted_line(text: str) -> Line:
    return Line(_muted(text))


def _plain(rows: Sequence[Row]) -> list[str]:
    """For ``vibe -p``, which has no screen."""

    def text(part: Any) -> str:
        if isinstance(part, str):
            return part
        return part.text if isinstance(part, Span) else "".join(map(text, part))

    return [text(row.text if isinstance(row, Line) else row) for row in rows]
