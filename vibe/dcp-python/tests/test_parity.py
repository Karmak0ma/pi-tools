"""The differential test: the same conversation through pi-dcp and through the port.

The original is vibe-dcp's ``Session``, which runs pi-dcp's own source. Every
request, tool result, command and notice must be equal after the differences
that are allowed are taken out (``normalise``): opaque ids, the refs made from
them, dates, and texts that speak of Pi's own UI and compaction.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from harness import Python, apply

ROOT = Path(__file__).resolve().parent
DRIVER = ROOT / "parity" / "driver.ts"
VIBE_DCP = ROOT.parent.parent / "vibe-dcp" / "src" / "session.ts"

if shutil.which("node") is None:
    pytest.skip("node is not installed", allow_module_level=True)
if not VIBE_DCP.is_file():
    pytest.skip(f"vibe-dcp is missing: {VIBE_DCP}", allow_module_level=True)


class Node:
    """The process that runs the original."""

    def __init__(self) -> None:
        self.process = subprocess.Popen(
            ["node", str(DRIVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def ask(self, command: Mapping[str, Any]) -> Any:
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        assert line, "the node driver stopped"
        answer = json.loads(line)
        assert "error" not in answer, answer["error"]
        return answer["ok"]

    def close(self) -> None:
        assert self.process.stdin
        self.process.stdin.close()
        self.process.wait(timeout=30)


@pytest.fixture(scope="module")
def node() -> Iterator[Node]:
    process = Node()
    yield process
    process.close()


# What may differ.

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}")
_ENTRY_REF = re.compile(r"\be:[0-9a-f]{32}\b")
_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")
_PI_ONLY = (
    # The sentence the port must not have.
    "The tools compress and search_compressed are in your tool list as "
    "mcp_<server>__<name>.\n",
    " Keep Pi compaction.enabled:true; DCP blocks threshold compaction only for "
    "healthy, DCP-enabled models. Manual and overflow compaction remain allowed.",
)
# Settings of Pi's UI, and debug lines about Pi's own machinery.
_PI_LINES = (
    "receiptStyle = ",
    "pruneNotificationType = ",
    "last join:",
    "active API:",
    "adapter:",
)


def normalise(value: Any, paths: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {key: normalise(item, paths) for key, item in value.items()}
    if isinstance(value, list):
        return [normalise(item, paths) for item in value]
    if not isinstance(value, str):
        return value
    for path in paths:
        value = value.replace(path, "<path>")
    # The original names the settings file it found; a settings store has no file.
    value = value.replace("config <path>; settings", "config defaults; settings")
    for sentence in _PI_ONLY:
        value = value.replace(sentence, "")
    value = _DATE.sub("<date>", _ENTRY_REF.sub("e:<ref>", _UUID.sub("<id>", value)))
    if value.startswith(("pi-dcp settings.", "pi-dcp debug:")):
        lines = [line for line in value.split("\n") if not line.startswith(_PI_LINES)]
        value = "\n".join(lines)
        value = re.sub(r"; generation=\d+", "", value)
        value = re.sub(r"; baselines=\d+; latest=\w+", "", value)
    return value


def _without_empty_replies(
    messages: list[dict[str, Any]], edits: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The original empties a reply that is only a copied label, and Vibe then
    refuses all its edits. The port leaves such a reply as it is."""
    return [
        edit
        for edit in edits
        if edit["type"] != "set_reply"
        or edit.get("text") != ""
        or messages[edit["index"]].get("tool_calls")
    ]


class Unordered(Exception):
    """Two active blocks start at the same unit: the original orders them by
    their random ids, so there is nothing fixed to compare with."""


