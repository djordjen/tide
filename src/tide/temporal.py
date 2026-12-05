"""One codec for `time` and `duration` field values.

Below every layer that needs it -- the wire, the remote client, the SQL
adapter, both renderers -- so "what does `PT1H30M` mean" and "how is a
quarter past nine written" each have exactly one answer.

The ISO 8601 forms are Pydantic's: the generated REST models serialize and
validate these types through it, so parsing with the same adapter is what
keeps a hand-decoded value and a model-decoded one from disagreeing.
"""

from __future__ import annotations

from datetime import time, timedelta
import re

from pydantic import TypeAdapter, ValidationError

_TIME = TypeAdapter(time)
_DURATION = TypeAdapter(timedelta)
_CLOCK = re.compile(r"(?P<sign>-?)(?P<hours>\d+):(?P<minutes>[0-5]\d)(?::(?P<seconds>[0-5]\d))?")

SECONDS_PER_DAY = 24 * 60 * 60


def parse_time(value: str) -> time:
    """A wall-clock time from `HH:MM` or `HH:MM:SS`; ValueError otherwise."""

    if not isinstance(value, str):
        raise ValueError("a time is written as HH:MM or HH:MM:SS")
    clock = _CLOCK.fullmatch(value.strip())
    if clock is not None and not clock["sign"] and int(clock["hours"]) < 24:
        # What a person types: `9:30`, without the leading zero ISO wants.
        return time(
            int(clock["hours"]), int(clock["minutes"]), int(clock["seconds"] or 0)
        )
    try:
        parsed = _TIME.validate_python(value.strip())
    except ValidationError as error:
        raise ValueError("a time is written as HH:MM or HH:MM:SS") from error
    # A wall-clock time has no zone, as the TimeSpan it usually adopts has none.
    return parsed.replace(tzinfo=None)


def parse_duration(value: str | int | float) -> timedelta:
    """A length of time from ISO 8601, `H:MM[:SS]`, or a number of seconds."""

    if isinstance(value, bool):
        raise ValueError("a duration is not a boolean")
    if isinstance(value, str):
        clock = _CLOCK.fullmatch(value.strip())
        if clock is not None:
            seconds = (
                int(clock["hours"]) * 3600
                + int(clock["minutes"]) * 60
                + int(clock["seconds"] or 0)
            )
            return timedelta(seconds=-seconds if clock["sign"] else seconds)
        value = value.strip()
    try:
        return _DURATION.validate_python(value)
    except ValidationError as error:
        raise ValueError(
            "a duration is written as H:MM, H:MM:SS or ISO 8601 (PT1H30M)"
        ) from error


def format_duration(value: timedelta) -> str:
    """The ISO 8601 form the wire carries, e.g. `PT1H30M`."""

    return str(_DURATION.dump_python(value, mode="json"))


def display_time(value: time) -> str:
    """`09:00`, or `09:00:05` when the seconds say something."""

    return value.strftime("%H:%M:%S" if value.second else "%H:%M")


def display_duration(value: timedelta) -> str:
    """`1:30`, `1:30:05`, `-0:15` -- hours unbounded, never days."""

    total = round(value.total_seconds())
    sign = "-" if total < 0 else ""
    hours, remainder = divmod(abs(total), 3600)
    minutes, seconds = divmod(remainder, 60)
    text = f"{sign}{hours}:{minutes:02d}"
    return f"{text}:{seconds:02d}" if seconds else text


def seconds_from_time(value: time) -> float:
    """Seconds since midnight: how XPO stores a time-of-day `TimeSpan`."""

    return (
        value.hour * 3600
        + value.minute * 60
        + value.second
        + value.microsecond / 1_000_000
    )


def time_from_seconds(seconds: float) -> time:
    """The wall-clock time a stored number of seconds stands for.

    A value outside one day wraps rather than raising: the column belongs to
    another application, and a row it wrote oddly must still be readable.
    """

    whole, fraction = divmod(float(seconds) % SECONDS_PER_DAY, 1)
    hours, remainder = divmod(int(whole), 3600)
    minutes, secs = divmod(remainder, 60)
    return time(hours, minutes, secs, round(fraction * 1_000_000) % 1_000_000)
