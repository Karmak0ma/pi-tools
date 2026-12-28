"""How DCP's tool calls look in the transcript.

Drawn from ``dcp_engine``'s numbers, after pi-dcp's receipt in its style "full". What
the model reads of a call is not touched by any of this.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from vibe.extensions import Card, CardRow, Line, Markdown, Span, bar

from .dcp_engine import Receipt

_BAR, _WIDE_BAR = 24, 40
_MAX_RANGES = 3
_LABELED_RUNS = 3
_SPARKS = "▁▂▃▄▅▆▇█"
# The theme's own colors are taken: by how full the context is, and by the savings.
_SUMMARY = "#3fa7c4"
_LABEL = Span("[dcp]", "bold accent")


def searching(arguments: Mapping[str, Any]) -> Card:
    if arguments.get("action") == "read":
        what = f"Read {arguments.get('source')}"
    else:
        what = f"Search “{_line(arguments.get('query'))}”"
    return Card([_LABEL, " ", what], background="surface")


def compressing(arguments: Mapping[str, Any], receipt: Receipt | None = None) -> Card:
    """The card of a call that runs, or with its receipt of one that worked."""
    ranges = _ranges(arguments)
    title = [_LABEL, " Compress context"]
    rows: list[CardRow] = []
    if len(ranges) == 1:
        title += ["  ", *_range(ranges[0], arguments)]
    else:
        title.append(Span(f" · {len(ranges)} ranges", "muted"))
        rows += [Line(["  ", *_range(r, arguments)]) for r in ranges[:_MAX_RANGES]]
        if more := len(ranges) - _MAX_RANGES:
            rows += [Line(Span(f"  … {more} more", "muted"))] if more > 0 else []
    expanded: list[CardRow] = []
    for each in ranges:
        if len(ranges) > 1:
            expanded += ["", Line(_range(each, arguments, "bold"))]
        expanded += ["", Markdown(str(each.get("summary") or "").strip())]
        cues = each.get("recall")
        if isinstance(cues, list) and cues:
            expanded += ["", Line(Span("Recall", "bold muted"))]
            expanded += [Line(Span(f"› {_line(cue)}", "muted")) for cue in cues]
    if receipt is not None:
        rows.append(_short(receipt))
        expanded += ["", *_long(receipt)]
    return Card(title, rows, expanded, background="surface")


def _ranges(arguments: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    content = arguments.get("content")
    items = content if isinstance(content, list) else []
    return [item for item in items if isinstance(item, Mapping)]


def _range(
    item: Mapping[str, Any], arguments: Mapping[str, Any], style: str = ""
) -> list[str | Span]:
    topic = item.get("topic") or arguments.get("topic") or "Compressed context"
    ids = f"{item.get('startId')} → {item.get('endId')}"
    return [Span(ids, "accent"), "  ", Span(_line(topic), style)]


def _short(receipt: Receipt) -> Line:
    done = Span("✓ ", "success")
    if not receipt.used_before or not receipt.window:
        saved = Span(f"{_tokens(receipt.saved)} tokens", "bold success")
        return Line([done, saved, Span(" saved", "muted")])
    left = _left(receipt)
    summaries = sum(kind == "summary" for kind, _ in receipt.parts)
    noun = "summary" if summaries == 1 else "summaries"
    return Line(
        [
            done,
            *_layout(receipt, _BAR),
            "  ",
            Span(_percent(left, receipt.window), _fullness(left, receipt.window)),
            Span(f" used · {summaries} {noun}  ", "muted"),
            Span(f"+{_percent(receipt.saved, receipt.window)}", "bold success"),
        ]
    )


def _long(receipt: Receipt) -> list[CardRow]:
    rows: list[CardRow] = [
        Line(Span(f"◆ CONTEXT COMPRESSED · #{receipt.number}", "bold success")),
        "",
    ]
    if receipt.used_before and receipt.window:
        left = _left(receipt)
        full = _fullness(left, receipt.window)
        window = Span(f"  {_tokens(receipt.window)}", "muted")
        rows.append(Line([_name("context"), *_layout(receipt, _WIDE_BAR), window]))
        sums = {
            kind: sum(tokens for each, tokens in receipt.parts if each == kind)
            for kind in ("system", "history", "summary")
        }
        count = sum(kind == "summary" for kind, _ in receipt.parts)
        legend = [
            *_legend("muted", "system", sums["system"]),
            *_legend(full, "history", sums["history"]),
            *_legend(_SUMMARY, f"summaries ({count})", sums["summary"]),
            *_legend("success", "saved", receipt.saved),
        ]
        rows.append(Line([_name(""), *legend]))
        rows.append(
            Line(
                [
                    _name(""),
                    Span(_percent(left, receipt.window), f"bold {full}"),
                    Span(" used · ", "muted"),
                    Span(f"+{_percent(receipt.saved, receipt.window)}", "bold success"),
                    Span(" regained by this call", "muted"),
                ]
            )
        )
        rows.append("")
    if len(receipt.history) > 1:
        rows += [Line([_name("history"), *_sparks(receipt)]), ""]
    rows += [
        _table("this call", receipt.saved, f"{receipt.tools} tools", receipt.messages),
        Line(
            [
                _name("session"),
                Span(f"{receipt.session_saved:>9,}", "bold"),
                Span(f" tokens   compression {receipt.number}", "muted"),
            ]
        ),
    ]
    return rows


def _table(name: str, tokens: int, tools: str, messages: int) -> Line:
    rest = Span(f" tokens   {tools}   {messages} messages", "muted")
    return Line([_name(name), Span(f"{tokens:>9,}", "bold"), rest])


def _layout(receipt: Receipt, width: int) -> list[Span]:
    """What fills the context: system, history and summaries, then what came free."""
    window = receipt.window
    full = _fullness(_left(receipt), window)
    styles = {"system": "muted", "history": full, "summary": _SUMMARY}
    parts = receipt.parts or (("history", _left(receipt)),)
    # A sliver of each of many summaries would fill the bar: as many as fit well.
    if len(parts) > width // 2:
        sums = {kind: 0 for kind, _ in parts}
        for kind, tokens in parts:
            sums[kind] += tokens
        parts = tuple(sums.items())
    drawn = [(tokens / window, styles[kind]) for kind, tokens in parts]
    return bar([*drawn, (receipt.saved / window, "success")], width)


def _sparks(receipt: Receipt) -> Sequence[str | Span]:
    runs = receipt.history
    highest = max(*runs, 1)
    last = len(runs) - 1
    sparks = [
        Span(
            _SPARKS[max(0, min(7, round(saved / highest * 7)))],
            "success" if index == last else "accent",
        )
        for index, saved in enumerate(runs)
    ]
    first = max(0, len(runs) - _LABELED_RUNS)
    labels = [
        f"#{receipt.number - last + index} {_tokens(runs[index])}"
        for index in range(first, len(runs))
    ]
    return [*sparks, Span(f"  {' · '.join(labels)}", "muted")]


def _legend(style: str, name: str, tokens: int) -> list[str | Span]:
    amount = Span(f"{_tokens(tokens)}  ", "bold")
    return [Span("■", style), Span(f" {name} ", "muted"), amount]


def _name(text: str) -> Span:
    return Span(f"{text:<11}", "muted")


def _left(receipt: Receipt) -> int:
    return max(0, (receipt.used_before or 0) - receipt.saved)


def _fullness(tokens: int, window: int) -> str:
    """The colors of the sidebar's context meter."""
    percent = tokens / window * 100
    return "error" if percent > 60 else "warning" if percent > 40 else "accent"


def _percent(tokens: int, window: int) -> str:
    return f"{tokens / window * 100:.1f}%"


def _tokens(count: int) -> str:
    if count < 1_000:
        return str(count)
    if count < 100_000:
        return f"{count / 1_000:.1f}k"
    return f"{count / 1_000:.0f}k" if count < 1_000_000 else f"{count / 1e6:.1f}M"


def _line(text: object) -> str:
    return " ".join(str(text or "").split())
