"""What the user chose for the advisor."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Self


@dataclass(slots=True)
class Settings:
    enabled: bool = True
    # Aliases as in ``/model``, and thinking levels. None is the model's own level.
    model: str | None = None
    thinking: str | None = None
    fallback: str | None = None
    fallback_thinking: str | None = None
    # Of the conversation, that the advisor reads. 0 is all of it.
    max_chars: int = 25_000
    # In one session, until Vibe ends. 0 is no limit.
    max_calls: int = 5

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read anew for each use: another Vibe may have changed them."""
        try:
            saved = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return cls()
        settings = cls()
        if not isinstance(saved, dict):
            return settings
        for field in fields(cls):
            value, default = saved.get(field.name), getattr(settings, field.name)
            if isinstance(default, bool):
                valid = isinstance(value, bool)
            elif isinstance(default, int):
                valid = type(value) is int and value >= 0
            else:
                valid = isinstance(value, str) and bool(value)
            if valid:
                setattr(settings, field.name, value)
        return settings

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Another Vibe must never read half a file.
        new = path.with_name(f".{path.name}.{os.getpid()}")
        new.write_text(json.dumps(asdict(self), indent=2) + "\n", "utf-8")
        new.replace(path)
