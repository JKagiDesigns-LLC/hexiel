"""http: API calls with auth from the secrets store, OpenAPI exploration, HTML tables, RSS.

No network here: every request goes through a stub transport, so the tests cover hexiel's own
behaviour — the header the auth puts on the request, the JSON body, the answer cap, the spec card,
the table reader, the feed reader."""

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import httptool as H
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext


def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


def call(args, c):
    """Through the tool's own dispatcher: a plain error line is part of the contract."""
    return H.http_tool().run(args, c)


class Stub:
    """A transport that answers from a table of (method, path) -> (status, body, content-type)."""

    def __init__(self, routes: dict, seen: list):
        self.routes = routes
        self.seen = seen

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        key = (request.method, request.url.path)
        status, body, ctype = self.routes.get(key, (404, "not found", "text/plain"))
        return httpx.Response(status, text=body, headers={"content-type": ctype})


@pytest.fixture
def wire(monkeypatch):
    seen: list = []

    def install(routes: dict):
        stub = Stub(routes, seen)
        transport = httpx.MockTransport(stub.handler)
        real_client = httpx.Client

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "Client", fake_client)
        return seen

    return install


# ---------------------------------------------------------------- op=call


def test_call_returns_the_json_answer(tmp_path, wire):
    seen = wire(
        {
            ("GET", "/pets"): (
                200,
                json.dumps([{"id": 1, "name": "rex"}]),
                "application/json",
            )
        }
    )
    out = H.call({"url": "https://api.test/pets"}, ctx(tmp_path))
    assert not out.is_error and '"name": "rex"' in out.text
    assert "200 OK (json)" in out.text
    assert seen[0].headers["user-agent"].startswith("hexiel-agent")


def test_call_sends_query_parameters(tmp_path, wire):
    seen = wire({("GET", "/pets"): (200, "[]", "application/json")})
    H.call(
        {"url": "https://api.test/pets", "params": {"limit": 5, "q": "cat"}},
        ctx(tmp_path),
    )
    assert "limit=5" in str(seen[0].url) and "q=cat" in str(seen[0].url)


def test_call_posts_a_json_body(tmp_path, wire):
    seen = wire({("POST", "/pets"): (201, '{"id": 2}', "application/json")})
    out = H.call(
        {"url": "https://api.test/pets", "method": "post", "body": {"name": "new"}},
        ctx(tmp_path),
    )
    assert not out.is_error and "201" in out.text
    assert seen[0].method == "POST" and json.loads(seen[0].content) == {"name": "new"}
    assert seen[0].headers["content-type"] == "application/json"


def test_call_reports_an_error_status_with_the_body(tmp_path, wire):
    wire({("GET", "/nope"): (404, '{"error": "no such pet"}', "application/json")})
    out = H.call({"url": "https://api.test/nope"}, ctx(tmp_path))
    assert out.is_error and "404" in out.text and "no such pet" in out.text


def test_call_strips_html_down_to_text(tmp_path, wire):
    wire(
        {
            ("GET", "/page"): (
                200,
                "<html><body><h1>Title</h1><p>Body</p></body></html>",
                "text/html",
            )
        }
    )
    out = H.call({"url": "https://api.test/page"}, ctx(tmp_path))
    assert "Title" in out.text and "<h1>" not in out.text


def test_call_needs_a_url(tmp_path):
    out = call({"op": "call"}, ctx(tmp_path))
    assert out.is_error and "url" in out.text


def test_call_reports_an_unusable_url(tmp_path):
    out = call({"op": "call", "url": "ht!tp://bad"}, ctx(tmp_path))
    assert out.is_error and "URL" in out.text


def test_big_json_answer_is_saved_for_offset_reading(tmp_path, wire):
    big = json.dumps([{"i": i} for i in range(3000)])
    wire({("GET", "/big"): (200, big, "application/json")})
    out = H.call({"url": "https://api.test/big"}, ctx(tmp_path))
    assert "saved to" in out.text
    saved = list((tmp_path / ".hexiel" / "http").glob("*.json"))
    assert saved and json.loads(saved[0].read_text()) == json.loads(big)


# ---------------------------------------------------------------- auth


def test_auth_reads_the_secret_and_sends_a_bearer_token(tmp_path, wire, monkeypatch):
    monkeypatch.setenv("PET_TOKEN", "s3cret")
    seen = wire({("GET", "/me"): (200, "{}", "application/json")})
    H.call({"url": "https://api.test/me", "auth": "PET_TOKEN"}, ctx(tmp_path))
    assert seen[0].headers["authorization"] == "Bearer s3cret"


