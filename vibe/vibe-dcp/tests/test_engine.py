"""What the differential test cannot show: the parts the original does not have,
and the differences that are meant."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from harness import Python, Refused, apply

from dcp_engine import ContextRequest, Dcp, EntryLog, ToolError, entry_log
from dcp_engine.entry_log import MessageNames, message_names

NOTES = "the port is 48213\n" + "line of the notes\n" * 300


class Chat:
    """The port alone, with a history."""

    def __init__(self, home: Path, settings: dict[str, Any] | None = None) -> None:
        self.port = Python(home, settings or {})
        self.tokens = 50_000
        self.messages: list[dict[str, Any]] = [{"role": "system", "text": "rules"}]
        self.turn = 0
        self.calls = 0

    def reply(self, text: str) -> None:
        self.messages.append({"role": "assistant", "text": text, "tool_calls": []})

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
                "context_tokens": self.tokens,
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
    edits = chat.port.compaction(messages)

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
    """pi-dcp under vibe-dcp-mcp forgets it for a turn (see README)."""
    chat = conversation(tmp_path)
    chat.compress("m0002", "m0003")
    chat.user("no answer to this one")
    assert "48213" not in chat.sent()
    chat.port.command("decompress b0001")
    chat.user("again")
    assert "48213" in chat.sent()


def test_an_empty_reply_inside_a_block(tmp_path: Path) -> None:
    """vibe-dcp-mcp fails the whole request here; the port drops the empty reply."""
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


def _rebases(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The turns in which the engine takes the conversation for a rewound one."""
    turns: list[int] = []
    original = Dcp._rebase

    def rebase(self: Dcp) -> None:
        turns.append(chat.turn)
        original(self)

    monkeypatch.setattr(Dcp, "_rebase", rebase)
    return turns


@pytest.mark.parametrize("shows_first", [True, False])
@pytest.mark.parametrize(
    ("tokens", "nudged"), [(40_000, [2, 4, 6, 8, 10, 12]), (20_000, [7, 12])]
)
def test_plain_turns_are_no_rewind_and_nudges_keep_their_distance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shows_first: bool,
    tokens: int,
    nudged: list[int],
) -> None:
    # Counted in model calls, of which each turn here has three.
    nudge = {
        "turnsBetweenNudges": 6,
        "minPotentialSavingsTokens": 50,
        # No mid-task nudges here.
        "minPotentialSavingsPercent": 100,
    }
    chat = Chat(tmp_path, {"nudge": nudge})
    chat.port.shows_first, chat.tokens = shows_first, tokens
    rebases = _rebases(chat, monkeypatch)
    seen = 0
    turns = []
    for number in range(1, 13):
        chat.user(f"question {number}")
        chat.tool("bash", {"command": str(number)}, f"{number} {NOTES}")
        sent = apply(chat.indexed(), chat.request())
        count = sum(text.startswith("[pi-dcp nudge]") for text in sent)
        turns += [number] * (count - seen)
        seen = count
        chat.reply("ok")
    assert rebases == []
    assert turns == nudged


def test_a_nudge_comes_during_a_long_task(tmp_path: Path) -> None:
    chat = Chat(tmp_path)
    chat.tokens = 10_000
    chat.user("a long task")
    counts = []
    for number in range(1, 19):
        chat.tool("bash", {"command": str(number)}, f"{number} " + "x" * 16_000)
        assert chat.port.dcp is not None
        counts.append(len(chat.port.dcp.state().nudge_keys))
    # The second output counts once the model has read it, on the third request.
    # The next nudge keeps the distance of iterationNudgeThreshold.
    assert counts == [0, 0, *[1] * 15, 2]


@pytest.mark.parametrize("shows_first", [True, False])
def test_a_rewind_is_still_noticed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shows_first: bool
) -> None:
    chat = conversation(tmp_path)
    chat.port.shows_first = shows_first
    chat.reply("ok")
    chat.user("one more")
    rebases = _rebases(chat, monkeypatch)

    # To an earlier message, in the same turn and then in a new one.
    del chat.messages[-2:]
    chat.request()
    assert rebases == [3]
    del chat.messages[-1:]
    chat.user("another way")
    assert rebases == [3, 4]

    # Of a decision only: the reply that compressed is gone.
    history = list(chat.messages)
    chat.compress("m0002", "m0003")
    chat.messages = history
    chat.request()
    assert rebases == [3, 4, 4]

    # A new process starts with fresh counters, and notices what comes after.
    chat.port.restart()
    chat.port.shows_first = shows_first
    del chat.messages[-1:]
    chat.request()
    assert rebases == [3, 4, 4]
    del chat.messages[-1:]
    chat.request()
    assert rebases == [3, 4, 4, 4]


