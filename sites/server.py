"""Per-site MCP servers and the ASGI dispatcher that serves them at /{collection}/mcp.

The collection comes from the URL, never from the model. Two MCPServer instances are
shared by all sites: one with the event tool and one without, chosen per collection
depending on whether its schema has event/exhibition fields.
"""

import logging
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import anyio.to_thread
from mcp.server import MCPServer
from starlette.responses import JSONResponse
from typesense.exceptions import ObjectNotFound, RequestMalformed

from sites import events, pages, timeutil

logger = logging.getLogger("hbg.sites")

current_collection: ContextVar[str] = ContextVar("current_collection")

COLLECTION_NAME = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")

ClientGetter = Callable[[], Any]


@dataclass(frozen=True)
class SiteInfo:
    """What a site's collection supports."""

    collection: str
    has_event_schedule: bool
    has_exhibitions: bool

    @property
    def has_events(self) -> bool:
        """True when the event tool is useful for this site."""
        return self.has_event_schedule or self.has_exhibitions


class SiteRegistry:
    """Look up collections and cache what they support.

    Field support is detected by probing a filter: Typesense rejects filters on
    fields it does not know, which works for explicit and auto-detected schemas alike.
    """

    def __init__(
        self,
        client: ClientGetter,
        ttl: float = 600,
        missing_ttl: float = 60,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._client = client
        self._ttl = ttl
        self._missing_ttl = missing_ttl
        self._clock = clock
        self._cache: dict[str, tuple[float, SiteInfo | None]] = {}

    async def get(self, collection: str) -> SiteInfo | None:
        """SiteInfo for an existing collection, None for an unknown or invalid name."""
        if not COLLECTION_NAME.match(collection):
            return None
        cached = self._cache.get(collection)
        if cached and cached[0] > self._clock():
            return cached[1]

        info = await anyio.to_thread.run_sync(self._load, collection)
        ttl = self._ttl if info else self._missing_ttl
        self._cache[collection] = (self._clock() + ttl, info)
        return info

    def _load(self, collection: str) -> SiteInfo | None:
        """Fetch the collection and probe its event fields (runs in a worker thread)."""
        target = self._client().collections[collection]
        try:
            target.retrieve()
        except ObjectNotFound:
            return None
        info = SiteInfo(
            collection=collection,
            has_event_schedule=self._supports(target, "schemaEvent.eventSchedule.{endDate:>0}"),
            has_exhibitions=self._supports(target, "schemaExhibitionEvent.endDate:>0"),
        )
        logger.info("Site %s: events=%s exhibitions=%s", collection,
                    info.has_event_schedule, info.has_exhibitions)
        return info

    @staticmethod
    def _supports(target: Any, filter_by: str) -> bool:
        """True if Typesense accepts a filter on the field."""
        try:
            target.documents.search(
                {"q": "*", "filter_by": filter_by, "per_page": 1, "include_fields": "id"}
            )
        except (RequestMalformed, ObjectNotFound):
            return False
        return True


SITE_INSTRUCTIONS = """\
Search tools for ONE website (a venue such as a museum, library, culture house or concert hall).
The website is fixed by this connection: never put the site's, organisation's or city's name
in a query. Every fact you give a visitor (titles, links, dates, times, prices, opening hours)
must come from these tools' results in this conversation; link to the page's `url`.
Use get_today before reasoning about any date ("today", "this weekend", "on the 5th").
"""

SITE_EVENTS_INSTRUCTIONS = SITE_INSTRUCTIONS + """\
Use search_events for what is on (events, exhibitions, dates) and search_site for everything
else (opening hours, directions, prices, café, accessibility, contact).
"""


def create_site_server(client: ClientGetter, registry: SiteRegistry, *, with_events: bool) -> MCPServer:
    """Build the MCP server used by every site, with or without the event tool."""
    server = MCPServer(
        "HBG site search",
        instructions=SITE_EVENTS_INSTRUCTIONS if with_events else SITE_INSTRUCTIONS,
    )

    def documents_search(params: dict) -> dict:
        """Search the current site's collection."""
        return client().collections[current_collection.get()].documents.search(params)

    @server.tool()
    async def get_today() -> dict:
        """Today's date, weekday and time in Sweden, plus common date ranges.

        Call this before interpreting any relative date ("today", "tomorrow",
        "this weekend", "next week", "on Saturday", "the 5th"). Never assume the
        current date or year.

        Returns:
            dict with date (YYYY-MM-DD), weekday (Swedish), time, text,
            tomorrow, this_weekend {date_from, date_to} (the rest of the weekend
            if it is already Saturday or Sunday) and next_week {date_from, date_to}.
        """
        return timeutil.today_info(timeutil.now())

    @server.tool()
    async def search_site(queries: list[str] | str, limit: int = pages.DEFAULT_RESULTS) -> dict:
        """Search the website's pages for general information about the venue.

        Use for opening hours, address and directions, parking, restaurant/café,
        shop, entrance fees, accessibility, contact details, rooms and similar.

        Search is keyword-based, so send 2-4 short Swedish keyword variants in one
        call, e.g. ["öppettider", "öppet", "helgdagar"] or ["parkering", "hitta hit",
        "buss"]. Never include dates, weekdays or the site's name in a query.

        Args:
            queries: One or more short keyword queries (a list is best).
            limit: Maximum number of pages to return (1-10, default 5).

        Returns:
            dict with `results`: [{title, url, excerpt}], best match first. The
            excerpt is the part of the page that matches; it may not contain the
            answer, in which case try other keywords once before saying so.
        """
        return await anyio.to_thread.run_sync(
            lambda: pages.search_pages(documents_search, queries, limit)
        )

    if with_events:
        @server.tool()
        async def search_events(
            date_from: str | None = None,
            date_to: str | None = None,
            topic: str | None = None,
        ) -> dict:
            """Find events and exhibitions on the website for a period.

            Dates are YYYY-MM-DD in Swedish time; get them from get_today.
              - today / one day: date_from only
              - a period ("this weekend", "next week"): date_from and date_to (inclusive)
              - "what's coming up": no dates (next occurrence of upcoming events)
              - past periods work too ("last week")

            Args:
                date_from: First day, YYYY-MM-DD.
                date_to: Last day (inclusive), YYYY-MM-DD. Defaults to date_from.
                topic: Optional keyword(s) such as "barn", "jazz", "workshop".
                    Leave empty for everything in the period.

            Returns:
                dict with `period` (text), `events` and `exhibitions` (only those the
                site has). Each event has title, url and either `occurrences`
                (every occurrence in the period, with `date` and ready-made Swedish
                `when` text; `already_ended` marks ones that are over) or, without
                dates, `next` and `more_occurrences`. Each exhibition has title, url,
                first_day, last_day and Swedish `shown` text. Mention every entry.
                Prices, age limits and descriptions are NOT included: refer to the url.
            """
            site = await registry.get(current_collection.get())
            return await anyio.to_thread.run_sync(
                lambda: events.find_events(
                    documents_search,
                    has_event_schedule=site.has_event_schedule if site else True,
                    has_exhibitions=site.has_exhibitions if site else True,
                    date_from=date_from,
                    date_to=date_to,
                    topic=topic,
                    now=timeutil.now(),
                )
            )

    return server


class SiteDispatcher:
    """ASGI app mounted at /{collection}: picks the site server and sets the collection."""

    def __init__(self, registry: SiteRegistry, events_app: Any, basic_app: Any):
        self.registry = registry
        self.events_app = events_app
        self.basic_app = basic_app

    async def __call__(self, scope, receive, send):
        collection = scope.get("path_params", {}).get("collection", "")
        try:
            info = await self.registry.get(collection)
        except Exception:
            logger.exception("Could not look up site %s in Typesense", collection)
            response = JSONResponse({"error": "search service unavailable"}, status_code=503)
            await response(scope, receive, send)
            return
        if info is None:
            response = JSONResponse({"error": f"unknown site '{collection}'"}, status_code=404)
            await response(scope, receive, send)
            return

        app = self.events_app if info.has_events else self.basic_app
        token = current_collection.set(collection)
        try:
            await app(scope, receive, send)
        finally:
            current_collection.reset(token)