def test_auth_as_a_query_parameter(tmp_path, wire, monkeypatch):
    monkeypatch.setenv("PET_KEY", "abc123")
    seen = wire({("GET", "/me"): (200, "{}", "application/json")})
    H.call(
        {
            "url": "https://api.test/me",
            "auth": "PET_KEY",
            "auth_scheme": "query",
            "auth_param": "api_key",
        },
        ctx(tmp_path),
    )
    assert (
        "api_key=abc123" in str(seen[0].url) and "authorization" not in seen[0].headers
    )


def test_auth_header_scheme_and_custom_header(tmp_path, wire, monkeypatch):
    monkeypatch.setenv("PET_KEY", "xyz")
    seen = wire({("GET", "/me"): (200, "{}", "application/json")})
    H.call(
        {
            "url": "https://api.test/me",
            "auth": "PET_KEY",
            "auth_scheme": "header",
            "auth_header": "X-Api-Key",
        },
        ctx(tmp_path),
    )
    assert seen[0].headers["x-api-key"] == "xyz"


def test_missing_secret_says_how_to_store_one(tmp_path):
    out = call(
        {"op": "call", "url": "https://api.test/me", "auth": "NOT_SET_ANYWHERE"},
        ctx(tmp_path),
    )
    assert out.is_error and "auth set" in out.text


def test_bad_auth_scheme_lists_the_schemes(tmp_path):
    out = call(
        {
            "op": "call",
            "url": "https://api.test/me",
            "auth": "NOPE",
            "auth_scheme": "nod",
        },
        ctx(tmp_path),
    )
    assert out.is_error and "bearer" in out.text  # the scheme list, never a value


# ---------------------------------------------------------------- op=openapi


SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "Pet API", "version": "1.0"},
    "servers": [{"url": "https://api.pets.test/v1"}],
    "security": [{"bearerAuth": []}],
    "paths": {
        "/pets": {
            "get": {
                "summary": "List pets",
                "parameters": [
                    {"name": "limit", "in": "query", "schema": {"type": "integer"}}
                ],
            },
            "post": {
                "summary": "Add a pet",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "age": {"type": "integer"},
                                },
                            }
                        }
                    }
                },
            },
        },
        "/pets/{id}": {"get": {"summary": "One pet"}},
    },
}


def test_openapi_lists_endpoints_with_parameters(tmp_path):
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    out = H.openapi({"spec": str(spec)}, ctx(tmp_path))
    assert not out.is_error
    assert "GET /pets — List pets" in out.text
    assert "limit: integer in query" in out.text
    assert "POST /pets — Add a pet" in out.text and "name, age" in out.text
    assert "base url: https://api.pets.test/v1" in out.text
    assert "auth" in out.text.lower() and "auth set" in out.text


def test_openapi_filter_narrows_the_list(tmp_path):
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    out = H.openapi({"spec": str(spec), "filter": "add"}, ctx(tmp_path))
    assert "Add a pet" in out.text and "List pets" not in out.text


def test_openapi_fetches_a_spec_url(tmp_path, wire):
    wire({("GET", "/openapi.json"): (200, json.dumps(SPEC), "application/json")})
    out = H.openapi({"spec": "https://api.pets.test/openapi.json"}, ctx(tmp_path))
    assert "GET /pets" in out.text


def test_openapi_refuses_a_non_spec(tmp_path, wire):
    wire({("GET", "/page"): (200, "<html>hi</html>", "text/html")})
    out = call({"op": "openapi", "spec": "https://api.pets.test/page"}, ctx(tmp_path))
    assert out.is_error and "OpenAPI" in out.text


def test_openapi_missing_file(tmp_path):
    out = call({"op": "openapi", "spec": "nope.json"}, ctx(tmp_path))
    assert out.is_error and "no such spec file" in out.text


# ---------------------------------------------------------------- op=tables


PAGE = """<html><body>
<h1>Report</h1>
<table><tr><th>Region</th><th>Sales</th></tr>
<tr><td>North</td><td>100</td></tr>
<tr><td>South</td><td>250</td></tr></table>
<table><tr><td>a</td><td>b</td></tr><tr><td>1</td><td>2</td></tr></table>
</body></html>"""


def test_tables_writes_csv_files(tmp_path, wire):
    wire({("GET", "/report"): (200, PAGE, "text/html")})
    out = H.tables({"url": "https://site.test/report"}, ctx(tmp_path))
    assert not out.is_error and "2 CSV file(s)" in out.text
    first = (tmp_path / "tables" / "table-1.csv").read_text()
    assert first.splitlines()[0] == "Region,Sales" and "North,100" in first


