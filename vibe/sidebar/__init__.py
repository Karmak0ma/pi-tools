"""A sidebar for Mistral Vibe: model, context, limits, usage, plan, subagents and diff.

The Vibe version of ``pi/sidebar-vflo``. See ``README.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

from vibe.extensions import (
    Command,
    CommandResult,
    ExtensionAPI,
    Line,
    Meter,
    PlanLimit,
    Row,
    SessionContext,
    SessionEndEvent,
    SessionStartEvent,
    SessionUsage,
    Span,
    Todo,
    TodoStatus,
    TurnSettledEvent,
)

from .diff import Diff, read_diff
from .settings import PALETTES, Section, Settings

# Vibe sends only a panel that changed, so most of these cost next to nothing.
_REDRAW_S = 1.0
# The agent's changes show when its turn ends. This is for the user's own.
_DIFF_S = 300.0
# How many rows a list has until a click shows the rest.
_SHORT: Mapping[Section, int] = {"todos": 8, "subagents": 8, "diff": 5}
_LONG = 100
# How many completed items of the plan are shown.
_DONE_SHOWN = 2
# For how many turns a finished plan stays, and a cancelled item.
_DONE_TURNS = 5
_USAGE = "/sidebar [settings | expand todos|subagents|diff]"


def extension(vibe: ExtensionAPI) -> None:
    # One for all sessions: the sidebar is the user's, not the conversation's.
    settings = Settings(vibe.data_dir / "settings.json")

    @vibe.on("session_start")
    async def start(event: SessionStartEvent, session: SessionContext) -> None:
        # Nobody sees a panel anywhere else.
        if session.is_subagent or not session.interactive:
            return
        session.state["sidebar"] = Sidebar(session, settings)

    @vibe.on("turn_settled")
    async def settled(event: TurnSettledEvent, session: SessionContext) -> None:
        if sidebar := session.state.get("sidebar"):
            sidebar.turn_settled()

    @vibe.on("session_end")
    async def end(event: SessionEndEvent, session: SessionContext) -> None:
        if sidebar := session.state.get("sidebar"):
            await sidebar.stop()

    async def command(args: str, session: SessionContext) -> CommandResult:
        sidebar: Sidebar | None = session.state.get("sidebar")
        if sidebar is None:
            return CommandResult("The sidebar needs a terminal.")
        match args.split():
            case []:
                settings.visible = not settings.visible
                settings.save()
            case ["settings"]:
                await _change(settings, sidebar)
            case ["expand", section] if section in _SHORT:
                sidebar.expanded ^= {section}
            case _:
                return CommandResult(f"Usage: {_USAGE}")
        sidebar.draw()
        return CommandResult()

    vibe.register_command(
        Command(
            name="sidebar",
            description="Show or hide the sidebar, or choose what is in it",
            run=command,
            argument_hint="[settings]",
            shortcut="alt+s",
        )
    )


async def _change(settings: Settings, sidebar: Sidebar) -> None:
    """Ask what to change until the user presses Esc."""
    while True:
        options = {
            f"{'☐' if name in settings.hidden else '☑'} {name}": name
            for name in get_args(Section.__value__)
        }
        colors = f"colors: {settings.colors}"
        chosen = await sidebar.session.ui.select(
            "Sidebar", [*options, colors], detail="Esc when you are done."
        )
        if chosen is None:
            return
        if chosen == colors:
            names = list(PALETTES)
            following = (names.index(settings.colors) + 1) % len(names)
            settings.colors = names[following]
        else:
            settings.hidden ^= {options[chosen]}
        settings.save()
        sidebar.draw()


class Sidebar:
    """The panel of one session. Everything here runs on Vibe's event loop."""

    def __init__(self, session: SessionContext, settings: Settings) -> None:
        self.session = session
        # The sections that show all their rows.
        self.expanded: set[str] = set()
        self._settings = settings
        self._turns = 0
        # The turn after which an item of the plan was first seen finished.
        self._done: dict[str, int] = {}
        self._diff = Diff()
        self._diff_wanted = asyncio.Event()
        self.draw()
        self._tasks = [
            asyncio.create_task(self._keep_drawing()),
            asyncio.create_task(self._keep_diff()),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def turn_settled(self) -> None:
        self._turns += 1
        self._diff_wanted.set()

    async def _keep_drawing(self) -> None:
        while True:
            await asyncio.sleep(_REDRAW_S)
            self.draw()

    async def _keep_diff(self) -> None:
        while True:
            if self._shows("diff"):
                # Before the read: a turn that ends during it changed more.
                self._diff_wanted.clear()
                self._diff = Diff.of(await read_diff(self.session.cwd) or ())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._diff_wanted.wait(), _DIFF_S)
            else:
                await asyncio.sleep(_REDRAW_S)

    def _shows(self, section: Section) -> bool:
        return self._settings.visible and section not in self._settings.hidden

    def draw(self) -> None:
        if not self._settings.visible:
            self.session.ui.set_panel(None)
            return
        try:
            rows = self._rows()
        except Exception as error:
            # In a task nobody would hear of it, and the panel would just stand still.
            rows = [Line(Span(f"sidebar: {error!r}", "error"))]
        self.session.ui.set_panel(rows, title="Session")

    def _rows(self) -> list[Row]:
        session = self.session
        paint = Paint(PALETTES[self._settings.colors])
        usage = session.usage
        sections: dict[Section, list[Row]] = {
            "model": _model(session.model, session.thinking, paint),
            "context": _context(usage, paint),
            # Of the plan that pays for the model: the usage extension knows the others.
            "limits": _limits(
                session.shared.get("usage") or session.plan_limits, time.time(), paint
            ),
            "usage": _usage(usage, paint),
            "todos": self._cut(
                "todos",
                _todos(session.todos, self._current(session.todos), paint),
                paint,
            ),
            "subagents": self._cut(
                "subagents",
                _subagents(session.shared.get("subagents", ()), paint),
                paint,
            ),
            "diff": self._cut(
                "diff",
                _diff(self._diff, self._limit("diff"), paint),
                paint,
                len(self._diff.files),
            ),
        }
        rows: list[Row] = []
        for name, content in sections.items():
            if content and self._shows(name):
                rows += ["", *content] if rows else content
        return rows

    def _limit(self, section: Section) -> int:
        return _LONG if section in self.expanded else _SHORT[section]

    def _cut(
        self, section: Section, rows: list[Row], paint: Paint, count: int | None = None
    ) -> list[Row]:
        """The title and as many rows as the user wants, which a click changes.

        ``count`` is how many there are, if ``rows`` has only those to show.
        """
        titled, listed = rows[:1], rows[1:]
        expanded = section in self.expanded
        shown = listed[: self._limit(section)]
        if left := (len(listed) if count is None else count) - len(shown):
            shown.append(Line(paint(f"… {left} more", "muted")))
        if not expanded and not left:
            return rows
        command = f"sidebar expand {section}"
        return [
            Line(row.text, right=row.right, command=command)
            for row in [*titled, *shown]
            if isinstance(row, Line)
        ]

    def _current(self, todos: Sequence[Todo]) -> list[Todo]:
        """The last finished items of the plan, the ongoing one, and what is to come."""
        ended = [todo for todo in todos if todo.status in ("completed", "cancelled")]
        # One that was opened again starts anew when it is finished again.
        self._done = {
            todo.text: self._done.get(todo.text, self._turns) for todo in ended
        }
        recent = [
            todo for todo in ended if self._turns - self._done[todo.text] < _DONE_TURNS
        ]
        # Completed items stay for as long as the plan has open ones.
        completed = _having("completed", todos if len(ended) < len(todos) else recent)
        return [
            *completed[-_DONE_SHOWN:],
            *_having("in_progress", todos),
            *_having("pending", todos),
            *_having("cancelled", recent),
        ]


