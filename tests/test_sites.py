import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from typesense.exceptions import ObjectNotFound, RequestMalformed

import main
from sites import events, pages, timeutil
from sites.server import SiteRegistry

TZ = timeutil.TZ


def unix(text: str) -> int:
    """Unix time for a Swedish local time string like '2026-10-10 14:00'."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp())


def utc_midnight(day: str) -> int:
    """How exhibitions store their days: midnight UTC."""
    return int(datetime.fromisoformat(f"{day}T00:00:00+00:00").timestamp())


# Monday 5 October 2026, 10.15 Swedish summer time
NOW = datetime(2026, 10, 5, 10, 15, tzinfo=TZ)


# --- timeutil -----------------------------------------------------------------


@pytest.mark.parametrize(
    "now, weekend, next_week",
    [
        pytest.param(NOW, ("2026-10-10", "2026-10-11"), ("2026-10-12", "2026-10-18"), id="monday"),
        pytest.param(datetime(2026, 10, 10, 9, 0, tzinfo=TZ), ("2026-10-10", "2026-10-11"),
                     ("2026-10-12", "2026-10-18"), id="saturday"),
        pytest.param(datetime(2026, 10, 11, 9, 0, tzinfo=TZ), ("2026-10-11", "2026-10-11"),
                     ("2026-10-12", "2026-10-18"), id="sunday"),
    ],
)
def test_today_info_ranges(now, weekend, next_week):
    """Weekend and next week are computed in Swedish time."""
    info = timeutil.today_info(now)

    assert (info["this_weekend"]["date_from"], info["this_weekend"]["date_to"]) == weekend
    assert (info["next_week"]["date_from"], info["next_week"]["date_to"]) == next_week


def test_today_info_text():
    """Swedish weekday and date text."""
    info = timeutil.today_info(NOW)

    assert info["weekday"] == "måndag"
    assert info["text"] == "måndag 5 oktober 2026"
    assert info["tomorrow"] == {"date": "2026-10-06", "weekday": "tisdag"}


def test_day_start_follows_daylight_saving():
    """Midnight is +02:00 in summer and +01:00 in winter."""
    assert timeutil.day_start(datetime(2026, 10, 10).date()) == 1791583200
    assert timeutil.day_start(datetime(2026, 10, 28).date()) == 1793142000


# --- event windows and filters ----------------------------------------------


def test_window_for_single_day():
    """Only date_from means that one day, midnight to midnight."""
    window = events.resolve_window("2026-10-10", None, NOW)

    assert (window.start, window.end) == (1791583200, 1791669600)
    assert window.label() == "lördag 10 oktober"


def test_window_for_period_and_filters():
    """A weekend uses the overlap filters from the original skill."""
    window = events.resolve_window("2026-10-10", "2026-10-11", NOW)

    assert window.label() == "lördag 10 oktober – söndag 11 oktober"
    assert events.event_filter(window) == (
        "schemaEvent.eventSchedule.{startDate:<1791756000 && endDate:>1791583200}"
    )
    assert events.exhibition_filter(window) == (
        "schemaExhibitionEvent.startDate:<1791756000 && schemaExhibitionEvent.endDate:>=1791583200"
    )


def test_open_window_filters():
    """No dates: events not yet over, exhibitions still showing today."""
    window = events.resolve_window(None, None, NOW)

    assert window.open_ended
    assert events.event_filter(window) == f"schemaEvent.eventSchedule.{{endDate:>{int(NOW.timestamp())}}}"
    assert events.exhibition_filter(window) == (
        f"schemaExhibitionEvent.endDate:>={timeutil.day_start(NOW.date())}"
    )


@pytest.mark.parametrize(
    "date_from, date_to, message",
    [
        pytest.param("10/10/2026", None, "YYYY-MM-DD", id="bad-format"),
        pytest.param("2026-10-11", "2026-10-10", "after", id="reversed"),
        pytest.param("2026-01-01", "2027-06-01", "at most", id="too-long"),
    ],
)
def test_window_rejects_invalid_dates(date_from, date_to, message):
    """Errors explain what to send instead."""
    with pytest.raises(ValueError, match=message):
        events.resolve_window(date_from, date_to, NOW)


# --- events and exhibitions ---------------------------------------------------


def event_doc(title, *schedule):
    """A Typesense event document with nested eventSchedule."""
    return {
        "post_title": title,
        "permalink": f"https://example.org/{title}",
        "schemaEvent": {"eventSchedule": [
            {"startDate": unix(start), "endDate": unix(end) if end else None}
            for start, end in schedule
        ]},
    }


def test_build_event_keeps_only_occurrences_in_window():
    """A daily event only shows the occurrence on the asked-for day (skill example)."""
    window = events.resolve_window("2026-10-28", None, NOW)
    doc = event_doc("daily", *[(f"2026-10-{d} 09:00", f"2026-10-{d} 21:00") for d in range(26, 32)])

    event = events.build_event(doc, window)

    assert event["occurrences"] == [{"date": "2026-10-28", "when": "onsdag 28 oktober kl. 09.00–21.00"}]


def test_build_event_open_ended_shows_next_occurrence():
    """Upcoming: next occurrence plus a count of the rest; ended ones are skipped."""
    window = events.resolve_window(None, None, NOW)
    doc = event_doc("series", ("2026-10-01 18:00", "2026-10-01 20:00"),
                    ("2026-10-08 18:00", None), ("2026-10-15 18:00", None))

    event = events.build_event(doc, window)

    assert event["next"] == {"date": "2026-10-08", "when": "torsdag 8 oktober kl. 18.00"}
    assert event["more_occurrences"] == 1


def test_build_event_marks_already_ended_and_multi_day():
    """Earlier today is marked as ended; multi-day occurrences show both ends."""
    window = events.resolve_window("2026-10-05", None, NOW)
    early = events.build_event(event_doc("early", ("2026-10-05 08:00", "2026-10-05 09:00")), window)
    long = events.build_event(event_doc("long", ("2026-10-05 20:00", "2026-10-06 02:00")), window)

    assert early["occurrences"][0]["already_ended"] is True
    assert long["occurrences"][0]["when"] == "måndag 5 oktober kl. 20.00 – tisdag 6 oktober kl. 02.00"
    assert "already_ended" not in long["occurrences"][0]


def test_build_exhibition_never_loses_the_last_day():
    """Midnight UTC on 1 November is still 1 November in Sweden (skill example)."""
    window = events.resolve_window("2026-10-28", None, NOW)
    doc = {
        "post_title": "Expo",
        "permalink": "https://example.org/expo",
        "schemaExhibitionEvent": {"startDate": utc_midnight("2026-09-01"),
                                  "endDate": utc_midnight("2026-11-01")},
    }

    exhibition = events.build_exhibition(doc, window)

    assert exhibition["last_day"] == "2026-11-01"
    assert exhibition["shown"] == "visas t.o.m. söndag 1 november"


def test_build_exhibition_not_yet_open():
    """Exhibitions opening later in the period say when they open."""
    window = events.resolve_window(None, None, NOW)
    doc = {"post_title": "Soon", "permalink": "u",
           "schemaExhibitionEvent.startDate": utc_midnight("2026-11-05"),
           "schemaExhibitionEvent.endDate": utc_midnight("2027-01-10")}

    exhibition = events.build_exhibition(doc, window)

    assert exhibition["shown"] == "öppnar torsdag 5 november, visas t.o.m. söndag 10 januari 2027"


class PagedSearch:
    """Fake documents.search that pages through fixed documents per filter."""

    def __init__(self, by_filter):
        self.by_filter = by_filter
        self.calls = []

    def __call__(self, params):
        self.calls.append(params)
        docs = next(v for k, v in self.by_filter.items() if params["filter_by"].startswith(k))
        size, page = params["per_page"], params["page"]
        chunk = docs[(page - 1) * size: page * size]
        return {"found": len(docs), "hits": [{"document": d} for d in chunk]}


def test_find_events_pages_through_and_sorts(monkeypatch):
    """All pages are fetched and events are sorted by their first matching occurrence."""
    monkeypatch.setattr(events, "PER_PAGE", 2)
    docs = [event_doc(f"e{i}", (f"2026-10-10 {20 - i}:00", None)) for i in range(5)]
    search = PagedSearch({"schemaEvent": docs})

    result = events.find_events(search, has_event_schedule=True, has_exhibitions=False,
                                date_from="2026-10-10", date_to="2026-10-11", topic=None, now=NOW)

    assert [e["title"] for e in result["events"]] == ["e4", "e3", "e2", "e1", "e0"]
    assert "exhibitions" not in result
    assert [c["page"] for c in search.calls] == [1, 2, 3]
    assert search.calls[0]["q"] == "*"
    assert search.calls[0]["include_fields"] == events.INCLUDE_FIELDS


def test_find_events_caps_open_ended_list(monkeypatch):
    """Upcoming lists are capped and report how many were left out."""
    monkeypatch.setattr(events, "OPEN_ENDED_EVENT_LIMIT", 2)
    docs = [event_doc(f"e{i}", (f"2026-10-1{i} 12:00", None)) for i in range(4)]
    search = PagedSearch({"schemaEvent": docs, "schemaExhibition": []})

    result = events.find_events(search, has_event_schedule=True, has_exhibitions=True,
                                date_from=None, date_to=None, topic="jazz", now=NOW)

    assert [e["title"] for e in result["events"]] == ["e0", "e1"]
    assert result["events_not_shown"] == 2
    assert result["exhibitions"] == []
    assert search.calls[0]["q"] == "jazz"


# --- page search ----------------------------------------------------------------


def test_html_to_text_keeps_blocks_and_drops_scripts():
    """Block elements become lines; scripts and entities are handled."""
    html = "<h2>Öppettider</h2><p>Mån&ndash;fre 10&ndash;17<br>Lör 11&ndash;16</p><script>x()</script>"

    assert pages.html_to_text(html) == "Öppettider\nMån–fre 10–17\nLör 11–16"


def test_excerpt_picks_matching_section():
    """A long page is cut down to the matching heading and the lines after it."""
    filler = [f"Rad {i} " + "text " * 20 for i in range(40)]
    lines = filler[:20] + ["Parkering", "P-hus Knutpunkten, 20 kr/tim"] + filler[20:]

    result = pages.excerpt("\n".join(lines), pages.query_stems(["parkera"]), max_chars=400)

    assert "P-hus Knutpunkten" in result
    assert result.startswith("Rad 19")
    assert "Rad 0 " not in result


def test_search_pages_merges_queries():
    """Hits from several queries are merged; pages found by more queries rank higher."""
    def search(params):
        hits = {
            "öppettider": ["a", "b"],
            "öppet": ["b", "c"],
        }[params["q"]]
        return {"hits": [{"document": {"id": h, "post_title": h, "permalink": f"/{h}",
                                       "content": f"<p>{h}</p>"}} for h in hits]}

    result = pages.search_pages(search, ["öppettider", " öppet ", "Öppettider", ""])

    assert result["queries"] == ["öppettider", "öppet"]
    assert [r["title"] for r in result["results"]] == ["b", "a", "c"]
    assert result["results"][0] == {"title": "b", "url": "/b", "excerpt": "b"}


def test_search_pages_requires_a_query():
    """Blank queries are rejected."""
    with pytest.raises(ValueError):
        pages.search_pages(lambda p: {}, ["  "])


# --- site registry and HTTP endpoints ------------------------------------------


class FakeCollection:
    """A collection whose schema knows only some event fields."""

    def __init__(self, fields, docs=()):
        self.fields = fields
        self.docs = list(docs)
        self.searches = []
        self.documents = self

    def retrieve(self):
        return {"name": "x"}

    def search(self, params):
        self.searches.append(params)
        filter_by = params.get("filter_by", "")
        if filter_by and not any(filter_by.startswith(f) for f in self.fields):
            raise RequestMalformed("Could not find a filter field")
        return {"found": len(self.docs), "hits": [{"document": d} for d in self.docs]}


class FakeCollections(dict):
    """Missing collections raise like Typesense does."""

    def __missing__(self, name):
        return SimpleNamespace(retrieve=lambda: (_ for _ in ()).throw(ObjectNotFound("nope")))


@pytest.fixture
def fake_sites(monkeypatch):
    """Two sites: one with events and exhibitions, one with only pages."""
    page = {"id": "1", "post_title": "Hitta hit", "permalink": "https://kulturhus.example/hitta",
            "content": "<p>Parkering finns i P-huset.</p>"}
    collections = FakeCollections({
        "kulturhus": FakeCollection(["schemaEvent", "schemaExhibitionEvent"], [page]),
        "bibliotek": FakeCollection([], [page]),
    })
    monkeypatch.setattr(main, "typesense_client", SimpleNamespace(collections=collections))
    return collections


def test_registry_detects_capabilities_and_caches(fake_sites):
    """Probing finds the event fields, unknown names are None, results are cached."""
    registry = SiteRegistry(lambda: main.typesense_client)

    async def run():
        return [await registry.get(n) for n in ("kulturhus", "bibliotek", "saknas", "../etc", "kulturhus")]

    culture, library, missing, invalid, again = asyncio.run(run())

    assert culture.has_event_schedule and culture.has_exhibitions
    assert not library.has_events
    assert missing is None and invalid is None
    assert again is culture
    assert len(fake_sites["kulturhus"].searches) == 2


async def _session_call(app, path, tool=None, arguments=None):
    """Open an MCP session against `path` and list tools (and optionally call one)."""
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://localhost") as http:
            async with streamable_http_client(f"http://localhost{path}", http_client=http) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = sorted(t.name for t in (await session.list_tools()).tools)
                    result = await session.call_tool(tool, arguments or {}) if tool else None
                    return tools, result


def _app():
    settings = main.Settings(allowed_hosts="localhost:*,localhost", allowed_origins="http://localhost:*",
                             typesense_api_key="k", typesense_host="h", mcp_auth_token="t")
    return main.build_app(settings)


def test_site_endpoint_exposes_event_tools_only_where_supported(fake_sites):
    """Each URL gets the tools its collection supports, without collection_name."""
    events_tools, _ = asyncio.run(_session_call(_app(), "/kulturhus/mcp"))
    basic_tools, _ = asyncio.run(_session_call(_app(), "/bibliotek/mcp"))

    assert events_tools == ["get_today", "search_events", "search_site"]
    assert basic_tools == ["get_today", "search_site"]


def test_site_endpoint_searches_the_collection_from_the_url(fake_sites):
    """The collection in the URL reaches the tool, the model never names it."""
    _, result = asyncio.run(_session_call(_app(), "/bibliotek/mcp", "search_site",
                                          {"queries": ["parkering", "hitta hit"]}))

    payload = json.loads(result.content[0].text)
    assert payload["results"][0]["url"] == "https://kulturhus.example/hitta"
    tool_searches = [s["q"] for s in fake_sites["bibliotek"].searches if "filter_by" not in s]
    assert tool_searches == ["parkering", "hitta hit"]
    assert fake_sites["kulturhus"].searches == []


def test_unknown_site_returns_404(fake_sites):
    """Unknown collections are rejected before any MCP handling."""
    async def run():
        app = _app()
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                          base_url="http://localhost") as http:
                return await http.post("/saknas/mcp", json={})

    response = asyncio.run(run())

    assert response.status_code == 404


def test_legacy_endpoint_still_lists_old_tools(fake_sites):
    """/mcp keeps working for clients that pass collection_name."""
    tools, _ = asyncio.run(_session_call(_app(), "/mcp"))

    assert tools == ["get_collection_info", "list_collections", "search"]


def test_search_events_over_http(fake_sites, monkeypatch):
    """search_events runs end to end and only searches the kinds the site has."""
    monkeypatch.setattr(timeutil, "now", lambda: NOW)
    _, result = asyncio.run(_session_call(_app(), "/kulturhus/mcp", "search_events",
                                          {"date_from": "2026-10-10", "date_to": "2026-10-11"}))

    payload = json.loads(result.content[0].text)
    assert payload["period"] == "lördag 10 oktober – söndag 11 oktober"
    assert payload["events"] == [] and payload["exhibitions"] == []


def test_site_lookup_failure_returns_503(monkeypatch):
    """If Typesense cannot be reached the endpoint says so instead of crashing."""
    class Unreachable(dict):
        def __missing__(self, name):
            raise ConnectionError("Typesense is down")

    monkeypatch.setattr(main, "typesense_client", SimpleNamespace(collections=Unreachable()))

    async def run():
        app = _app()
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                          base_url="http://localhost") as http:
                return await http.post("/kulturhus/mcp", json={})

    assert asyncio.run(run()).status_code == 503
