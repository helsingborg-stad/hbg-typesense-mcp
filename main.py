import hmac
import ipaddress
import logging
from contextlib import AsyncExitStack, asynccontextmanager

import uvicorn

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
import typesense
from pydantic_settings import (
    BaseSettings,
    SettingsConfigDict,
)
from typesense.configuration import NodeConfigDict, ConfigDict
from typesense.types.document import SearchParameters
from starlette.applications import Starlette
from starlette.routing import Mount, Route

from sites.server import SiteDispatcher, SiteRegistry, create_site_server

mcp = MCPServer("HBG Typesense MCP")


class Settings(BaseSettings, extra="ignore"):
    listen_host: str = "0.0.0.0"
    listen_port: int = 8000
    typesense_api_key: str = ""
    typesense_host: str = ""
    typesense_port: int = 8080
    typesense_protocol: str = "http"
    allowed_hosts: str = ""
    allowed_origins: str = ""
    log_dir: str = "logs"
    log_level: str = "INFO"
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5
    log_to_console: bool = True
    mcp_auth_token: str = ""
    disable_auth: bool = False
    enable_legacy_endpoint: bool = True
    site_cache_ttl: int = 600

    model_config = SettingsConfigDict(env_file=".env")


settings = Settings()

typesense_client = typesense.Client(
    ConfigDict(
        api_key=settings.typesense_api_key,
        nodes=[
            NodeConfigDict(
                host=settings.typesense_host,
                port=settings.typesense_port,
                protocol=settings.typesense_protocol,
            )
        ],
    )
)


class BearerTokenMiddleware:
    """Reject HTTP requests that lack a valid `Authorization: Bearer <token>` header."""

    def __init__(self, app, token: str):
        if not token:
            raise ValueError("MCP_AUTH_TOKEN must be set")
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        provided = dict(scope["headers"]).get(b"authorization", b"")
        if not hmac.compare_digest(provided, self.expected):
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="mcp"'),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": b'{"error":"unauthorized"}',
            })
            return

        await self.app(scope, receive, send)


