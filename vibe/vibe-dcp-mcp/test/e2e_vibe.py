"""vibe-dcp-mcp in Vibe's own terminal UI, against Vibe's mock model server.

It needs a Vibe checkout with context tools, and runs from there:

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
            tool_name="mcp_dcp__compress",
            arguments={"topic": "Notes", "content": content},
        )
    return assistant_text_chunks(f"Answer {index}.")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_compression_and_commands_in_one_session(
    streaming_mock_server, setup_e2e_env, e2e_workdir, spawned_vibe_process, monkeypatch
) -> None:
    vibe_home = Path(os.environ["VIBE_HOME"])
    dcp_home = vibe_home / "dcp"
    monkeypatch.setenv("VIBE_DCP_DIR", str(dcp_home))
    with (vibe_home / "config.toml").open("a") as config:
        config.write(
            '\n\n[[mcp_servers]]\nname = "dcp"\ntransport = "stdio"\n'
            f'command = ["node", "{_ROOT}/src/server.ts"]\n'
            'context_tool = "transform_context"\n'
            f'env = {{ VIBE_DCP_DIR = "{dcp_home}" }}\n'
            '\n[tools.dcp_compress]\npermission = "always"\n'
        )
    (vibe_home / "hooks.toml").write_text(
        '[[hooks]]\nname = "dcp"\ntype = "pre_agent"\nmatch = "main"\n'
        f'command = "node {_ROOT}/src/hook.ts"\n'
    )
    (vibe_home / "skills").mkdir()
    (vibe_home / "skills/dcp").symlink_to(_ROOT / "skills/dcp")
    (e2e_workdir / "notes.txt").write_text(f"{'filler\n' * 200}{_SECRET}\n")
    requests = streaming_mock_server.requests

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def send(text: str) -> None:
            child.send(text)
            # Lets the completion list for `/` settle, so Enter sends the text.
            wait_for_rendered_text(child, captured, needle=text.removeprefix("/"), timeout=30)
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

        # This one asks the model, in pi-dcp's words and not the user's.
        send("/dcp compress ports")
        wait_requests(4)
        wait_for_rendered_text(child, captured, needle="Answer 3", timeout=60)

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
