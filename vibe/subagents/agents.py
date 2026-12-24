"""The kinds of subagents: two built in, the user's Markdown files, a project's."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True, slots=True)
class Agent:
    name: str
    description: str
    instructions: str
    # None: the parent's model, and what thinking that model is set to.
    model: str | None = None
    thinking: str | None = None
    # Whether it may start subagents of its own.
    subagents: bool = False
    # Names or patterns, such as `web_*`. None: every tool.
    tools: tuple[str, ...] | None = None
    disabled_tools: tuple[str, ...] = ()


_BUILT_IN = (
    Agent(
        name="explore",
        description="Fast read-only codebase reconnaissance",
        instructions="""You are an exploration agent. Your job is to quickly scan and understand codebases.

Rules:
- Do NOT edit any files
- Do NOT run destructive commands
- Be concise in your findings
- Report paths, patterns, and key observations
- If you find what you're looking for, stop immediately""",
        tools=(
            *("read_file", "grep", "bash", "skill", "todo", "web_*"),
            "unified_harness_scratchpad",
            # What keeps its own context small, when that extension is there.
            *("compact_context", "dcp__*"),
        ),
    ),
    Agent(
        name="build",
        description="General-purpose agent with coding capabilities",
        instructions="""You are a build agent. Your job is to implement code changes.

Rules:
- Make targeted, precise edits
- Follow existing code patterns and conventions
- Test your changes when possible
- Be thorough but efficient
- Report what you changed and why""",
        subagents=True,
    ),
)


def project_folder(cwd: Path) -> Path | None:
    """The project folder whose ``.vibe/agents`` holds agents for ``cwd``.

    The closest one, up to the user's home: what is there is Vibe's own.
    """
    for folder in (cwd, *cwd.parents):
        if folder == Path.home():
            return None
        if any((folder / ".vibe/agents").glob("*.md")):
            return folder
    return None


def load_agents(*folders: Path) -> tuple[dict[str, Agent], list[str]]:
    """All agents by name, and what is wrong with the files left out.

    A file takes the place of a built-in agent of that name, and a later folder
    that of an earlier one.
    """
    agents = {agent.name: agent for agent in _BUILT_IN}
    problems: list[str] = []
    for path in [path for folder in folders for path in sorted(folder.glob("*.md"))]:
        try:
            agent = _parse(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as error:
            problems.append(f"subagents: {path.name} is left out: {error}")
        else:
            agents[agent.name] = agent
    return agents, problems


def _parse(text: str) -> Agent:
    opening, separator, rest = text.partition("---\n")
    header, closing, body = rest.partition("\n---")
    if opening.strip() or not separator or not closing:
        raise ValueError("it does not start with settings between two lines of ---")
    settings = yaml.safe_load(header)
    if not isinstance(settings, dict):
        raise ValueError("its settings are not a list of names and values")
    # A setting that is ignored in silence could be the one that forbids something.
    known = {"name", "description", "model", "thinking", "subagents"}
    known |= {"tools", "disabled_tools"}
    if unknown := settings.keys() - known:
        raise ValueError(f"unknown setting {', '.join(sorted(map(str, unknown)))}")
    subagents = settings.get("subagents", False)
    if not isinstance(subagents, bool):
        raise ValueError("subagents must be true or false")
    return Agent(
        name=_text(settings, "name", required=True) or "",
        description=_text(settings, "description", required=True) or "",
        # The closing line may hold more dashes.
        instructions=body.lstrip("-").strip(),
        model=_text(settings, "model"),
        thinking=_text(settings, "thinking"),
        subagents=subagents,
        tools=_names(settings, "tools"),
        disabled_tools=_names(settings, "disabled_tools") or (),
    )


def _names(settings: dict[str, Any], name: str) -> tuple[str, ...] | None:
    value = settings.get(name)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(each, str) for each in value):
        raise ValueError(f"{name} must be a list of names")
    return tuple(value)


def _text(settings: dict[str, Any], name: str, *, required: bool = False) -> str | None:
    value = settings.get(name)
    # YAML reads `thinking: off` as false.
    if value is False and name == "thinking":
        return "off"
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a text")
    return value.strip()
