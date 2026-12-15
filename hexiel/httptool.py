"""The `http` tool: call an API, explore an OpenAPI spec, turn HTML tables into CSV, read RSS.

`web_fetch` (tools.py) already reads a page as text. This is the tool for *data* on the web:

  op=call      one HTTP request with a method, JSON body and auth from the secrets store; the answer
               comes back as JSON (or text/CSV), capped, with the status and the content type
  op=openapi   an OpenAPI/Swagger document → the endpoints, their parameters and what they return,
               so the model can call one without guessing (spec= a URL or a file)
  op=tables    the HTML tables on a page → CSV files (or one table by index)
  op=rss       an RSS or Atom feed → its items (title, link, date, summary)

Auth never appears in the request the model writes: `auth=` names a *secret* ("GITHUB_TOKEN"), and
the value is read from the environment or hexiel's secrets store and put in the right header
(`Bearer`, or the scheme the spec's security scheme asks for)."""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

from .dataformats import safe_xml_root
from .tools import ToolDef, ToolResult, _resolve_path, html_to_text, text_result

MAX_BODY = 20_000  # characters of an answer the model sees
MAX_TABLES = 12  # tables one op=tables call lists or writes
TIMEOUT = 40  # seconds for one request: long enough for a slow API, short enough to stay useful
UA = {"user-agent": "hexiel-agent/0.1 (+local)"}
SECRETS_HINT = (
    "auth names a *secret*, not a value: store one with `hexiel auth set NAME` "
    "(or export NAME=...) and pass auth=NAME"
)


class HttpToolError(ValueError):
    """A problem the caller can act on: said as one line, never a traceback."""


# ---------------------------------------------------------------- auth from the secrets store


def secret_value(name: str) -> str:
    """The secret called `name` from the environment or hexiel's key store (never from the model)."""
    import os

    name = str(name or "").strip()
    if not name:
        return ""
    if os.environ.get(name):
        return os.environ[name]
    try:
        from . import auth

        return str(auth.keys().get(name, ""))
    except Exception:  # noqa: BLE001 - no store is fine, the error below says what to do
        return ""


def _auth_headers(args: dict) -> dict:
    """Headers for `auth=` (a secret name) and `headers=` (plain extras the model may set)."""
    out: dict = {}
    for key, value in (args.get("headers") or {}).items():
        out[str(key)] = str(value)
    name = str(args.get("auth") or "").strip()
    if not name:
        return out
    scheme = str(args.get("auth_scheme") or "bearer").lower()
    if scheme not in ("bearer", "basic", "header", "query", "none"):
        raise HttpToolError(
            f"auth_scheme must be bearer, basic, header, query or none (got {scheme!r})"
        )
    value = secret_value(name)
    if not value:
        raise HttpToolError(f"no secret called {name!r} — {SECRETS_HINT}")
    if scheme == "bearer":
        out["Authorization"] = f"Bearer {value}"
    elif scheme == "basic":
        out["Authorization"] = f"Basic {value}"
    elif scheme == "header":
        out[str(args.get("auth_header") or "Authorization")] = value
    elif scheme == "query":
        out["__query__" + str(args.get("auth_param") or "api_key")] = value
    return out


def _split_query_headers(headers: dict, params: dict) -> tuple[dict, dict]:
    """Auth sent as a query parameter is marked with a prefix so it never lands in a header."""
    params = dict(params or {})
    for key, value in list(headers.items()):
        if key.startswith("__query__"):
            params[key.removeprefix("__query__")] = value
            del headers[key]
    return headers, params


# ---------------------------------------------------------------- op=call


def _body_text(resp: httpx.Response) -> tuple[str, str]:
    """(text for the model, format) — JSON pretty-printed when the answer is JSON."""
    ctype = resp.headers.get("content-type", "")
    body = resp.text
    if "json" in ctype or body.lstrip()[:1] in ("{", "["):
        try:
            parsed = resp.json()
        except ValueError:
            return body[:MAX_BODY], "text"
        text = json.dumps(parsed, indent=2, ensure_ascii=False)[:MAX_BODY]
        return text, "json"
    if "html" in ctype:
        return html_to_text(body)[:MAX_BODY], "html"
    return body[:MAX_BODY], "text"