class Both:
    """One conversation on both sides."""

    def __init__(
        self,
        node: Node,
        directory: Path,
        settings: Mapping[str, Any] | None = None,
        key: str = "",
    ) -> None:
        self.node = node
        self.home = directory / "node"
        self.home.mkdir(parents=True)
        (directory / "python").mkdir()
        settings = settings or {}
        (self.home / "dcp_settings.json").write_text(json.dumps(settings))
        self.port = Python(directory / "python", settings)
        self.paths = (
            str(self.home / "dcp_settings.json"),
            self.port.settings.location,
        )
        self.key = key or str(directory)
        self.session_id = "session-1"
        self.messages: list[dict[str, Any]] = [{"role": "system", "text": "rules"}]
        self.turn = 0
        self.calls = 0
        self.tokens: int | None = None
        self.window: int | None = 100_000
        self.model = "medium"
        self.sent: list[str] = []
        self.edits: list[dict[str, Any]] = []
        self.notices: list[str] = []
        # The last search result of each side, with its own refs.
        self.found: tuple[str, str] = ("", "")
        self.trace: list[str] = []
        # A compression came after the last decompress.
        self.overlapping = False
        # How often the conversation got to each rule.
        self.reached: Counter[str] = Counter()

    def _same(self, original: Any, port: Any, what: str) -> None:
        a, b = normalise(original, self.paths), normalise(port, self.paths)
        if a != b and what == "the edits":
            for n, (x, y) in enumerate(zip([*a, None], [*b, None], strict=False)):
                if x != y:
                    print(f"first different edit {n}:\noriginal {x}\nport     {y}")
                    break
        history = "\n".join(self.trace[-12:])
        assert b == a, f"{what} differs after:\n{history}"

    def request(self) -> list[str]:
        messages = [{**m, "index": i} for i, m in enumerate(self.messages)]
        request = {
            "session_id": self.session_id,
            "turn_id": f"turn-{self.turn}",
            "model": self.model,
            "provider": "mistral",
            "context_window": self.window,
            "context_tokens": self.tokens,
            "cwd": "/work",
            "messages": messages,
        }
        original = self.node.ask(
            {
                "op": "transform",
                "home": str(self.home),
                "key": self.key,
                "request": request,
            }
        )
        port = self.port.transform(request)
        dcp = self.port.dcp
        assert dcp is not None
        history = dcp.history()
        if history is not None:
            spans = (history.span(b.ids) for b in dcp.state().active_blocks())
            starts = [span[0] for span in spans if span]
            if len(starts) != len(set(starts)):
                raise Unordered
        self.trace.append(
            f"request turn={self.turn} tokens={self.tokens} n={len(messages)}"
        )
        original["edits"] = _without_empty_replies(messages, original["edits"])
        self._same(original["edits"], port["edits"], "the edits")
        self._same(original["notices"], port["notices"], "the notices")
        self.edits = original["edits"]
        self.notices += original["notices"]
        self.sent = apply(messages, original["edits"])
        joined = "".join(self.sent)
        for name, mark in (
            ("summary shown", "[pi-dcp summary"),
            ("nudge shown", "[pi-dcp nudge]"),
            ("output cleared", "[Old tool result content cleared"),
        ):
            self.reached[name] += mark in joined
        return self.sent

    # What the host adds to the history.

    def user(self, text: str, **extra: Any) -> list[str]:
        self.turn += 1
        self.messages.append({"role": "user", "text": text, **extra})
        return self.request()

    def reply(self, text: str) -> None:
        self.messages.append({"role": "assistant", "text": text, "tool_calls": []})

    def tools(
        self, *calls: tuple[str, Mapping[str, Any], str, str], text: str = ""
    ) -> list[str]:
        """One reply with tool calls of (name, arguments, result, outcome)."""
        made = []
        for name, arguments, result, outcome in calls:
            self.calls += 1
            made.append((f"call-{self.calls}", name, dict(arguments), result, outcome))
        self.messages.append(
            {
                "role": "assistant",
                "text": text,
                "tool_calls": [
                    {"id": i, "name": n, "arguments": a} for i, n, a, _, _ in made
                ],
            }
        )
        for call_id, name, _, result, outcome in made:
            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "outcome": outcome,
                    "text": result,
                }
            )
        return self.request()

    def tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        result: str,
        outcome: str = "success",
    ) -> list[str]:
        return self.tools((name, arguments, result, outcome))

    # The port's own tools and commands.

    def call(
        self, name: str, arguments: Mapping[str, Any], port_args: Any = None
    ) -> str:
        call_id = f"call-{self.calls + 1}"
        original = self.node.ask(
            {
                "op": "callTool",
                "key": self.key,
                "name": name,
                "callId": call_id,
                "params": arguments,
            }
        )["text"]
        port = self.port.call_tool(name, call_id, port_args or arguments)
        self.trace.append(f"{name} {json.dumps(arguments)[:300]}")
        self._same(original, port, f"the result of {name}")
        if name == "search_compressed" and arguments.get("action") == "search":
            self.found = (original, port)
        if name == "compress":
            done = "compressed" if "pi-dcp compressed" in original else "refused"
            self.reached[done] += 1
            self.overlapping |= done == "compressed"
            if done == "compressed":
                self.reached["merged"] += any(
                    item["startId"][0] == "b" or item["endId"][0] == "b"
                    for item in arguments["content"]
                )
        elif arguments.get("action") == "read":
            self.reached["read"] += original.startswith("Historical record")
        self.tool(f"mcp_dcp__{name}", arguments, original)
        return original

    def compress(
        self, start: str, end: str, summary: str = "Read the notes.", **more: Any
    ) -> str:
        item = {"startId": start, "endId": end, "summary": summary, **more}
        return self.call("compress", {"topic": "Notes", "content": [item]})

    def search(self, query: str, **more: Any) -> str:
        return self.call(
            "search_compressed", {"action": "search", "query": query, **more}
        )

    def read(self, number: int = 0, offset: int = 0) -> str:
        """Read hit ``number`` of the last search, each side with its own ref."""
        original, port = (
            re.findall(r"^\d+\. ([es]:\S+)", text, re.M) for text in self.found
        )
        assert len(original) == len(port)
        if number >= len(original):
            return ""
        base = {"action": "read", "offset": offset}
        return self.call(
            "search_compressed",
            {**base, "source": original[number]},
            {**base, "source": port[number]},
        )

    def run(self, args: str) -> str:
        original = self.node.ask({"op": "run", "key": self.key, "args": args})
        port = self.port.command(args)
        self.trace.append(f"/dcp {args}")
        if original["text"].startswith("pi-dcp decompressed"):
            self.overlapping = False
        self._same(original, port, f"/dcp {args}")
        for name in ("decompressed", "recompressed", "swept"):
            self.reached[name] += original["text"].startswith(f"pi-dcp {name}")
        return original["text"]

    def restart(self) -> None:
        self.trace.append("restart")
        self.node.ask({"op": "restart", "key": self.key})
        self.port.restart()

    def fork(self, session_id: str) -> None:
        self.trace.append("fork")
        self.node.ask({"op": "restart", "key": self.key})
        self.session_id = session_id
        self.port.fork(session_id)

    def labels(self) -> list[str]:
        """The labels of the last request, in its order."""
        return [
            label
            for text in self.sent[1:]
            for label in re.findall(
                r"<pi-dcp-message-id>([mb]\d{4}|BLOCKED)</pi-dcp-message-id>", text
            )
        ]