def test_tables_index_picks_one(tmp_path, wire):
    wire({("GET", "/report"): (200, PAGE, "text/html")})
    out = H.tables({"url": "https://site.test/report", "index": 1}, ctx(tmp_path))
    assert "table 2:" in out.text  # numbered as the page ordered it
    written = sorted(p.name for p in (tmp_path / "tables").glob("*.csv"))
    assert written == ["table-2.csv"]


def test_tables_out_of_range_index(tmp_path, wire):
    wire({("GET", "/report"): (200, PAGE, "text/html")})
    out = H.tables({"url": "https://site.test/report", "index": 9}, ctx(tmp_path))
    assert out.is_error and "out of range" in out.text


def test_tables_none_on_the_page(tmp_path, wire):
    wire({("GET", "/plain"): (200, "<p>no tables</p>", "text/html")})
    out = H.tables({"url": "https://site.test/plain"}, ctx(tmp_path))
    assert out.is_error and "no HTML tables" in out.text


def test_table_reader_survives_broken_html():
    rows = H._tables_of("<table><tr><td>a<td>b<tr><td>1<td>2</table>")
    assert rows and rows[0][0] == ["a", "b"]


# ---------------------------------------------------------------- op=rss


RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>Feed</title>
<item><title>First post</title><link>https://site.test/1</link>
<pubDate>Mon, 01 Dec 2026 10:00:00 GMT</pubDate>
<description>A short summary</description></item>
<item><title>Second post</title><link>https://site.test/2</link></item>
</channel></rss>"""

ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>Atom feed</title>
<entry><title>Hello</title><link href="https://site.test/atom-1"/>
<updated>2026-12-02T09:00:00Z</updated><summary>Atom summary</summary></entry>
</feed>"""


def test_rss_lists_items(tmp_path, wire):
    wire({("GET", "/feed.xml"): (200, RSS, "application/rss+xml")})
    out = H.rss({"url": "https://site.test/feed.xml"}, ctx(tmp_path))
    assert "2 item(s)" in out.text
    assert "First post" in out.text and "https://site.test/1" in out.text
    assert "A short summary" in out.text


def test_atom_entries_are_read_too(tmp_path, wire):
    wire({("GET", "/feed"): (200, ATOM, "application/atom+xml")})
    out = H.rss({"url": "https://site.test/feed"}, ctx(tmp_path))
    assert (
        "Hello" in out.text
        and "https://site.test/atom-1" in out.text
        and "Atom summary" in out.text
    )


def test_rss_limit(tmp_path, wire):
    wire({("GET", "/feed.xml"): (200, RSS, "application/rss+xml")})
    out = H.rss({"url": "https://site.test/feed.xml", "limit": 1}, ctx(tmp_path))
    assert "First post" in out.text and "Second post" not in out.text


def test_rss_reports_a_page_with_no_items(tmp_path, wire):
    wire({("GET", "/page"): (200, "<html><body>hi</body></html>", "text/html")})
    out = H.rss({"url": "https://site.test/page"}, ctx(tmp_path))
    assert out.is_error and "no items" in out.text


def test_rss_refuses_a_feed_that_declares_an_entity(tmp_path, wire):
    """A feed is the least trusted input the tool has: a DTD inside it must not reach the parser."""
    evil = (
        '<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        "<rss><channel><item><title>&x;</title></item></channel></rss>"
    )
    wire({("GET", "/evil"): (200, evil, "application/rss+xml")})
    out = call({"op": "rss", "url": "https://site.test/evil"}, ctx(tmp_path))
    assert out.is_error and "not a readable feed" in out.text


def test_rss_rejects_unreadable_xml(tmp_path, wire):
    wire({("GET", "/broken"): (200, "<rss><channel><item>", "application/rss+xml")})
    out = call({"op": "rss", "url": "https://site.test/broken"}, ctx(tmp_path))
    assert out.is_error and "not a readable feed" in out.text


# ---------------------------------------------------------------- the tool surface


def test_unknown_op_lists_the_ops(tmp_path):
    out = H.http_tool().run({"op": "fetch"}, ctx(tmp_path))
    assert out.is_error and "call" in out.text and "openapi" in out.text


def test_tool_definition_is_wired():
    tool = H.http_tool()
    assert tool.name == "http"
    assert set(tool.parameters["properties"]["op"]["enum"]) == {
        "call",
        "openapi",
        "tables",
        "rss",
    }
    assert tool.readonly is False  # tables writes CSV, big answers are cached


def test_web_group_includes_http():
    from hexiel import toolsets

    assert "http" in [t.name for t in toolsets._group_tools("web")]
