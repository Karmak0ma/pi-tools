"""Tool output that must survive.

Pruning never clears a protected output. A compression does not refuse it
either: it copies it into the summary, so that one write call does not become a
wall in the middle of the history.
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, cast

from .jscompat import trim
from .view import Msg

# Never pruned, whatever the settings say: they record what changed.
PRUNE_PROTECTED = frozenset({"compress", "write", "edit", "todo"})
_PATH_KEYS = frozenset({"path", "filePath", "filepath", "target"})
# A stored format: a merge finds older protected output by this text.
_INTRO = (
    "\n\nThe following protected tool output was part of this range and is "
    "preserved verbatim:"
)


def _paths(value: object, cwd: str) -> Iterable[str]:
    if isinstance(value, list):
        for item in cast("list[object]", value):
            yield from _paths(item, cwd)
    elif isinstance(value, Mapping):
        for key, child in cast("Mapping[str, object]", value).items():
            if key in _PATH_KEYS and isinstance(child, str):
                yield os.path.normpath(os.path.join(cwd or os.getcwd(), child))
            yield from _paths(child, cwd)


_WILDCARDS = {"**/": "(?:.*/)?", "*": ".*", "?": "."}


def _glob(path: str, pattern: str) -> bool:
    # `**/` is any number of folders, also none. `*` and `?` also match "/": a
    # pattern that protects too much is the safe failure. One pass, because a
    # second one would rewrite the `*` and `?` that the first one inserted.
    source = re.sub(
        r"\*\*/|[*?]|[.+^${}()|\[\]\\]",
        lambda m: _WILDCARDS.get(m[0], "\\" + m[0]),
        pattern,
    )
    try:
        return re.fullmatch(source, path) is not None
    except re.error:
        return True


def matches_pattern(args: object, patterns: Sequence[str], cwd: str) -> bool:
    return any(_glob(path, p) for path in _paths(args, cwd) for p in patterns)


def protected_from_pruning(
    name: str,
    args: object,
    tools: Collection[str],
    patterns: Sequence[str],
    cwd: str,
) -> bool:
    return (
        name in PRUNE_PROTECTED or name in tools or matches_pattern(args, patterns, cwd)
    )


def sections(
    messages: Sequence[Msg],
    covered: Collection[str],
    tools: Collection[str],
    patterns: Sequence[str],
    cwd: str,
) -> str:
    """The protected output of one unit's calls, verbatim.

    Calls that a merged block covers are left out: that block already carries
    their output, which may differ from what the history holds now.
    """
    calls: dict[str, tuple[str, Mapping[str, Any]]] = {
        call.id: (call.name, call.args)
        for message in messages
        for call in message.calls
    }
    found: list[str] = []
    for message in messages:
        call = calls.get(message.call_id)
        if message.role != "toolResult" or call is None or message.call_id in covered:
            continue
        name, args = call
        if name not in tools and not matches_pattern(args, patterns, cwd):
            continue
        if text := trim("\n".join(message.texts)):
            found.append(f"\n### Tool: {name}\n{text}")
    return "".join(found)


def append(summary: str, bodies: Iterable[str]) -> str:
    """``summary`` and the protected output after it, each body once."""
    kept = list(dict.fromkeys(body for body in bodies if body))
    return summary + _INTRO + "".join(kept) if kept else summary


def extract(summary: str, authored: str) -> str:
    """The protected output a block carries, so that a merge can copy it."""
    suffix = summary[len(authored) :]
    return suffix[len(_INTRO) :] if suffix.startswith(_INTRO) else ""