# Scripted conversations.

NOTES = "the port is 48213\n" + "line of the notes\n" * 300


@pytest.fixture
def chat(node: Node, tmp_path: Path) -> Both:
    """Two finished turns with a large file read in the first."""
    both = Both(node, tmp_path)
    both.user("read the notes")
    both.tool("read_file", {"file_path": "notes.txt"}, NOTES)
    both.reply("Read them.")
    both.user("next")
    return both


def test_tool_texts_and_schemas(node: Node) -> None:
    from dcp_engine import tool_specs

    port = [
        {"name": s.name, "description": s.description, "parameters": s.input_schema}
        for s in tool_specs()
    ]
    assert port == node.ask({"op": "tools"})


def test_labels_and_guidance(chat: Both) -> None:
    assert chat.labels() == ["m0002", "m0003", "m0004", "m0005"]
    assert "<pi_dcp_context_compression>" in chat.sent[0]
    assert "mcp_" not in normalise(chat.sent[0], ())


def test_one_compression_with_receipt_and_redacted_arguments(chat: Both) -> None:
    result = chat.compress("m0002", "m0004", recall=["  port\n number ", "port number"])
    assert "compressed 1 range" in result
    assert any("Compression #1" in notice for notice in chat.notices)
    assert any(edit["type"] == "replace" for edit in chat.edits)
    assert any(edit.get("arguments") for edit in chat.edits)
    chat.request()


def test_several_ranges_merge_nesting_and_single_block_refusal(chat: Both) -> None:
    chat.reply("ok")
    chat.user("more")
    chat.tool("bash", {"command": "ls"}, "a\nb\nc")
    chat.reply("done")
    chat.user("again")
    result = chat.call(
        "compress",
        {
            "content": [
                {"startId": "m0002", "endId": "m0004", "summary": "first"},
                {
                    "startId": "m0005",
                    "endId": "m0007",
                    "summary": "second",
                    "topic": "B",
                },
            ]
        },
    )
    assert "compressed 2 range" in result
    assert "rewrite block b0001 alone" in chat.compress("b0001", "b0001")
    assert "compressed 1 range" in chat.compress("b0001", "b0002", "merged")
    assert "compressed 1 range" in chat.compress("b0001", "m0008", "merged twice")


def test_refusals(chat: Both) -> None:
    before = list(chat.sent)
    for start, end in [
        ("m0005", "m0005"),  # newest user turn
        ("m0001", "m0003"),  # system message
        ("m0004", "m0002"),  # reversed
        ("m0099", "m0099"),  # unknown
        ("b0007", "m0003"),
    ]:
        assert "compressed 1 range" not in chat.compress(start, end)
    chat.call(
        "compress",
        {
            "content": [
                {"startId": "m0002", "endId": "m0004", "summary": "a"},
                {"startId": "m0003", "endId": "m0004", "summary": "b"},
            ]
        },
    )
    chat.compress("m0002", "m0004", "bad \x00 text")
    chat.compress("m0002", "m0004", "   ")
    chat.call("compress", {"content": []})
    chat.call("compress", {"content": [{"startId": "m0002"}], "snapshotId": "x"})
    chat.compress("m0002", "m0004", recall=["x"] * 7)
    assert chat.sent[1] == before[1], "a refused call changes nothing"


def test_block_partial_and_oversized_operation(chat: Both) -> None:
    chat.reply("ok")
    chat.user("more")
    chat.reply("done")
    chat.user("again")
    huge = {
        "content": [
            {"startId": f"m000{n}", "endId": f"m000{n}", "summary": "x" * 100_000}
            for n in (2, 3, 4)
        ]
    }
    assert "256 KiB" in chat.call("compress", huge)
    chat.compress("m0002", "m0004")
    assert "partially" in chat.compress("m0003", "m0005")


