"""The few places where JavaScript and Python give different results.

The rules were written for JavaScript strings. Sizes, limits, page offsets and
token estimates must come out the same here, or a range that pi-dcp accepts
would be refused, and a search page would be cut at another place.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any, cast

# The characters String.prototype.trim removes. str.strip differs from it for
# U+FEFF and for the information separators U+001C to U+001F.
JS_SPACE = (
    "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)

_ASTRAL = re.compile("[\U00010000-\U0010ffff]")


def trim(text: str) -> str:
    return text.strip(JS_SPACE)


def one_line(text: str) -> str:
    """``text.replace(/\\s+/g, " ").trim()``."""
    return trim(re.sub(f"[{JS_SPACE}]+", " ", text))


def units(text: str) -> str:
    """``text`` with one character for each UTF-16 code unit.

    Lengths and slices of the result are the lengths and slices JavaScript sees.
    """
    if text.isascii():
        return text

    def pair(match: re.Match[str]) -> str:
        code = ord(match[0]) - 0x10000
        return chr(0xD800 + (code >> 10)) + chr(0xDC00 + (code & 0x3FF))

    return _ASTRAL.sub(pair, text)


def from_units(text: str) -> str:
    """The reverse of :func:`units`."""
    if text.isascii():
        return text
    return text.encode("utf-16-le", "surrogatepass").decode(
        "utf-16-le", "surrogatepass"
    )


def length(text: str) -> int:
    """``text.length``."""
    return len(units(text))


def text_tokens(text: str) -> int:
    """pi-dcp's one estimate for text: UTF-8 bytes over four, and never zero."""
    return max(1, math.ceil(len(text.encode("utf-8", "surrogatepass")) / 4))


def _number(value: float) -> str:
    if not math.isfinite(value):
        return "null"
    if value == int(value) and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    # Python pads exponents to two digits, JavaScript does not.
    return re.sub(r"e([+-])0+", r"e\1", text)


def _index_key(key: str) -> bool:
    return key.isascii() and key.isdigit() and str(int(key)) == key


def dumps(value: object, *, sort_keys: bool = False) -> str:
    """``JSON.stringify``, or pi-dcp's canonical JSON with ``sort_keys``."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, Mapping):
        items = cast("Mapping[str, Any]", value)
        keys = list(items)
        if sort_keys:
            keys.sort()
        else:
            # JavaScript lists keys that look like array indexes first.
            keys = sorted((k for k in keys if _index_key(k)), key=int) + [
                k for k in keys if not _index_key(k)
            ]
        body = ",".join(
            f"{json.dumps(k, ensure_ascii=False)}:"
            f"{dumps(items[k], sort_keys=sort_keys)}"
            for k in keys
        )
        return "{" + body + "}"
    sequence = cast("list[object]", value)
    return "[" + ",".join(dumps(item, sort_keys=sort_keys) for item in sequence) + "]"
