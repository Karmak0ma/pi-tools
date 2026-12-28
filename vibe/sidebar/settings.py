"""What the user chose for the sidebar."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, get_args

type Section = Literal[
    "model", "context", "limits", "usage", "todos", "subagents", "diff"
]

# Those of ``pi/sidebar-vflo``. What a palette leaves out has Vibe's own color.
# ``input``, ``output`` and ``cache`` are not colors of Vibe, so every palette has them.
PALETTES: Mapping[str, Mapping[str, str]] = {
    # Vibe gives extensions no purple of its theme: this is that of monokai.
    "theme": {"input": "accent", "output": "#BB97EE", "cache": "success"},
    "monokai": {
        "muted": "#7E8294",
        "accent": "#6DCAE8",
        "success": "#9ED06C",
        "warning": "#EDC763",
        "error": "#FB617E",
        "input": "#77D5F0",
        "output": "#BB97EE",
        "cache": "#9ED06C",
    },
    "catppuccin": {
        "muted": "#afafd7",
        "accent": "#d7afff",
        "success": "#afd7af",
        "warning": "#ffd75f",
        "error": "#ff8787",
        "input": "#87d7ff",
        "output": "#d787d7",
        "cache": "#afd7d7",
    },
    "dracula": {
        "muted": "#afafd7",
        "accent": "#af87ff",
        "success": "#5fff87",
        "warning": "#ffff87",
        "error": "#ff5f5f",
        "input": "#87d7ff",
        "output": "#ff87d7",
        "cache": "#af87ff",
    },
}


class Settings:
    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            saved = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        self.visible = saved.get("visible") is not False
        hidden = saved.get("hidden")
        known = get_args(Section.__value__)
        self.hidden: set[str] = {
            name for name in known if isinstance(hidden, list) and name in hidden
        }
        colors = saved.get("colors")
        self.colors: str = colors if colors in PALETTES else "theme"

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        saved = {
            "visible": self.visible,
            "hidden": sorted(self.hidden),
            "colors": self.colors,
        }
        self._path.write_text(json.dumps(saved, indent=2) + "\n", "utf-8")
