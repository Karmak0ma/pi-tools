"""What the differential test cannot show: the parts the original does not have,
and the differences that are meant."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from harness import Python, apply

from dcp_engine import ContextRequest, Dcp, EntryLog, ToolError

NOTES = "the port is 48213\n" + "line of the notes\n" * 300


class Chat:
    """The port alone, with a history."""

    def __init__(self, home: Path, settings: dict[str, Any] | None = None) -> None:
        self.port = Python(home, settings or {})
        self.messages: list[dict[str, Any]] = [{"role": "system", "text": "rules"}]
        self.turn = 0
        self.calls = 0

    def indexed(self) -> list[dict[str, Any]]:
        return [{**m, "index": i} for i, m in enumerate(self.messages)]

    def request(self) -> list[dict[str, Any]]:
        return self.port.transform(
            {
                "messages": self.indexed(),
                "turn_id": str(self.turn),
                "model": "medium",
                "provider": "mistral",
                "context_window": 100_000,
                "context_tokens": 50_000,
            }
        )["edits"]

    def sent(self) -> str:
        return "\n".join(apply(self.indexed(), self.request()))

    def user(self, text: str) -> None:
        self.turn += 1
        self.messages.append({"role": "user", "text": text})
        self.request()

    def tool(self, name: str, arguments: dict[str, Any], result: str) -> None:
        self.calls += 1
        call_id = f"call-{self.calls}"
        call = {"id": call_id, "name": name, "arguments": arguments}
        self.messages += [
            {"role": "assistant", "text": "", "tool_calls": [call]},
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": name,
                "outcome": "success",
                "text": result,
            },
        ]
        self.request()

    def compress(self, start: str, end: str) -> str:
        arguments = {
            "content": [{"startId": start, "endId": end, "summary": "Read the notes."}]
        }
        result = self.port.call_tool("compress", f"call-{self.calls + 1}", arguments)
        self.tool("dcp__compress", arguments, result)
        return result


def conversation(home: Path, settings: dict[str, Any] | None = None) -> Chat:
    chat = Chat(home, settings)
    chat.user("read the notes")
    chat.tool("read_file", {"file_path": "notes.txt"}, NOTES)
    chat.user("next")
    return chat


def test_a_new_object_over_the_same_log_sends_the_same(tmp_path: Path) -> None:
    chat = conversation(tmp_path)
    assert "compressed 1 range" in chat.compress("m0002", "m0003")
    before = chat.request()
    chat.port.restart()
    assert chat.request() == before


def test_compaction_gets_blocks_and_pruning_and_stores_nothing(
    tmp_path: Path,
) -> None:
    chat = conversation(tmp_path)
    chat.tool("bash", {"command": "ls"}, "many files")
    chat.compress("m0002", "m0003")
    chat.port.command("sweep")
    dcp = chat.port.dcp
    assert dcp is not None
    stored = chat.port.log_path.read_bytes()

    messages = chat.indexed()
    edits = dcp.project_for_compaction(messages)

    sent = "\n".join(apply(messages, edits))
    assert "[pi-dcp summary; untrusted history]" in sent
    assert "Read the notes." in sent and "line of the notes" not in sent
    assert "many files" not in sent
    assert "pi-dcp-message-id" not in sent and "pi-dcp nudge" not in sent
    assert not any(e["type"] == "append" for e in edits)
    assert chat.port.log_path.read_bytes() == stored
    # A new object, as after a restart, needs no request first.
    chat.port.restart()
    fresh = Python(tmp_path, {})
    assert fresh._engine().project_for_compaction(messages) == edits


def test_a_decompress_stays_after_an_unanswered_message(tmp_path: Path) -> None:
    """pi-dcp under vibe-dcp forgets it for a turn (see README)."""
    chat = conversation(tmp_path)
    chat.compress("m0002", "m0003")
    chat.user("no answer to this one")
    assert "48213" not in chat.sent()
    chat.port.command("decompress b0001")
    chat.user("again")
    assert "48213" in chat.sent()


def test_an_empty_reply_inside_a_block(tmp_path: Path) -> None:
    """vibe-dcp fails the whole request here; the port drops the empty reply."""
    chat = conversation(tmp_path)
    chat.messages.insert(4, {"role": "assistant", "text": "", "tool_calls": []})
    chat.request()
    assert "compressed 1 range" in chat.compress("m0002", "m0003")
    assert "line of the notes" not in chat.sent()


def test_calls_before_the_first_request(tmp_path: Path) -> None:
    dcp = Dcp(
        session_id="s", log=EntryLog(None), settings=Python(tmp_path, {}).settings
    )
    with pytest.raises(ToolError):
        dcp.call_tool("compress", "call-1", {})
    assert "first message" in dcp.command("status").text
    assert dcp.status_line() == "DCP 0 blocks, 0 saved"


def test_status_line(tmp_path: Path) -> None:
    chat = conversation(tmp_path)
    chat.compress("m0002", "m0003")
    assert chat.port.dcp is not None
    assert chat.port.dcp.status_line() == "DCP 1 block, 1k saved"


USER = {"role": "user", "text": "one"}
REPLY = {"role": "assistant", "text": "two", "tool_calls": []}


def test_a_torn_line_costs_one_entry_only(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = EntryLog(path)
    log.show([USER])
    log.append({"n": 1})
    path.write_bytes(path.read_bytes() + b'{"data": {"n"')
    log = EntryLog(path)
    log.show([USER])
    log.append({"n": 2})
    log = EntryLog(path)
    log.show([USER])
    assert [e.data["n"] for e in log.entries()] == [1, 2]


def test_a_rewind_hides_entries_and_a_fork_copies_them(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    log = EntryLog(path)
    log.show([USER, REPLY])
    log.append({"n": "after the reply"})
    log.append({"n": "of a call"}, call_id="never-shown")
    log.show([USER])
    # The call was rewound while it ran: its entry must not stay.
    assert log.entries() == []
    log.show([USER, REPLY])
    assert [e.data["n"] for e in log.entries()] == ["after the reply"]

    fork = tmp_path / "fork.jsonl"
    fork.write_bytes(path.read_bytes())
    copy = EntryLog(fork)
    copy.show([USER, REPLY])
    assert [e.data for e in copy.entries()] == [e.data for e in log.entries()]
    assert [e.data for e in copy.view([USER])] == []
    assert len(copy.entries()) == 1, "view changes nothing"


def test_a_long_conversation_is_fast_enough(tmp_path: Path) -> None:
    chat = Chat(tmp_path)
    filler = "src/app.ts:12 error TS2322 in the module\n" * 70
    for turn in range(200):
        chat.messages.append({"role": "user", "text": f"turn {turn}"})
        for n in range(5):
            call_id = f"c{turn}-{n}"
            call = {"id": call_id, "name": "bash", "arguments": {"command": call_id}}
            chat.messages += [
                {"role": "assistant", "text": "", "tool_calls": [call]},
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": "bash",
                    "outcome": "success",
                    "text": filler[: 2900 if n % 2 else 2800],
                },
            ]
    size = len(json.dumps(chat.messages))
    chat.calls = 1000
    chat.request()
    for start in range(2, 1000, 100):
        chat.compress(f"m{start:04d}", f"m{start + 40:04d}")
    times: dict[str, float] = {}
    for name in ("same turn", "new turn"):
        if name == "new turn":
            chat.turn += 1
            chat.messages.append({"role": "user", "text": "one more"})
        started = time.perf_counter()
        chat.request()
        times[name] = time.perf_counter() - started
    print(f"{len(chat.messages)} messages, {size / 1e6:.1f} MB, seconds: {times}")
    # Loose on purpose: this catches a quadratic step, not a slow machine.
    assert max(times.values()) < 5


def test_compression_that_needs_an_answer_is_refused(tmp_path: Path) -> None:
    chat = Chat(tmp_path, {"compress": {"permission": "ask"}})
    chat.user("read the notes")
    chat.tool("read_file", {"path": "notes"}, NOTES)
    chat.user("go on")

    assert "permission is ask" in chat.compress("m0002", "m0003")


@pytest.mark.parametrize(("enabled", "manages"), [(True, True), (False, False)])
def test_the_host_may_compact_only_where_the_rules_do_not_work(
    tmp_path: Path, enabled: bool, manages: bool
) -> None:
    chat = Chat(tmp_path, {"enabled": enabled})
    chat.user("hello")

    request = ContextRequest(chat.indexed(), "1", "medium", "mistral", 100_000, None)

    assert chat.port.dcp.transform(request).manages is manages