def request(args: dict) -> tuple[httpx.Response, str]:
    """One prepared request. Raises HttpToolError with a message the model can act on."""
    url = str(args.get("url") or "").strip()
    if not url:
        raise HttpToolError("give url=")
    if "://" not in url:
        url = "https://" + url
    method = str(args.get("method") or ("POST" if args.get("body") else "GET")).upper()
    headers = UA | _auth_headers(args)
    headers, params = _split_query_headers(headers, args.get("params") or {})
    kwargs: dict = {"params": params or None, "headers": headers, "timeout": TIMEOUT}
    body = args.get("body")
    if body is not None:
        if isinstance(body, (dict, list)):
            kwargs["json"] = body
            headers.setdefault("content-type", "application/json")
        else:
            kwargs["content"] = str(body)
            headers.setdefault(
                "content-type", str(args.get("content_type") or "text/plain")
            )
    try:
        with httpx.Client(follow_redirects=True, timeout=TIMEOUT) as client:
            resp = client.request(method, url, **kwargs)
    except httpx.InvalidURL as exc:
        raise HttpToolError(f"not a usable URL: {exc}") from None
    except httpx.HTTPError as exc:
        raise HttpToolError(f"the request failed: {exc}") from None
    return resp, method


def call(args: dict, ctx) -> ToolResult:
    resp, method = request(args)
    text, fmt = _body_text(resp)
    status = f"{resp.status_code} {resp.reason_phrase}"
    line = f"{method} {resp.url} -> {status} ({fmt})"
    if resp.status_code >= 400:
        return text_result(f"{line}\n{text[:4000]}", True)
    # JSON answers are also parked on disk: a big list is cheaper to read with offset/limit than to re-fetch
    if len(resp.text) > len(text) and args.get("save") is not False:
        try:
            name = re.sub(
                r"[^A-Za-z0-9]+", "-", str(resp.url).removeprefix("https://")
            ).strip("-")[:80]
            path = Path(ctx.cwd) / ".hexiel" / "http" / f"{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(resp.text)
            text += f"\n… full answer ({len(resp.text)} chars) saved to {path}"
        except OSError:  # the answer is the point; the on-disk copy is a convenience
            pass
    return text_result(f"{line}\n{text}")


# ---------------------------------------------------------------- op=openapi


def _load_spec(source: str, ctx) -> dict:
    raw = str(source or "").strip()
    if not raw:
        raise HttpToolError("give spec= (an OpenAPI document: a URL or a file)")
    if raw.startswith(("http://", "https://")):
        resp, _method = request({"url": raw})
        if resp.status_code >= 400:
            raise HttpToolError(
                f"could not fetch the spec: {resp.status_code} {resp.reason_phrase}"
            )
        try:
            return resp.json()
        except ValueError:
            raise HttpToolError(
                "the URL did not return a JSON OpenAPI document"
            ) from None
    path = _resolve_path(raw, ctx)
    if not path.is_file():
        raise HttpToolError(f"no such spec file: {path}")
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise HttpToolError(f"could not read the spec: {exc}") from None


def _spec_base(doc: dict, source: str) -> str:
    servers = doc.get("servers") or []
    if servers and servers[0].get("url"):
        return str(servers[0]["url"]).rstrip("/")
    host = doc.get("host")
    if host:  # Swagger 2.0
        scheme = (doc.get("schemes") or ["https"])[0]
        return f"{scheme}://{host}{doc.get('basePath', '')}".rstrip("/")
    if source.startswith("http"):
        return (
            source.split("/", 3)[:3]
            and "https://" + source.split("//", 1)[1].split("/", 1)[0]
        )
    return ""


def _param_line(param: dict) -> str:
    where = param.get("in", "query")
    required = " (required)" if param.get("required") else ""
    kind = param.get("type") or (param.get("schema") or {}).get("type") or "any"
    return f"{param.get('name')}: {kind} in {where}{required}"


def openapi(args: dict, ctx) -> ToolResult:
    doc = _load_spec(args.get("spec"), ctx)
    paths = doc.get("paths") or {}
    if not isinstance(paths, dict):
        raise HttpToolError("this OpenAPI document has no `paths` — is it a spec?")
    base = _spec_base(doc, str(args.get("spec")))
    title = (doc.get("info") or {}).get("title", "OpenAPI")
    filt = str(args.get("filter") or "").lower()
    lines = [
        f"{title} — {doc.get('openapi') or doc.get('swagger') or '?'}"
        + (f", {len(paths)} path(s)" if not filt else "")
        + (f"\nbase url: {base}" if base else "")
    ]
    shown = 0
    for path, item in sorted(paths.items()):
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method.upper() not in (
                "GET",
                "POST",
                "PUT",
                "PATCH",
                "DELETE",
                "HEAD",
                "OPTIONS",
            ):
                continue
            if not isinstance(op, dict):
                continue
            if (
                filt
                and filt not in f"{method} {path}".lower()
                and filt not in str(op.get("summary", "")).lower()
            ):
                continue
            shown += 1
            if shown > 80:
                lines.append("… more endpoints — narrow it with filter=")
                break
            summary = op.get("summary") or op.get("operationId") or ""
            lines.append(f"{method.upper()} {path} — {summary}"[:160])
            for param in op.get("parameters", []) or []:
                if isinstance(param, dict):
                    lines.append("    " + _param_line(param))
            body = op.get("requestBody") or {}
            if body:
                schema = (
                    body.get("content", {}).get("application/json", {}) or {}
                ).get("schema", {})
                props = ", ".join(list(schema.get("properties") or {})[:8])
                lines.append(f"    body: {props or schema.get('type', 'json')}")
        if shown > 80:
            break
    security = doc.get("security") or doc.get("securityDefinitions")
    if security:
        lines.append("auth: " + json.dumps(security)[:300] + f"\n  ({SECRETS_HINT})")
    return text_result("\n".join(lines))


