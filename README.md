# HBG Typesense MCP server

MCP server for searching Helsingborg's websites, indexed in Typesense.

## Endpoints

One instance serves every site. Each Typesense collection gets its own URL:

```
https://<host>/<collection>/mcp      e.g. https://<host>/dunkerskulturhus/mcp
```

The collection is fixed by the URL, so prompts and skills never need to name it.
Every request needs `Authorization: Bearer <MCP_AUTH_TOKEN>`.

For local testing you can turn the token check off with `DISABLE_AUTH=true`. The
server then refuses to start unless `LISTEN_HOST` is a loopback address:

```
DISABLE_AUTH=true LISTEN_HOST=127.0.0.1 uv run main.py
```

| Tool | Description |
|---|---|
| `get_today` | Today's date and weekday in Sweden, plus ready-made ranges (tomorrow, this weekend, next week). |
| `search_site` | General page search. Takes several keyword variants in one call, merges the hits and returns a readable excerpt per page. |
| `search_events` | Events and exhibitions for a period given as `YYYY-MM-DD` dates. Swedish time, filters, paging and occurrence selection are handled by the server, and dates come back as Swedish text. Only listed for collections that have event or exhibition fields. |

Whether a collection has events is detected automatically (by probing the
`schemaEvent.eventSchedule` and `schemaExhibitionEvent` fields) and cached for
`SITE_CACHE_TTL` seconds. Unknown collections return 404.

The old endpoint `/mcp` (tools `list_collections`, `get_collection_info` and `search`
with `collection_name`) is kept while clients migrate. Turn it off with
`ENABLE_LEGACY_ENDPOINT=false`.

A skill written for the new tools is in `skill-files/helsingborg-sajt.md`.

## Tests

Run all tests from the project root:

```bash
uv run pytest
```

uv installs the development dependencies automatically. Tests use a fake
Typesense client and do not require a running Typesense server or API credentials.

## Publishing the Docker image

In GitHub Actions, run **Publish Docker image** manually and select the branch
or tag to build. The workflow publishes the selected revision to
`ghcr.io/helsingborg-stad/hbg-typesense-mcp`, tagged with the selected branch
or tag name. Characters that are invalid in Docker tags, such as `/`, are
replaced with `-`; names that normalize to the same tag will overwrite it.
The workflow does not automatically publish a `latest` tag.

The workflow uses `GITHUB_TOKEN` with permission to write packages. Package
visibility and access can be managed in the GitHub Container Registry settings.
