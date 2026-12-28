"""The receipt of a compression, drawn from the engine's numbers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("vibe.extensions", reason="cards are drawn with Vibe's types")

# As Vibe loads it: the folder is the package, whatever its name.
_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("dcp_extension", _ROOT / "__init__.py")
assert _SPEC and _SPEC.loader
sys.modules["dcp_extension"] = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sys.modules["dcp_extension"])

from dcp_extension import cards  # noqa: E402
from dcp_extension.dcp_engine import Receipt  # noqa: E402
from vibe.extensions import Line, Span  # noqa: E402


def test_the_user_hears_of_an_invalid_setting(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    settings = sys.modules["dcp_extension"]._Settings(path)
    assert settings.problem() is None
    path.write_text('{"compress": {"permission": "deny"}, "nudge": {"typo": 1}}')
    problem = settings.problem()
    assert "nudge.typo" in problem and str(path) in problem
    path.write_text("not JSON")
    assert "default settings" in settings.problem()


_CALL = {
    "topic": "Work",
    "content": [{"startId": "m0001", "endId": "m0004", "summary": "It is done."}],
}


def _text(row: object) -> str:
    assert isinstance(row, Line)
    parts = [row.text] if isinstance(row.text, str | Span) else row.text
    return "".join(p if isinstance(p, str) else p.text for p in parts)


def _receipt(**changes: object) -> Receipt:
    facts = {
        "number": 2,
        "saved": 20_000,
        "tools": 3,
        "messages": 9,
        "session_saved": 50_000,
        "used_before": 80_000,
        "window": 200_000,
        "parts": (("system", 10_000), ("summary", 100), ("history", 49_900)),
        "history": (30_000, 20_000),
    }
    return Receipt(**(facts | changes))  # type: ignore[arg-type]


def test_the_bar_shows_what_is_left_and_what_came_free() -> None:
    card = cards.compressing(_CALL, _receipt())
    [row] = card.rows
    assert "30.0% used · 1 summary  +10.0%" in _text(row)
    assert isinstance(row, Line)
    cells = {
        s.style: len(s.text) for s in row.text if isinstance(s, Span) and "█" in s.text
    }
    assert sum(cells.values()) == 24
    # A small summary is still there to see.
    assert cells[cards._SUMMARY] == 1


def test_without_a_count_from_the_provider_only_the_savings_are_shown() -> None:
    card = cards.compressing(_CALL, _receipt(used_before=None, parts=()))
    assert _text(card.rows[0]) == "✓ 20.0k tokens saved"
    assert card.expanded


def test_many_blocks_do_not_fill_the_bar() -> None:
    parts = tuple(("summary", 10) for _ in range(100)) + (("history", 59_000),)
    [row] = cards.compressing(_CALL, _receipt(parts=parts)).rows
    assert isinstance(row, Line)
    cells = sum(len(s.text) for s in row.text if isinstance(s, Span) and "█" in s.text)
    assert cells == 24 and "100 summaries" in _text(row)
