"""What the advisor reads of the conversation.

Vibe shows an extension the messages of each model call. What tools answered since the
last one is not in them yet, so it is kept apart until the next call has it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from vibe.extensions import Message

# Of one tool result, and of the arguments of one call. Longer ones lose their middle.
_MAX_TOOL_CHARS = 4_000
_GAP = "\n\n"


class Conversation:
    def __init__(self) -> None:
        self._messages: Sequence[Message] = ()
        self._since: list[Message] = []

    def sent(self, messages: Sequence[Message]) -> None:
        """The model is called with ``messages``."""
        self._messages = messages
        self._since = []

    def answered(
        self, name: str, arguments: Mapping[str, Any], text: str, failed: bool
    ) -> None:
        """A tool ran after the last model call."""
        call = {"name": name, "arguments": arguments}
        outcome = "failure" if failed else "success"
        self._since += [
            {"role": "assistant", "text": "", "tool_calls": [call]},
            {"role": "tool", "name": name, "text": text, "outcome": outcome},
        ]

    def text(self, max_chars: int) -> str:
        """The newest of it within ``max_chars``, or all of it for 0.

        The user's last message has a place kept for it, up to half of the room. An entry
        that is too long is left out whole, and the text says where some are missing.
        """
        messages = [*self._messages, *self._since]
        entries = [(message, _entry(message)) for message in messages]
        shown = [(message, text) for message, text in entries if text]
        texts = [text for _, text in shown]
        if not max_chars or len(_GAP.join(texts)) <= max_chars:
            return _GAP.join(texts)
        asked = [i for i, (message, _) in enumerate(shown) if _from_user(message)]
        return _join(texts, _newest(texts, asked[-1] if asked else None, max_chars))


def _newest(texts: Sequence[str], asked: int | None, max_chars: int) -> set[int]:
    kept: set[int] = set()
    # Each may stand beside a gap, which has to be told.
    cost = [len(text) + len(_GAP) + len(_omitted(len(texts))) for text in texts]
    left = max_chars
    if asked is not None and cost[asked] <= max_chars // 2:
        kept.add(asked)
        left -= cost[asked]
    for index in reversed(range(len(texts))):
        if index in kept:
            continue
        if cost[index] <= left:
            kept.add(index)
            left -= cost[index]
        elif cost[index] <= max_chars // 2:
            # Not one long entry in the way, but the end of the room.
            break
    return kept


def _join(texts: Sequence[str], kept: set[int]) -> str:
    parts: list[str] = []
    missing = 0
    for index, text in enumerate(texts):
        if index not in kept:
            missing += 1
            continue
        if missing:
            parts.append(_omitted(missing))
            missing = 0
        parts.append(text)
    if missing:
        parts.append(_omitted(missing))
    return _GAP.join(parts)


def _omitted(count: int) -> str:
    return f"[{count} {'entry' if count == 1 else 'entries'} left out here]"


def _from_user(message: Message) -> bool:
    return message.get("role") == "user" and not message.get("context")


def _entry(message: Message) -> str:
    text = str(message.get("text") or "").strip()
    match message.get("role"):
        case "user" if text:
            # Vibe writes some itself, such as the summary after a compaction.
            who = (
                "Context from Vibe, not the user" if message.get("context") else "User"
            )
            return f"{who}: {text}"
        case "assistant":
            calls = [
                f"[Tool Call: {call.get('name')}({_arguments(call.get('arguments'))})]"
                for call in message.get("tool_calls") or ()
            ]
            said = [text] if text else []
            return f"Executor: {'\n'.join([*said, *calls])}" if said or calls else ""
        case "tool":
            kind = "error" if message.get("outcome") == "failure" else "output"
            return f"[Tool Result for {message.get('name')}] ({kind}):\n{_cut(text)}"
    # The system prompt is Vibe's own, and long.
    return ""


def _arguments(arguments: object) -> str:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False, default=str)
    return _cut(arguments)


def _cut(text: str) -> str:
    if len(text) <= _MAX_TOOL_CHARS:
        return text
    half = _MAX_TOOL_CHARS // 2
    missing = len(text) - 2 * half
    return f"{text[:half]}\n[{missing} characters left out]\n{text[-half:]}"
