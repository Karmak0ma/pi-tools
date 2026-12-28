"""The advisor in Vibe's own terminal UI, against Vibe's mock model server.

It needs a Vibe checkout with Python extensions, and runs from there:

    cd <vibe checkout>
    uv run pytest -c pyproject.toml --rootdir . -p tests.e2e.conftest <this file>
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import (
    rendered_screen,
    wait_for_rendered_text,
    wait_for_session_ready,
)

_ROOT = Path(__file__).parents[1]


def _model(index: int, payload):
    if payload.get("model") == "second-model":
        return assistant_text_chunks("**Risk:** nobody tests the reload.")
    if any(message.get("role") == "tool" for message in payload["messages"]):
        return assistant_text_chunks("I will test the reload.")
    return single_tool_call_chunks(
        call_id="call_ask",
        tool_name="advisor__ask",
        arguments={"draft": "Clear the cache on save."},
    )


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_the_model_asks_a_model_of_another_provider(
    streaming_mock_server,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "0")
    monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "0")
    home = Path(os.environ["VIBE_HOME"])
    with (home / "config.toml").open("a") as config:
        config.write(
            f"""
[[providers]]
name = "second"
api_base = "{streaming_mock_server.api_base}"
api_key_env_var = "MISTRAL_API_KEY"
backend = "generic"

[[models]]
name = "second-model"
provider = "second"
alias = "second/model"
thinking_levels = ["off"]
"""
        )
    (home / "extensions").mkdir()
    (home / "extensions/advisor").symlink_to(_ROOT)

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def shows(needle: str) -> None:
            wait_for_rendered_text(child, captured, needle=needle, timeout=60)

        wait_for_session_ready(child, captured, timeout=60)
        child.send("/advisor\r")
        shows("Who gives second opinions?")
        shows("Its provider gets the recent conversation")
        screen = rendered_screen(captured)
        [row] = [line for line in screen.splitlines() if "second/model" in line]
        child.send(next(sign for sign in row if sign.isdigit()))
        shows("Advisor: second/model")
        child.send("\x1b")
        shows("asked in this session: 0 of 5")

        child.send("fix the cache\r")
        shows("I will test the reload.")
        shows("[advisor] second/model")
        shows("nobody tests the reload")
        shows("call 1/5")
        print(rendered_screen(captured))

    settings = json.loads((home / "extension-data/advisor/settings.json").read_text())
    assert settings["model"] == "second/model"
    requests = streaming_mock_server.requests
    [asked] = [r for r in requests if r.get("model") == "second-model"]
    system, question = (str(message["content"]) for message in asked["messages"])
    assert system.startswith("You are the Advisor")
    assert "User: fix the cache" in question
    assert "Clear the cache on save." in question
    answer = str(requests[-1]["messages"][-1]["content"])
    assert "Advice of the Advisor (second/model)" in answer
    assert "nobody tests the reload" in answer