# ---------------------------------------------------------------- op=tables


class _TableParser:
    """The smallest HTML table reader that survives real pages (attributes, colspan, nested tags)."""

    def __init__(self) -> None:
        self.tables: list[list[list[str]]] = []
        self._stack: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def feed(self, html: str) -> None:
        from html.parser import HTMLParser

        outer = self

        class Parser(HTMLParser):
            def handle_starttag(self, tag, _attrs):
                if tag == "table":
                    outer._close_row()  # a row left open by sloppy HTML still counts
                    outer._stack.append([])
                elif tag == "tr" and outer._stack:
                    outer._close_row()
                    outer._row = []
                elif tag in ("td", "th") and outer._row is not None:
                    outer._close_cell()
                    outer._cell = []

            def handle_endtag(self, tag):
                if tag in ("td", "th"):
                    outer._close_cell()
                elif tag == "tr":
                    outer._close_row()
                elif tag == "table" and outer._stack:
                    outer._close_row()
                    outer.tables.append(outer._stack.pop())

            def handle_data(self, data):
                if outer._cell is not None and data.strip():
                    outer._cell.append(data)

        parser = Parser()
        try:
            parser.feed(html)
        except Exception:  # noqa: BLE001,S110 - broken HTML must not kill the tool
            pass
        self._close_row()
        self.tables += self._stack  # a table left open still counts
        self._stack = []

    def _close_cell(self) -> None:
        """`<td>a<td>b` has no closing tags: the next cell (or the row's end) closes this one."""
        if self._cell is None:
            return
        if self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
        self._cell = None

    def _close_row(self) -> None:
        self._close_cell()
        if self._row is not None and self._stack:
            self._stack[-1].append(self._row)
        self._row = None


def _tables_of(html: str) -> list[list[list[str]]]:
    parser = _TableParser()
    parser.feed(html)
    return [
        t
        for t in parser.tables
        if len(t) >= 2 and any(any(c for c in row) for row in t)
    ]


