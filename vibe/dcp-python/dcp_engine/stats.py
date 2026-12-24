"""Savings: the totals of a session, the ledger over all sessions, and their text.

Savings belong to operations, not to requests: a block that is sent a hundred
times was still saved once.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

# old-error-input has no producer. Its row stays so that the report is pi-dcp's.
SOURCES = {
    "compression": "Range compression",
    "deduplication": "Duplicate outputs",
    "sweep": "Swept outputs",
    "old-error-input": "Old error inputs",
    "question-input": "Question inputs",
}
# source -> [events, tokens]
type Totals = dict[str, list[int]]


def empty() -> Totals:
    return {source: [0, 0] for source in SOURCES}


def add(totals: Totals, savings: Mapping[str, Sequence[int]]) -> None:
    for source, (events, tokens) in savings.items():
        totals[source][0] += events
        totals[source][1] += tokens


def savings_of(operation: Mapping[str, Any]) -> Totals:
    """What one stored operation saved."""
    totals = empty()
    if operation["type"] == "compression.created":
        for block in operation["blocks"]:
            saved = block["estimatedSavingsTokens"] - block["creditedPruneTokens"]
            add(totals, {"compression": (1, max(0, saved))})
    elif operation["type"] == "tools.pruned":
        sources = {"dedup-output": "deduplication", "sweep-output": "sweep"}
        for decision in operation["decisions"]:
            # No tokens: it switches on an output an earlier decision counted.
            if decision["estimatedTokens"] > 0:
                kind: str = decision["kind"]
                source = sources.get(kind, kind)
                add(totals, {source: (1, decision["estimatedTokens"])})
    return totals


class Ledger:
    """The append-only file of savings, which sessions share."""

    def __init__(self, path: Path | None) -> None:
        self._path = path

    def read(self) -> tuple[Totals, set[str]]:
        totals, seen = empty(), set[str]()
        if self._path is None:
            return totals, seen
        try:
            text = self._path.read_text("utf-8", "replace")
        except OSError:
            return totals, seen
        for line in text.splitlines():
            try:
                record = json.loads(line)
                operation = cast("str", record["operationId"])
                savings = {
                    source: (bucket["events"], bucket["tokens"])
                    for source, bucket in record["savings"].items()
                    if source in SOURCES
                }
                if operation not in seen:
                    add(totals, savings)
                    seen.add(operation)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return totals, seen

    def record(
        self,
        operation_id: str,
        session_id: str,
        at: float,
        operation: Mapping[str, Any],
    ) -> None:
        """Statistics never make an operation fail."""
        savings = {
            source: {"events": events, "tokens": tokens}
            for source, (events, tokens) in savings_of(operation).items()
            if events
        }
        if self._path is None or not savings:
            return
        record = {
            "schema": 1,
            "operationId": operation_id,
            "sessionId": session_id,
            "createdAt": int(at * 1000),
            "savings": savings,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(handle, (json.dumps(record) + "\n").encode())
            finally:
                os.close(handle)
        except OSError:
            pass


def _table(totals: Totals) -> list[str]:
    divider = f"{'─' * 28}  {'─' * 8}  {'─' * 16}"

    def row(name: str, events: int, tokens: int) -> str:
        return f"{name:<28}  {f'{events:,}':>8}  {f'{tokens:,}':>16}"

    return [
        f"{'Source':<28}  {'Events':>8}  {'Tokens saved':>16}",
        divider,
        *(row(label, *totals[source]) for source, label in SOURCES.items()),
        divider,
        row(
            "Total",
            sum(bucket[0] for bucket in totals.values()),
            sum(bucket[1] for bucket in totals.values()),
        ),
    ]


def report(session: Totals, total: Totals) -> str:
    return "\n".join(
        [
            "pi-dcp savings (current session)",
            *_table(session),
            "",
            "all sessions",
            *_table(total),
        ]
    )
