"""Display helpers for card text: names, exam type, dates in the clinic's time zone, money."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "America/Chicago"


def _zone(tz_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def exam_type(raw: str | None) -> str:
    """'Abdominal Ultrasound (Complete) + (Optional) Add ...' -> 'Abdominal Ultrasound (Complete)'."""
    text = (raw or "").split(" + (Optional)")[0].strip()
    return text or "N/A"


def patient_name(appt: dict) -> str:
    return " ".join(p for p in (appt.get("firstName"), appt.get("lastName")) if p).strip() or "N/A"


def parse_acuity_datetime(value: str | None) -> datetime | None:
    """Acuity sends '2026-12-10T14:15:00-0600'."""
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M%z"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _localize(value: datetime | None, tz_name: str | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        # timestamp without time zone columns (report_status.report_sent_at) are read as UTC.
        value = value.replace(tzinfo=UTC)
    return value.astimezone(_zone(tz_name))


def _hour_minute(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def short_datetime(value: datetime | None, tz_name: str | None) -> str:
    """12/10/2026 2:15 PM (style of the existing invoice cards)."""
    dt = _localize(value, tz_name)
    if dt is None:
        return "N/A"
    return f"{dt.month:02d}/{dt.day:02d}/{dt.year} {_hour_minute(dt)}"


def long_datetime(value: datetime | None, tz_name: str | None) -> str:
    """Dec 3, 2026, 3:45 PM (style of the sonographer card)."""
    dt = _localize(value, tz_name)
    if dt is None:
        return "N/A"
    return f"{dt.strftime('%b')} {dt.day}, {dt.year}, {_hour_minute(dt)}"


def dollars(amount) -> str:
    """Decimal/number from a numeric(10,2) column -> '$1,169.00'; None -> 'N/A'."""
    if amount is None:
        return "N/A"
    return f"${Decimal(str(amount)):,.2f}"


def parse_iso(value) -> datetime | None:
    """A datetime, or an ISO string as Postgres' json_build_object writes it; None if unreadable."""
    if value is None or isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def money(amount_cents: int | None, currency: str | None) -> str:
    cents = amount_cents or 0
    return f"${cents // 100:,}.{cents % 100:02d} {(currency or 'usd').upper()}"
