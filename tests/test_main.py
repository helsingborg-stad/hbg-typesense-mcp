import asyncio
from types import SimpleNamespace

import pytest

import main


class FakeDocuments:
    """Record search parameters and return a fixed response without network access."""

    def __init__(self):
        """Initialize the recorded search parameters."""
        self.last_params = None

    def search(self, params):
        """Record the supplied parameters and return fake search hits."""
        self.last_params = params
        return {"hits": [{"id": 1}]}


@pytest.fixture
def fake_documents(monkeypatch):
    """Replace the Typesense client for one test and restore it automatically."""
    documents = FakeDocuments()
    client = SimpleNamespace(collections={"demo": SimpleNamespace(documents=documents)})
    monkeypatch.setattr(main, "typesense_client", client)
    return documents


@pytest.mark.parametrize(
    "search_arguments, expected_query",
    [
        pytest.param({"query": "sunshine"}, "sunshine", id="query-alias"),
        pytest.param({"q": "sunshine"}, "sunshine", id="q-parameter"),
        pytest.param(
            {"q": "sunshine", "query": "sunshine"},
            "sunshine",
            id="matching-aliases",
        ),
        pytest.param({"q": ""}, "", id="empty-query"),
    ],
)
def test_search_forwards_query_and_returns_hits(
    fake_documents, search_arguments, expected_query
):
    """Accept either query parameter and return the Typesense response."""
    result = asyncio.run(main.search("demo", **search_arguments))

    assert result["hits"] == [{"id": 1}]
    assert fake_documents.last_params["q"] == expected_query


@pytest.mark.parametrize(
    "search_arguments, expected_message",
    [
        pytest.param(
            {},
            "A search term is required. Provide 'q' or 'query'.",
            id="missing-query",
        ),
        pytest.param(
            {"q": "sunshine", "query": "rain"},
            "Use either 'q' or 'query', not both with different values.",
            id="conflicting-aliases",
        ),
    ],
)
def test_search_rejects_invalid_queries_before_calling_typesense(
    fake_documents, search_arguments, expected_message
):
    """Reject missing or conflicting queries without contacting Typesense."""
    with pytest.raises(ValueError) as error:
        asyncio.run(main.search("demo", **search_arguments))

    assert str(error.value) == expected_message
    assert fake_documents.last_params is None


async def _ok_app(scope, receive, send):
    """Minimal downstream ASGI app that always answers 200."""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _call(app, headers):
    """Run one HTTP request through an ASGI app and return the response status."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "headers": headers}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


@pytest.mark.parametrize(
    "headers, expected_status",
    [
        pytest.param([(b"authorization", b"Bearer secret")], 200, id="valid-token"),
        pytest.param([(b"authorization", b"Bearer wrong")], 401, id="wrong-token"),
        pytest.param([(b"authorization", b"secret")], 401, id="missing-scheme"),
        pytest.param([], 401, id="no-header"),
    ],
)
def test_bearer_token_middleware(headers, expected_status):
    """Only requests carrying the configured bearer token reach the app."""
    app = main.BearerTokenMiddleware(_ok_app, "secret")

    assert _call(app, headers) == expected_status


def test_bearer_token_middleware_requires_token():
    """Refuse to start without a configured token."""
    with pytest.raises(ValueError):
        main.BearerTokenMiddleware(_ok_app, "")


@pytest.mark.parametrize(
    "disable_auth, host, token, headers, expected_status",
    [
        pytest.param(True, "127.0.0.1", "", [], 200, id="disabled-on-loopback"),
        pytest.param(True, "::1", "secret", [], 200, id="disabled-ignores-token"),
        pytest.param(True, "localhost", "", [], 200, id="disabled-on-localhost"),
        pytest.param(False, "127.0.0.1", "secret", [], 401, id="enabled-requires-token"),
        pytest.param(False, "0.0.0.0", "secret", [(b"authorization", b"Bearer secret")], 200,
                     id="enabled-valid-token"),
    ],
)
def test_with_auth_is_off_only_with_disable_auth(disable_auth, host, token, headers, expected_status):
    """DISABLE_AUTH=true on a loopback address lets requests through without a token."""
    settings = main.Settings(disable_auth=disable_auth, listen_host=host, mcp_auth_token=token)

    assert _call(main.with_auth(_ok_app, settings), headers) == expected_status


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "mcp.example.org"])
def test_disable_auth_refuses_non_loopback_hosts(host):
    """Auth can never be turned off on an address reachable from other machines."""
    settings = main.Settings(disable_auth=True, listen_host=host, mcp_auth_token="secret")

    with pytest.raises(ValueError, match="loopback"):
        main.with_auth(_ok_app, settings)


def test_with_auth_requires_token_when_enabled():
    """Without DISABLE_AUTH the server still refuses to start without a token."""
    with pytest.raises(ValueError):
        main.with_auth(_ok_app, main.Settings(disable_auth=False, mcp_auth_token=""))
