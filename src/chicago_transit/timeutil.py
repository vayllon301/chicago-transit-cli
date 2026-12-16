"""Chicago-local time handling. CTA feeds give local times without an offset."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CHICAGO = ZoneInfo("America/Chicago")

_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y%m%d %H:%M:%S",
    "%Y%m%d %H:%M",
    "%Y-%m-%d",
)


def now() -> datetime:
    return datetime.now(CHICAGO)


def parse_cta(value: object) -> datetime | None:
    """Parse a CTA local timestamp ("2015-04-30T20:23:53", "20130610 15:00:21", ...)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    for fmt in _FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CHICAGO)
        except ValueError:
            continue
    return None


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat(timespec="seconds")


def iso_cta(value: object) -> str | None:
    """Normalize a CTA local timestamp to ISO 8601 with offset; keep unparseable text as-is."""
    dt = parse_cta(value)
    if dt is not None:
        return iso(dt)
    return value if isinstance(value, str) and value.strip() else None


def from_unix(ts: int | float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(CHICAGO)


def resolve_now(explicit_now: datetime | None = None) -> datetime:
    if explicit_now is None:
        return now()
    if explicit_now.tzinfo is None:
        return explicit_now.replace(tzinfo=CHICAGO)
    return explicit_now.astimezone(CHICAGO)


def clock(iso_str: str | None, fallback: str = "") -> str:
    return iso_str[11:16] if iso_str and len(iso_str) >= 16 else (iso_str or fallback)


def parse_gtfs_seconds(value: str | None) -> int | None:
    """Parse a GTFS HH:MM:SS time (hours may exceed 23 for post-midnight trips) into seconds."""
    if not value:
        return None
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if not (0 <= h < 48 and 0 <= m < 60 and 0 <= s < 61):
        return None
    return h * 3600 + m * 60 + s


_REL = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*$", re.IGNORECASE)
_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def parse_when(value: str, reference: datetime | None = None) -> datetime:
    """Parse "90m", "24h", "7d", "2w" (that long before reference) or an ISO date/datetime.

    Naive datetimes are taken as Chicago local time.
    """
    ref = reference or now()
    match = _REL.match(value)
    if match:
        amount = float(match.group(1))
        return ref - timedelta(seconds=amount * _UNITS[match.group(2).lower()])
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(
            f"Cannot read time {value!r}: use 90m, 24h, 7d, 2w or an ISO date such as 2026-11-30T08:00"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CHICAGO)
    return dt


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Cannot read date {value!r}: use YYYY-MM-DD") from exc


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_FUTURE_REL = re.compile(r"\+(\d{1,4})\s*(m|min|h)", re.IGNORECASE)
_CLOCK = re.compile(r"(?:([a-z]+)\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)
_FUTURE_HELP = "use 09:00, 9am, 'tomorrow 09:00', 'fri 17:30', +30m or 2026-12-17T09:00 (Chicago time)"


def parse_future(value: str, reference: datetime | None = None) -> datetime:
    """Parse the time of a trip still to come. A bare clock time means its next occurrence."""
    ref = resolve_now(reference)
    text = value.strip().lower()
    if text == "now":
        return ref
    if match := _FUTURE_REL.fullmatch(text):
        amount = int(match.group(1)) * (60 if match.group(2).lower() == "h" else 1)
        return (ref.astimezone(timezone.utc) + timedelta(minutes=amount)).astimezone(CHICAGO)
    match = _CLOCK.fullmatch(text)
    if match is None:
        try:
            return resolve_now(datetime.fromisoformat(value.strip()))
        except ValueError as exc:
            raise ValueError(f"Cannot read time {value!r}: {_FUTURE_HELP}") from exc

    day_word, hour, minute, half = match.group(1), int(match.group(2)), int(match.group(3) or 0), match.group(4)
    if half:
        hour = hour % 12 + (12 if half == "pm" else 0) if 1 <= hour <= 12 else 99
    elif match.group(3) is None:
        hour = 99  # a bare "9" could be morning or evening
    if hour > 23 or minute > 59:
        raise ValueError(f"Cannot read time {value!r}: {_FUTURE_HELP}")

    ref_utc = ref.astimezone(timezone.utc)

    def at(days: int) -> datetime:
        first = datetime(ref.year, ref.month, ref.day, hour, minute, tzinfo=CHICAGO) + timedelta(days=days)
        # When clocks go back an hour repeats: take its second pass once the first is over.
        second = first.replace(fold=1)
        return second if first.astimezone(timezone.utc) <= ref_utc < second.astimezone(timezone.utc) else first

    def ahead_of_now(days: int) -> bool:
        return at(days).astimezone(timezone.utc) > ref_utc  # same-zone datetimes would compare wall clocks

    if day_word is None:
        return at(0) if ahead_of_now(0) else at(1)
    if day_word in ("today", "tomorrow"):
        return at(int(day_word == "tomorrow"))
    days = [i for i, name in enumerate(_WEEKDAYS) if len(day_word) >= 3 and name.startswith(day_word)]
    if not days:
        raise ValueError(f"Cannot read time {value!r}: {_FUTURE_HELP}")
    ahead = (days[0] - ref.weekday()) % 7
    return at(ahead) if ahead_of_now(ahead) else at(ahead + 7)