class Paint:
    """Makes text in the colors the user chose."""

    def __init__(self, palette: Mapping[str, str]) -> None:
        self._palette = palette

    def __call__(self, text: str, color: str, *, bold: bool = False) -> Span:
        return Span(text, f"{'bold ' if bold else ''}{self.style(color)}")

    def style(self, color: str) -> str:
        return self._palette.get(color, color)

    def title(self, text: str, right: str = "") -> Line:
        return Line(self(text, "accent", bold=True), right=self(right, "muted"))


def _model(model: str, thinking: str, paint: Paint) -> list[Row]:
    level = paint(thinking, "accent")
    return [
        paint.title("Model"),
        Line(model),
        Line(paint("Thinking", "muted"), right=level),
    ]


def _context(usage: SessionUsage, paint: Paint) -> list[Row]:
    window = usage.context_window
    share = usage.context_tokens / window if window else 0.0
    color = "error" if share > 0.6 else "warning" if share > 0.4 else "accent"
    text = f"{tokens(usage.context_tokens)} / {tokens(window)}"
    return [
        paint.title("Context"),
        Line(paint(text, color), right=paint(f"{share:.1%}", color)),
        Meter(min(share, 1.0), paint.style(color)),
    ]


def _limits(limits: Sequence[PlanLimit], now: float, paint: Paint) -> list[Row]:
    """Bars that get empty, other than that of the context: they show what is left."""
    rows: list[Row] = []
    for limit in limits:
        left = max(0.0, 100 - limit.percent)
        color = "error" if left < 20 else "warning" if left < 40 else "accent"
        name = paint(limit.window.capitalize(), "muted")
        rows.append(Line(name, right=paint(f"{left:.1f}% left", color)))
        rows.append(Meter(left / 100, paint.style(color)))
        if text := until(limit.resets_at, now):
            rows.append(Line(paint(text, "muted")))
    return [paint.title("Limits"), *rows] if rows else []


