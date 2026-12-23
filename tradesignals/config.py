"""Environment parsing helpers shared by the CLI and the adapters.

Safety-relevant flags (ALPACA_PAPER, XTB_DEMO) must never fail open: an unrecognised value
raises instead of silently selecting a live account. Nor may a number switch a risk limit off.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """A setting is missing or unusable. The message names it and says how to fix it."""


def env_bool(name: str, default: bool) -> bool:
    """Parse a boolean environment variable strictly.

    Unset or empty -> ``default``; ``true/1/yes/on`` -> True; ``false/0/no/off`` -> False
    (case-insensitive, surrounding whitespace ignored). Anything else raises ``ValueError``.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name}={raw!r} is not a boolean; use true or false (in .env or the environment)")


def positive(raw: str, whole: bool = False) -> float:
    """Parse a finite number greater than 0, or raise ``ValueError`` saying what is expected.

    ``nan`` matters most: every comparison with it is false, so a limit of nan never triggers.
    """
    kind = "whole number" if whole else "number"
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0 or (whole and not value.is_integer()):
        raise ValueError(f"must be a {kind} greater than 0")
    return int(value) if whole else value


def port(raw: str) -> int:
    """Parse a TCP port, or raise ``ValueError`` saying what is expected."""
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= 65535:
        raise ValueError("must be a port number between 1 and 65535")
    return value


def env_number(name: str, default: float, whole: bool = False) -> float:
    """Parse a positive number strictly. Unset or empty -> ``default``; anything unusable raises."""
    return _parsed(name, default, lambda raw: positive(raw, whole))


def env_port(name: str, default: int) -> int:
    return int(_parsed(name, default, port))


def _parsed(name: str, default: float, parse: Callable[[str], float]) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return parse(raw.strip())
    except ValueError as e:
        raise ConfigError(
            f"{name}={raw!r} {e}; correct it in .env or the environment, "
            f"or leave it empty for the default ({default:g})"
        ) from None