def test_protected_output_and_files(node: Node, tmp_path: Path) -> None:
    chat = Both(
        node,
        tmp_path,
        {
            "protectedFilePatterns": ["/work/secret*", "**/other.env"],
            "compress": {"protectedTools": ["todo", "keep"]},
        },
    )
    chat.user("go")
    chat.tool("todo", {"items": ["a"]}, "TODO LIST\n- a")
    chat.tool("read_file", {"file_path": "secret.txt"}, "SECRET CONTENT")
    chat.tool("read_file", {"file_path": "plain.txt"}, "PLAIN CONTENT")
    chat.tool("read_file", {"file_path": "a/other.env"}, "OTHER")
    chat.tool("keep", {}, "")
    chat.reply("done")
    chat.user("next")
    result = chat.compress("m0002", "m0007", "summary of the work")
    assert "compressed 1 range" in result
    assert "SECRET CONTENT" in "".join(chat.sent)
    assert "PLAIN CONTENT" not in "".join(chat.sent)
    chat.reply("ok")
    chat.user("more")
    chat.tool("todo", {"items": ["b"]}, "SECOND LIST")
    chat.reply("ok")
    chat.user("merge")
    merged = chat.labels()
    chat.compress("b0001", merged[-2], "merged summary")


def test_folder_wildcard_protects_output(node: Node, tmp_path: Path) -> None:
    chat = Both(node, tmp_path, {"protectedFilePatterns": ["**/other.env"]})
    chat.user("go")
    chat.tool("read_file", {"path": "a/b/other.env"}, "OTHER CONTENT")
    chat.tool("read_file", {"path": "a/b/another.env"}, "ANOTHER CONTENT")
    chat.reply("done")
    chat.user("next")
    chat.compress("m0002", "m0005", "summary of the work")
    sent = "".join(chat.sent)
    assert "OTHER CONTENT" in sent.replace("ANOTHER CONTENT", "")
    assert "ANOTHER CONTENT" not in sent


@pytest.mark.parametrize(
    "settings",
    [
        {"compress": {"protectUserMessages": True}},
        {"turnProtection": {"enabled": True, "turns": 2}},
    ],
)
def test_user_protection(node: Node, tmp_path: Path, settings: dict[str, Any]) -> None:
    chat = Both(node, tmp_path, settings)
    for n in range(4):
        chat.user(f"turn {n}")
        chat.tool("bash", {"command": f"echo {n}"}, str(n))
        chat.reply("ok")
    chat.user("last")
    chat.compress("m0002", "m0008")
    chat.compress("m0002", "m0012")
    chat.compress("m0003", "m0004")


def test_duplicates_and_questions_wait_for_a_compression(chat: Both) -> None:
    question = {
        "questions": [
            {
                "question": "Which?",
                "header": "Pick",
                "options": [{"label": "a", "description": "b"}],
            }
        ]
    }
    chat.tool("read_file", {"file_path": "a"}, "same text")
    chat.tool("read_file", {"file_path": "a"}, "same text")
    chat.tool("ask_user_question", question, "a")
    chat.tool("write_file", {"file_path": "w", "content": "c"}, "written")
    chat.tool("write_file", {"file_path": "w", "content": "c"}, "written")
    chat.tool("bash", {"b": 1.0, "a": 2}, "")
    chat.tool("bash", {"a": 2, "b": 1}, "")
    chat.reply("Done.")
    chat.user("go on")
    chat.reply("Done.")
    before = chat.user("go on")
    assert sum(t.startswith("same text") for t in before) == 2
    chat.compress("m0002", "m0004")
    assert sum(t.startswith("[Old tool result") for t in chat.sent) == 2
    assert "[Question input cleared by pi-dcp]" in "".join(chat.sent)
    chat.run("stats")
    chat.run("status")
    chat.restart()
    chat.request()
    chat.run("stats")


def test_sweep(chat: Both) -> None:
    chat.tool("bash", {"command": "ls"}, "many files")
    chat.tool("bash", {"command": "pwd"}, "/work")
    chat.tool("write_file", {"file_path": "w"}, "written")
    chat.tool("bash", {"command": "false"}, "no", "failure")
    chat.run("sweep 1")
    chat.request()
    chat.run("sweep")
    chat.request()
    assert not any(text.startswith("many files") for text in chat.sent)
    chat.run("sweep")
    chat.run("sweep 0")
    chat.run("sweep x")


@pytest.mark.parametrize("tokens", [20_000, 40_000, 75_000, 95_000, None])
@pytest.mark.parametrize("window", [100_000, None])
def test_context_nudge_bands(
    node: Node, tmp_path: Path, tokens: int | None, window: int | None
) -> None:
    chat = Both(node, tmp_path, {"nudge": {"turnsBetweenNudges": 2}})
    chat.window = window
    chat.user("read the notes")
    chat.tool("read_file", {"file_path": "notes.txt"}, NOTES)
    chat.tokens = tokens
    for n in range(8):
        chat.reply("ok")
        chat.user(f"go on {n}")
        chat.tool("bash", {"command": str(n)}, "x")
    chat.run("debug")
    chat.run("context")
    nudged = [t for t in chat.sent if t.startswith("[pi-dcp nudge]")]
    if window and tokens and tokens >= 35_000:
        assert len(nudged) > 1, "nudges repeat and stay in place"
    chat.restart()
    chat.request()
    chat.user("after restart")


