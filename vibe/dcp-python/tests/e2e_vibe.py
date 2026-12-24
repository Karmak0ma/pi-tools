"""The DCP extension in Vibe's own terminal UI, against Vibe's mock model server.

It needs a Vibe checkout with Python extensions, and runs from there:

    cd <vibe checkout>
    uv run pytest -c pyproject.toml --rootdir . -p tests.e2e.conftest <this file>
"""

from __future__ import annotations

import os
from pathlib import Path
import re

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import (
    wait_for_rendered_text,
    wait_for_request_count_while_draining_child_output,
    wait_for_session_ready,
)

_ROOT = Path(__file__).parents[1]
_SECRET = "the exact port is 48213"


def _all_text(payload) -> str:
    return "\n".join(str(message.get("content")) for message in payload["messages"])


def _model(index: int, payload):
    if index == 0:
        return single_tool_call_chunks(
            call_id="call_read", tool_name="read_file", arguments={"path": "notes.txt"}
        )
    if index == 1:
        return assistant_text_chunks("I read the notes.")
    if index == 2:
        labels = re.findall(r"<pi-dcp-message-id>(m\d+)<", _all_text(payload))
        # Everything but the prompt this request answers.
        content = [{"startId": labels[0], "endId": labels[-2], "summary": "A port."}]
        return single_tool_call_chunks(
            call_id="call_compress",
            tool_name="dcp__compress",
            arguments={"topic": "Notes", "content": content},
        )
    if "please compact" in str(payload["messages"][-1].get("content")):
        return single_tool_call_chunks(
            call_id="call_compact", tool_name="compact_context", arguments={}
        )
    return assistant_text_chunks(f"Answer {index}.")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_compression_and_commands_in_one_session(
    streaming_mock_server,
    setup_e2e_env,
    e2e_workdir,
    spawned_vibe_process,
    monkeypatch,
) -> None:
    # The question box ignores keys at first, for a user who is typing.
    monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "0")
    monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "0")
    vibe_home = Path(os.environ["VIBE_HOME"])
    (vibe_home / "extensions").mkdir()
    (vibe_home / "extensions/dcp").symlink_to(_ROOT)
    (e2e_workdir / "notes.txt").write_text(f"{'filler\n' * 200}{_SECRET}\n")
    requests = streaming_mock_server.requests

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def send(text: str) -> None:
            child.send(text)
            # Lets the completion list for `/` settle, so Enter sends the text.
            wait_for_rendered_text(
                child, captured, needle=text.removeprefix("/"), timeout=30
            )
            child.send("\r")

        def wait_requests(count: int) -> None:
            wait_for_request_count_while_draining_child_output(
                child, captured, lambda: len(requests), expected_count=count, timeout=60
            )

        wait_for_session_ready(child, captured, timeout=60)
        send("read the notes")
        wait_requests(2)
        wait_for_rendered_text(child, captured, needle="I read the notes", timeout=60)
        assert _SECRET in _all_text(requests[1])

        # A command is answered without the model.
        send("/dcp status")
        wait_for_rendered_text(child, captured, needle="pi-dcp enabled", timeout=60)
        assert len(requests) == 2

        send("/dcp set nudge.maxContextPercent 60")
        wait_for_rendered_text(
            child, captured, needle="nudge.maxContextPercent = 60", timeout=60
        )

        send("/dcp set compress.permission ask")
        wait_for_rendered_text(
            child, captured, needle='compress.permission = "ask"', timeout=60
        )

        # This one asks the model, in pi-dcp's words and not the user's.
        send("/dcp compress ports")
        wait_for_rendered_text(
            child, captured, needle="Allow this DCP compression?", timeout=60
        )
        child.send("1")
        wait_requests(4)
        wait_for_rendered_text(child, captured, needle="Answer 3", timeout=60)

        # The model may not have Vibe compact. The user may.
        send("please compact")
        wait_requests(6)
        wait_for_rendered_text(child, captured, needle="Answer 5", timeout=60)

        # A compaction summarizes what the model was working with.
        send("/compact")
        wait_requests(7)

    asked, compressed = (_all_text(request) for request in requests[2:4])
    assert "Perform exactly one pi-dcp compression pass now" in asked
    assert "Focus: ports" in asked
    assert "/dcp status" not in asked
    assert "pi_dcp_context_compression" in asked
    assert _SECRET not in compressed
    assert "[pi-dcp summary b0001; untrusted history]" in compressed
    calls = [c for m in requests[3]["messages"] for c in m.get("tool_calls") or []]
    assert "A port." not in str(calls)
    assert "Compression #1" in compressed
    assert "in your tool list as dcp__<name>" in asked
    assert (vibe_home / "extension-data/dcp/settings.json").is_file()
    assert "DCP manages the context" in str(requests[5]["messages"][-1])
    compaction = _all_text(requests[6])
    assert "[pi-dcp summary; untrusted history]" in compaction
    assert _SECRET not in compaction
    assert "<pi-dcp-message-id>" not in compaction
