"""Plays the host: it keeps a history and asks for edits and tools.

``Python`` drives this package. ``tests/test_parity.py`` adds a second side that
drives the original and compares every answer.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dcp_engine import ContextRequest, Dcp, EntryLog, ToolError


class Settings:
    """A settings store in memory, with a file-like name for the messages."""

    def __init__(self, location: str, patch: Mapping[str, Any]) -> None:
        self.location = location
        self.patch: dict[str, Any] = json.loads(json.dumps(patch))

    def load(self) -> Mapping[str, Any]:
        return json.loads(json.dumps(self.patch))

    def save(self, patch: Mapping[str, Any]) -> None:
        _merge(self.patch, patch)


def _merge(into: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(into.get(key), dict):
            _merge(into[key], value)
        else:
            into[key] = value


class Python:
    def __init__(self, home: Path, settings: Mapping[str, Any]) -> None:
        self.home = home
        self.settings = Settings(str(home / "settings.json"), settings)
        self.session_id = "session-1"
        self.log_path = home / "session-1.jsonl"
        self.dcp: Dcp | None = None
        # Vibe shows the log each request before it asks for edits. Another host
        # may leave that to the engine.
        self.shows_first = True

    def _engine(self) -> Dcp:
        if self.dcp is None:
            self.log = EntryLog(self.log_path)
            self.dcp = Dcp(
                session_id=self.session_id,
                log=self.log,
                settings=self.settings,
                stats_path=self.home / "stats.jsonl",
                project="/work",
            )
        return self.dcp

    def transform(self, request: Mapping[str, Any]) -> dict[str, Any]:
        engine = self._engine()
        if self.shows_first:
            self.log.show(request["messages"])
        answer = engine.transform(
            ContextRequest(
                messages=request["messages"],
                turn_id=request["turn_id"],
                model=request["model"],
                provider=request["provider"],
                context_window=request["context_window"],
                context_tokens=request["context_tokens"],
            )
        )
        return {"edits": answer.edits, "notices": answer.notices}

    def compaction(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        engine = self._engine()
        if self.shows_first:
            self.log.show(messages)
        return engine.project_for_compaction(messages)

    def call_tool(self, name: str, call_id: str, params: Mapping[str, Any]) -> str:
        try:
            return self._engine().call_tool(name, call_id, params)
        except ToolError as error:
            return str(error)

    def command(self, args: str) -> dict[str, Any]:
        answer = self._engine().command(args)
        result: dict[str, Any] = {"text": answer.text}
        if answer.prompt is not None:
            result["prompt"] = answer.prompt
        return result

    def restart(self) -> None:
        self.dcp = None

    def fork(self, session_id: str) -> None:
        """A fork has its own copy of the log and another session id."""
        copy = self.home / f"{session_id}.jsonl"
        if self.log_path.exists():
            copy.write_bytes(self.log_path.read_bytes())
        self.session_id, self.log_path, self.dcp = session_id, copy, None


class Refused(ValueError):
    """The host would refuse these edits, and with them all others."""


def _check(messages: list[dict[str, Any]], edits: list[dict[str, Any]]) -> None:
    """The rules of ``apply_context_edits`` in Vibe."""

    def need(condition: object, why: str) -> None:
        if not condition:
            raise Refused(f"{why}: {edit}")

    size = len(messages)
    results = {n for n, m in enumerate(messages) if m["role"] == "tool"}
    starts: set[int] = set()
    covered: set[int] = set()
    for edit in edits:
        need(edit.get("text") or edit["type"] == "set_reply", "no text")
        if edit["type"] == "replace":
            need(0 <= edit["start"] < edit["end"] <= size, "no such range")
            span = range(edit["start"], edit["end"])
            need(covered.isdisjoint(span), "ranges overlap")
            need(all(messages[n]["role"] != "system" for n in span), "system prompt")
            need(results.isdisjoint((edit["start"], edit["end"])), "a call is split")
            covered.update(span)
            starts.add(edit["start"])
    for edit in edits:
        kind = edit["type"]
        if kind == "replace":
            continue
        index = edit["index"]
        if kind == "insert":
            need(0 < index <= size, "no such place")
            need(index not in covered or index in starts, "also replaced")
            need(index not in results, "a call is split")
            continue
        need(0 <= index < size, "no such message")
        need(index not in covered, "also replaced")
        role = messages[index]["role"]
        if kind == "append":
            need(role != "assistant", "a reply")
        elif kind == "set_tool_result":
            need(role == "tool", "not a tool result")
        else:
            need(kind == "set_reply" and role == "assistant", "not a reply")
            calls = {call["id"] for call in messages[index].get("tool_calls") or ()}
            need(calls.issuperset(edit.get("arguments", {})), "no such call")
            text = edit.get("text")
            text = messages[index]["text"] if text is None else text
            need(text or calls, "would be empty")


def apply(messages: list[dict[str, Any]], edits: list[dict[str, Any]]) -> list[str]:
    """The edits applied as the host applies them, one string for each message."""
    _check(messages, edits)
    texts: list[str | None] = []
    for message in messages:
        calls = message.get("tool_calls")
        texts.append(message["text"] + (json.dumps(calls) if calls else ""))
    before: dict[int, list[str]] = {}
    replaced: dict[int, str] = {}
    for edit in edits:
        kind = edit["type"]
        if kind == "replace":
            texts[edit["start"] : edit["end"]] = [None] * (edit["end"] - edit["start"])
            replaced[edit["start"]] = edit["text"]
        elif kind == "append":
            texts[edit["index"]] = (texts[edit["index"]] or "") + edit["text"]
        elif kind == "set_tool_result":
            texts[edit["index"]] = edit["text"]
        elif kind == "insert":
            before.setdefault(edit["index"], []).append(edit["text"])
        else:
            message = messages[edit["index"]]
            arguments = edit.get("arguments", {})
            calls = [
                {**c, "arguments": arguments.get(c["id"], c["arguments"])}
                for c in message.get("tool_calls") or ()
            ]
            texts[edit["index"]] = edit.get("text", message["text"]) + (
                json.dumps(calls) if calls else ""
            )
    sent: list[str] = []
    for index, text in enumerate(texts):
        sent += before.get(index, [])
        text = replaced.get(index, text)
        if text is not None:
            sent.append(text)
    return sent + before.get(len(texts), [])
