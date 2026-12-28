"""Asks Claude Code, Codex and GitHub how much of the user's plan is left.

The two programs answer this without asking a model, and use the login they keep
themselves. GitHub is asked with the token that Vibe keeps after ``/login copilot``. A
report has the shape of ``UsageReport`` in ``pi/pi-usage-vflo/src/types.ts``, for pi
reads the same file.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx2
from mistralai_vibe_local_harness.vibe.adapters.generic._claude_code import (
    ClaudeCodeError,
    claude_code_arguments,
    claude_code_environment,
    claude_code_program,
    stop_claude_code,
)
from vibe.core.accounts import COPILOT as COPILOT_ACCOUNT
from vibe.core.accounts import read_accounts
from vibe.utils.http import build_ssl_context

_TIMEOUT_S = 20
_LINE_LIMIT = 4 * 1024 * 1024
_ID = "vibe-usage"

type Report = dict[str, Any]


class UsageError(RuntimeError):
    """Why there are no numbers, for the user to read."""

    def __init__(
        self, message: str, *, wait_s: float = 300.0, refused: bool = False
    ) -> None:
        super().__init__(message)
        # How long asking again is of no use.
        self.wait_s = wait_s
        # The provider itself said to wait, which counts for every program.
        self.refused = refused


@dataclass(frozen=True, slots=True)
class Provider:
    # As pi names it, in the file that both read.
    id: str
    name: str
    # In the status line.
    short: str
    # How the aliases of its models begin in Vibe.
    prefix: str
    ask: Callable[[Path], Awaitable[Report]]


async def _ask_claude(folder: Path) -> Report:
    try:
        command = [claude_code_program(os.environ), *claude_code_arguments()]
        environment = claude_code_environment(os.environ)
    except ClaudeCodeError as error:
        raise UsageError(str(error)) from None
    requests = [
        {"subtype": "initialize"},
        # Without it, Claude Code also reads all its old sessions for statistics.
        {"subtype": "get_usage", "skip_behaviors": True},
    ]
    message = await _answer(
        "Claude Code",
        [*command, "--mcp-config", '{"mcpServers": {}}'],
        [
            {"type": "control_request", "request_id": name, "request": request}
            for name, request in zip(("start", _ID), requests, strict=True)
        ],
        lambda event: _object(event.get("response")).get("request_id") == _ID,
        folder,
        environment,
    )
    answer = _object(message.get("response"))
    if answer.get("subtype") != "success":
        raise UsageError(f"Claude Code: {_text(answer.get('error'))}")
    return claude_report(_object(answer.get("response")), time.time())


async def _ask_codex(folder: Path) -> Report:
    program = shutil.which("codex")
    if program is None:
        raise UsageError("Codex is not installed. Its CLI reports the ChatGPT limits.")
    client = {"name": "vibe_usage", "title": "Vibe usage", "version": "1"}
    message = await _answer(
        "Codex",
        [program, "app-server"],
        [
            {"id": 0, "method": "initialize", "params": {"clientInfo": client}},
            {"method": "initialized"},
            {"id": _ID, "method": "account/rateLimits/read"},
        ],
        lambda event: event.get("id") == _ID,
        folder,
        os.environ,
    )
    if "error" in message:
        raise UsageError(f"Codex: {_text(_object(message['error']).get('message'))}")
    return codex_report(_object(message.get("result")), time.time())


async def _ask_copilot(folder: Path) -> Report:
    account = read_accounts().get(COPILOT_ACCOUNT, {})
    # GitHub's own token. That for the models, ``access``, does not open this address.
    token = account.get("refresh")
    if not token:
        # Costs nothing to look again, and the user may sign in right now.
        raise UsageError("Not signed in. Run /login copilot.", wait_s=10)
    address = f"https://api.{account.get('domain') or 'github.com'}"
    try:
        async with httpx2.AsyncClient(
            verify=build_ssl_context(), timeout=_TIMEOUT_S
        ) as client:
            response = await client.get(
                f"{address}/copilot_internal/user",
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "vibe-usage",
                },
            )
    except httpx2.HTTPError as error:
        raise UsageError(f"GitHub did not answer: {type(error).__name__}") from None
    if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
        wait = _number(response.headers.get("Retry-After")) or 0
        raise UsageError(
            "GitHub asks to wait (HTTP 429).",
            wait_s=min(3600, max(300, wait)),
            refused=True,
        )
    if response.status_code == HTTPStatus.UNAUTHORIZED:
        raise UsageError("Your GitHub Copilot sign-in has ended. Run /login copilot.")
    if not response.is_success:
        # The body is not shown: nobody knows what it repeats.
        raise UsageError(f"GitHub refused the question (HTTP {response.status_code}).")
    try:
        answer = response.json()
    except ValueError:
        raise UsageError("GitHub gave an answer that cannot be read.") from None
    return copilot_report(_object(answer), time.time())


CLAUDE = Provider("anthropic", "Claude", "claude", "claude-code/", _ask_claude)
CODEX = Provider("openai-codex", "OpenAI Codex", "codex", "chatgpt/", _ask_codex)
COPILOT = Provider(
    "github-copilot", "GitHub Copilot", "copilot", "copilot/", _ask_copilot
)
PROVIDERS = (CLAUDE, CODEX, COPILOT)


def provider_of(model: str) -> Provider | None:
    """The plan that pays for a model, by its alias."""
    return next((each for each in PROVIDERS if model.startswith(each.prefix)), None)


def claude_report(answer: Mapping[str, Any], now: float) -> Report:
    limits = _object(answer.get("rate_limits"))
    buckets = []
    for key, name, label, minutes in (
        ("five_hour", "5h", "5-hour window", 300),
        ("seven_day", "7d", "Weekly window", 10_080),
    ):
        window = _object(limits.get(key))
        used = _number(window.get("utilization"))
        if used is None:
            continue
        reset = _moment(window.get("resets_at"))
        buckets.append(
            _bucket(
                f"anthropic:{name}",
                label,
                ("anthropic", "Claude subscription"),
                used,
                minutes,
                reset,
            )
        )
    if not buckets:
        raise UsageError(
            "Claude Code reported no plan limits. Check with `claude auth status` "
            "that it is signed in with a subscription."
        )
    plan = answer.get("subscription_type")
    return _report(CLAUDE, "claude-code", "Claude", buckets, [], plan, now)


def codex_report(answer: Mapping[str, Any], now: float) -> Report:
    main = _object(answer.get("rateLimits"))
    groups = _object(answer.get("rateLimitsByLimitId")) or {
        str(main.get("limitId") or "codex"): main
    }
    buckets = []
    for group, limits in groups.items():
        limits = _object(limits)
        title = "Codex" if group == "codex" else _text(limits.get("limitName") or group)
        for position in ("primary", "secondary"):
            window = _object(limits.get(position))
            used = _number(window.get("usedPercent"))
            if used is None:
                continue
            minutes = _number(window.get("windowDurationMins"))
            label = {300: "5-hour window", 10_080: "Weekly window"}.get(
                int(minutes or 0), f"{position.capitalize()} limit"
            )
            reset = _number(window.get("resetsAt"))
            buckets.append(
                {
                    **_bucket(
                        f"{group}:{position}",
                        label,
                        (group, title),
                        used,
                        minutes,
                        reset,
                    ),
                    "modelKeys": [group, title],
                }
            )
    metrics: list[dict[str, Any]] = []
    credits = _object(main.get("credits"))
    if "hasCredits" in credits:
        balance = _number(credits.get("balance"))
        value: float | str = "available" if balance is None else balance
        if not credits["hasCredits"]:
            value = "none"
        elif credits.get("unlimited"):
            value = "unlimited"
        metrics.append({"id": "credits", "label": "Credits", "value": value})
    resets = _number(_object(answer.get("rateLimitResetCredits")).get("availableCount"))
    if resets is not None:
        metrics.append(
            {
                "id": "reset-credits",
                "label": "Usage limit resets",
                "value": int(resets),
                "unit": "count",
            }
        )
    if not buckets and not metrics:
        raise UsageError("Codex reported no plan limits.")
    plan = main.get("planType")
    return _report(CODEX, "codex-app-server", "ChatGPT", buckets, metrics, plan, now)


def copilot_report(answer: Mapping[str, Any], now: float) -> Report:
    snapshots = _object(answer.get("quota_snapshots"))
    quotas = [
        (key, _object(snapshots.get(key)))
        for key in ("premium_interactions", "premium_models", "chat")
    ]
    counts = ("remaining", "quota_remaining", "entitlement", "overage_count")

    def has_share(quota: Mapping[str, Any]) -> bool:
        share = _number(quota.get("percent_remaining"))
        return quota.get("unlimited") is True or share is not None

    # One that has only numbers must not hide another that has a percentage.
    chosen = [each for each in quotas if has_share(each[1])] or [
        each
        for each in quotas
        if any(_number(each[1].get(count)) is not None for count in counts)
    ]
    if not chosen:
        raise UsageError("GitHub reported no Copilot limits.")
    key, quota = chosen[0]
    label = "Chat requests" if key == "chat" else "Premium requests"

    buckets = []
    left = _number(quota.get("percent_remaining"))
    if left is not None:
        reset = (
            quota.get("quota_reset_at")
            or quota.get("reset_date")
            or answer.get("quota_reset_date_utc")
            or answer.get("quota_reset_date")
        )
        bucket = _bucket(
            f"github-copilot:{key.replace('_', '-')}",
            label,
            ("github-copilot", "GitHub Copilot"),
            100 - min(100, max(0, left)),
            None,
            _moment(reset),
        )
        buckets.append({**bucket, "period": "monthly"})

    metrics: list[dict[str, Any]] = []
    if quota.get("unlimited") is True:
        metrics.append({"id": "quota", "label": label, "value": "unlimited"})
    remaining = quota.get("remaining")
    if remaining is None:
        remaining = quota.get("quota_remaining")
    for id, name, value in (
        ("requests-remaining", f"{label} left", remaining),
        ("entitlement", f"{label} included", quota.get("entitlement")),
        ("overage", "Additional requests used", quota.get("overage_count")),
    ):
        count = _number(value)
        if count is not None:
            metrics.append({"id": id, "label": name, "value": count, "unit": "count"})
    plan = answer.get("copilot_plan")
    return _report(
        COPILOT, "github-copilot-user", "GitHub Copilot", buckets, metrics, plan, now
    )


def _bucket(
    id: str,
    label: str,
    group: tuple[str, str],
    used: float,
    minutes: float | None,
    resets_at: float | None,
) -> dict[str, Any]:
    bucket = {
        "id": id,
        "label": label,
        "groupId": group[0],
        "groupLabel": group[1],
        "used": used,
        "remaining": 100 - min(100, max(0, used)),
        "limit": 100,
        "unit": "percent",
        "windowMinutes": minutes,
        "resetsAt": resets_at,
    }
    # In pi's shape what is not known is left out.
    return {key: value for key, value in bucket.items() if value is not None}


def _report(
    provider: Provider,
    source: str,
    plan_of: str,
    buckets: Sequence[dict[str, Any]],
    metrics: Sequence[dict[str, Any]],
    plan: Any,
    now: float,
) -> Report:
    return {
        "providerId": provider.id,
        "providerName": provider.name,
        "capturedAt": int(now * 1000),
        "source": source,
        "semantics": {
            "kind": "consumer-subscription",
            "label": f"{plan_of} subscription limits",
        },
        "buckets": list(buckets),
        "metrics": list(metrics),
        **({"notes": [f"Plan: {_text(plan)}"]} if plan else {}),
    }


async def _answer(
    name: str,
    command: Sequence[str],
    messages: Sequence[Mapping[str, Any]],
    wanted: Callable[[Mapping[str, Any]], bool],
    folder: Path,
    environment: Mapping[str, str],
) -> dict[str, Any]:
    """Start the program, send the messages, and stop it once it gave the answer."""
    folder.mkdir(parents=True, exist_ok=True)
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=folder,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_LINE_LIMIT,
            start_new_session=True,
        )
    except OSError as error:
        raise UsageError(f"{name} did not start: {error.strerror}") from None
    assert process.stdin and process.stdout
    try:
        async with asyncio.timeout(_TIMEOUT_S):
            process.stdin.write(
                "".join(f"{json.dumps(message)}\n" for message in messages).encode()
            )
            await process.stdin.drain()
            async for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    # It can print a notice before its answers.
                    continue
                if isinstance(event, dict) and wanted(event):
                    return event
    except TimeoutError:
        raise UsageError(f"{name} did not answer in {_TIMEOUT_S} seconds.") from None
    except (OSError, ValueError):
        raise UsageError(f"{name} gave an answer that cannot be read.") from None
    finally:
        # Works for any program that leads its own group.
        stop_claude_code(process)
        await process.wait()
    raise UsageError(f"{name} ended without an answer.")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if number != number or abs(number) == float("inf"):
        return None
    return int(number) if number.is_integer() else number


def _moment(value: Any) -> int | None:
    """Seconds since the epoch, of a date or of a number of seconds or milliseconds."""
    number = _number(value)
    if number is not None:
        return round(number / 1000 if number > 10_000_000_000 else number)
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return round((moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp())


def _text(value: Any) -> str:
    return " ".join(str(value or "no reason given").split())[:200]
