# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

MCP (Model Context Protocol) server that wraps Typesense search for Helsingborg's websites. One instance serves every site: each Typesense collection has its own endpoint `/{collection}/mcp` with purpose-built tools, served over stateless HTTP using the MCP SDK. The old `/mcp` endpoint, where the model passes `collection_name`, is kept for migration.

## Commands

```bash
# Install dependencies
uv sync --frozen

# Run the server
uv run main.py

# Run locally without a bearer token (loopback only; refuses to start otherwise)
DISABLE_AUTH=true LISTEN_HOST=127.0.0.1 uv run main.py

# Docker
docker build -t hbg-typesense-mcp .
docker run -p 8000:8000 -e TYPESENSE_API_KEY=xxx -e TYPESENSE_HOST=xxx -e MCP_AUTH_TOKEN=xxx hbg-typesense-mcp

# Docker Compose (Traefik + Let's Encrypt)
# Set DOMAIN and ACME_EMAIL in .env first
docker compose up --build -d
docker compose logs -f
docker compose down
```

## Architecture

Settings, auth, the legacy tools and app assembly (`build_app`) live in `main.py`; per-site endpoints live in `sites/`:
- **`sites/server.py`** — `SiteRegistry` checks that a collection exists and probes whether it has event/exhibition fields (cached). `SiteDispatcher` is mounted at `/{collection}`, sets the `current_collection` contextvar and forwards to one of two shared `MCPServer`s (with or without `search_events`). The tools read the collection from that contextvar and never take it as a parameter.
- **`sites/events.py`** — pure logic for `search_events`: date windows in Swedish time, Typesense filters, paging, occurrence selection and Swedish formatting.
- **`sites/pages.py`** — `search_site`: runs several queries, merges them with reciprocal rank fusion, and turns HTML into excerpts.
- **`sites/timeutil.py`** — Europe/Stockholm helpers (`timeutil.now()` is patched in tests).
- **Settings** — `pydantic-settings` `BaseSettings` class loading from `.env` file. Required: `typesense_api_key`, `typesense_host`, `mcp_auth_token`.
- **Auth** — `BearerTokenMiddleware` wraps the whole ASGI app; every HTTP request must send `Authorization: Bearer <MCP_AUTH_TOKEN>` or gets a 401. The server refuses to start if the token is empty. `with_auth()` applies it; the only bypass is `DISABLE_AUTH=true`, which is refused unless `LISTEN_HOST` is a loopback address (`127.0.0.1`, `::1`, `localhost`), so it cannot be used in Docker or behind Traefik.
- **MCP server** — `FastMCP` configured for stateless HTTP with JSON responses and DNS rebinding protection. Configurable `allowed_hosts`/`allowed_origins`.
- **Typesense client** — Initialized from settings, searches the configured collection across `post_title` and `content` fields.
- **ASGI app** — `build_app()` returns a Starlette app with the site mount and the legacy route; its lifespan runs every MCP server's session manager. Wrapped by `with_auth()` (normally `BearerTokenMiddleware`) and served by uvicorn directly.

## Logging

`setup_logging()` (from `src/logger/setup.py`) configures the root logger at import time in `main.py`, so it also applies under `--reload` and to library loggers (uvicorn, mcp). Timestamps are ISO 8601 in UTC. Handlers, all writing to `LOG_DIR` (default `logs/`, gitignored):
- **`app.log`** — `RotatingFileHandler`, everything *below* ERROR (filtered by `BelowErrorFilter`).
- **`error.log`** — plain `FileHandler`, ERROR and above with full tracebacks.
- **stderr** — same formatter, disable with `LOG_TO_CONSOLE=false`.

`uvicorn.run()` is called with `log_config=None` and `access_log=False`; `RequestLoggingMiddleware` is the single source of request logs (`METHOD /path <status> <ms> client=<ip>`, at ERROR for 5xx and unhandled exceptions).

Every `@mcp.tool()` function must also be decorated with `@log_tool_errors` (applied *below* `@mcp.tool()`). FastMCP converts tool exceptions into an error result over HTTP 200, so without it failures never reach `error.log`.

## Environment Variables

See `.env.example` for all available variables. Copy to `.env` and fill in required values. `ALLOWED_HOSTS` and `ALLOWED_ORIGINS` are JSON-formatted lists.

## Conventions

- Python 3.11+, managed with `uv`
- Commit messages use emoji prefixes (e.g. `✨ Feat:`, `🎉 Init:`)
