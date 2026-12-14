"""Swedish local time helpers: every site is in Sweden, so all dates are Europe/Stockholm."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Stockholm")

WEEKDAYS = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"]
MONTHS = [
    "januari", "februari", "mars", "april", "maj", "juni",
    "juli", "augusti", "september", "oktober", "november", "december",
]


def now() -> datetime:
    """Return the current time in Swedish local time (patched in tests)."""
    return datetime.now(TZ)


def parse_date(value: str, name: str) -> date:
    """Parse a YYYY-MM-DD string, with an error message a model can act on."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(
            f"'{name}' must be a date in the format YYYY-MM-DD, got {value!r}."
        ) from None


def day_start(day: date) -> int:
    """Unix time of Swedish midnight at the start of `day` (DST-aware)."""
    return int(datetime.combine(day, time(0), TZ).timestamp())


def to_local(timestamp: float) -> datetime:
    """Convert a unix timestamp to Swedish local time."""
    return datetime.fromtimestamp(timestamp, TZ)


def format_date(day: date, today: date, weekday: bool = True) -> str:
    """Format as 'lördag 10 oktober', adding the year only when it is not this year."""
    text = f"{day.day} {MONTHS[day.month - 1]}"
    if day.year != today.year:
        text += f" {day.year}"
    return f"{WEEKDAYS[day.weekday()]} {text}" if weekday else text


def format_clock(moment: datetime) -> str:
    """Format a time of day the Swedish way, e.g. '14.00'."""
    return f"{moment.hour:02d}.{moment.minute:02d}"


def day_info(day: date) -> dict:
    """Date plus Swedish weekday name."""
    return {"date": day.isoformat(), "weekday": WEEKDAYS[day.weekday()]}


def today_info(current: datetime) -> dict:
    """Today's date and the date ranges visitors most often ask about."""
    today = current.date()
    weekday = today.weekday()
    if weekday >= 5:  # already the weekend: the rest of it
        weekend = (today, today + timedelta(days=6 - weekday))
    else:
        saturday = today + timedelta(days=5 - weekday)
        weekend = (saturday, saturday + timedelta(days=1))
    next_monday = today + timedelta(days=7 - weekday)

    return {
        **day_info(today),
        "time": format_clock(current),
        "text": f"{format_date(today, today)} {today.year}",
        "timezone": "Europe/Stockholm",
        "tomorrow": day_info(today + timedelta(days=1)),
        "this_weekend": {"date_from": weekend[0].isoformat(), "date_to": weekend[1].isoformat()},
        "next_week": {
            "date_from": next_monday.isoformat(),
            "date_to": (next_monday + timedelta(days=6)).isoformat(),
        },
    }