def _table_csv(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(row + [""] * (width - len(row)))
    return buf.getvalue()


def _fetch_page(args: dict) -> str:
    url = str(args.get("url") or "").strip()
    if not url:
        raise HttpToolError("give url= (the page with tables)")
    if "://" not in url:
        url = "https://" + url
    resp, _method = request(
        {"url": url, "headers": args.get("headers"), "auth": args.get("auth")}
    )
    if resp.status_code >= 400:
        raise HttpToolError(f"{url} returned {resp.status_code} {resp.reason_phrase}")
    return resp.text


def tables(args: dict, ctx) -> ToolResult:
    found = _tables_of(_fetch_page(args))
    if not found:
        return text_result("no HTML tables on that page", True)
    index = args.get("index")
    if index is not None:
        i = int(index)
        if not 0 <= i < len(found):
            return text_result(
                f"error: index {i} is out of range (0…{len(found) - 1})", True
            )
        found = [(i, found[i])]
    else:
        found = list(enumerate(found))
    folder = (
        _resolve_path(str(args["out"]), ctx)
        if args.get("out")
        else Path(ctx.cwd) / "tables"
    )
    written: list[Path] = []
    lines = []
    for number, rows in found[:MAX_TABLES]:
        # the CSV is named for the index the *page* gave the table, so the number in the answer and
        # the number in the filename always agree
        label = number + 1
        lines.append(
            f"table {label}: {len(rows)} row(s) x {max(len(r) for r in rows)} column(s) — "
            + " | ".join(rows[0][:6])
        )
        if args.get("csv", True):
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"table-{label}.csv"
            path.write_text(_table_csv(rows))
            written.append(path)
    if written:
        lines.append(f"wrote {len(written)} CSV file(s) to {folder}")
    return ToolResult(text="\n".join(lines), outputs=written)


# ---------------------------------------------------------------- op=rss


FEED_NS = {"atom": "http://www.w3.org/2005/Atom"}


def _feed_items(xml_text: str) -> list[dict]:
    try:
        root = safe_xml_root(xml_text)  # a feed is untrusted input: no DTD, no entity expansion
    except ET.ParseError as exc:
        raise HttpToolError(f"not a readable feed: {exc}") from None
    items = root.findall(".//item") or root.findall(".//atom:entry", FEED_NS)

    def text_of(node, *names: str) -> str:
        for name in names:
            found = node.find(name) if ":" not in name else node.find(name, FEED_NS)
            if found is not None and (found.text or found.get("href")):
                return (found.text or found.get("href", "")).strip()
        return ""

    out = []
    for item in items:
        out.append(
            {
                "title": text_of(item, "title", "atom:title"),
                "link": text_of(item, "link", "atom:link")
                or (item.findtext("guid") or "").strip(),
                "date": text_of(item, "pubDate", "atom:updated", "atom:published"),
                "summary": " ".join(
                    text_of(item, "description", "atom:summary", "atom:content").split()
                )[:300],
            }
        )
    return out


def rss(args: dict, ctx) -> ToolResult:
    url = str(args.get("url") or args.get("spec") or "").strip()
    if not url:
        raise HttpToolError("give url= (the feed)")
    if "://" not in url:
        url = "https://" + url
    resp, _method = request({"url": url})
    if resp.status_code >= 400:
        raise HttpToolError(f"{url} returned {resp.status_code} {resp.reason_phrase}")
    items = _feed_items(resp.text)
    if not items:
        return text_result("the feed has no items", True)
    limit = max(1, min(int(args.get("limit") or 20), 50))
    lines = [f"{resp.url}: {len(items)} item(s)"]
    for item in items[:limit]:
        line = f"- {item['title']}"
        if item["date"]:
            line += f" ({item['date']})"
        if item["link"]:
            line += f"\n  {item['link']}"
        if item["summary"]:
            line += f"\n  {item['summary']}"
        lines.append(line)
    return text_result("\n".join(lines))


# ---------------------------------------------------------------- the tool

OPS = {"call": call, "openapi": openapi, "tables": tables, "rss": rss}

DESCRIPTION = (
    "Talk to HTTP APIs and web data. op=call sends one request (method, url, params, JSON body) and "
    "returns the status, the content type and the answer (JSON pretty-printed, HTML as text); auth= "
    "names a secret (from `hexiel auth set NAME` or the environment) and auth_scheme=bearer|basic|"
    "header|query puts it where the API wants it — never paste a token into the call. op=openapi "
    "reads an OpenAPI/Swagger document (spec= a URL or a file) and lists its endpoints, parameters "
    "and auth, so a call can be written without guessing; filter= narrows the list. op=tables turns "
    "the HTML tables on a page into CSV files (index= picks one). op=rss reads an RSS or Atom feed's "
    "items. Answers are capped; a large JSON answer is also saved under .hexiel/http/ to read with "
    "offset/limit."
)


def http_tool() -> ToolDef:
    def o(**props) -> dict:
        return {"type": "object", "properties": props}

    def run(args, ctx):
        op = str(args.get("op") or "call").lower()
        fn = OPS.get(op)
        if fn is None:
            return text_result(f"error: op must be one of {', '.join(OPS)}", True)
        try:
            return fn(args, ctx)
        except HttpToolError as exc:
            return text_result(f"error: {exc}", True)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return text_result(f"error: {type(exc).__name__}: {exc}", True)

    return ToolDef(
        "http",
        DESCRIPTION,
        o(
            op={"type": "string", "enum": list(OPS)},
            url={"type": "string", "description": "the endpoint, page or feed"},
            spec={"type": "string", "description": "openapi: the spec's URL or file"},
            method={
                "type": "string",
                "description": "call: GET (default), POST, PUT, PATCH, DELETE…",
            },
            params={"type": "object", "description": "call: query parameters"},
            body={
                "description": "call: the JSON body (an object/array) or a raw string"
            },
            headers={"type": "object", "description": "call: extra headers"},
            auth={
                "type": "string",
                "description": "the NAME of a stored secret to send",
            },
            auth_scheme={
                "type": "string",
                "enum": ["bearer", "basic", "header", "query", "none"],
            },
            auth_header={
                "type": "string",
                "description": "auth_scheme=header: which header",
            },
            auth_param={
                "type": "string",
                "description": "auth_scheme=query: which parameter",
            },
            filter={
                "type": "string",
                "description": "openapi: only endpoints matching this",
            },
            index={
                "type": "integer",
                "description": "tables: which table (default: all)",
            },
            csv={
                "type": "boolean",
                "description": "tables: write CSV files (default true)",
            },
            limit={"type": "integer", "description": "rss: items to show (default 20)"},
            out={
                "type": "string",
                "description": "tables: the folder for the CSV files",
            },
        ),
        run=run,
    )
