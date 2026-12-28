"""How a question to the advisor looks in the transcript."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from vibe.extensions import Card, CardRow, Line, Markdown, Reply, Span

# Of the advice, until a click shows all of it.
_SHORT = 1_200


@dataclass(slots=True)
class Consultation:
    """One question, from its start to its end."""

    question: str
    draft: str
    # Which of the session's, such as ``2/5``.
    number: str
    model: str = ""
    thinking: str = ""
    # Why the first model did not answer.
    failed: list[str] = field(default_factory=list)
    text: str = ""
    reply: Reply | None = None
    started_at: float = field(default_factory=time.monotonic)

    def card(self) -> Card:
        title = [Span("[advisor]", "bold accent"), f" {self.model}"]
        if self.thinking:
            title.append(Span(f" · {self.thinking}", "muted"))
        asked: list[CardRow] = []
        for name, text in (("Question", self.question), ("Draft", self.draft)):
            if text:
                asked += [Line(Span(name, "bold muted")), Markdown(text), ""]
        problems: list[CardRow] = [
            Line(Span(f"✗ {' '.join(problem.split())}", "warning"))
            for problem in self.failed
        ]
        facts = Line(Span(self._facts(), "muted"))
        short = self.text
        if len(short) > _SHORT:
            # The end while it is written, then the beginning.
            short = f"{short[:_SHORT]}…" if self.reply else f"…{short[-_SHORT:]}"
        rows = [*problems, *([Markdown(short), ""] if short else []), facts]
        full = [*asked, *problems, *([Markdown(self.text), ""] if self.text else [])]
        return Card(title, rows, [*full, facts], background="surface")

    def _facts(self) -> str:
        parts = [f"call {self.number}"]
        if self.reply is None:
            return f"{parts[0]} · {'writing' if self.text else 'thinking'}"
        seconds = int(time.monotonic() - self.started_at)
        sent, got = self.reply.input_tokens, self.reply.output_tokens
        parts += [
            f"↑{_tokens(sent)} ↓{_tokens(got)}",
            f"{seconds // 60}:{seconds % 60:02}",
        ]
        return " · ".join(parts)


def _tokens(count: int) -> str:
    return str(count) if count < 1_000 else f"{count / 1_000:.1f}k"
