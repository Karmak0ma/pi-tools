"""The latest report of each plan, in a file that every Vibe and pi share.

The providers refuse a second question soon after the first, for minutes. So whoever
asks writes the answer to the file, and the others take it from there. The file is that
of ``pi/pi-usage-vflo``, whose ``shared-report.ts`` explains it, when there is a pi.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .providers import Provider, Report, UsageError

FRESH_S = 300.0
_VERSION = 1
# pi writes no end for a failure in some old entries.
_PI_BACKOFF_S = 30.0


def shared_file(data_dir: Path) -> Path:
    pi = Path.home() / ".pi" / "agent"
    return (pi if pi.is_dir() else data_dir) / "usage-vflo-shared.json"


@dataclass(frozen=True, slots=True)
class Answer:
    # The last good one, also after a failure.
    report: Report | None
    # Seconds since the epoch.
    captured_at: float
    # Why there is nothing newer.
    error: str | None
    # Not worth asking again before.
    next_at: float


class Reports:
    """One for all sessions of this Vibe."""

    def __init__(self, file: Path, folder: Path) -> None:
        self._file = file
        self._folder = folder
        self._locks: dict[str, asyncio.Lock] = {}
        # What went wrong here, and until when. Not for pi, which has its own login.
        self._failures: dict[str, tuple[str, float]] = {}

    async def get(self, provider: Provider, *, force: bool = False) -> Answer:
        """The report of a plan. ``force`` asks anew, unless the provider said wait."""
        async with self._locks.setdefault(provider.id, asyncio.Lock()):
            now = time.time()
            entry = self._entries().get(provider.id, {})
            report, captured_at = _saved(entry)
            if report and now - captured_at < FRESH_S and not force:
                return Answer(report, captured_at, None, captured_at + FRESH_S)

            error, until = self._failures.get(provider.id, ("", 0.0))
            if refused := _refusal(entry):
                error, until = refused
            if now < until and (refused or not force):
                return Answer(report, captured_at, error, until)

            try:
                report = await provider.ask(self._folder)
            except UsageError as failure:
                until = time.time() + failure.wait_s
                self._failures[provider.id] = (str(failure), until)
                if failure.refused:
                    self._publish_refusal(provider, str(failure), until)
                return Answer(report, captured_at, str(failure), until)
            self._failures.pop(provider.id, None)
            captured_at = report["capturedAt"] / 1000
            self._publish(provider, report)
            return Answer(report, captured_at, None, captured_at + FRESH_S)

    def _entries(self) -> dict[str, dict[str, Any]]:
        try:
            saved = json.loads(self._file.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(saved, dict) or saved.get("version") != _VERSION:
            return {}
        entries = saved.get("providers")
        if not isinstance(entries, dict):
            return {}
        return {name: each for name, each in entries.items() if isinstance(each, dict)}

    def _publish(self, provider: Provider, report: Report) -> None:
        self._write(
            provider, {"report": report, "capturedAt": report["capturedAt"]}, keep=False
        )

    def _publish_refusal(self, provider: Provider, message: str, until: float) -> None:
        failure = {
            "at": int(time.time() * 1000),
            "message": message,
            "status": 429,
            "until": int(until * 1000),
        }
        self._write(provider, {"failure": failure}, keep=True)

    def _write(self, provider: Provider, entry: dict[str, Any], *, keep: bool) -> None:
        # Read again: another program may have written while this one asked.
        entries = self._entries()
        old = entries.get(provider.id, {}) if keep else {}
        entries[provider.id] = {**old, **entry}
        content = json.dumps({"version": _VERSION, "providers": entries}, indent=2)
        draft = self._file.with_name(f"{self._file.name}.{os.getpid()}.vibe.tmp")
        # It only saves questions, so a full disk must not take the numbers away.
        with contextlib.suppress(OSError):
            self._file.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(f"{content}\n", "utf-8")
            draft.replace(self._file)


def _saved(entry: dict[str, Any]) -> tuple[Report | None, float]:
    """The report of an entry, if it has what is needed to show it."""
    report, captured_at = entry.get("report"), entry.get("capturedAt")
    if not isinstance(report, dict) or not isinstance(captured_at, int | float):
        return None, 0.0
    for name, needed in (
        ("buckets", ("label", "used")),
        ("metrics", ("label", "value")),
    ):
        rows = report.get(name)
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and all(key in row for key in needed) for row in rows
        ):
            return None, 0.0
    # A clock that was set back must not keep it fresh for ever.
    return report, min(captured_at / 1000, time.time())


def _refusal(entry: dict[str, Any]) -> tuple[str, float] | None:
    """The answer 429 that pi or a Vibe got, while it counts."""
    failure = entry.get("failure")
    if not isinstance(failure, dict) or failure.get("status") != 429:
        return None
    until, at = failure.get("until"), failure.get("at")
    if isinstance(until, int | float):
        end = until / 1000
    elif isinstance(at, int | float):
        end = at / 1000 + _PI_BACKOFF_S
    else:
        return None
    if end <= time.time():
        return None
    return str(failure.get("message") or "The provider asks to wait."), end
