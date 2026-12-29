"""How the calls of the subagent tools look in the transcript.

As in the pi extension: a row for each task with its state, and below it what it does
now. The answers are not shown: they are for the model, whose reply the user reads.
"""

from __future__ import annotations

from collections.abc import Sequence
import time
from typing import TYPE_CHECKING, Any

from vibe.extensions import Card, CardRow, Line, Markdown, Span, bar

if TYPE_CHECKING:
    from .parent import Child, Task

_BADGES = {
    "queued": (" WAIT ", "bold text on track", "queued", "muted"),
    "running": (" RUN  ", "bold #1c1c1c on warning", "running", "warning"),
    "completed": (" DONE ", "bold #1c1c1c on success", "done", "success"),
    "paused": (" STOP ", "bold text on track", "paused", "muted"),
    "failed": (" FAIL ", "bold #ffffff on error", "failed", "error"),
    "killed": (" STOP ", "bold text on track", "killed", "muted"),
}
_LABEL = Span("[subagent]", "bold accent")
_INDENT = " " * 7
_BAR = 10
# Of the message of a failed task.
_MAX_ERROR_CHARS = 300
# Of a message to a subagent, until a click shows all of it.
_MAX_MESSAGE_CHARS = 300


def card(
    tasks: Sequence[tuple[Child, Task]],
    what: str = "",
    notes: Sequence[Sequence[str]] = (),
    *,
    brief: bool = False,
) -> Card:
    """A row for each task, with its ``notes`` if there are any.

    ``what`` the call does stands before the number of tasks. ``brief`` is for a call
    that can be about all tasks of a session: Vibe cuts a card at 200 rows, so a click
    shows the first line of each prompt and not all of it.
    """
    width = max((len(child.agent) for child, _ in tasks), default=0)
    rows: list[CardRow] = []
    expanded: list[CardRow] = []
    for index, (child, task) in enumerate(tasks):
        shown = _rows(child, task, width)
        if notes and notes[index]:
            said = " · ".join(notes[index])
            shown.append(Line(Span(f"{_INDENT}! {said}", "warning")))
        rows += shown
        lines = [_title(task)] if brief else task.prompt.strip().splitlines()
        prompt = [Line([_INDENT, line]) for line in lines]
        expanded += ["", shown[0], *prompt, *shown[1:]]
    return Card(_heading(tasks, what), rows, expanded, background="surface")


def message(child: Child, task: Task, text: str, when: str) -> Card:
    """What was said to a subagent at work, and ``when`` it reads that."""
    row = _rows(child, task, len(child.agent))[0]
    short = " ".join(text.split())
    if len(short) > _MAX_MESSAGE_CHARS:
        short = f"{short[:_MAX_MESSAGE_CHARS]}…"
    said = Line([Span(f"{_INDENT}→ ", "accent"), short])
    reads = Line(Span(f"{_INDENT}it reads this {when}", "muted"))
    title = _heading([(child, task)], "message to ")
    expanded = [row, "", Markdown(text), "", reads]
    return Card(title, [row, said, reads], expanded, background="surface")


def note(text: str) -> Card:
    """Of a call that is about no subagent."""
    return Card([_LABEL, Span(f" {text}", "muted")], background="surface")


def _heading(tasks: Sequence[tuple[Child, Task]], what: str) -> list[str | Span]:
    count = f"{what}{len(tasks)} subagent{'s' if len(tasks) != 1 else ''}"
    title: list[str | Span] = [_LABEL, f" {count}"]
    states = [task.state for _, task in tasks]
    for state, (_, _, word, style) in _BADGES.items():
        if number := states.count(state):
            title += [Span(" · ", "muted"), Span(f"{number} {word}", style)]
    return title


def _rows(child: Child, task: Task, width: int) -> list[CardRow]:
    # Each task of a subagent writes over the numbers of the one before it.
    progress = child.progress
    if progress.get("task") != task.id:
        progress = {}
    badge, style, _, _ = _BADGES[task.state]
    name = Span(f" {child.agent:<{width}} ", "bold")
    left = [Span(badge, style), name, Span(f"{task.id} ", "muted"), *_context(progress)]
    if not progress:
        left.append(_title(task))
    rows: list[CardRow] = [Line(left, right=Span(_numbers(task, progress), "muted"))]
    if task.state == "running":
        doing = progress.get("doing", "thinking") if progress else "starting"
        rows.append(Line([Span(f"{_INDENT}└ ", "muted"), str(doing)], right=" "))
    elif task.state == "failed":
        error = " ".join(task.text.split())[:_MAX_ERROR_CHARS]
        rows.append(Line(Span(f"{_INDENT}✗ {error}", "error")))
    return rows


def _context(progress: dict[str, Any]) -> list[str | Span]:
    window = progress.get("context_window")
    if not window:
        return []
    full = progress["context_tokens"] / window
    # The colors of the sidebar's context meter.
    style = "error" if full > 0.6 else "warning" if full > 0.4 else "accent"
    return [*bar([(full, style)], _BAR), Span(f"{full:>5.0%}", "muted")]


def _numbers(task: Task, progress: dict[str, Any]) -> str:
    parts = []
    if calls := progress.get("calls"):
        parts.append(f"{calls} call{'s' if calls > 1 else ''}")
    if progress.get("input_tokens"):
        sent, got = progress["input_tokens"], progress["output_tokens"]
        parts.append(f"↑{_tokens(sent)} ↓{_tokens(got)}")
    if task.started_at is not None:
        seconds = int((task.ended_at or time.time()) - task.started_at)
        parts.append(f"{seconds // 60}:{seconds % 60:02}")
    return "  ".join(parts)


def _tokens(count: int) -> str:
    if count < 1_000:
        return str(count)
    return f"{count / 1_000:.1f}k" if count < 1e6 else f"{count / 1e6:.1f}M"


def _title(task: Task) -> Span:
    return Span(task.prompt.strip().splitlines()[0][:60], "muted")
