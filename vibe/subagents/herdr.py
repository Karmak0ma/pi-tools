"""The few things this extension asks of Herdr: open, watch and close panes.

Herdr is not asked how far a subagent is. Its status does not change when a turn is
interrupted, and typing into a pane mixes with what the user types there. Parent and
child talk through files instead; see ``child.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import suppress
import json
import os
import shutil
from typing import Any

# A pane narrower than this is split downwards: half of it could not show a session.
_MIN_WIDTH_TO_SPLIT_RIGHT = 120
_CALL_TIMEOUT_S = 15.0


class HerdrError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Herdr:
    """A pane is named here by its id and its terminal's.

    Herdr gives the id of a closed pane out again, also after a restart. The terminal
    tells whether it is still the same pane, so that nothing else gets closed.
    """

    def __init__(self, binary: str, own_pane: str) -> None:
        self._binary = binary
        self._own_pane = own_pane
        # Where the next pane goes depends on those before it.
        self._opening = asyncio.Lock()

    @classmethod
    def around(cls) -> Herdr | None:
        """The Herdr this process runs in, if it does."""
        pane = os.environ.get("HERDR_PANE_ID")
        binary = os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr")
        if os.environ.get("HERDR_ENV") != "1" or not pane or not binary:
            return None
        return cls(binary, pane) if shutil.which(binary) else None

    async def open(self, beside: Sequence[str], cwd: str) -> str:
        """A new pane, without moving the focus. ``beside``: this parent's others.

        The first one opens to the right of the parent. Each later one halves the
        tallest of them, so that the parent keeps its half.
        """
        async with self._opening:
            answer = await self._call("pane", "layout", "--pane", self._own_pane)
            sizes = {p["pane_id"]: p["rect"] for p in answer["layout"]["panes"]}
            others = [_id(pane) for pane in beside if _id(pane) in sizes]
            if others:
                target, direction = (
                    max(others, key=lambda p: sizes[p]["height"]),
                    "down",
                )
            else:
                target = self._own_pane
                wide = sizes[target]["width"] >= _MIN_WIDTH_TO_SPLIT_RIGHT
                direction = "right" if wide else "down"
            answer = await self._call(
                *("pane", "split", "--pane", target, "--direction", direction),
                *("--cwd", cwd, "--no-focus"),
            )
        return f"{answer['pane']['pane_id']} {answer['pane']['terminal_id']}"

    async def name(self, pane: str, label: str) -> None:
        # A pane without its name works as well.
        with suppress(HerdrError):
            await self._call("pane", "rename", _id(pane), label)

    async def run(self, pane: str, command: str) -> None:
        await self._call("pane", "run", _id(pane), command)

    async def exists(self, pane: str) -> bool:
        try:
            answer = await self._call("pane", "get", _id(pane))
        except HerdrError as error:
            # Another error says nothing about the pane, such as a busy Herdr.
            return error.code != "pane_not_found"
        return pane == f"{_id(pane)} {answer['pane']['terminal_id']}"

    async def panes_in(self, folder: str) -> list[str]:
        """Those whose shell is in ``folder``, a path without symbolic links."""
        answer = await self._call("pane", "list")
        return [
            f"{pane['pane_id']} {pane['terminal_id']}"
            for pane in answer["panes"]
            if pane.get("cwd") == folder
        ]

    async def close(self, pane: str) -> None:
        if not await self.exists(pane):
            return
        try:
            await self._call("pane", "close", _id(pane))
        except HerdrError as error:
            if error.code != "pane_not_found":
                raise

    async def screen(self, pane: str) -> str:
        """What the pane shows; empty when it cannot be read."""
        try:
            output = await self._output(
                "pane", "read", _id(pane), "--source", "visible"
            )
            return output.strip()
        except HerdrError:
            return ""

    async def waits_for_user(self, pane: str) -> bool:
        """Known only with Vibe's ``herdr`` plugin on, which reports it."""
        try:
            answer = await self._call("agent", "get", _id(pane))
        except HerdrError:
            return False
        return answer.get("agent", {}).get("agent_status") == "blocked"

    async def _call(self, *arguments: str) -> dict[str, Any]:
        output = await self._output(*arguments)
        try:
            return json.loads(output)["result"] if output.strip() else {}
        except (ValueError, KeyError) as error:
            raise HerdrError("bad_answer", f"herdr answered: {output[:200]}") from error

    async def _output(self, *arguments: str) -> str:
        process = await asyncio.create_subprocess_exec(
            self._binary,
            *arguments,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(_CALL_TIMEOUT_S):
                out, err = await process.communicate()
        except TimeoutError as error:
            raise HerdrError("timeout", "herdr did not answer") from error
        finally:
            if process.returncode is None:
                process.kill()
        if process.returncode == 0:
            return out.decode(errors="replace")
        text = (out or err).decode(errors="replace").strip()
        try:
            problem = json.loads(text)["error"]
            raise HerdrError(problem["code"], f"herdr: {problem['message']}")
        except (ValueError, KeyError, TypeError):
            raise HerdrError("failed", f"herdr: {text[:200]}") from None


def _id(pane: str) -> str:
    return pane.partition(" ")[0]
