"""Between the host's flat messages, the messages the rules work on, and edits.

A rule changes a copy of a message. The edits are then read from the difference
between what came in and what goes out, so no rule has to know about edits.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

from .entry_log import Message
from .jscompat import dumps, text_tokens, trim

LABEL_TAG = "pi-dcp-message-id"
_MARKER = f"<{LABEL_TAG}>"
# One label, or the start of one: a model can stop right after it copied the
# opening tag, mostly because a tool call follows.
_ECHO = re.compile(
    rf"\n*<{LABEL_TAG}>(?:[^<]*</{LABEL_TAG}>|(?:m[0-9]{{4}}|b[0-9]{{4}}|BLOCKED)?\s*(?=<|\Z))"
)

# Protection rules and users name a few tools as Pi does.
_PI_NAMES = {"read_file": "read", "write_file": "write"}
# The host puts a server's tools under a prefix.
_OWN_TOOL = re.compile(r"^.+__(compress|search_compressed)$")


def tool_name(name: str) -> str:
    match = _OWN_TOOL.match(name)
    return match[1] if match else _PI_NAMES.get(name, name)


def format_label(ref: str) -> str:
    return f"\n<{LABEL_TAG}>{ref}</{LABEL_TAG}>"


@dataclass(frozen=True, slots=True)
class Call:
    id: str
    name: str
    args: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Msg:
    """A message as the rules see it.

    ``role`` is system, user, custom (written by the harness), assistant,
    toolResult, summary or nudge. ``texts`` are its text parts.
    """

    role: str
    texts: tuple[str, ...]
    # Position in the host's messages; None for a message made here.
    index: int | None = None
    calls: tuple[Call, ...] = ()
    call_id: str = ""
    name: str = ""
    is_error: bool = False

    @property
    def text(self) -> str:
        return "".join(self.texts)

    @property
    def visible(self) -> bool:
        """Whether a provider would send it.

        A label is content: on an otherwise empty message it would make the
        provider send a message it would have left out.
        """
        if self.role == "toolResult":
            return True
        return bool(self.calls) or any(trim(text) for text in self.texts)

    @property
    def empty(self) -> bool:
        """An assistant turn without content. It is not part of the history."""
        return self.role == "assistant" and not self.texts and not self.calls

    def labeled(self, tag: str) -> Msg:
        suffix = format_label(tag)
        if self.role == "system":
            return self
        if self.role == "toolResult":
            return replace(self, texts=(*self.texts, suffix))
        if not self.texts:
            return replace(self, texts=(suffix,))
        return replace(self, texts=(*self.texts[:-1], self.texts[-1] + suffix))

    @property
    def tokens(self) -> int:
        total = sum(text_tokens(text) for text in self.texts)
        total += sum(text_tokens(dumps(call.args)) for call in self.calls)
        # pi-dcp counts the (empty) tool bookkeeping of a system message too.
        return total + (1 if self.role == "system" else 0)


def estimate(messages: Sequence[Msg]) -> int:
    return sum(message.tokens for message in messages)


def _arguments(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    rest = dict(cast("Mapping[str, Any]", value))
    if "file_path" not in rest:
        return rest
    # Protected file patterns look for `path`; the host's file tools say `file_path`.
    path = rest.pop("file_path")
    return {"path": path, **rest}


def strip_echoes(text: str) -> str:
    return _ECHO.sub("", text)


def to_msg(message: Message, index: int) -> Msg:
    role: str = message["role"]
    text: str = message.get("text") or ""
    if role == "tool":
        return Msg(
            "toolResult",
            (text,),
            index,
            call_id=message.get("tool_call_id") or "",
            name=tool_name(message.get("name") or ""),
            is_error=message.get("outcome") == "failure",
        )
    if role == "assistant":
        texts: tuple[str, ...] = (text,) if text else ()
        # The host stored the reply before anyone could remove the labels the
        # model imitated, so they are removed from each request instead.
        if _MARKER in text:
            cleaned = strip_echoes(text)
            texts = (cleaned,) if trim(cleaned) else ()
        calls = tuple(
            Call(call["id"], tool_name(call["name"]), _arguments(call.get("arguments")))
            for call in message.get("tool_calls") or ()
        )
        return Msg(role, texts, index, calls)
    if role == "user" and message.get("context"):
        return Msg("custom", (text,), index)
    return Msg(role, (text,), index)


def to_edits(
    original: Sequence[Message], before: Sequence[Msg], after: Sequence[Msg]
) -> list[dict[str, Any]]:
    """The edits that turn ``before`` into ``after``."""
    edits: list[dict[str, Any]] = []
    sent = [cast("int", message.index) for message in before]
    position = 0
    added: list[str] = []
    ends: list[Msg | None] = [*after, None]
    for message in ends:
        if message is not None and message.index is None:
            added.append(message.text)
            continue
        first = position
        index = None if message is None else message.index
        while position < len(sent) and sent[position] != index:
            position += 1
        removed = sent[first:position]
        if removed:
            # Several blocks can follow each other: the first takes the place of
            # the whole gap and the others are inserted behind it, in order.
            edits.append(
                {
                    "type": "replace",
                    "start": removed[0],
                    "end": removed[-1] + 1,
                    "text": added.pop(0),
                }
            )
        following = len(original) if index is None else index
        edits.extend(
            {"type": "insert", "index": following, "text": text} for text in added
        )
        added = []
        if message is not None:
            edits.extend(
                _message_edits(original[cast("int", index)], before[position], message)
            )
            position += 1
    return edits


def _message_edits(original: Message, before: Msg, after: Msg) -> list[dict[str, Any]]:
    index = after.index
    raw: str = original.get("text") or ""
    text = after.text
    if after.role == "assistant":
        edit: dict[str, Any] = {"type": "set_reply", "index": index}
        # Against the host's text: `before` has lost imitated labels already. A reply
        # that was only a label keeps it: a host refuses to send an empty one.
        if text != raw and (text or after.calls):
            edit["text"] = text
        earlier = {call.id: dumps(call.args) for call in before.calls}
        changed = {
            call.id: dict(call.args)
            for call in after.calls
            if dumps(call.args) != earlier.get(call.id)
        }
        if changed:
            edit["arguments"] = changed
        return [edit] if len(edit) > 2 else []
    edits: list[dict[str, Any]] = []
    if text.startswith(raw):
        text = text[len(raw) :]
    else:
        # Only a cleared tool result differs before its label.
        cleared = after.texts[0]
        edits.append({"type": "set_tool_result", "index": index, "text": cleared})
        text = text[len(cleared) :]
    if text:
        edits.append({"type": "append", "index": index, "text": text})
    return edits
