"""What the sidebar makes of the facts that Vibe gives it."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sidebar import Paint, Sidebar, _limits, until
from sidebar.diff import Changed, read_diff
from sidebar.settings import Settings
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


@pytest.mark.asyncio
async def test_a_long_list_is_cut_until_a_click_and_finished_todos_go(
    tmp_path: Path,
) -> None:
    shown: list[Any] = []
    session: Any = SimpleNamespace(
        cwd=tmp_path,
        model="medium",
        thinking="high",
        usage=SessionUsage(50_000, 100_000, 3000, 1000, 1_250_000),
        plan_limits=(),
        todos=[Todo("old", "completed")]
        + [Todo(f"item {number}", "pending") for number in range(9)],
        shared={},
        ui=SimpleNamespace(set_panel=lambda rows, title="": shown.append(rows)),
    )
    sidebar = Sidebar(session, Settings(tmp_path / "settings.json"))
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
        for _ in range(5):
            sidebar.turn_settled()
        sidebar.draw()
        later = _lines(shown[-1])
    finally:
        await sidebar.stop()

    assert "50k / 100k|50.0%" in cut
    assert "Out|1.2M" in cut
    assert "Hit|33.3%" in cut
    assert "○ item 7|" in cut and "○ item 8|" not in cut
    assert (_plain(more.text), more.command) == ("… 2 more", "sidebar expand todos")
    assert whole[-1] == "✓ old|"
    assert later[-1] == "○ item 8|"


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
