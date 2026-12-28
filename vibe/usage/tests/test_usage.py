"""What the extension makes of the answers of Claude Code and Codex."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import usage as package
from usage import _overview, _plain, plan_limits, provider_of, status
from usage import providers
from usage.providers import (
    CLAUDE,
    CODEX,
    COPILOT,
    Provider,
    UsageError,
    _answer,
    claude_report,
    codex_report,
    copilot_report,
)
from usage.reports import Answer, Reports

_CLAUDE = {
    "subscription_type": "max",
    "rate_limits": {
        "five_hour": {"utilization": 62, "resets_at": "2026-12-28T03:30:00+00:00"},
        "seven_day": {"utilization": 38, "resets_at": None},
        "seven_day_opus": None,
    },
}
_CODEX_LIMITS = {
    "limitId": "codex",
    "primary": {"usedPercent": 59, "windowDurationMins": 300, "resetsAt": 1000},
    "secondary": {"usedPercent": 61, "windowDurationMins": 10080, "resetsAt": 2000},
    "credits": {"hasCredits": True, "unlimited": False, "balance": "12.5"},
    "planType": "plus",
}
_SPARK = {
    "limitId": "spark",
    "limitName": "Spark",
    "primary": {"usedPercent": 5, "windowDurationMins": 300, "resetsAt": 1000},
    "secondary": None,
}

_DAMAGED = {"report": {"buckets": [{}], "metrics": []}, "capturedAt": 9e15}


def _ready(report: Any, error: str | None = None) -> Answer:
    return Answer(report, 0.0, error, 300.0)


def _provider(answers: list[Any]) -> Provider:
    async def ask(folder: Path) -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return Provider("anthropic", "Claude", "claude", "claude-code/", ask)


def _report(used: int, at: float) -> Any:
    limits = {"rate_limits": {"five_hour": {"utilization": used}}}
    return claude_report(limits, at)


def test_claude_shows_what_is_left_of_both_windows() -> None:
    answer = _ready(claude_report(_CLAUDE, 0.0))

    assert status(CLAUDE, answer, 0.0) == "claude 5h 38% · wk 62%"
    assert [
        (each.window, each.percent, each.resets_at) for each in plan_limits(answer)
    ] == [
        ("5 hours", 62.0, "2026-12-28T03:30:00+00:00"),
        ("week", 38.0, None),
    ]


def test_codex_shows_the_plan_in_short_and_everything_in_the_overview() -> None:
    limits = {"spark": _SPARK, "codex": _CODEX_LIMITS}
    raw = {
        "rateLimits": _CODEX_LIMITS,
        "rateLimitsByLimitId": limits,
        "rateLimitResetCredits": {"availableCount": 2},
    }
    answer = _ready(codex_report(raw, 0.0))

    assert status(CODEX, answer, 0.0) == "codex 5h 41% · wk 39%"
    text = "\n".join(
        _plain(
            _overview(
                [_ready(None, "not signed in"), answer, _ready(None, "none")], 0.0
            )
        )
    )
    assert "not signed in" in text
    assert "Plan: plus" in text
    assert " 95% left" in text
    assert "Credits                   12.5" in text
    assert "Usage limit resets        2" in text


def test_an_answer_without_limits_is_an_error_and_not_zero() -> None:
    with pytest.raises(UsageError):
        claude_report({"rate_limits_available": False, "rate_limits": None}, 0.0)
    with pytest.raises(UsageError):
        codex_report({"rateLimits": None}, 0.0)


def test_old_numbers_say_so() -> None:
    answer = _ready(claude_report(_CLAUDE, 0.0), "no network")

    assert status(CLAUDE, answer, 720.0) == "claude 5h 38% · wk 62% (12m old)"
    assert status(CLAUDE, _ready(None, "x"), 0.0) == "claude usage unavailable"


def test_the_model_tells_whose_plan_pays() -> None:
    assert provider_of("claude-code/claude-opus-5-6") is CLAUDE
    assert provider_of("chatgpt/gpt-5") is CODEX
    assert provider_of("copilot/gpt-5") is COPILOT
    assert provider_of("anthropic/claude-opus-5-6") is None
    assert provider_of("mistral-large-4-0") is None


@pytest.mark.asyncio
async def test_a_report_is_shared_and_other_entries_stay(tmp_path: Path) -> None:
    file = tmp_path / "shared.json"
    codex = {"report": {"providerId": "openai-codex"}, "capturedAt": 1}
    file.write_text(json.dumps({"version": 1, "providers": {"openai-codex": codex}}))
    now = time.time()

    first = await Reports(file, tmp_path).get(_provider([_report(10, now)]))
    # Another Vibe, which would fail if it asked.
    second = await Reports(file, tmp_path).get(_provider([]))

    assert first.report == second.report
    assert json.loads(file.read_text())["providers"]["openai-codex"] == codex
    assert [path.name for path in tmp_path.iterdir()] == ["shared.json"]


@pytest.mark.asyncio
async def test_a_failure_keeps_the_last_report_and_waits(tmp_path: Path) -> None:
    now = time.time()
    old = _report(10, now - 1000)
    reports = Reports(tmp_path / "shared.json", tmp_path)
    provider = _provider([old, UsageError("offline"), _report(20, now)])

    await reports.get(provider)
    failed = await reports.get(provider)
    waiting = await reports.get(provider)
    forced = await reports.get(provider, force=True)

    assert (failed.report, failed.error) == (old, "offline")
    assert waiting == failed
    assert forced.error is None and forced.report != old


@pytest.mark.asyncio
async def test_a_refusal_that_pi_got_counts_also_when_forced(tmp_path: Path) -> None:
    file = tmp_path / "shared.json"
    failure = {"status": 429, "message": "slow down", "at": 0}
    failure["until"] = (time.time() + 100) * 1000
    file.write_text(
        json.dumps({"version": 1, "providers": {"anthropic": {"failure": failure}}})
    )

    answer = await Reports(file, tmp_path).get(_provider([]), force=True)

    assert answer.error == "slow down"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    ["", "[]", json.dumps({"version": 1, "providers": {"anthropic": _DAMAGED}})],
)
async def test_a_damaged_file_is_as_none(tmp_path: Path, content: str) -> None:
    file = tmp_path / "shared.json"
    file.write_text(content)

    answer = await Reports(file, tmp_path).get(_provider([_report(1, time.time())]))

    assert answer.error is None


@pytest.mark.asyncio
async def test_a_program_that_stays_is_stopped_after_its_answer(tmp_path: Path) -> None:
    script = 'read line; echo $$ > pid; echo notice; echo "$line"; sleep 60'

    answer = await _answer(
        "It",
        ["sh", "-c", script],
        [{"id": 1}],
        lambda event: event["id"] == 1,
        tmp_path,
        {},
    )

    assert answer == {"id": 1}
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)
    with pytest.raises(UsageError, match="without an answer"):
        await _answer(
            "It", ["true"], [], lambda event: True, tmp_path, {"PATH": "/bin:/usr/bin"}
        )


@pytest.mark.asyncio
async def test_the_status_follows_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(package, "_LOOK_S", 0.0)

    async def get(provider: Provider) -> Answer:
        return Answer(claude_report(_CLAUDE, 0.0), time.time(), None, time.time() + 300)

    shown: list[str | None] = []
    session: Any = SimpleNamespace(
        model="claude-code/x", shared={}, ui=SimpleNamespace(set_status=shown.append)
    )
    task = asyncio.create_task(package._keep_showing(session, SimpleNamespace(get=get)))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert shown[-1] == "claude 5h 38% · wk 62%"
    assert len(session.shared["usage"]) == 2

    session.model = "mistral-large-4-0"
    await asyncio.sleep(0.05)
    task.cancel()
    assert shown[-1] is None
    assert "usage" not in session.shared


# The same payloads as in the tests of pi-usage-vflo.
def test_copilot_shows_the_premium_requests_that_are_left() -> None:
    quota = {
        "entitlement": 300,
        "remaining": 123,
        "percent_remaining": 41,
        "overage_count": 2,
    }
    raw = {
        "copilot_plan": "individual_pro",
        "quota_reset_date_utc": "2026-09-01T00:00:00Z",
        "quota_snapshots": {"premium_interactions": quota},
    }
    report = copilot_report(raw, 0.0)
    answer = _ready(report)

    assert status(COPILOT, answer, 0.0) == "copilot premium 41%"
    [limit] = plan_limits(answer)
    assert (limit.window, limit.percent) == ("Premium requests", 59)
    [bucket] = report["buckets"]
    assert bucket["id"] == "github-copilot:premium-interactions"
    assert (bucket["remaining"], bucket["resetsAt"]) == (41, 1_788_220_800)
    assert [metric["value"] for metric in report["metrics"]] == [123, 300, 2]
    assert report["notes"] == ["Plan: individual_pro"]


def test_copilot_takes_the_quota_that_says_something() -> None:
    chat = {"percent_remaining": "72.5", "quota_reset_at": 1_788_220_800_000}
    limits = {"premium_interactions": {"entitlement": 300}, "chat": chat}
    report = copilot_report({"quota_snapshots": limits}, 0.0)
    unlimited = {"quota_snapshots": {"premium_interactions": {"unlimited": True}}}

    assert report["buckets"][0]["resetsAt"] == 1_788_220_800
    assert status(COPILOT, _ready(report), 0.0) == "copilot chat 72%"
    answer = _ready(copilot_report(unlimited, 0.0))
    assert status(COPILOT, answer, 0.0) == "copilot unlimited"
    with pytest.raises(UsageError):
        copilot_report({}, 0.0)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A GitHub that notes the questions and gives the answers of the test."""
    fake = SimpleNamespace(
        asked=[], answer=httpx2.Response(200, json={}), account={"refresh": "gh-secret"}
    )

    def answer(request: httpx2.Request) -> httpx2.Response:
        fake.asked.append(request)
        return fake.answer

    client = httpx2.AsyncClient
    monkeypatch.setattr(
        providers.httpx2,
        "AsyncClient",
        lambda **options: client(transport=httpx2.MockTransport(answer)),
    )
    monkeypatch.setattr(providers, "read_accounts", lambda: {"copilot": fake.account})
    return fake


