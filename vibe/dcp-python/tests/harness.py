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

    def _engine(self) -> Dcp:
        if self.dcp is None:
            self.dcp = Dcp(
                session_id=self.session_id,
                log=EntryLog(self.log_path),
                settings=self.settings,
                stats_path=self.home / "stats.jsonl",
                project="/work",
            )
        return self.dcp

    def transform(self, request: Mapping[str, Any]) -> dict[str, Any]:
        answer = self._engine().transform(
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


def apply(messages: list[dict[str, Any]], edits: list[dict[str, Any]]) -> list[str]:
    """The edits applied as the host applies them, one string for each message."""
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
