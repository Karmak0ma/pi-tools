"""Import one Pi session into Vibe as a session that can be resumed.

Run it with the Python of the installed Vibe, whose private import code it uses:

    ~/.local/share/uv/tools/mistral-vibe/bin/python import_pi_session.py <file.jsonl>

The active branch is imported. Thinking blocks and Pi's system prompts are left out.
The compressions of pi-dcp are carried over to the DCP extension of Vibe. The Pi file
is only read. VIBE_HOME decides which Vibe gets the session.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dcp-python"))

from dcp_engine import state as dcp_state  # noqa: E402
from dcp_engine import units as dcp_units  # noqa: E402
from dcp_engine import view as dcp_view  # noqa: E402
from dcp_engine.entry_log import Entry, message_names  # noqa: E402

DCP_ENTRY = "pi-dcp.v2.operation"
# Nudges are left out: Vibe's DCP decides on its own ones.
DCP_OPERATIONS = {
    "compression.created",
    "tools.pruned",
    "blocks.activation.changed",
    "manual.changed",
}
NO_RESULT = "[No result: the call was interrupted in Pi.]"


class ImportRefused(Exception):
    """The session holds something this script cannot carry over."""


@dataclass
class Converted:
    source: dict[str, Any]
    # The messages in the format of Vibe's importer.
    history: list[dict[str, Any]] = field(default_factory=list)
    # The same messages as an extension sees them; DCP names messages by these.
    views: list[dict[str, Any]] = field(default_factory=list)
    times: list[float] = field(default_factory=list)
    # Pi entry id -> its first and last message.
    places: dict[str, tuple[int, int]] = field(default_factory=dict)
    # A DCP operation, its time, and the message it follows.
    operations: list[tuple[dict[str, Any], float, int]] = field(default_factory=list)
    left_out: Counter[str] = field(default_factory=Counter)

    def add(self, entry_id: str, at: float, message: dict[str, Any], view: dict[str, Any]) -> None:
        index = len(self.history)
        self.history.append(message)
        self.views.append({"index": index, **view})
        self.times.append(at)
        self.places[entry_id] = (self.places.get(entry_id, (index, index))[0], index)


def seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def active_path(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {entry["id"]: entry for entry in entries}
    path: list[dict[str, Any]] = []
    entry = entries[-1] if entries else None
    while entry is not None:
        path.append(entry)
        entry = by_id.get(entry.get("parentId"))
    return path[::-1]


def blocks_of(content: Any, *, keep_images: bool) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    for block in content:
        if block["type"] == "text":
            if block["text"]:
                blocks.append({"type": "text", "text": block["text"]})
        elif block["type"] == "image":
            # Without its data, an image reads as Vibe shows one to extensions.
            blocks.append(
                {"type": "image", "data": block["data"], "mimeType": block["mimeType"]}
                if keep_images
                else {"type": "text", "text": "[image]"}
            )
        else:
            raise ImportRefused(f"unknown content block {block['type']!r}")
    return blocks


def text_of(blocks: list[dict[str, Any]]) -> str:
    return "\n".join(
        block["text"] if block["type"] == "text" else f"[{block['type']}]"
        for block in blocks
    )


def shell_text(message: dict[str, Any]) -> str:
    text = f"Ran `{message['command']}`\n```\n{message['output'] or '(no output)'}\n```"
    if message.get("cancelled"):
        return f"{text}\n\n(command cancelled)"
    if message.get("exitCode"):
        return f"{text}\n\nCommand exited with code {message['exitCode']}"
    return text


def convert(path_to_file: Path) -> Converted:
    # Split at newlines only: a string may hold other line separators.
    lines = path_to_file.read_text("utf-8").split("\n")
    rows = [json.loads(line) for line in lines if line.strip()]
    if not rows or rows[0].get("type") != "session":
        raise ImportRefused("this is not a Pi session file")
    path = active_path(rows[1:])
    result = Converted(rows[0])
    result.left_out["entries on other branches"] = len(rows) - 1 - len(path)

    removed: set[str] = set()
    covered: set[str] = set()
    answered: set[str] = set()
    for entry in path:
        if entry["type"] == "compaction":
            raise ImportRefused("sessions that Pi compacted are not supported")
        if entry["type"] == "context_edit":
            if entry.get("replacement") is not None:
                raise ImportRefused("a context_edit with a replacement is not supported")
            removed.add(entry["targetId"])
        if entry.get("customType") == DCP_ENTRY:
            for block in entry["data"]["operation"].get("blocks", ()):
                covered.update(block["coverage"]["effectiveEntryIds"])
        if entry["type"] == "message" and entry["message"]["role"] == "toolResult":
            answered.add(entry["message"]["toolCallId"])

    for entry in path:
        entry_id, at = entry["id"], seconds(entry["timestamp"])
        keep_images = entry_id not in covered

        def user(content: Any) -> None:
            blocks = blocks_of(content, keep_images=keep_images)
            if blocks:
                result.add(
                    entry_id,
                    at,
                    {"role": "user", "content": blocks},
                    {"role": "user", "text": text_of(blocks)},
                )

        if entry_id in removed:
            result.left_out["entries removed from the context"] += 1
            continue
        if entry.get("customType") == DCP_ENTRY:
            operation = entry["data"]["operation"]
            if operation["type"] in DCP_OPERATIONS:
                result.operations.append((entry["data"], at, len(result.history) - 1))
            continue
        if entry["type"] == "custom_message":
            user(entry["content"])
            continue
        if entry["type"] == "branch_summary":
            user(f"Summary of another branch of this conversation:\n\n{entry['summary']}")
            continue
        if entry["type"] != "message":
            continue

        message = entry["message"]
        match message["role"]:
            case "system":
                result.left_out["system prompts"] += 1
            case "user":
                user(message["content"])
            case "bashExecution":
                if not message.get("excludeFromContext"):
                    user(shell_text(message))
            case "toolResult":
                blocks = blocks_of(message["content"], keep_images=keep_images)
                outcome = "failure" if message.get("isError") else "success"
                head = {
                    "role": "tool",
                    "tool_call_id": message["toolCallId"],
                    "name": message["toolName"],
                    "outcome": outcome,
                }
                result.add(
                    entry_id, at, {**head, "content": blocks}, {**head, "text": text_of(blocks)}
                )
            case "assistant":
                add_reply(result, entry_id, at, message, answered)
            case role:
                raise ImportRefused(f"unknown message role {role!r}")
    if not result.history:
        raise ImportRefused("the session holds no conversation")
    return result


def add_reply(
    result: Converted, entry_id: str, at: float, message: dict[str, Any], answered: set[str]
) -> None:
    parts: list[dict[str, Any]] = []
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in message["content"]:
        match block["type"]:
            case "thinking":
                result.left_out["thinking blocks"] += 1
            case "text":
                if block["text"].strip():
                    texts.append(block["text"])
                    content = {"type": "text", "text": block["text"]}
                    parts.append({"type": "content", "content": content})
            case "toolCall":
                call = {
                    "id": block["id"],
                    "name": block["name"],
                    "arguments": block["arguments"],
                }
                calls.append(call)
                arguments = {
                    "type": "json",
                    "raw": json.dumps(block["arguments"], ensure_ascii=False),
                    "value": block["arguments"],
                }
                parts.append({"type": "tool_call", **call, "arguments": arguments})
            case kind:
                raise ImportRefused(f"unknown reply block {kind!r}")
    if not parts:
        result.left_out["empty replies"] += 1
        return
    result.add(
        entry_id,
        at,
        {"role": "assistant", "parts": parts},
        {"role": "assistant", "text": "\n".join(texts), "tool_calls": calls},
    )
    # A provider refuses a call without a result.
    for call in calls:
        if call["id"] in answered:
            continue
        head = {
            "role": "tool",
            "tool_call_id": call["id"],
            "name": call["name"],
            "outcome": "failure",
        }
        blocks = [{"type": "text", "text": NO_RESULT}]
        result.add(entry_id, at, {**head, "content": blocks}, {**head, "text": NO_RESULT})
        result.left_out["missing tool results, filled in"] += 1


def dcp_items(converted: Converted) -> list[dict[str, Any]]:
    """The lines of the DCP extension's file: what Pi's operations say, in Vibe's names."""
    names = message_names(converted.views)

    def renamed(entry_ids: list[str]) -> list[str]:
        found = (converted.places.get(entry_id) for entry_id in entry_ids)
        return [names[n] for place in found if place for n in range(place[0], place[1] + 1)]

    def neighbour(entry_id: str | None, side: int) -> str | None:
        # None leaves that end open: Pi's system prompts are not in the history.
        place = converted.places.get(entry_id or "")
        return names[place[side]] if place else None

    items: list[dict[str, Any]] = [
        {"seen": name, "at": at} for name, at in zip(names, converted.times, strict=True)
    ]
    for data, at, after in converted.operations:
        operation = dict(data["operation"])
        place: dict[str, Any] = {"after": names[max(after, 0)]}
        if operation["type"] == "compression.created":
            place = {"call": operation["toolCallId"]}
            operation["blocks"] = [
                {
                    **block,
                    # Pi leaves these two out when there is nothing to say.
                    "recall": block.get("recall", []),
                    "creditedPruneTokens": block.get("creditedPruneTokens", 0),
                    "coverage": {
                        **block["coverage"],
                        "directEntryIds": renamed(block["coverage"]["directEntryIds"]),
                        "effectiveEntryIds": renamed(block["coverage"]["effectiveEntryIds"]),
                    },
                    "anchor": {
                        "beforeEntryId": neighbour(block["anchor"].get("beforeEntryId"), 1),
                        "afterEntryId": neighbour(block["anchor"].get("afterEntryId"), 0),
                    },
                }
                for block in operation["blocks"]
            ]
        stored = {
            "id": data["opId"],
            "session": data["originSessionId"],
            "key": data["requestKey"],
            "op": operation,
        }
        items.append({"data": stored, "at": at, **place})
    return items