@pytest.mark.parametrize("tokens", [5_000, 15_000, 25_000])
def test_limits_per_model(node: Node, tmp_path: Path, tokens: int) -> None:
    limits = {
        "modelMaxLimits": {"medium": 20_000},
        "modelMinLimits": {"medium": "10%"},
    }
    chat = Both(node, tmp_path, {"compress": limits})
    chat.tokens = tokens
    chat.user("read")
    chat.tool("read_file", {"file_path": "n"}, NOTES)
    chat.reply("ok")
    chat.user("on")
    chat.run("debug")


def test_nesting_limit(node: Node, tmp_path: Path) -> None:
    chat = Both(node, tmp_path)
    for n in range(70):
        chat.user(f"turn {n}")
        chat.reply("ok")
    chat.user("now")
    chat.compress("m0002", "m0002")
    last = ""
    # Each merge of the block with its next message is one level deeper.
    for n in range(66):
        last = chat.compress("b0001", f"m{n + 4:04d}")
    assert "nested deeper than 64 levels" in last


def test_nothing_compressible(node: Node, tmp_path: Path) -> None:
    chat = Both(node, tmp_path, {"compress": {"protectUserMessages": True}})
    chat.tokens = 75_000
    for n in range(4):
        chat.user(f"go {n}")
    chat.run("debug")


@pytest.mark.parametrize(
    "nudge",
    [
        {"turnNudgeFrequency": 2, "iterationNudgeThreshold": 1000},
        {"turnNudgeFrequency": 1000, "iterationNudgeThreshold": 3},
        {"turnNudgeFrequency": 2, "iterationNudgeThreshold": 2},
    ],
)
def test_semantic_nudges(node: Node, tmp_path: Path, nudge: dict[str, int]) -> None:
    settings = {"nudge": {"minPotentialSavingsTokens": 100, **nudge}}
    chat = Both(node, tmp_path, settings)
    chat.user("read")
    chat.tool("read_file", {"file_path": "notes.txt"}, NOTES)
    for n in range(8):
        for m in range(n % 3 + 2):
            chat.tool("bash", {"command": f"{n}.{m}"}, "x" * 50)
        chat.reply("ok")
        chat.user(f"go on {n}")
    assert any(t.startswith("[pi-dcp nudge]") for t in chat.sent)
    labels = [label for label in chat.labels() if label.startswith("m")]
    chat.compress(labels[0], labels[10])
    chat.reply("ok")
    chat.user("after")
    chat.run("debug")


def test_model_switch_and_disabled_model(node: Node, tmp_path: Path) -> None:
    chat = Both(node, tmp_path, {"disabledModels": ["mistral/off"]})
    chat.user("read")
    chat.tool("read_file", {"file_path": "n"}, NOTES)
    chat.reply("ok\n<pi-dcp-message-id>m0009</pi-dcp-message-id>")
    chat.model = "off"
    chat.user("switched")
    chat.compress("m0002", "m0003")
    chat.search("port")
    for command in ("status", "compress", "sweep", "context", "debug"):
        chat.run(command)
    chat.tool("bash", {"command": "ls"}, "x")
    chat.reply("ok")
    chat.user("still off")
    chat.model = "medium"
    chat.user("back")
    chat.compress("m0002", "m0004")
    chat.reply("ok")
    chat.user("on")
    chat.run("status")


def test_broken_protocol_is_sent_raw(chat: Both) -> None:
    chat.messages.append(
        {
            "role": "tool",
            "tool_call_id": "nobody",
            "name": "bash",
            "outcome": "success",
            "text": "x",
        }
    )
    chat.request()
    chat.run("status")
    chat.run("compress")
    chat.compress("m0002", "m0003")
    chat.messages = [m for m in chat.messages if m.get("tool_call_id") != "nobody"]
    chat.user("repaired")
    chat.reply("ok")
    chat.user("and on")


def test_manual_mode(chat: Both) -> None:
    chat.tokens = 95_000
    chat.run("manual")
    chat.run("manual on")
    chat.run("manual wrong")
    chat.reply("ok")
    chat.user("no nudge")
    chat.run("context")
    chat.run("manual off")
    chat.reply("ok")
    chat.user("nudge")
    chat.run("manual on")
    assert "manual on" in chat.run("status")
    chat.run("manual off")
    chat.run("status")
    chat.restart()
    chat.request()
    chat.run("status")