@pytest.mark.parametrize("shows_first", [True, False])
@pytest.mark.parametrize("default", [True, False])
def test_manual_mode_outlives_a_compaction(
    tmp_path: Path, shows_first: bool, default: bool
) -> None:
    chat = Chat(tmp_path, {"manualMode": {"enabled": default}})
    chat.port.shows_first = shows_first

    def compact() -> None:
        asked = [*chat.indexed(), {"role": "user", "text": "Sum it up", "index": 9}]
        chat.port.compaction(asked)

    def compacted() -> str:
        summary = {"role": "user", "context": True, "text": f"Summary {chat.turn}"}
        chat.messages = [chat.messages[0], summary]
        chat.user("go on")
        return chat.port.command("status")["text"]

    chosen = "off" if default else "on"
    chat.user("hello")
    chat.reply("hi")
    chat.user("and")
    chat.port.command(f"manual {chosen}")
    compact()
    assert f"manual {chosen}" in compacted()
    chat.reply("ok")
    # Also a choice made after Vibe asked for the summary, or when that failed.
    compact()
    other = "on" if default else "off"
    chat.port.command(f"manual {other}")
    chat.request()
    assert f"manual {other}" in chat.port.command("status")["text"]
    assert f"manual {other}" in compacted()


def test_a_reply_that_is_only_a_label_costs_no_other_edit(tmp_path: Path) -> None:
    chat = conversation(tmp_path)
    chat.reply("<pi-dcp-message-id>m0003</pi-dcp-message-id>")
    chat.user("go on")
    chat.compress("m0002", "m0003")
    assert "line of the notes" not in chat.sent()
    # With a call there is something left, so the label goes.
    call = {"id": "x", "name": "bash", "arguments": {}}
    label = "<pi-dcp-message-id>m0099</pi-dcp-message-id>"
    chat.messages.append({"role": "assistant", "text": label, "tool_calls": [call]})
    chat.messages.append(
        {
            "role": "tool",
            "tool_call_id": "x",
            "name": "bash",
            "outcome": "success",
            "text": "",
        }
    )
    assert "m0099" not in chat.sent()


_CALL = {"id": "c", "name": "bash", "arguments": {}}
_RESULT = {"tool_call_id": "c", "name": "bash", "outcome": "success", "text": "out"}
_EDITED = [
    {"role": "system", "text": "rules"},
    {"role": "user", "text": "one"},
    {"role": "assistant", "text": "", "tool_calls": [_CALL]},
    {"role": "tool", **_RESULT},
    {"role": "assistant", "text": "two", "tool_calls": []},
]


@pytest.mark.parametrize(
    ("fits", "edits"),
    [
        (True, [{"type": "replace", "start": 1, "end": 4, "text": "x"}]),
        (True, [{"type": "insert", "index": 5, "text": "x"}]),
        (True, [{"type": "set_reply", "index": 2, "text": ""}]),
        (True, [{"type": "set_reply", "index": 2, "arguments": {"c": {"a": 1}}}]),
        (False, [{"type": "set_reply", "index": 4, "text": ""}]),
        (False, [{"type": "set_reply", "index": 2, "arguments": {"d": {}}}]),
        (False, [{"type": "set_reply", "index": 1, "text": "x"}]),
        (False, [{"type": "append", "index": 4, "text": "x"}]),
        (False, [{"type": "append", "index": 1, "text": ""}]),
        (False, [{"type": "append", "index": 5, "text": "x"}]),
        (False, [{"type": "set_tool_result", "index": 1, "text": "x"}]),
        (False, [{"type": "insert", "index": 0, "text": "x"}]),
        (False, [{"type": "insert", "index": 3, "text": "x"}]),
        (False, [{"type": "replace", "start": 1, "end": 3, "text": "x"}]),
        (False, [{"type": "replace", "start": 0, "end": 2, "text": "x"}]),
        (False, [{"type": "replace", "start": 4, "end": 6, "text": "x"}]),
        (
            False,
            [
                {"type": "replace", "start": 1, "end": 4, "text": "x"},
                {"type": "append", "index": 1, "text": "x"},
            ],
        ),
        (
            False,
            [
                {"type": "replace", "start": 1, "end": 4, "text": "x"},
                {"type": "replace", "start": 1, "end": 2, "text": "x"},
            ],
        ),
    ],
)
def test_the_harness_refuses_what_vibe_refuses(
    fits: bool, edits: list[dict[str, Any]]
) -> None:
    def refused(run: Any, error: type[Exception]) -> bool:
        try:
            run()
        except error:
            return True
        return False

    assert refused(lambda: apply(_EDITED, edits), Refused) is not fits

    vibe = pytest.importorskip("mistralai_vibe_local_harness.vibe._context_projection")

    def text(value: str) -> list[Any]:
        return [vibe.RustTextContentBlock(text=value)] if value else []

    arguments = vibe.RustJsonToolArguments(raw="{}", value={})
    call = vibe.RustModelToolCallPart(id="c", name="bash", arguments=arguments)
    facts = {key: _RESULT[key] for key in ("tool_call_id", "name", "outcome")}
    messages = [
        vibe.RustSystemMessage(content=text("rules")),
        vibe.RustUserMessage(content=text("one")),
        vibe.RustAssistantMessage(content=[call]),
        vibe.RustToolMessage(**facts, content=text("out")),
        vibe.RustAssistantMessage(content=text("two")),
    ]

    def applied() -> None:
        answer = vibe.read_context_answer({"edits": edits})
        vibe.apply_context_edits(messages, answer)

    assert refused(applied, vibe.ContextEditError) is not fits