def _usage(usage: SessionUsage, paint: Paint) -> list[Row]:
    sent = usage.input_tokens
    hit = f"{usage.cached_input_tokens / sent:.1%}" if sent else "—"
    facts = [
        # As pi counts: what the provider had to read anew.
        ("In", tokens(sent - usage.cached_input_tokens), "input"),
        ("Out", tokens(usage.output_tokens), "output"),
        ("Cache", tokens(usage.cached_input_tokens), "cache"),
        ("Hit", hit, "cache" if sent else "muted"),
    ]
    rows = [
        Line(paint(name, "muted"), right=paint(value, color))
        for name, value, color in facts
    ]
    return [paint.title("Session usage"), *rows]


# Those of Vibe's own plan panel.
_TODO_MARKS = {
    "pending": ("☐", ""),
    "in_progress": ("▶", "warning"),
    "completed": ("☑", "success"),
    "cancelled": ("☒", "muted"),
}


def _having(status: TodoStatus, todos: Sequence[Todo]) -> list[Todo]:
    return [todo for todo in todos if todo.status == status]


def _todos(plan: Sequence[Todo], shown: Sequence[Todo], paint: Paint) -> list[Row]:
    """The items of ``shown``, and how much of the whole ``plan`` is done."""
    if not shown:
        return []
    done = len(_having("completed", plan))
    total = len(plan) - len(_having("cancelled", plan))
    rows: list[Row] = [paint.title("Todos", f"{done}/{total}")]
    for todo in shown:
        mark, color = _TODO_MARKS[todo.status]
        rows.append(Line(paint(f"{mark} {todo.text}", color)))
    return rows


_SUBAGENT_COLORS = {"completed": "success", "failed": "error", "paused": "warning"}


def _subagents(shared: Sequence[Mapping[str, Any]], paint: Paint) -> list[Row]:
    if not shared:
        return []
    rows: list[Row] = [paint.title("Subagents")]
    for each in shared:
        state = str(each["state"])
        color = _SUBAGENT_COLORS.get(state, "accent")
        text = [str(each["agent"]), paint(f" {each['task']}", "muted")]
        rows.append(Line(text, right=paint(state, color)))
    return rows


def _diff(diff: Diff, limit: int, paint: Paint) -> list[Row]:
    """The title and the first ``limit`` files: there can be thousands."""
    if not diff.files:
        return []

    def counts(added: int, removed: int) -> list[Span]:
        return [paint(f"+{added}", "success"), paint(f" -{removed}", "error")]

    title = paint.title("Diff")
    rows: list[Row] = [
        Line(
            [title.text, paint(f" {len(diff.files)}", "muted")],
            right=counts(diff.added, diff.removed),
        )
    ]
    for file in diff.files[:limit]:
        if file.untracked:
            right: Any = paint("new", "success")
        elif file.added is None or file.removed is None:
            right = paint("bin", "muted")
        else:
            right = counts(file.added, file.removed)
        path = Path(file.path)
        # The name first: a long path is cut at its end.
        folder = "" if path.parent == Path() else f" {path.parent}"
        rows.append(Line([path.name, paint(folder, "muted")], right=right))
    return rows


def tokens(count: int) -> str:
    """As in ``12.3k``."""
    size = float(max(0, count))
    for unit in ("", "k", "M"):
        if size < 1000:
            break
        size /= 1000
    else:
        unit = "B"
    return f"{size:.1f}{unit}" if unit and size < 10 else f"{size:.0f}{unit}"


def until(moment: str | None, now: float) -> str:
    """How long until a limit is reset. Rounded up, so that it is never too early."""
    if moment is None:
        return ""
    try:
        at = datetime.fromisoformat(moment)
    except ValueError:
        return ""
    seconds = (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp() - now
    if seconds <= 0:
        return "reset pending"
    days, hours = divmod(int(-(-seconds // 3600)), 24)
    parts = [f"{days}d" if days else "", f"{hours}h" if hours else ""]
    return f"{' '.join(filter(None, parts))} until reset"