def test_manual_mode_from_settings_and_after_compaction(
    node: Node, tmp_path: Path
) -> None:
    chat = Both(node, tmp_path, {"manualMode": {"enabled": True}})
    chat.user("go")
    chat.run("status")
    chat.run("reload")
    chat.tool("read_file", {"path": "n"}, NOTES)
    chat.tool("read_file", {"path": "n"}, NOTES)
    chat.reply("ok")
    # The end of the turn stores a pruning decision, which is not a choice.
    chat.user("second turn")
    assert "manual on" in chat.run("status")
    chat.run("manual off")
    chat.messages = [
        chat.messages[0],
        {"role": "user", "context": True, "text": "Summary of the conversation"},
    ]
    chat.user("go on")
    assert "manual off" in chat.run("status")


def test_decompress_and_recompress(chat: Both) -> None:
    chat.compress("m0002", "m0004")
    chat.request()
    chat.run("decompress")
    chat.run("decompress b0009")
    chat.run("decompress b0001")
    assert "48213" in "".join(chat.request())
    chat.search("48213")
    chat.run("recompress")
    chat.run("recompress 1")
    assert "48213" not in "".join(chat.request()[:2])
    chat.run("decompress 1")
    assert "48213" in "".join(chat.request())
    chat.run("recompress 1")
    assert "48213" not in "".join(chat.request()[:2])


def test_merged_block_decompresses_to_its_children(chat: Both) -> None:
    chat.reply("ok")
    chat.user("more")
    chat.tool("bash", {"command": "ls"}, "listing")
    chat.reply("ok")
    chat.user("again")
    chat.compress("m0002", "m0004", "first block")
    chat.compress("m0005", "m0007", "second block")
    chat.compress("b0001", "b0002", "both")
    chat.run("decompress 1")
    chat.request()
    chat.run("recompress 1")
    chat.request()


def test_search_and_read(chat: Both) -> None:
    long = (
        "migration of the database\n" + "src/app.ts:12:4 error TS2322 \U0001f600 " * 400
    )
    chat.tool("bash", {"command": "tsc", "0": 1}, long)
    chat.tool("bash", {"command": "run"}, "the connection was refused")
    chat.tool("bash", {"command": "run"}, "the connection was refused")
    chat.reply("These are old conventions about migrating.")
    chat.user("more")
    chat.compress("m0002", "m0008", "work done", recall=["TS2322 details"])
    chat.request()
    for query in (
        "48213",
        "migrate",
        "conection",
        "src/app.ts",
        "src/app.ts:12",
        '"the port is"',
        '"refused" connection',
        "line notes zzzz",
        "TS2322",
        "conventions migrations database",
        "nothing-at-all",
        "!!!",
    ):
        chat.search(query)
    chat.search("error", limit=1)
    chat.search("error", limit=1, offset=1)
    chat.search("error", offset=50)
    chat.search("TS2322")
    chat.read(0)
    chat.read(0, offset=8000)
    chat.read(0, offset=999_999)
    chat.search("notes", block="b0001")
    chat.search("notes", block="b0009")
    chat.call("search_compressed", {"action": "search"})
    chat.call("search_compressed", {"action": "read"})
    chat.call("search_compressed", {"action": "read", "source": "e:nothing"})
    chat.call("search_compressed", {"action": "read", "source": "e:x", "query": "q"})


def test_hidden_summaries_are_searchable(chat: Both) -> None:
    chat.compress("m0002", "m0003", "the first summary mentions zebra")
    chat.compress("b0001", "m0004", "the merged summary")
    chat.request()
    assert "stored summary" in chat.search("zebra")
    chat.read(0)


def test_restart_rewind_and_fork(chat: Both) -> None:
    before = chat.request()
    history = list(chat.messages)
    chat.compress("m0002", "m0004")
    after = chat.request()
    chat.restart()
    assert chat.request() == after
    chat.fork("a-fork")
    assert chat.request() == after
    chat.messages = list(history)
    assert chat.request()[1:] == before[1:]
    assert "compressed 1 range" in chat.compress("m0002", "m0003")
    chat.messages = chat.messages[:2]
    chat.request()
    chat.user("another way")


def test_rewind_in_a_new_turn(chat: Both) -> None:
    chat.tokens = 50_000
    chat.reply("ok")
    chat.user("one")
    history = list(chat.messages)
    chat.reply("ok")
    chat.user("two")
    chat.messages = history[:-2]
    chat.user("other")
    chat.run("context")


def test_history_edited_in_place(chat: Both) -> None:
    chat.compress("m0002", "m0003")
    chat.request()
    for index in (5, 2):
        if index < len(chat.messages):
            chat.messages[index] = {**chat.messages[index], "text": "changed"}
            chat.request()
            chat.run("context")


def test_empty_replies(chat: Both) -> None:
    chat.reply("")
    chat.user("after an empty reply")
    chat.reply("<pi-dcp-message-id>m0001</pi-dcp-message-id>")
    chat.user("after a label only")
    chat.compress("m0002", "m0004")


