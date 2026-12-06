"""Indian Standard Time (Asia/Kolkata, UTC+05:30) helpers and Jinja filters."""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def now_ist() -> datetime:
    """Return current timezone-aware datetime in Asia/Kolkata (IST)."""
    return datetime.now(IST)


def today_ist() -> date:
    """Return today's calendar date in Asia/Kolkata (IST)."""
    return now_ist().date()


def to_ist(dt: datetime | str | None) -> datetime | None:
    """Convert a naive-UTC datetime, aware datetime, or ISO string into Asia/Kolkata (IST)."""
    if dt is None or dt == "":
        return None
    if isinstance(dt, str):
        text = dt.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST)


def format_ist(dt: datetime | str | None, fmt: str = "%d %b %Y, %I:%M %p IST") -> str:
    """Format a datetime (or ISO string) in IST for UI, voice scripts, and logs."""
    ist_dt = to_ist(dt)
    if ist_dt is None:
        return "—"
    return ist_dt.strftime(fmt)


def format_ist_short(dt: datetime | str | None) -> str:
    """Compact IST timestamp for tables and badges."""
    return format_ist(dt, "%d %b, %I:%M %p IST")


def format_ist_input(dt: datetime | str | None) -> str:
    """Format a datetime (or ISO string) in IST for HTML datetime-local inputs."""
    ist_dt = to_ist(dt)
    if ist_dt is None:
        return ""
    return ist_dt.strftime("%Y-%m-%dT%H:%M")


def format_ist_date(val: date | datetime | str | None) -> str:
    """Format a date, datetime, or ISO date string in IST."""
    if val is None or val == "":
        return "—"
    if isinstance(val, str):
        if "T" in val or " " in val:
            val = to_ist(val).date()
        else:
            val = date.fromisoformat(val[:10])
    elif isinstance(val, datetime):
        val = to_ist(val).date()
    return val.strftime("%d %b %Y")


def ist_input_to_utc(raw: str | datetime) -> datetime:
    """Parse an HTML datetime-local / ISO input as IST (if naive) and return naive UTC."""
    if isinstance(raw, str):
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    else:
        dt = raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(UTC).replace(tzinfo=None)
