"""State that belongs to places in a conversation.

A session's history is Vibe's, and a rewind or a fork changes it without asking
anyone else. State kept next to it must follow. Each entry here is therefore
pinned to a place in the history, not to a session or a time:

- to the tool call that made it, while a tool runs;
- otherwise to the message that was last when it was written.

A message is named by a hash of itself and of every message before it. The name
is the same in every request, in another process and in a fork, and it changes
when anything before it does. An entry whose place is not in the conversation is
not shown. So a rewind hides what was decided after it, a copy of the file is
right for a fork, and neither has to be reported here.

A compaction rebuilds the history, so it hides every entry written before it.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

type Message = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Entry:
    data: Mapping[str, Any]
    # Seconds since the epoch.
    at: float
    # The message it follows. For an entry of a tool call, the reply that made
    # the call. While that call still runs the reply is not in the messages yet:
    # the index is then the last message.
    index: int


def message_names(messages: Sequence[Message]) -> list[str]:
    """The names of the messages, in order.

    A system prompt at the start is named by its position: Vibe may change it
    between two requests, and that must not rename the whole conversation.
    """
    return MessageNames().of(messages)


class MessageNames:
    """Names messages, and remembers the last conversation it named.

    A request repeats all of the one before it, so only its new messages have to
    be hashed. A message counts as known when it equals the one at its place, and
    the names are those that :func:`message_names` gives.

    Equal is not quite the same: ``1 == True`` in Python. Only the arguments of a
    call can differ in that way, and two calls also differ in their ID.
    """

    def __init__(self) -> None:
        # One value, replaced as a whole: threads may share this object.
        self._last: tuple[Sequence[Message], list[str]] = ((), [])

    def of(self, messages: Sequence[Message]) -> list[str]:
        known, known_names = self._last
        names: list[str] = []
        previous = ""
        # Whether all messages so far have the names they had.
        same = True
        for position, message in enumerate(messages):
            same = same and position < len(known)
            if message["role"] == "system" and not previous:
                same = same and known[position]["role"] == "system"
                names.append(f"system-{position}")
                continue
            same = same and message == known[position]
            previous = known_names[position] if same else _name(previous, message)
            names.append(previous)
        # The start of the known conversation leaves the rest of it known.
        if not same:
            self._last = (list(messages), names)
        return list(names)


def _name(previous: str, message: Message) -> str:
    content = {key: value for key, value in message.items() if key != "index"}
    text = previous + json.dumps(content, sort_keys=True, ensure_ascii=False)
    # A lone surrogate is valid in a message and not in UTF-8.
    raw = text.encode("utf-8", "surrogatepass")
    return hashlib.sha256(raw).hexdigest()[:32]


def _callers(messages: Sequence[Message]) -> dict[str, int]:
    """Tool call id -> the index of the reply that made it."""
    return {
        call["id"]: index
        for index, message in enumerate(messages)
        for call in message.get("tool_calls") or ()
    }


class EntryLog:
    """The entries of one session, in a JSON Lines file that is only appended to."""

    def __init__(self, path: Path | None) -> None:
        """Read ``path``; None keeps the entries in memory."""
        self._path = path
        self._stored: list[dict[str, Any]] = []
        self._seen: dict[str, float] = {}
        self._naming = MessageNames()
        self._names: list[str] = []
        self._callers: dict[str, int] = {}
        self._running: set[str] = set()
        # Set when a process died in the middle of a line: the next line must
        # not be glued to it.
        self._torn = False
        if path is None:
            return
        try:
            text = path.read_text("utf-8", "replace")
        except FileNotFoundError:
            return
        self._torn = bool(text) and not text.endswith("\n")
        for line in text.split("\n"):
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            if "seen" in item:
                self._seen.setdefault(item["seen"], item["at"])
            elif "data" in item:
                self._stored.append(item)

    def show(self, messages: Sequence[Message]) -> None:
        """Take ``messages`` as the conversation from now on."""
        self._names = self._naming.of(messages)
        self._callers = _callers(messages)
        # A request is only made once every tool call has ended. A call that
        # these messages do not have was rewound: its entries must not stay.
        self._running.clear()
        now = time.time()
        unseen = [name for name in self._names if name not in self._seen]
        self._seen.update(dict.fromkeys(unseen, now))
        self._write([{"seen": name, "at": now} for name in unseen])

    @property
    def names(self) -> Sequence[str]:
        """The names of the messages shown last."""
        return self._names

    def entries(self) -> list[Entry]:
        """The entries that belong to the conversation, in its order."""
        return self._belonging(self._names, self._callers, self._running)

    def view(self, messages: Sequence[Message]) -> list[Entry]:
        """The entries that belong to ``messages``. Changes and stores nothing."""
        return self._belonging(self._naming.of(messages), _callers(messages), set())

    def _belonging(
        self, names: Sequence[str], callers: Mapping[str, int], running: set[str]
    ) -> list[Entry]:
        places = {name: index for index, name in enumerate(names)}
        shown: list[Entry] = []
        for item in self._stored:
            call = item.get("call")
            if call is None:
                index = places.get(item["after"])
            elif call in running:
                index = len(names) - 1
            else:
                index = callers.get(call)
            if index is not None:
                shown.append(Entry(item["data"], item["at"], index))
        # Stable: entries of one place stay in the order they were written.
        return sorted(shown, key=lambda entry: entry.index)

    def append(
        self,
        data: Mapping[str, Any],
        *,
        after: int | None = None,
        call_id: str | None = None,
    ) -> None:
        """Store ``data`` after message ``after`` (the last), or for a running call."""
        item: dict[str, Any] = {"data": data, "at": time.time()}
        if call_id is not None:
            item["call"] = call_id
            if call_id not in self._callers:
                self._running.add(call_id)
        elif self._names:
            item["after"] = self._names[-1 if after is None else after]
        else:
            raise ValueError("an entry needs a conversation to belong to")
        self._stored.append(item)
        self._write([item])

    def seen_at(self, index: int) -> float:
        """When message ``index`` was first shown. Vibe's messages carry no date."""
        return self._seen[self._names[index]]

    def _write(self, items: Sequence[Mapping[str, Any]]) -> None:
        if self._path is None or not items:
            return
        lines = "".join(json.dumps(item) + "\n" for item in items)
        if self._torn:
            lines = "\n" + lines
            self._torn = False
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Entries hold what the conversation held: only the user may read them.
        handle = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(handle, lines.encode())
        finally:
            os.close(handle)