def check_dcp(converted: Converted, items: list[dict[str, Any]]) -> tuple[int, int]:
    """How many blocks were active in Pi, and how many are with these ``items``."""
    messages = [dcp_view.to_msg(view, index) for index, view in enumerate(converted.views)]
    names = message_names(converted.views)
    history = dcp_units.build(messages, names)
    if history is None or not all(unit.settled for unit in history.units):
        raise ImportRefused("tool calls and results do not pair up")
    places = {name: index for index, name in enumerate(names)}
    callers = {
        call["id"]: index
        for index, view in enumerate(converted.views)
        for call in view.get("tool_calls", ())
    }
    entries = [
        Entry(item["data"], item["at"], callers[item["call"]] if "call" in item else places[item["after"]])
        for item in items
        if "data" in item
    ]
    state = dcp_state.reduce(sorted(entries, key=lambda entry: entry.index))
    expected = len(state.active_blocks())
    return expected, len(dcp_state.reconcile(state, history).active_blocks())


async def store(converted: Converted, items: list[dict[str, Any]], title: str | None) -> str:
    from mistralai_vibe_local_harness.vibe import ExternalCommittedHistory
    from vibe._experimental_harness import create_experimental_harness_host
    from vibe.app_server._unified_import_writer import UnifiedSessionImportWriter
    from vibe.app_server._unified_scheduled_loops import unified_session_dir
    from vibe.core.config import SessionLoggingConfig

    config = SessionLoggingConfig()
    host: Any = create_experimental_harness_host()
    host.configure_storage(config.save_dir)
    try:
        session_id = await host.import_committed_history(
            ExternalCommittedHistory(
                harness="pi",
                session_id=converted.source["id"],
                cwd=converted.source["cwd"],
                history=converted.history,
                source_cwd=None,
                title=title,
                created_at=int(seconds(converted.source["timestamp"]) * 1000),
            )
        )
        folder = Path(unified_session_dir(config.save_dir, session_id)) / "extensions"
        target = folder / "dcp.jsonl"
        if target.exists():
            raise ImportRefused(f"already imported: vibe --resume {session_id}")
        await UnifiedSessionImportWriter(config)._write_metadata(
            host, session_id, None, titled=title
        )
        folder.mkdir(mode=0o700, exist_ok=True)
        target.touch(mode=0o600)
        target.write_text("".join(json.dumps(item) + "\n" for item in items), "utf-8")
    finally:
        await host.shutdown()
    return session_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Import a Pi session into Vibe.")
    parser.add_argument("session", type=Path, help="the .jsonl file of the Pi session")
    parser.add_argument("--title", help="title of the session in Vibe")
    parser.add_argument("--dry-run", action="store_true", help="convert and check only")
    options = parser.parse_args()
    try:
        converted = convert(options.session)
        if not Path(converted.source["cwd"]).is_dir():
            raise ImportRefused(f"the folder {converted.source['cwd']} does not exist")
        items = dcp_items(converted)
        expected, active = check_dcp(converted, items)
        print(f"{len(converted.history)} messages, {active} of {expected} DCP blocks active")
        for what, count in converted.left_out.items():
            print(f"  {what}: {count}")
        if active != expected:
            raise ImportRefused("some DCP blocks do not fit the converted history")
        if options.dry_run:
            return 0
        session_id = asyncio.run(store(converted, items, options.title))
    except ImportRefused as error:
        print(f"Not imported: {error}", file=sys.stderr)
        return 1
    print(f"cd {converted.source['cwd']} && vibe --resume {session_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