@pytest.mark.parametrize(
    ("settings", "permission", "problem"),
    [
        ({"nudge": {"typo": 1}}, "deny", "unknown configuration key: nudge.typo"),
        ({"pruneNotification": "loud"}, "deny", "pruneNotification has an invalid"),
        ({"nudge": {"minContextPercent": 80}}, "deny", "cannot exceed"),
        ({"nudge": 5}, "deny", "nudge must be an object"),
        ({"compress": {"permission": "no"}}, "ask", "compress.permission has an"),
    ],
)
def test_an_invalid_setting_costs_only_itself(
    tmp_path: Path, settings: dict[str, Any], permission: str, problem: str
) -> None:
    valid = {"compress": {"permission": "deny"}, "protectedFilePatterns": ["/s*"]}
    chat = Chat(tmp_path, valid | settings)
    chat.user("hello")
    assert chat.port.dcp is not None
    config = chat.port.dcp.runtime.config
    assert config.permission == permission
    assert config.protected_file_patterns == ("/s*",)
    assert (config.min_context_percent, config.max_context_percent) == (35, 70)
    for command in ("status", "reload"):
        assert problem in chat.port.command(command)["text"]

    # A change that the file would not take is neither saved nor claimed.
    stored = chat.port.settings.load()
    answer = chat.port.command("set turnProtection.turns 2")["text"]
    assert answer.startswith("Not saved: correct ") and problem in answer
    assert chat.port.settings.load() == stored


def test_set_can_correct_the_invalid_setting(tmp_path: Path) -> None:
    chat = Chat(tmp_path, {"compress": {"permission": "no"}})
    chat.user("hello")
    assert "saved to" in chat.port.command("set compress.permission deny")["text"]
    assert "Invalid" not in chat.port.command("status")["text"]
    assert chat.port.settings.load() == {"compress": {"permission": "deny"}}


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


def _conversation(turns: int) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "text": "Be brief."}]
    for n in range(turns):
        call = {"id": f"c{n}", "name": "bash", "arguments": {"command": f"ls {n}"}}
        messages += [
            {"role": "user", "text": f"question {n}"},
            {"role": "assistant", "text": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{n}", "name": "bash", "text": "ok"},
        ]
    return [{"index": n, **message} for n, message in enumerate(messages)]


def test_remembered_names_are_the_ones_a_new_process_gives() -> None:
    whole = _conversation(4)
    other_prompt = [{**whole[0], "text": "Be long."}, *whole[1:]]
    changed = [*whole[:5], {**whole[5], "text": "?"}, *whole[6:]]
    no_prompt = [{**whole[0], "role": "user"}, *whole[1:]]
    two_prompts = [whole[0], {**whole[1], "role": "system"}, *whole[2:]]
    late_prompt = [*whole[:4], {**whole[4], "role": "system"}, *whole[5:]]
    shown = [whole, whole[:5], whole, other_prompt, changed, whole[:7], [], no_prompt]
    shown += [whole, two_prompts, whole, late_prompt, whole, _conversation(6)]
    naming = MessageNames()

    for messages in shown:
        copy = json.loads(json.dumps(messages))
        assert naming.of(copy) == message_names(messages)


def test_a_request_hashes_only_its_new_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashed: list[object] = []
    name = entry_log._name

    def count(previous: str, message: entry_log.Message) -> str:
        hashed.append(message["text"])
        return name(previous, message)

    monkeypatch.setattr(entry_log, "_name", count)
    chat = Chat(tmp_path)
    for n in range(20):
        chat.user(f"question {n}")
        chat.reply(f"answer {n}")
    chat.request()
    hashed.clear()
    chat.user("one more")
    chat.request()

    # The first message tells the engine whether this is still the conversation.
    assert set(hashed) == {"question 0", "one more"}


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
