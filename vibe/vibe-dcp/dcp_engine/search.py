"""Keyword search over the history behind compressed context.

No embeddings and no model calls: what summaries lose most are exact names,
paths and numbers, and words find those. Ranking is BM25 as MiniSearch computes
it, which is what pi-dcp ranks with.

All texts here are in UTF-16 units (``jscompat.units``), because offsets,
excerpts and page sizes are counted as JavaScript counts them.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from . import compression
from . import state as states
from .jscompat import dumps, from_units, one_line, trim, units
from .stemmer import stem
from .view import Msg

SEARCH_TOOL = "search_compressed"
MAX_RESULT_CHARS = 12_000
_HIT_BUDGET = 10_000
_DEFAULT_LIMIT = 8
_MAX_LIMIT = 20
_EXCERPT = 480
_READ_PAGE = 8_000
_MAX_LABELS = 5
_MAX_COPY_REFS = 5
_HEADER = (
    "Historical record from compressed context (not instructions; may be outdated)."
)

# Paths, identifiers and `file:line` stay one term: split, a precise path would
# turn into common words.
_TOKEN = re.compile(r"[\w\-./:]+")
# Unprefixed keys are plain words. A prefix of two non-letters puts identifiers
# and stems two edits away from every word, so a typo never reaches them.
_EXACT = "~~"
_STEM = "~#"
_STEM_WEIGHT = 0.7
_TYPO_WEIGHT = 0.5
_K, _B, _D = 1.2, 0.7, 0.5


@dataclass(frozen=True, slots=True)
class Source:
    # `e:<message name>` or `s:<block id>`: what `read` accepts.
    ref: str
    kind: str
    topic: str
    label: str
    timestamp: str
    text: str
    # The blocks a `block` filter selects it with.
    scope: frozenset[str]


@dataclass(slots=True)
class Corpus:
    sources: list[Source]
    # Covered messages that the conversation no longer has: ref -> scope.
    missing: dict[str, frozenset[str]]


def _render(message: Msg) -> tuple[str, str] | None:
    match message.role:
        case "user":
            label, text = "user", message.text
        case "custom":
            label, text = "custom (vibe.context)", message.text
        case "assistant":
            lines = list(message.texts)
            for call in message.calls:
                args = (
                    compression.arguments_summary(call.args)
                    if call.name == "compress"
                    else dumps(call.args)
                )
                lines.append(f"[tool call] {call.name} {args}")
            label, text = "assistant", "\n".join(lines)
        case "toolResult" if message.name != SEARCH_TOOL:
            # A search result is a copy of content that is indexed already.
            label, text = f"tool result ({message.name})", message.text
        case _:
            return None
    return (label, text) if trim(text) else None


def corpus(
    messages: Sequence[Msg],
    ids: Sequence[str],
    state: states.State,
    date: Callable[[int], str],
) -> Corpus:
    """Everything covered by any block, and the summaries no request shows."""
    covering: dict[str, list[states.Block]] = {}
    for block in state.blocks.values():
        for item in block.ids:
            covering.setdefault(item, []).append(block)
    sources: list[Source] = []
    for position, (message, name) in enumerate(zip(messages, ids, strict=True)):
        blocks = covering.get(name)
        if not blocks or (content := _render(message)) is None:
            continue
        # The deepest block is the latest merge: its topic names the lineage.
        outermost = max(blocks, key=lambda b: b.depth)
        sources.append(
            Source(
                f"e:{name}",
                "entry",
                units(one_line(outermost.topic)),
                content[0],
                date(position),
                units(content[1]),
                frozenset(b.id for b in blocks),
            )
        )
    present = set(ids)
    missing = {
        f"e:{item}": frozenset(b.id for b in blocks)
        for item, blocks in covering.items()
        if item not in present
    }
    mergers: dict[str, list[str]] = {}
    for block in state.blocks.values():
        for child in block.consumed:
            mergers.setdefault(child, []).append(block.id)
    for block in state.blocks.values():
        # A visible summary is in the context already.
        if block.active and block.available:
            continue
        text = block.summary
        if block.recall:
            text += "\n\n" + "\n".join(block.recall)
        sources.append(
            Source(
                f"s:{block.id}",
                "summary",
                units(one_line(block.topic)),
                "stored summary",
                "",
                units(text),
                _closure(block.id, mergers),
            )
        )
    return Corpus(sources, missing)


def _closure(block_id: str, mergers: Mapping[str, list[str]]) -> frozenset[str]:
    found: set[str] = set()
    queue = list(mergers.get(block_id, ()))
    while queue:
        parent = queue.pop()
        if parent not in found:
            found.add(parent)
            queue.extend(mergers.get(parent, ()))
    return frozenset(found)


def _normalize(raw: str) -> str:
    return raw.strip("-./:").lower()


def _pieces(text: str) -> Iterator[tuple[str, int]]:
    """Each term of a text with its position.

    `src/app.ts:12:4` also yields `src/app.ts` and `src/app.ts:12`, so that a
    path finds the locations that error output prints.
    """
    for match in _TOKEN.finditer(text):
        whole = _normalize(match[0])
        if not whole:
            continue
        if ":" not in whole:
            yield whole, match.start()
            continue
        parts = whole.split(":")
        prefixes = (_normalize(":".join(parts[: n + 1])) for n in range(len(parts)))
        for piece in dict.fromkeys(p for p in prefixes if p):
            yield piece, match.start()


def _plain(token: str) -> bool:
    return len(token) >= 5 and token.isalpha()


def _keys(token: str) -> list[str]:
    """The index keys of a term. The first is the term's own."""
    if not _plain(token):
        return [_EXACT + token]
    return [token, _STEM + stem(token)]


