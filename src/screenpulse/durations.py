"""Duration and cron parsing helpers."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from croniter import croniter

_TOKEN_RE = re.compile(r"(\d+)\s*(d|h|m|s)", re.IGNORECASE)

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}


def parse_duration_seconds(value: str | int) -> int:
    """Parse human duration strings like '15m', '2h30m', '45s', or integer seconds."""
    if isinstance(value, int):
        if value <= 0:
            raise ValueError("Duration must be positive.")
        return value

    text = value.strip()
    if not text:
        raise ValueError("Duration cannot be empty.")

    if text.isdigit():
        seconds = int(text)
        if seconds <= 0:
            raise ValueError("Duration must be positive.")
        return seconds

    pos = 0
    total = 0
    for match in _TOKEN_RE.finditer(text):
        if text[pos : match.start()].strip():
            raise ValueError(f"Invalid duration syntax: {value!r}")
        amount = int(match.group(1))
        unit = match.group(2).lower()
        total += amount * _UNIT_SECONDS[unit]
        pos = match.end()

    if pos == 0 or text[pos:].strip():
        raise ValueError(
            f"Invalid duration {value!r}. Use formats like '30s', '15m', '2h', '1h30m', or seconds."
        )
    if total <= 0:
        raise ValueError("Duration must be positive.")
    return total


def format_duration(seconds: int) -> str:
    """Format seconds into a compact human-readable string like '1h 30m' or '15m'."""
    seconds = max(0, int(seconds))
    if seconds == 0:
        return "0s"
    parts: list[str] = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            qty, seconds = divmod(seconds, size)
            parts.append(f"{qty}{unit}")
    return " ".join(parts)


def validate_cron(expression: str) -> str:
    """Validate a 5-field cron expression and return the normalized string."""
    expr = expression.strip()
    if not expr or not croniter.is_valid(expr):
        raise ValueError(
            f"Invalid cron expression {expression!r}. Example: '*/15 * * * *'"
        )
    return expr


def parse_expiry(until: str, now: datetime | None = None) -> datetime:
    """Parse an expiry string as either a duration ('4h') or ISO8601 timestamp."""
    now = now or datetime.now(timezone.utc)
    text = until.strip()
    try:
        seconds = parse_duration_seconds(text)
        return now + timedelta(seconds=seconds)
    except ValueError:
        pass

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone().astimezone(timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except ValueError as exc:
        raise ValueError(
            f"Invalid --until value {until!r}. Use a duration like '4h' or ISO timestamp."
        ) from exc