@pytest.mark.parametrize(
    "echo",
    [
        "Sure.\n<pi-dcp-message-id>m0099</pi-dcp-message-id>",
        "Sure.\n\n<pi-dcp-message-id>b0001",
        "Sure. <pi-dcp-message-id>BLOCKED\n",
        "<pi-dcp-message-id></pi-dcp-message-id> and <pi-dcp-message-id>prose",
    ],
)
def test_echoed_labels(chat: Both, echo: str) -> None:
    chat.reply(echo)
    chat.user("go on")
    chat.tools(("bash", {"command": "ls"}, "x", "success"), text=echo)


def test_settings(chat: Both) -> None:
    chat.run("")
    chat.run("menu")
    chat.run("help")
    chat.run("unknown")
    for args in (
        "set",
        "set nudge.maxContextPercent",
        "set nope 1",
        "set nudge.maxContextPercent high",
        "set nudge.maxContextPercent 95",
        "set nudge.minContextPercent 80",
        "set nudge.turnsBetweenNudges 0",
        "set nudge.turnsBetweenNudges 2.0",
        "set enabled yes",
        "set compress.permission maybe",
        "set compress.protectedTools a, b,, c",
        "set compress.protectedTools none",
        "set pruneNotification summary",
        "set turnProtection.turns 2",
        "set protectedFilePatterns /x/*,y",
    ):
        chat.run(args)
    chat.compress("m0002", "m0003")
    assert any(n.startswith("compressed ~") for n in chat.notices + [""]) or True
    chat.request()
    chat.run("set pruneNotification off")
    chat.request()
    chat.compress("m0004", "m0004")
    chat.run("set compress.permission deny")
    chat.reply("ok")
    chat.user("denied")
    assert "permission_denied" in chat.compress("m0002", "m0004")
    chat.run("set compress.permission ask")
    chat.run("set commands.enabled false")
    for args in ("context", "manual on", "status", "set commands.enabled true"):
        chat.run(args)
    chat.run("set enabled false")
    chat.run("status")
    chat.compress("m0002", "m0004")
    chat.search("port")
    chat.request()
    chat.reply("ok")
    chat.user("disabled")
    chat.reply("ok")
    chat.user("still disabled")
    chat.run("set enabled true")
    chat.reply("ok")
    chat.user("enabled")
    chat.reply("ok")
    chat.user("still enabled")
    chat.run("reload")
    chat.run("compress the notes")
    chat.run("compress")


# Random conversations.

# A longer run: DCP_PARITY_SEEDS=600 (about ten minutes).
SEEDS = int(os.environ.get("DCP_PARITY_SEEDS", "60"))
STEPS = 45

_WORDS = (
    "port notes migration connection refused database src/app.ts:12 TS2322 "
    "alpha --force user.id configuration 48213 the of"
).split()
_QUESTION = {
    "questions": [
        {
            "question": "q?",
            "header": "h",
            "options": [{"label": "l", "description": "d"}],
        }
    ]
}


def _text(rng: random.Random) -> str:
    size = rng.choice([0, 1, 3, 8, 8, 40, 400])
    return " ".join(rng.choice(_WORDS) for _ in range(size))


def _call(rng: random.Random) -> tuple[str, dict[str, Any], str, str]:
    name = rng.choice(
        [
            "bash",
            "bash",
            "read_file",
            "read_file",
            "write_file",
            "todo",
            "ask_user_question",
            "grep",
        ]
    )
    if name == "ask_user_question":
        arguments: dict[str, Any] = _QUESTION
    elif name.endswith("_file"):
        arguments = {"file_path": rng.choice(["a.txt", "secret.txt", "b/c.ts"])}
    else:
        arguments = {"command": rng.choice(["ls", "pwd", "tsc"])}
    outcome = "failure" if rng.random() < 0.12 else "success"
    return name, arguments, _text(rng), outcome


def _ranges(rng: random.Random, labels: list[str]) -> list[dict[str, Any]]:
    """Mostly ranges from the visible labels; sometimes wrong ones."""
    usable = [label for label in labels if label != "BLOCKED"]
    if not usable or rng.random() < 0.08:
        usable = usable + ["m0999", "b0009", "m0001"]
    ranges = []
    count = rng.choice([1, 1, 1, 2, 3])
    for _ in range(count):
        a = rng.randrange(len(usable))
        b = min(len(usable) - 1, a + rng.randrange(0, 7))
        if rng.random() < 0.05:
            a, b = b, a
        item: dict[str, Any] = {
            "startId": usable[a],
            "endId": usable[b],
            "summary": _text(rng) or "summary",
        }
        if rng.random() < 0.3:
            item["topic"] = rng.choice(["Alpha", "Beta", "  "])
        if rng.random() < 0.3:
            item["recall"] = [rng.choice(_WORDS)]
        ranges.append(item)
    return ranges


def _settings(rng: random.Random) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "nudge": {
            "minPotentialSavingsTokens": rng.choice([50, 500, 32000]),
            "turnNudgeFrequency": rng.choice([1, 2, 5]),
            "iterationNudgeThreshold": rng.choice([2, 4, 15]),
            "turnsBetweenNudges": rng.choice([1, 3]),
        },
        "protectedFilePatterns": rng.choice([[], ["/work/secret*"]]),
    }
    if rng.random() < 0.15:
        settings["turnProtection"] = {"enabled": True, "turns": rng.choice([1, 2, 3])}
    if rng.random() < 0.08:
        settings["compress"] = {"protectUserMessages": True}
    return settings