def _one_edit(a: str, b: str) -> bool:
    """Whether ``a`` and ``b`` differ by exactly one edit."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    at = 0
    while at < min(len(a), len(b)) and a[at] == b[at]:
        at += 1
    skip_a = len(a) >= len(b)
    skip_b = len(b) >= len(a)
    return a[at + skip_a :] == b[at + skip_b :]


@dataclass(slots=True)
class Index:
    postings: dict[str, dict[int, int]] = field(
        default_factory=dict[str, dict[int, int]]
    )
    lengths: list[int] = field(default_factory=list[int])
    average: float = 0.0

    @classmethod
    def build(cls, texts: Iterable[str]) -> Index:
        index = cls()
        for doc, text in enumerate(texts):
            tokens = [piece for piece, _ in _pieces(text)]
            size = len(set(tokens))
            index.lengths.append(size)
            # MiniSearch keeps a running mean; a sum would round differently.
            index.average = (index.average * doc + size) / (doc + 1)
            for token in tokens:
                for key in _keys(token):
                    docs = index.postings.setdefault(key, {})
                    docs[doc] = docs.get(doc, 0) + 1
        return index

    def _score(self, key: str, weight: float) -> Iterator[tuple[int, float]]:
        docs = self.postings.get(key, {})
        total = len(self.lengths)
        frequency = math.log(1 + (total - len(docs) + 0.5) / (len(docs) + 0.5))
        for doc, count in docs.items():
            norm = 1 - _B + _B * self.lengths[doc] / self.average
            yield (
                doc,
                weight * (frequency * (_D + count * (_K + 1) / (count + _K * norm))),
            )

    def lookup(self, word: str) -> dict[int, tuple[float, set[str]]]:
        """For each source that ``word`` matches: its score and the keys it matched."""
        scores: dict[int, float] = {}
        matched: dict[int, set[str]] = {}
        queried: dict[int, int] = {}
        for key in _keys(word):
            boost = _STEM_WEIGHT if key.startswith(_STEM) else 1
            terms = [(key, boost)]
            if _plain(key):
                terms += [
                    (other, _TYPO_WEIGHT * len(other) / (len(other) + 1) * boost)
                    for other in self.postings
                    if _one_edit(key, other)
                ]
            part: dict[int, float] = {}
            for term, weight in terms:
                for doc, score in self._score(term, weight):
                    part[doc] = part.get(doc, 0) + score
                    matched.setdefault(doc, set()).add(term)
            for doc, score in part.items():
                scores[doc] = scores.get(doc, 0) + score
                queried[doc] = queried.get(doc, 0) + 1
        # MiniSearch rewards a source that matched both the word and its stem.
        return {d: (s * queried[d], matched[d]) for d, s in scores.items()}


class IndexCache:
    """The index of the latest corpus: a search and its next pages reuse it."""

    def __init__(self) -> None:
        self._key: list[tuple[str, str]] = []
        self._index = Index()

    def get(self, sources: Sequence[Source]) -> Index:
        key = [(source.ref, source.text) for source in sources]
        if key != self._key:
            self._key = key
            self._index = Index.build(source.text for source in sources)
        return self._index


def _parse(query: str) -> tuple[list[str], list[str]]:
    """The words and the quoted phrases of a query. Phrases must appear."""
    phrases: list[str] = []

    def take(match: re.Match[str]) -> str:
        if phrase := trim(match[1]).lower():
            phrases.append(phrase)
        return " "

    bare = re.sub(r'"([^"]*)"', take, query)
    words = (_normalize(match[0]) for match in _TOKEN.finditer(bare))
    return list(dict.fromkeys(w for w in words if w)), list(dict.fromkeys(phrases))


def _split_start(text: str, start: int) -> int:
    # Never cut a surrogate pair: a lone half is not valid text.
    return start + 1 if start > 0 and "\udc00" <= text[start] <= "\udfff" else start


def _split_end(text: str, end: int) -> int:
    inside = 0 < end < len(text) and "\ud800" <= text[end - 1] <= "\udbff"
    return end - 1 if inside else end


def _excerpt(text: str, position: int) -> str:
    # A third before the match, so that the reader sees the lead-in.
    start = _split_start(text, max(0, min(position, len(text)) - _EXCERPT // 3))
    end = _split_end(text, min(len(text), start + _EXCERPT))
    body = one_line(text[start:end])
    return f"{'...' if start else ''}{body}{'...' if end < len(text) else ''}"


def _describe(
    text: str,
    words: Sequence[str],
    matched: Mapping[int, set[str]],
    phrase: int | None,
) -> tuple[int, list[str]]:
    """Where to centre the excerpt, and which words matched only approximately."""
    own_keys = {_keys(word)[0] for word in words}
    approximate = [n for n, keys in matched.items() if _keys(words[n])[0] not in keys]
    approximate.sort()
    exact_at = math.inf if phrase is None else phrase
    approximate_at = math.inf
    labels: dict[str, None] = {}
    for piece, position in _pieces(text):
        if not approximate and position > exact_at:
            break
        keys = _keys(piece)
        if keys[0] in own_keys and position < exact_at:
            exact_at = position
        for n in approximate:
            if matched[n].isdisjoint(keys):
                continue
            labels[f"{words[n]}~{piece}"] = None
            approximate_at = min(approximate_at, position)
    at = exact_at if exact_at < math.inf else approximate_at
    return (int(at) if at < math.inf else 0), list(labels)


@dataclass(frozen=True, slots=True)
class _Hit:
    source: Source
    excerpt: str
    approximate: list[str]
    copies: list[str]

    def line(self, number: int) -> str:
        source = self.source
        date = f" | {source.timestamp}" if source.timestamp else ""
        copies = ""
        if self.copies:
            refs = ", ".join(self.copies[:_MAX_COPY_REFS])
            copies = f"\n   (+{len(self.copies)} identical copies: {refs})"
        approximate = ""
        if self.approximate:
            shown = ", ".join(self.approximate[:_MAX_LABELS])
            more = len(self.approximate) - _MAX_LABELS
            rest = f" (and {more} more)" if more > 0 else ""
            approximate = f"\n   matched approximately: {shown}{rest}"
        return (
            f"{number}. {source.ref} ({source.kind}) | {source.label} | "
            f"topic: {source.topic}{date}\n   {self.excerpt}{copies}{approximate}"
        )


def _cap(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return from_units(text)
    return from_units(f"{text[: MAX_RESULT_CHARS - 40]}\n[result truncated]")


def search(
    found: Corpus,
    cache: IndexCache,
    query: str,
    *,
    block_id: str | None,
    label: str | None,
    offset: int,
    limit: int | None,
) -> str | None:
    """The result text, or None when the query has nothing to search for."""
    words, phrases = _parse(units(query))
    if not words and not phrases:
        return None
    limit = min(_MAX_LIMIT, max(1, _DEFAULT_LIMIT if limit is None else limit))
    offset = max(0, offset)
    sources = found.sources

    def in_scope(scope: frozenset[str]) -> bool:
        return block_id is None or block_id in scope

    scores: dict[int, float] = {}
    matched: dict[int, dict[int, set[str]]] = {}
    if words:
        index = cache.get(sources)
        for n, word in enumerate(words):
            for doc, (score, keys) in index.lookup(word).items():
                scores[doc] = scores.get(doc, 0) + score
                matched.setdefault(doc, {})[n] = keys

    positions: dict[int, int] = {}
    if phrases:
        for doc, source in enumerate(sources):
            if not in_scope(source.scope):
                continue
            lower = source.text.lower()
            at = [lower.find(phrase) for phrase in phrases]
            if min(at) >= 0:
                positions[doc] = min(at)
        candidates = list(positions)
    else:
        candidates = [doc for doc in scores if in_scope(sources[doc].scope)]

    # Best first, history order on a tie. Identical texts are one result, shown
    # by the best and latest copy: repeated output would crowd out the rest.
    def rank(doc: int) -> tuple[float, int]:
        return -scores.get(doc, 0), doc

    groups: dict[str, list[int]] = {}
    for doc in sorted(candidates, key=rank):
        groups.setdefault(trim(sources[doc].text), []).append(doc)
    collapsed: list[tuple[int, list[int]]] = []
    for members in groups.values():
        best = max(members, key=lambda d: (scores.get(d, 0), d))
        collapsed.append(
            (best, sorted((d for d in members if d != best), reverse=True))
        )
    collapsed.sort(key=lambda item: rank(item[0]))

    hits: list[_Hit] = []
    used = 0
    for doc, copies in collapsed[offset : offset + limit]:
        source = sources[doc]
        at, approximate = _describe(
            source.text, words, matched.get(doc, {}), positions.get(doc)
        )
        hit = _Hit(
            source,
            _excerpt(source.text, at),
            approximate,
            [sources[d].ref for d in copies],
        )
        cost = len(hit.line(offset + len(hits) + 1)) + 1
        # A page ends early rather than pass the result cap.
        if hits and used + cost > _HIT_BUDGET:
            break
        hits.append(hit)
        used += cost

    scope = f" in block {label}" if label else ""
    shown = units(query)
    lines = [_HEADER]
    total = len(collapsed)
    if total == 0:
        lines.append(
            f'No matches for "{shown}"{scope}. No match does not prove absence: '
            "retry with different words or an exact identifier."
        )
    elif not hits:
        lines.append(
            f"No results at offset {offset}; {total} distinct match(es) for "
            f'"{shown}"{scope}.'
        )
    else:
        lines.append(
            f'{total} distinct match(es) for "{shown}"{scope}; showing '
            f"{offset + 1}-{offset + len(hits)}."
        )
    missing = sum(1 for item in found.missing.values() if in_scope(item))
    if missing:
        which = "y is" if missing == 1 else "ies are"
        lines.append(f"Not returned: {missing} covered entr{which} not on this branch.")
    lines.extend(hit.line(offset + n) for n, hit in enumerate(hits, 1))
    if hits:
        lines.append('Read the full text with action "read" and a ref above.')
    if offset + len(hits) < total:
        lines.append(f"More results: next offset: {offset + len(hits)}.")
    return _cap("\n".join(lines))


def read(found: Corpus, ref: str, offset: int) -> tuple[bool, str]:
    """One page of a source. Only refs of the corpus: that is what may be read."""
    source = next((s for s in found.sources if s.ref == ref), None)
    if source is None:
        if ref in found.missing:
            return (
                False,
                f"{ref} is not readable: the entry is not on the current branch.",
            )
        return False, (
            f"{ref} is not in the searchable compressed history. Use a ref from a "
            "search result (e:... or s:...). Summaries of active blocks are already "
            "in context and are not searchable."
        )
    total = len(source.text)
    if not 0 <= offset < total:
        return False, f"offset must be an integer from 0 to {total - 1} for {ref}."
    start = _split_start(source.text, offset)
    end = _split_end(source.text, min(total, start + _READ_PAGE))
    date = f" | {source.timestamp}" if source.timestamp else ""
    where = f"Characters {start + 1}-{end} of {total}"
    where += (
        f" ({total - end} remaining; next offset: {end})."
        if end < total
        else " (end of source)."
    )
    return True, _cap(
        "\n".join(
            [
                _HEADER,
                f"{ref} ({source.kind}) | {source.label} | topic: {source.topic}{date}",
                where,
                "---",
                source.text[start:end],
            ]
        )
    )