@pytest.mark.asyncio
async def test_the_token_goes_to_the_github_of_the_account(
    tmp_path: Path, github: Any
) -> None:
    quota = {"premium_interactions": {"percent_remaining": 67}}
    github.answer = httpx2.Response(200, json={"quota_snapshots": quota})
    github.account |= {"access": "model-secret", "domain": None}
    await COPILOT.ask(tmp_path)
    github.account["domain"] = "company.ghe.com"
    await COPILOT.ask(tmp_path)

    assert [str(request.url) for request in github.asked] == [
        "https://api.github.com/copilot_internal/user",
        "https://api.company.ghe.com/copilot_internal/user",
    ]
    assert github.asked[0].headers["Authorization"] == "Bearer gh-secret"

    github.account.clear()
    with pytest.raises(UsageError, match="/login copilot"):
        await COPILOT.ask(tmp_path)
    assert len(github.asked) == 2


@pytest.mark.asyncio
async def test_a_refusal_of_github_is_shared_and_keeps_the_report(
    tmp_path: Path, github: Any
) -> None:
    file = tmp_path / "shared.json"
    old = {"report": {"buckets": [], "metrics": []}, "capturedAt": 1}
    file.write_text(json.dumps({"version": 1, "providers": {"github-copilot": old}}))
    github.answer = httpx2.Response(
        429, headers={"Retry-After": "900"}, text="gh-secret"
    )

    first = await Reports(file, tmp_path).get(COPILOT)
    second = await Reports(file, tmp_path).get(COPILOT, force=True)

    assert len(github.asked) == 1
    assert first.error == second.error == "GitHub asks to wait (HTTP 429)."
    assert 890 < second.next_at - time.time() <= 900
    saved = json.loads(file.read_text())["providers"]["github-copilot"]
    assert saved["report"] == old["report"]
    assert "gh-secret" not in file.read_text()