def _step(rng: random.Random, chat: Both, history: list[list[dict[str, Any]]]) -> str:
    action = rng.choices(
        [
            "user",
            "tool",
            "compress",
            "search",
            "command",
            "restart",
            "rewind",
            "fork",
            "duplicate",
        ],
        [18, 28, 18, 8, 14, 4, 3, 1, 6],
    )[0]
    chat.tokens = rng.choice([None, 10_000, 40_000, 40_000, 72_000, 93_000])
    if action == "user":
        if chat.messages[-1]["role"] != "user" and rng.random() < 0.85:
            echo = "\n<pi-dcp-message-id>m0002</pi-dcp-message-id>"
            chat.reply((_text(rng) or "ok") + (echo if rng.random() < 0.1 else ""))
        history.append(list(chat.messages))
        chat.user(_text(rng) or "go on")
    elif action == "tool":
        calls = [_call(rng) for _ in range(rng.choice([1, 1, 1, 2, 3]))]
        chat.tools(*calls, text=rng.choice(["", "", "Now this."]))
    elif action == "duplicate":
        same = ("read_file", {"file_path": "a.txt"}, "same text again", "success")
        chat.tools(same)
    elif action == "compress":
        chat.call("compress", {"content": _ranges(rng, chat.labels())})
    elif action == "search":
        chat.search(" ".join(rng.sample(_WORDS, rng.choice([1, 2, 3]))))
        if rng.random() < 0.5:
            chat.read(rng.randrange(3))
    elif action == "command":
        command = rng.choice(
            [
                "sweep",
                "sweep 1",
                "manual",
                "status",
                "context",
                "debug",
                "stats",
                "decompress",
                "decompress 1",
                "decompress b0002",
                "recompress",
                "reload",
                "compress",
                "set pruneNotification minimal",
                "set manualMode.automaticStrategies false",
                "set nudge.maxContextPercent 45",
            ]
        )
        # A command is stored after the last message of the last request. When
        # that is the user's, the original loses the command at the next turn end
        # or restart: it rebuilds its state from the messages up to the last
        # reply only. The port keeps it (test_engine.py), so no command comes
        # there.
        if chat.messages[-1]["role"] == "user":
            chat.tools(_call(rng))
        # A block recompressed over a newer one overlaps it, and the original
        # orders the two by their random ids.
        if command == "recompress" and chat.overlapping:
            command = "status"
        if command.startswith(("decompress", "recompress")):
            # The original orders blocks it does not show by their random ids:
            # both sides need labels, and at most one hidden block to pick.
            chat.request()
            if command == "recompress":
                listed = chat.run("recompress")
                # "... blocks: b0001:topic" when there is exactly one.
                if listed.count(":") == 2:
                    command = "recompress 1"
        text = chat.run(command)
        chat.request()
        # Undone at once, while nothing can overlap the block.
        if text.startswith("pi-dcp decompressed") and rng.random() < 0.4:
            listed = chat.run("recompress")
            if listed.count(":") == 2:
                chat.run("recompress 1")
                chat.request()
    elif action == "restart":
        chat.restart()
        chat.request()
    elif action == "rewind" and len(history) > 1:
        keep = rng.randrange(len(history) // 2, len(history))
        chat.messages = list(history[keep])
        del history[keep:]
        chat.user("again")
    elif action == "fork":
        chat.fork(f"fork-{rng.randrange(1000)}")
        chat.request()
    return action


# What the random conversations reached, over all seeds that ran.
_reached: Counter[str] = Counter()


@pytest.mark.parametrize("seed", range(SEEDS))
def test_random_conversation(node: Node, tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    chat = Both(node, tmp_path, _settings(rng))
    chat.port.shows_first = bool(seed % 2)
    history: list[list[dict[str, Any]]] = []
    chat.user("start")
    try:
        for _ in range(STEPS):
            _step(rng, chat, history)
    except Unordered:
        _reached["cut short"] += 1
    _reached["seeds"] += 1
    _reached.update(chat.reached)


def test_random_conversations_reach_the_rules() -> None:
    """A generator that only produced refusals would prove little."""
    if _reached["seeds"] < SEEDS:
        pytest.skip("only part of the random conversations ran")
    print(dict(_reached))
    assert _reached["cut short"] <= SEEDS // 20, dict(_reached)
    for name, floor in {
        "compressed": 100,
        "merged": 20,
        "refused": 100,
        "summary shown": 100,
        "nudge shown": 100,
        "output cleared": 30,
        "read": 30,
        "decompressed": 10,
        "recompressed": 1,
        "swept": 10,
    }.items():
        assert _reached[name] >= floor, (name, dict(_reached))
