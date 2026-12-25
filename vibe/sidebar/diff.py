"""The changes in the session's repository that are not committed."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_TIMEOUT_S = 5.0
# Git's empty tree: what a repository without a commit is compared with.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


@dataclass(frozen=True, slots=True)
class Changed:
    path: str
    # None for a binary or a new file.
    added: int | None = None
    removed: int | None = None
    untracked: bool = False


@dataclass(frozen=True, slots=True)
class Diff:
    """The changed files and their totals, which are the same for every redraw."""

    files: Sequence[Changed] = ()
    added: int = 0
    removed: int = 0

    @classmethod
    def of(cls, files: Sequence[Changed]) -> Diff:
        added = sum(file.added or 0 for file in files)
        return cls(files, added, sum(file.removed or 0 for file in files))


async def read_diff(folder: Path) -> Sequence[Changed] | None:
    """The changed files of the whole repository; None when git cannot tell."""
    # Without this option git may write its index, and then a git command that the
    # agent runs at the same moment fails. Without renames there is one path a record.
    diff = ("--no-optional-locks", "diff", "--numstat", "-z", "--no-renames")
    tracked = await _git(folder, *diff, "HEAD")
    if tracked is None:
        tracked = await _git(folder, *diff, _EMPTY_TREE)
    if tracked is None:
        return None
    new = await _git(
        folder, "ls-files", "--others", "--exclude-standard", "-z", "--full-name", ":/"
    )
    files = [_changed(record) for record in tracked.split("\0") if record]
    files += [Changed(path, untracked=True) for path in (new or "").split("\0") if path]
    return sorted(files, key=lambda file: file.path)


def _changed(record: str) -> Changed:
    added, removed, path = record.split("\t", 2)
    if added == "-":
        return Changed(path)
    return Changed(path, int(added), int(removed))


async def _git(folder: Path, *args: str) -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=folder,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), _TIMEOUT_S)
    except TimeoutError:
        return None
    finally:
        # Also when the session closes in the meantime.
        if process.returncode is None:
            process.kill()
            await process.wait()
    return output.decode("utf-8", "replace") if process.returncode == 0 else None
