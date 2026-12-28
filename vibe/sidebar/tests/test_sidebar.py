"""What the sidebar makes of the facts that Vibe gives it."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sidebar as package
from sidebar import Paint, Sidebar, _limits, _usage, until
from sidebar.diff import Changed, read_diff
from sidebar.settings import PALETTES, Settings
from vibe.extensions import Line, PlanLimit, SessionUsage, Todo


def _plain(text: Any) -> str:
    if isinstance(text, str):
        return text
    if hasattr(text, "text"):
        return text.text
    return "".join(map(_plain, text))


def _lines(rows: Any) -> list[str]:
    return [
        f"{_plain(row.text)}|{_plain(row.right)}"
        for row in rows
        if isinstance(row, Line)
    ]


def test_limits_show_what_is_left_and_until_when() -> None:
    limits = [
        PlanLimit("month", 130.0, None),
        PlanLimit("week", 25.0, "1970-01-02T01:30:00Z"),
    ]

    assert _lines(_limits(limits, 0.0, Paint({}))) == [
        "Limits|",
        "Month|0.0% left",
        "Week|75.0% left",
        "1d 2h until reset|",
    ]
    assert until("1970-01-01T00:00:00Z", 1.0) == "reset pending"


@pytest.mark.parametrize("palette", PALETTES.values(), ids=PALETTES)
def test_usage_has_the_colors_of_pi(palette: Any) -> None:
    rows = _usage(SessionUsage(0, 0, 3000, 1000, 500), Paint(palette))[1:]
    empty = _usage(SessionUsage(0, 0, 0, 0, 0), Paint(palette))[-1]

    kinds = ("input", "output", "cache", "cache")
    # `Span` refuses a style that Vibe does not know.
    assert [row.right.style for row in rows] == [palette[kind] for kind in kinds]
    assert _lines([empty]) == ["Hit|—"]
    assert empty.right.style == palette.get("muted", "muted")


def _session(folder: Path, shown: list[Any], todos: list[Todo]) -> Any:
    return SimpleNamespace(
        cwd=folder,
        model="medium",
        thinking="high",
        usage=SessionUsage(50_000, 100_000, 3000, 1000, 1_250_000),
        plan_limits=(),
        todos=todos,
        shared={},
        ui=SimpleNamespace(set_panel=lambda rows, title="": shown.append(rows)),
    )


@pytest.mark.asyncio
async def test_a_redraw_makes_rows_only_of_the_files_it_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [Changed(f"src/{number:05}.py", 2, 1) for number in range(9_998)]
    files += [Changed("raw.bin"), Changed("src/new.py", untracked=True)]
    shown: list[Any] = []
    looked_at: list[str] = []

    def path(*parts: str) -> Path:
        looked_at.extend(parts)
        return Path(*parts)

    async def read(folder: Path) -> list[Changed]:
        return files

    monkeypatch.setattr(package, "read_diff", read)
    settings = Settings(tmp_path / "settings.json")
    sidebar = Sidebar(_session(tmp_path, shown, []), settings)
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        monkeypatch.setattr(package, "Path", path)
        sidebar.draw()
        short, made = _lines(shown[-1]), len(looked_at)
        sidebar.expanded = {"diff"}
        sidebar.draw()
        long = _lines(shown[-1])
    finally:
        await sidebar.stop()

    assert "Diff 10000|+19996 -9998" in short
    assert short[-2:] == ["00004.py src|+2 -1", "… 9995 more|"]
    assert made == 5
    assert long[-2:] == ["00099.py src|+2 -1", "… 9900 more|"]


@pytest.mark.asyncio
async def test_a_turn_that_ends_during_a_read_is_read_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = 0
    reading, go_on = asyncio.Event(), asyncio.Event()

    async def read(folder: Path) -> list[Changed]:
        nonlocal reads
        reads += 1
        reading.set()
        await go_on.wait()
        return []

    monkeypatch.setattr(package, "read_diff", read)
    settings = Settings(tmp_path / "settings.json")
    sidebar = Sidebar(_session(tmp_path, [], []), settings)
    try:
        await reading.wait()
        sidebar.turn_settled()
        go_on.set()
        await asyncio.sleep(0.05)
        assert reads == 2
    finally:
        await sidebar.stop()


@pytest.mark.asyncio
async def test_a_long_list_is_cut_until_a_click(
    tmp_path: Path,
) -> None:
    shown: list[Any] = []
    todos = [Todo("old", "completed")]
    todos += [Todo(f"item {number}", "pending") for number in range(9)]
    sidebar = Sidebar(
        _session(tmp_path, shown, todos), Settings(tmp_path / "settings.json")
    )
    try:
        cut = _lines(shown[-1])
        [more] = [
            row
            for row in shown[-1]
            if isinstance(row, Line) and "more" in _plain(row.text)
        ]
        sidebar.expanded = {"todos"}
        sidebar.draw()
        whole = _lines(shown[-1])
    finally:
        await sidebar.stop()

    assert "50k / 100k|50.0%" in cut
    assert "Out|1.2M" in cut
    assert "Hit|33.3%" in cut
    assert "☐ item 6|" in cut and "☐ item 7|" not in cut
    assert (_plain(more.text), more.command) == ("… 2 more", "sidebar expand todos")
    assert whole[-1] == "☐ item 8|"


@pytest.mark.asyncio
async def test_the_plan_goes_from_the_last_completed_items_to_the_next_ones(
    tmp_path: Path,
) -> None:
    shown: list[Any] = []
    todos = [
        Todo("next", "pending"),
        Todo("one", "completed"),
        Todo("dropped", "cancelled"),
        Todo("two", "completed"),
        Todo("now", "in_progress"),
        Todo("three", "completed"),
        Todo("last", "pending"),
    ]
    session = _session(tmp_path, shown, todos)
    sidebar = Sidebar(session, Settings(tmp_path / "settings.json"))

    def plan() -> list[str]:
        sidebar.draw()
        lines = _lines(shown[-1])
        starts = [at for at, line in enumerate(lines) if line.startswith("Todos|")]
        return lines[starts[0] :] if starts else []

    def five_turns() -> None:
        for _ in range(5):
            sidebar.turn_settled()

    try:
        first = plan()
        five_turns()
        later = plan()
        session.todos = [Todo(name, "completed") for name in ("now", "next", "last")]
        finished = plan()
        five_turns()
        gone = plan()
    finally:
        await sidebar.stop()

    open_plan = ["Todos|3/6", "☑ two|", "☑ three|", "▶ now|", "☐ next|", "☐ last|"]
    assert first == [*open_plan, "☒ dropped|"]
    assert later == open_plan
    assert finished == ["Todos|3/3", "☑ next|", "☑ last|"]
    assert gone == []


@pytest.mark.asyncio
async def test_the_plan_of_another_provider_takes_the_place_of_vibes(
    tmp_path: Path,
) -> None:
    shown: list[Any] = []
    session = _session(tmp_path, shown, [])
    session.plan_limits = [PlanLimit("month", 10.0, None)]
    sidebar = Sidebar(session, Settings(tmp_path / "settings.json"))
    try:
        own = _lines(shown[-1])
        session.shared["usage"] = [PlanLimit("5 hours", 62.0, None)]
        sidebar.draw()
        other = _lines(shown[-1])
    finally:
        await sidebar.stop()

    assert "Month|90.0% left" in own
    assert "5 hours|38.0% left" in other and "Month|90.0% left" not in other


def test_the_diff_has_each_kind_of_change(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        options = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(
            ["git", *options, *args], cwd=tmp_path, check=True, capture_output=True
        )

    inner = tmp_path / "inner"
    inner.mkdir()
    assert asyncio.run(read_diff(tmp_path)) is None

    git("init")
    (tmp_path / "a\tb.txt").write_text("one\ntwo\n")
    git("add", ".")
    assert asyncio.run(read_diff(tmp_path)) == [Changed("a\tb.txt", 2, 0)]

    git("commit", "-m", "first")
    (tmp_path / "a\tb.txt").write_text("one\nthree\n")
    (tmp_path / "raw.bin").write_bytes(b"\0\1")
    git("add", "raw.bin")
    (inner / "new.txt").write_text("new\n")
    # Also what is outside the session's folder, but in its repository.
    assert asyncio.run(read_diff(inner)) == [
        Changed("a\tb.txt", 1, 1),
        Changed("inner/new.txt", untracked=True),
        Changed("raw.bin"),
    ]