def is_loopback(host: str) -> bool:
    """True if the listen address is only reachable from this machine."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def with_auth(app, settings: Settings):
    """Require the bearer token unless DISABLE_AUTH=true and the server only listens on loopback."""
    if not settings.disable_auth:
        return BearerTokenMiddleware(app, settings.mcp_auth_token)
    if not is_loopback(settings.listen_host):
        raise ValueError(
            f"DISABLE_AUTH=true is only allowed when LISTEN_HOST is a loopback address "
            f"(127.0.0.1, ::1 or localhost), not {settings.listen_host!r}.")
    logging.getLogger("hbg").warning(
        "DISABLE_AUTH=true: bearer token authentication is OFF (listening on %s only).",
        settings.listen_host)
    return app


@mcp.tool()
async def list_collections():
    """List available Typesense collections with compact metadata.

    Use when:
        - You need to discover which collections exist.
        - You need a lightweight overview before selecting a collection.

    Do not use when:
        - You need full schema and settings for one collection
          (use get_collection_info).
        - You need document-level search results (use search).

    Returns:
        list[dict]: One item per collection with:
            - name (str): Collection name.
            - num_documents (int): Number of indexed documents.
            - field_names (list[str]): Names of fields in the collection.

    Notes:
        - This tool returns a trimmed subset of collection metadata.
    """
    collections = typesense_client.collections.retrieve()

    trimmed = [
        {
            "name": col["name"],
            "num_documents": col["num_documents"],
            "field_names": [f['name'] for f in col["fields"] if 'name' in f],
        }
        for col in collections
    ]

    return trimmed


@mcp.tool()
async def get_collection_info(collection_name: str):
    """Get full schema and metadata for a single Typesense collection.

    Use when:
        - You need complete collection details (fields, defaults, settings).
        - You need to verify a collection exists before querying.

    Do not use when:
        - You only need an overview of all collections (use list_collections).
        - You need matching documents for a user query (use search).

    Args:
        collection_name (str): Exact name of the collection to describe.

    Returns:
        dict: Full collection metadata returned by Typesense.

    Raises:
        typesense.exceptions.ObjectNotFound: If the collection does not exist.
    """
    collection = typesense_client.collections[collection_name].retrieve()
    return collection


@mcp.tool()
async def search(
    collection_name: str,
    q: str | None = None,
    query_by: str = "post_title,content",
    filter_by: str = "",
    sort_by: str = "",
    page: int = 1,
    per_page: int = 10,
    include_fields: str = "",
    query: str | None = None,
):
    """Search documents in a Typesense collection using free-text query.

    Use when:
        - The user asks to find relevant documents by keywords.
        - You already know the target collection name.

    Do not use when:
        - You need collection discovery (use list_collections).
        - You need full collection schema/metadata (use get_collection_info).

    Args:
        collection_name (str): Exact name of the collection to search.
        q (str | None, optional): User search text (query). Alias: query.
        query_by (str, optional): Comma-separated list of fields to search.
            Defaults to "post_title,content".
        filter_by (str, optional): Optional filter expression to restrict results.
        sort_by (str, optional): Comma-separated list of fields+order (e.g., "post_date:desc") to sort by. Field must be marked as sortable in the collection schema.
        page (int, optional): Page number for paginated results. Defaults to 1.
        per_page (int, optional): Number of results per page. Defaults to 10.
        include_fields (str, optional): Comma-separated list of fields to include in results. Defaults to all fields.
        query (str | None, optional): Alias for q.

    Returns:
        dict: Typesense search response containing hits and metadata.

    Notes:
        - Searches the fields: post_title, content.
        - If no matches are found, returns a valid response with empty hits.
    """
    if q is not None and query is not None and q != query:
        raise ValueError(
            "Use either 'q' or 'query', not both with different values.")

    search_term = q if q is not None else query
    if search_term is None:
        raise ValueError("A search term is required. Provide 'q' or 'query'.")

    results = typesense_client.collections[collection_name].documents.search(
        SearchParameters(q=search_term, query_by=query_by, filter_by=filter_by, sort_by=sort_by,
                         page=page, per_page=per_page, include_fields=include_fields)
    )
    return results

def build_app(settings: Settings) -> Starlette:
    """Assemble all endpoints into one ASGI app.

    - /{collection}/mcp: one endpoint per site; the collection is fixed by the URL.
    - /mcp: legacy endpoint where the model passes collection_name (optional).
    """
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.allowed_hosts.split(","),
        allowed_origins=settings.allowed_origins.split(","),
    )
    http_options = dict(
        stateless_http=True,
        host=settings.listen_host,
        transport_security=transport_security,
    )

    def client():
        """Resolve the client at call time so tests can replace it."""
        return typesense_client

    registry = SiteRegistry(client, ttl=settings.site_cache_ttl)
    events_server = create_site_server(client, registry, with_events=True)
    basic_server = create_site_server(client, registry, with_events=False)
    servers = [events_server, basic_server]

    routes = [
        Mount(
            "/{collection}",
            app=SiteDispatcher(
                registry,
                events_app=events_server.streamable_http_app(**http_options),
                basic_app=basic_server.streamable_http_app(**http_options),
            ),
        ),
    ]
    if settings.enable_legacy_endpoint:
        routes.append(Route("/mcp", endpoint=mcp.streamable_http_app(**http_options)))
        servers.append(mcp)

    @asynccontextmanager
    async def lifespan(_app):
        """Run the session manager of every mounted MCP server."""
        async with AsyncExitStack() as stack:
            for server in servers:
                await stack.enter_async_context(server.session_manager.run())
            yield

    return Starlette(routes=routes, lifespan=lifespan)


if __name__ == "__main__":
    logger = logging.getLogger("hbg")
    logger.info(
        "Starting Typesense MCP on %s:%s with allowed hosts %s and allowed origins %s", settings.listen_host, settings.listen_port, settings.allowed_hosts, settings.allowed_origins)
    app = with_auth(build_app(settings), settings)
    try:
        uvicorn.run(
            app,
            host=settings.listen_host,
            port=settings.listen_port,
            log_level=settings.log_level.lower(),
        )
    except KeyboardInterrupt:
        logger.info("Stopped Typesense MCP")
