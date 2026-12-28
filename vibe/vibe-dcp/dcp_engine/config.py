"""Settings: the names and defaults of pi-dcp, and the checks on a change.

pi-dcp keeps settings as nested JSON. They are held flat here, with one row for
each setting, so that loading, listing and ``/dcp set`` share one definition.
Settings that only steer Pi's terminal UI are not here; see the README.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, cast

type Limit = int | str


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = True
    disabled_models: tuple[str, ...] = ()
    commands_enabled: bool = True
    command_protected_tools: tuple[str, ...] = ("compress", "write", "edit", "todo")
    min_context_percent: int = 35
    max_context_percent: int = 70
    critical_context_percent: int = 90
    turns_between_nudges: int = 5
    turn_nudge_frequency: int = 5
    iteration_nudge_threshold: int = 15
    min_potential_savings_tokens: int = 32000
    # Of the current context. Decides the mid-task (iteration) nudge.
    min_potential_savings_percent: int = 40
    permission: str = "allow"
    protect_user_messages: bool = False
    protected_tools: tuple[str, ...] = ("todo",)
    max_context_limit: Limit = 100000
    min_context_limit: Limit = 50000
    model_max_limits: Mapping[str, Limit] = field(default_factory=dict[str, "Limit"])
    model_min_limits: Mapping[str, Limit] = field(default_factory=dict[str, "Limit"])
    manual_mode_enabled: bool = False
    automatic_strategies: bool = True
    turn_protection_enabled: bool = False
    turn_protection_turns: int = 4
    prune_notification: str = "detailed"
    protected_file_patterns: tuple[str, ...] = ()
    deduplication_enabled: bool = True
    deduplication_protected_tools: tuple[str, ...] = ()
    summary_max_chars: int = 100000


class SettingsError(ValueError):
    pass


type Check = Callable[[object, str], Any]


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f"{name} must be boolean")
    return value


def _integer(value: object) -> int | None:
    # JSON has one number type: 5.0 is an integer.
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value) if float(value).is_integer() else None


def _positive(value: object, name: str) -> int:
    number = _integer(value)
    if number is None or number < 1:
        raise SettingsError(f"{name} must be a positive integer")
    return number


def _percentage(value: object, name: str) -> int:
    number = _integer(value)
    if number is None or not 1 <= number <= 100:
        raise SettingsError(f"{name} must be an integer from 1 to 100")
    return number


def _strings(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        raise SettingsError(f"{name} must be a string array")
    items = cast("list[object]", value)
    if not all(isinstance(item, str) for item in items):
        raise SettingsError(f"{name} must be a string array")
    return tuple(cast("list[str]", items))


def _models(value: object, name: str) -> tuple[str, ...]:
    models = _strings(value, name)
    if any(not re.fullmatch(r"[^/\s]+/\S+", model) for model in models):
        raise SettingsError("disabledModels entries must use provider/model-id")
    return tuple(dict.fromkeys(models))


def _choice(*values: str) -> Check:
    def check(value: object, name: str) -> str:
        if not isinstance(value, str) or value not in values:
            raise SettingsError(f"{name} has an invalid value")
        return value

    return check


def _limit(value: object, name: str) -> Limit:
    number = _integer(value)
    if number is not None and number > 0:
        return number
    if (
        isinstance(value, str)
        and re.fullmatch(r"[0-9]+%", value)
        and 1 <= int(value[:-1]) <= 100
    ):
        return value
    raise SettingsError(f"{name} must be a positive integer or percentage")


def _limits(value: object, name: str) -> dict[str, Limit]:
    if not isinstance(value, Mapping):
        raise SettingsError(f"{name} must be an object")
    items = cast("Mapping[str, object]", value)
    return {key: _limit(item, f"{name}.{key}") for key, item in items.items()}


@dataclass(frozen=True, slots=True)
class Setting:
    name: str
    attribute: str
    check: Check
    # Shown by /dcp and changeable by /dcp set: the settings of pi-dcp's menu.
    listed: bool = True


# The order is the order /dcp lists them in.
SETTINGS: tuple[Setting, ...] = (
    Setting("enabled", "enabled", _boolean),
    Setting("commands.enabled", "commands_enabled", _boolean),
    Setting("nudge.minContextPercent", "min_context_percent", _percentage),
    Setting("nudge.maxContextPercent", "max_context_percent", _percentage),
    Setting("nudge.criticalContextPercent", "critical_context_percent", _percentage),
    Setting("nudge.turnsBetweenNudges", "turns_between_nudges", _positive),
    Setting("nudge.turnNudgeFrequency", "turn_nudge_frequency", _positive),
    Setting("nudge.iterationNudgeThreshold", "iteration_nudge_threshold", _positive),
    Setting(
        "nudge.minPotentialSavingsTokens", "min_potential_savings_tokens", _positive
    ),
    Setting(
        "nudge.minPotentialSavingsPercent",
        "min_potential_savings_percent",
        _percentage,
    ),
    Setting("compress.permission", "permission", _choice("allow", "ask", "deny")),
    Setting("compress.protectUserMessages", "protect_user_messages", _boolean),
    Setting("compress.protectedTools", "protected_tools", _strings),
    Setting("manualMode.enabled", "manual_mode_enabled", _boolean),
    Setting("manualMode.automaticStrategies", "automatic_strategies", _boolean),
    Setting("turnProtection.enabled", "turn_protection_enabled", _boolean),
    Setting("turnProtection.turns", "turn_protection_turns", _positive),
    Setting(
        "pruneNotification",
        "prune_notification",
        _choice("off", "minimal", "summary", "detailed"),
    ),
    Setting("protectedFilePatterns", "protected_file_patterns", _strings),
    Setting("disabledModels", "disabled_models", _models, listed=False),
    Setting(
        "commands.protectedTools", "command_protected_tools", _strings, listed=False
    ),
    Setting("compress.maxContextLimit", "max_context_limit", _limit, listed=False),
    Setting("compress.minContextLimit", "min_context_limit", _limit, listed=False),
    Setting("compress.modelMaxLimits", "model_max_limits", _limits, listed=False),
    Setting("compress.modelMinLimits", "model_min_limits", _limits, listed=False),
    Setting(
        "strategies.deduplication.enabled",
        "deduplication_enabled",
        _boolean,
        listed=False,
    ),
    Setting(
        "strategies.deduplication.protectedTools",
        "deduplication_protected_tools",
        _strings,
        listed=False,
    ),
    Setting("summary.maxChars", "summary_max_chars", _positive, listed=False),
)

_BY_NAME = {setting.name: setting for setting in SETTINGS}
_SECTIONS = {
    name.rsplit(".", depth)[0]
    for name in _BY_NAME
    for depth in range(1, name.count(".") + 1)
}


def _walk(
    patch: Mapping[str, object], prefix: str, changes: dict[str, Any]
) -> Iterator[str]:
    """Put what is valid into ``changes``, and tell what is not."""
    for key, value in patch.items():
        name = f"{prefix}{key}"
        setting = _BY_NAME.get(name)
        if setting is not None:
            try:
                changes[setting.attribute] = setting.check(value, name)
            except SettingsError as error:
                yield str(error)
                continue
            # A percentage here is the same choice as the nudge's percentage.
            if name in ("compress.maxContextLimit", "compress.minContextLimit"):
                if isinstance(value, str):
                    which = "max" if "max" in key else "min"
                    changes[f"{which}_context_percent"] = int(value[:-1])
        elif name in _SECTIONS:
            if not isinstance(value, Mapping):
                yield f"{name} must be an object"
                continue
            yield from _walk(cast("Mapping[str, object]", value), f"{name}.", changes)
        elif prefix == "nudge." and key != "type":
            yield f"unknown configuration key: {name}"


def _conflicts(config: Config) -> Iterator[tuple[str, tuple[str, ...]]]:
    """Settings that do not fit together: why, and their attributes."""
    low, high = config.min_context_limit, config.max_context_limit
    if type(low) is type(high) and int(str(low).rstrip("%")) > int(
        str(high).rstrip("%")
    ):
        yield (
            "minContextLimit cannot exceed maxContextLimit",
            ("min_context_limit", "max_context_limit"),
        )
    percentages = (
        "min_context_percent",
        "max_context_percent",
        "critical_context_percent",
    )
    if config.min_context_percent > config.max_context_percent:
        why = "nudge.minContextPercent cannot exceed nudge.maxContextPercent"
        yield why, percentages
    if config.max_context_percent >= config.critical_context_percent:
        why = "nudge.maxContextPercent must be below nudge.criticalContextPercent"
        yield why, percentages


def apply(config: Config, patch: Mapping[str, object]) -> Config:
    """``config`` with the nested ``patch`` over it. All of the patch, or an error."""
    changes: dict[str, Any] = {}
    for problem in _walk(patch, "", changes):
        raise SettingsError(problem)
    result = replace(config, **changes)
    for problem, _ in _conflicts(result):
        raise SettingsError(problem)
    return result


def read(patch: Mapping[str, object]) -> tuple[Config, list[str]]:
    """The settings in use, and what is wrong with those that are left out.

    The valid ones stay: one of them can be there to forbid something.
    """
    changes: dict[str, Any] = {}
    problems = list(_walk(patch, "", changes))
    section = patch.get("compress")
    if isinstance(section, Mapping) and "permission" in section:
        # Whatever it was meant to be, it was not the default, which allows all.
        changes.setdefault("permission", "ask")
    config = defaults = Config()
    config = replace(config, **changes)
    for problem, attributes in _conflicts(config):
        problems.append(problem)
        config = replace(config, **{a: getattr(defaults, a) for a in attributes})
    return config, problems


def load(patch: Mapping[str, object]) -> Config:
    return read(patch)[0]


def merged(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """The nested ``patch`` over the nested ``base``."""
    result = dict(base)
    for key, value in patch.items():
        old = result.get(key)
        both = isinstance(old, Mapping) and isinstance(value, Mapping)
        result[key] = merged(old, value) if both else value
    return result


def listed(config: Config) -> list[tuple[str, object]]:
    values: list[tuple[str, object]] = []
    for setting in SETTINGS:
        if setting.listed:
            value = getattr(config, setting.attribute)
            if isinstance(value, tuple):
                value = list(cast("tuple[str, ...]", value))
            values.append((setting.name, value))
    return values


def nest(name: str, value: object) -> dict[str, Any]:
    """``{"a": {"b": value}}`` for the name ``a.b``."""
    *outer, last = name.split(".")
    nested: dict[str, Any] = {last: value}
    for part in reversed(outer):
        nested = {part: nested}
    return nested
