"""The sidebar in Vibe's own terminal UI, against Vibe's mock model server.

It needs a Vibe checkout with Python extensions, and runs from there:

    cd <vibe checkout>
    uv run pytest -c pyproject.toml --rootdir . -p tests.e2e.conftest <this file>
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import (
    drain_child_output,
    rendered_screen,
    wait_for_rendered_text,
    wait_for_session_ready,
)

_ROOT = Path(__file__).parents[1]


def _model(index: int, payload):
    if index == 0:
        todos = [
            {"id": "1", "content": "Read the code", "status": "completed"},
            {"id": "2", "content": "Fix the bug", "status": "in_progress"},
        ]
        return single_tool_call_chunks(
            call_id="call_todo",
            tool_name="todo",
            arguments={"action": "write", "todos": todos},
        )
    return assistant_text_chunks("The plan is ready.")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_the_sidebar_is_there_from_the_start_and_follows(
    streaming_mock_server,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_INPUT_GRACE_PERIOD_MS", "0")
    monkeypatch.setenv("VIBE_TYPING_GRACE_PERIOD_MS", "0")
    folder = Path(os.environ["VIBE_HOME"]) / "extensions"
    folder.mkdir()
    (folder / "sidebar").symlink_to(_ROOT)
    subprocess.run(["git", "init"], cwd=e2e_workdir, check=True, capture_output=True)
    (e2e_workdir / "fresh.txt").write_text("new\n")

    with spawned_vibe_process(e2e_workdir) as (child, captured):

        def shows(needle: str) -> None:
            wait_for_rendered_text(child, captured, needle=needle, timeout=60)

        def hides(needle: str) -> None:
            until = time.monotonic() + 30
            while needle in rendered_screen(captured):
                assert time.monotonic() < until, rendered_screen(captured)
                drain_child_output(child, 0.2)

        wait_for_session_ready(child, captured, timeout=60)
        # Before the first message.
        shows("Session usage")
        shows("fresh.txt")
        child.send("make a plan\r")
        shows("The plan is ready.")
        shows("▶ Fix the bug")
        print(rendered_screen(captured))

        child.send("\x1bs")
        hides("Session usage")
        child.send("\x1bs")
        shows("Session usage")

        child.send("/sidebar settings\r")
        shows("☑ usage")
        child.send("4")
        hides("Session usage")
        child.send("\x1b")
        hides("Esc when you are done")

    settings = Path(os.environ["VIBE_HOME"]) / "extension-data/sidebar/settings.json"
    assert '"usage"' in settings.read_text()
