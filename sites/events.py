"""Event and exhibition search: date windows, Typesense filters, occurrence selection and formatting.

Everything a model used to do by hand (Swedish DST, unix conversion, filter syntax,
paging, picking the right occurrences) happens here, so the model only passes dates.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sites import timeutil

INCLUDE_FIELDS = (
    "post_title,permalink,schemaEvent.eventSchedule,"
    "schemaExhibitionEvent.startDate,schemaExhibitionEvent.endDate"
)
PER_PAGE = 250  # Typesense maximum
MAX_PAGES = 8
MAX_RANGE_DAYS = 366
OPEN_ENDED_EVENT_LIMIT = 20
OPEN_ENDED_EXHIBITION_LIMIT = 30

Search = Callable[[dict], dict]


@dataclass(frozen=True)
class Window:
    """The period a visitor asks about. `end` is None for 'from now on'."""

    start: int
    end: int | None
    first_day: date
    last_day: date | None
    now: datetime

    @property
    def open_ended(self) -> bool:
        """True when the visitor asked what is coming up, without an end date."""
        return self.end is None

    def label(self) -> str:
        """Human-readable period, e.g. 'lördag 5 december – söndag 6 december'."""
        today = self.now.date()
        if self.last_day is None:
            return "från och med nu"
        first = timeutil.format_date(self.first_day, today)
        if self.first_day == self.last_day:
            return first
        return f"{first} – {timeutil.format_date(self.last_day, today)}"


def resolve_window(date_from: str | None, date_to: str | None, now: datetime) -> Window:
    """Turn the tool's optional YYYY-MM-DD arguments into a Swedish-time window.

    - neither: from now on, no end
    - only date_from: that single day
    - only date_to: from today up to and including date_to
    """
    today = now.date()
    if date_from is None and date_to is None:
        return Window(int(now.timestamp()), None, today, None, now)

    first = timeutil.parse_date(date_from, "date_from") if date_from else today
    last = timeutil.parse_date(date_to, "date_to") if date_to else first
    if last < first:
        raise ValueError("'date_to' must be the same day as or after 'date_from'.")
    if (last - first).days >= MAX_RANGE_DAYS:
        raise ValueError(f"The period can be at most {MAX_RANGE_DAYS} days.")

    return Window(
        timeutil.day_start(first),
        timeutil.day_start(last + timedelta(days=1)),
        first,
        last,
        now,
    )


def event_filter(window: Window) -> str:
    """Match events with at least one single occurrence overlapping the window."""
    if window.open_ended:
        return f"schemaEvent.eventSchedule.{{endDate:>{window.start}}}"
    return f"schemaEvent.eventSchedule.{{startDate:<{window.end} && endDate:>{window.start}}}"


def exhibition_filter(window: Window) -> str:
    """Match exhibitions running at some point in the window (whole days, last day included)."""
    # Exhibitions are stored as midnight UTC of the first/last day; compare against
    # Swedish midnight so an exhibition on its last day is still included all day.
    day_start = timeutil.day_start(window.first_day)
    if window.open_ended:
        return f"schemaExhibitionEvent.endDate:>={day_start}"
    return (
        f"schemaExhibitionEvent.startDate:<{window.end} && "
        f"schemaExhibitionEvent.endDate:>={day_start}"
    )


def get_field(document: dict, dotted: str) -> Any:
    """Read a nested field, whether Typesense returned it nested or flattened."""
    if dotted in document:
        return document[dotted]
    value: Any = document
    for part in dotted.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _as_int(value: Any) -> int | None:
    """Coerce a timestamp to int; missing, empty or zero means 'not set'."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number or None


def occurrences(document: dict) -> list[tuple[int, int | None]]:
    """All (start, end) pairs from schemaEvent.eventSchedule, sorted by start."""
    schedule = get_field(document, "schemaEvent.eventSchedule") or []
    if isinstance(schedule, dict):
        schedule = [schedule]
    pairs = []
    for item in schedule:
        if not isinstance(item, dict):
            continue
        start = _as_int(item.get("startDate"))
        if start is not None:
            pairs.append((start, _as_int(item.get("endDate"))))
    return sorted(pairs)


def in_window(start: int, end: int | None, window: Window) -> bool:
    """Same overlap rule as the Typesense filter, for a single occurrence."""
    if end is None:
        return start >= window.start and (window.end is None or start < window.end)
    return end > window.start and (window.end is None or start < window.end)


def describe_occurrence(start: int, end: int | None, window: Window) -> dict:
    """Swedish date/time text for one occurrence."""
    today = window.now.date()
    begins = timeutil.to_local(start)
    when = f"{timeutil.format_date(begins.date(), today)} kl. {timeutil.format_clock(begins)}"
    if end is not None and end > start:
        ends = timeutil.to_local(end)
        if ends.date() == begins.date():
            when += f"–{timeutil.format_clock(ends)}"
        else:
            when += f" – {timeutil.format_date(ends.date(), today)} kl. {timeutil.format_clock(ends)}"

    entry = {"date": begins.date().isoformat(), "when": when}
    if (end or start) < window.now.timestamp():
        entry["already_ended"] = True
    return entry


def build_event(document: dict, window: Window) -> dict | None:
    """One event with the occurrences relevant to the window, or None if none match."""
    matching = [pair for pair in occurrences(document) if in_window(*pair, window)]
    if not matching:
        return None

    event = {
        "title": document.get("post_title", ""),
        "url": document.get("permalink", ""),
        "_sort": matching[0][0],
    }
    if window.open_ended:
        event["next"] = describe_occurrence(*matching[0], window)
        if len(matching) > 1:
            event["more_occurrences"] = len(matching) - 1
    else:
        event["occurrences"] = [describe_occurrence(*pair, window) for pair in matching]
    return event


def build_exhibition(document: dict, window: Window) -> dict | None:
    """One exhibition with first and last day (both inclusive), or None without dates."""
    start = _as_int(get_field(document, "schemaExhibitionEvent.startDate"))
    end = _as_int(get_field(document, "schemaExhibitionEvent.endDate"))
    if end is None:
        return None

    today = window.now.date()
    # Stored at midnight UTC, i.e. 01.00/02.00 Swedish time on the same day: use the date only.
    last_day = timeutil.to_local(end).date()
    exhibition = {
        "title": document.get("post_title", ""),
        "url": document.get("permalink", ""),
        "last_day": last_day.isoformat(),
        "_sort": end,
    }
    shown = f"visas t.o.m. {timeutil.format_date(last_day, today)}"
    if start is not None:
        first_day = timeutil.to_local(start).date()
        exhibition["first_day"] = first_day.isoformat()
        if first_day > window.first_day:
            shown = f"öppnar {timeutil.format_date(first_day, today)}, {shown}"
    exhibition["shown"] = shown
    return exhibition


def fetch_all(search: Search, params: dict) -> tuple[list[dict], int]:
    """Fetch every page of a search. Returns (documents, total found)."""
    documents: list[dict] = []
    found = 0
    for page in range(1, MAX_PAGES + 1):
        response = search({**params, "page": page, "per_page": PER_PAGE})
        found = response.get("found", 0)
        hits = response.get("hits", [])
        documents.extend(hit.get("document", {}) for hit in hits)
        if not hits or len(documents) >= found:
            break
    return documents, found


def _finish(items: list[dict], limit: int | None) -> list[dict]:
    """Sort chronologically, drop the internal sort key, optionally cap the list."""
    items.sort(key=lambda item: item["_sort"])
    for item in items:
        del item["_sort"]
    return items[:limit] if limit else items


def find_events(
    search: Search,
    *,
    has_event_schedule: bool,
    has_exhibitions: bool,
    date_from: str | None,
    date_to: str | None,
    topic: str | None,
    now: datetime,
) -> dict:
    """Search events and exhibitions for a period and return visitor-ready entries."""
    window = resolve_window(date_from, date_to, now)
    q = (topic or "").strip() or "*"
    base = {"q": q, "query_by": "post_title,content", "include_fields": INCLUDE_FIELDS}

    result: dict[str, Any] = {"period": window.label(), "today": timeutil.today_info(now)["text"]}

    if has_event_schedule:
        documents, _ = fetch_all(search, {**base, "filter_by": event_filter(window)})
        events = [e for e in (build_event(d, window) for d in documents) if e]
        total = len(events)
        limit = OPEN_ENDED_EVENT_LIMIT if window.open_ended else None
        result["events"] = _finish(events, limit)
        if limit and total > limit:
            result["events_not_shown"] = total - limit

    if has_exhibitions:
        documents, _ = fetch_all(search, {**base, "filter_by": exhibition_filter(window)})
        exhibitions = [e for e in (build_exhibition(d, window) for d in documents) if e]
        total = len(exhibitions)
        limit = OPEN_ENDED_EXHIBITION_LIMIT if window.open_ended else None
        result["exhibitions"] = _finish(exhibitions, limit)
        if limit and total > limit:
            result["exhibitions_not_shown"] = total - limit

    return result
