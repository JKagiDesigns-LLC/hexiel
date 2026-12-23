"""Provider plumbing: streaming chat over any OpenAI-compatible endpoint or Anthropic.

Internal message format (provider-agnostic):
    {"role": "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments": dict}]}
    {"role": "tool", "content": str, "tool_call_id": id}

Streaming providers yield ("text", delta) events and ("call", index, {"id"/"name"} deltas),
then a final ("done", usage) event. Callers accumulate the assistant message themselves
via the AssistantBuffer returned by AssistantBuffer.from_stream().
"""

import json
import re
import os
from collections.abc import Iterator

import httpx
import httpcore
import socket
import threading


class _TrackingBackend(httpcore.SyncBackend):
    """Remembers the sockets it opens so a blocked request can be cut from another thread."""

    def __init__(self, sockets: set, lock: threading.Lock):
        super().__init__()
        self._sockets, self._lock = sockets, lock

    def connect_tcp(self, *args, **kwargs):
        stream = super().connect_tcp(*args, **kwargs)
        sock = stream.get_extra_info("socket")
        if sock is not None:
            with self._lock:
                self._sockets.add(sock)
        return stream


class AbortableHTTP:
    """Mixin for providers: `self.client(timeout)` gives an httpx client whose in-flight request can be
    aborted with `self.abort()` (a read blocked on a silent server — e.g. a long prompt being processed —
    can't otherwise be interrupted). Closing the socket also tells the model server to stop working."""

    def _tracked(self):
        if not hasattr(self, "_socks"):
            self._socks, self._socks_lock = set(), threading.Lock()
        return self._socks, self._socks_lock

    def client(self, timeout: float) -> httpx.Client:
        transport = httpx.HTTPTransport()
        try:
            socks, lock = self._tracked()
            transport._pool._network_backend = _TrackingBackend(socks, lock)
        except AttributeError:        # httpx/httpcore internals changed: still works, just not abortable
            pass
        return httpx.Client(timeout=timeout, transport=transport)

    billing = ""                       # the account this provider's requests are paid from (spend.py); "" = free

    def meter(self, model: str, usage: dict) -> None:
        if self.billing:
            from . import spend
            spend.record(self.billing, model, usage)

    def abort(self) -> None:
        socks, lock = self._tracked()
        with lock:
            live = list(socks)
            socks.clear()
        for sock in live:
            try:
                sock.shutdown(socket.SHUT_RDWR)      # wakes the thread blocked in recv()
            except OSError:
                pass


class ProviderError(RuntimeError):
    pass


class RateLimitError(ProviderError):
    """429 / overloaded. retry_after: seconds until the limit resets (None = unknown).
    long_term: a quota that won't reset soon (monthly cap, billing) — don't sit and wait."""

    def __init__(self, message: str, retry_after: float | None = None, long_term: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.long_term = long_term


class TransientError(RateLimitError):
    """The connection to the model server failed (timeout, refused, dropped):
    retried by the same auto-resume path as a rate limit, after a short pause."""

    def __init__(self, message: str, retry_after: float = 5.0, timed_out: bool = False):
        super().__init__(message, retry_after=retry_after)
        self.timed_out = timed_out


RETRYABLE_STATUS = {429, 503, 529}          # rate limited, unavailable, Anthropic "overloaded"
_LONG_TERM = re.compile(r"monthly|weekly|daily (usage )?limit|insufficient_quota|billing|credit balance|"
                        r"usage limit|quota exceeded|add (usage )?credits", re.I)


def _duration(text: str) -> float | None:
    """'1h2m3.5s' / '6m0s' / '20ms' / '30s' → seconds."""
    parts = re.findall(r"([\d.]+)\s*(ms|h|m|s)", text)
    if not parts:
        return None
    unit = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    return sum(float(n) * unit[u] for n, u in parts)


def retry_after_from(headers, text: str) -> float | None:
    """Seconds until a rate limit resets, from the standard and provider headers or
    the error text. None when nothing says."""
    import datetime
    import email.utils
    now = datetime.datetime.now(datetime.timezone.utc)
    waits: list[float] = []
    raw = (headers.get("retry-after") or "").strip()
    if raw:
        try:
            waits.append(float(raw))
        except ValueError:
            try:
                waits.append((email.utils.parsedate_to_datetime(raw) - now).total_seconds())
            except (TypeError, ValueError):
                pass
    if not waits:
        for name, value in headers.items():
            name = name.lower()
            if name.startswith("anthropic-ratelimit-") and name.endswith("-reset"):
                try:
                    when = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
                    waits.append((when - now).total_seconds())
                except ValueError:
                    pass
            elif name.startswith("x-ratelimit-reset"):
                d = _duration(value)
                if d is not None:
                    waits.append(d)
    if not waits:
        m = re.search(r"(?:try again|retry|reset[s]?)\s+(?:in|after)\s+([\dhms. ]+)", text, re.I)
        if m:
            d = _duration(m.group(1))
            if d is not None:
                waits.append(d)
        m = re.search(r"reset[s]?\s+(?:at|on)\s+(\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:?\d\d)?)", text, re.I)
        if m:
            try:
                when = datetime.datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=datetime.timezone.utc)
                waits.append((when - now).total_seconds())
            except ValueError:
                pass
    waits = [w for w in waits if w > 0]
    return max(waits) if waits else None


def raise_for_status(status: int, headers, text: str, who: str) -> None:
    if status in RETRYABLE_STATUS:
        raise RateLimitError(f"{who} {status}: {text[:300]}", retry_after_from(headers, text),
                             long_term=status == 429 and bool(_LONG_TERM.search(text)))
    if 400 <= status < 500 and _LONG_TERM.search(text):
        # a billing/quota rejection rides a 400 (an exhausted Anthropic credit balance answers
        # "invalid_request_error: Your credit balance is too low..."), but it is a limit, not a bad
        # request: raising it as a long-term limit folds it into the chain walk (cool-down + fallback)
        # instead of failing the turn. A 429 carries a reset time; a credit-spent
        # 400 does not, so _limit_wait returns None and the fallback chain takes over.
        raise RateLimitError(f"{who} {status}: {text[:300]}", None, long_term=True)
    raise ProviderError(f"{who} {status}: {text[:500]}")


_OVERFLOW_TEXT = re.compile(
    r"prompt (is |turns out to be )?too long|context (window|length) (exceed|overflow|is too long|would exceed)|"
    r"exceeds? (the )?(maximum )?context|maximum context length|too many (input )?tokens|"
    r"input length and .?max_tokens.? exceed|reduce the length|context_limit_exceeded|"
    # TrueNAS Ollama (qwen*): "the prompt is longer than the context length currently available
    # to the model; shorten the prompt, adjust the context length in settings, ..."
    r"prompt is (longer|larger|bigger) than the context|longer than the context length", re.I)


def is_context_overflow(text: str) -> bool:
    """A provider rejection that means the INPUT is bigger than this model's (context) window.
    Matched loosely across providers (Anthropic, OpenAI, Ollama, vLLM wordings differ)."""
    return bool(_OVERFLOW_TEXT.search(text))


_MALFORMED_CALL_TEXT = re.compile(
    r"XML syntax error|error parsing tool call|failed to parse (the )?tool.?call|tool.?call.{0,40}(parse|invalid|malformed)|"
    r"(parse|invalid|malformed).{0,40}tool.?call|invalid (character|JSON).{0,80}function|"
    r"unexpected end of JSON input|element <\w+> closed by", re.I)


def is_malformed_tool_call(text: str) -> bool:
    """A provider rejection (usually a 500 from Ollama's tool-call parser) because the MODEL wrote a broken
    tool call — an unclosed XML tag, truncated JSON. The server is fine; asking again usually works."""
    return bool(_MALFORMED_CALL_TEXT.search(text))


_TOOL_ID_BAD = re.compile(r"[^a-zA-Z0-9_-]")


def safe_tool_id(call_id) -> str:
    """Anthropic requires tool_use ids to match ^[a-zA-Z0-9_-]+ (64 chars max); Ollama servers
    emit ids like 'functions.bash:175', which make every request to a Claude model fail (HTTP 400)
    the moment a fallback chain switches to one — each failure still paying for the whole prompt.
    Sanitizing at the provider boundary (both directions, both providers) keeps the raw history
    intact and rescues sessions saved before the fix without any migration."""
    sid = _TOOL_ID_BAD.sub("_", str(call_id or "").strip()) or "call_unknown"
    if len(sid) > 64:
        import hashlib
        sid = sid[:55] + "_" + hashlib.sha1(sid.encode(), usedforsecurity=False).hexdigest()[:8]
    return sid


def est_tokens(text: str) -> int:
    """Cheap heuristic; exact usage from the API is preferred whenever available."""
    return (len(text) + 3) // 4


class AssistantBuffer:
    """Accumulates streamed assistant content and tool calls into the internal format."""

    def __init__(self) -> None:
        self.text = ""
        self.tool_calls: list[dict] = []
        self._args_chunks: dict[int, list[str]] = {}

    def add_text(self, delta: str) -> None:
        self.text += delta

    def start_call(self, index: int, call_id: str, name: str) -> None:
        self.ensure_call(index)
        self.tool_calls[index]["id"] = call_id or f"call_{index}"
        if name:
            self.tool_calls[index]["name"] = name

    def ensure_call(self, index: int) -> None:
        while len(self.tool_calls) <= index:
            self.tool_calls.append({"id": "", "name": "", "arguments": {}})

    def add_args(self, index: int, chunk: str) -> None:
        self._args_chunks.setdefault(index, []).append(chunk)

    def finalize(self) -> dict:
        calls = []
        for i, call in enumerate(self.tool_calls):
            if not call["name"] and not call["id"]:      # a gap left by a sparse index: not a real call
                continue
            raw = "".join(self._args_chunks.get(i, []))
            try:
                args = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                args = {"_raw_arguments": raw}
            calls.append({"id": call["id"] or f"call_{i}", "name": call["name"],
                          "arguments": args})
        msg = {"role": "assistant", "content": self.text}
        if calls:
            msg["tool_calls"] = calls
        return msg


def _mark_cache_tail(messages: list[dict]) -> list[dict]:
    """Put a cache breakpoint on the last content block of the last message."""
    if not messages:
        return messages
    last = messages[-1]
    content = last.get("content")
    if isinstance(content, str):
        if not content:
            return messages
        content = [{"type": "text", "text": content}]
    if not content:
        return messages
    content = [dict(b) for b in content]
    content[-1]["cache_control"] = {"type": "ephemeral"}
    return messages[:-1] + [{**last, "content": content}]


class AnthropicProvider(AbortableHTTP):
    def __init__(self, api_key: str, base_url: str = "https://api.anthropic.com") -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    @classmethod
    def _convert_tools(cls, tools: list[dict]) -> list[dict]:
        return [
            {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
            for t in tools
        ]

    @classmethod
    def _convert_messages(cls, messages: list[dict]) -> list[dict]:
        converted = []
        for msg in messages:
            role = msg["role"]
            if role == "graphic":
                continue                 # a UI-only card; never a provider message
            if role == "tool":
                blocks = cls._tool_result_blocks(msg)
                prev = converted[-1] if converted else None
                if prev and prev["role"] == "user" and isinstance(prev["content"], list) \
                        and prev["content"] and prev["content"][0]["type"] == "tool_result":
                    # parallel tool calls: every result must ride in the ONE user message that
                    # follows the assistant turn, or Anthropic rejects the earlier tool_use ids
                    # (tool_result blocks first, then any images)
                    at = next((i for i, b in enumerate(prev["content"]) if b["type"] != "tool_result"),
                              len(prev["content"]))
                    prev["content"][at:at] = blocks[:1]
                    prev["content"].extend(blocks[1:])
                else:
                    converted.append({"role": "user", "content": blocks})
            elif role == "assistant":
                blocks = []
                if msg.get("content"):
                    blocks.append({"type": "text", "text": msg["content"]})
                for call in msg.get("tool_calls") or []:
                    blocks.append({
                        "type": "tool_use",
                        "id": safe_tool_id(call["id"]),
                        "name": call["name"],
                        "input": call["arguments"],
                    })
                converted.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            elif msg.get("images"):
                converted.append({"role": "user", "content": [
                    *({"type": "image", "source": {"type": "base64",
                                                   "media_type": img["media_type"],
                                                   "data": img["data"]}}
                      for img in msg["images"]),
                    {"type": "text", "text": msg.get("content", "")},
                ]})
            else:
                converted.append({"role": "user", "content": msg.get("content", "")})
        return converted

    @classmethod
    def _tool_result_blocks(cls, msg: dict) -> list[dict]:
        blocks = [{"type": "tool_result", "tool_use_id": safe_tool_id(msg["tool_call_id"]),
                   "content": msg.get("content", "")}]
        for image in msg.get("images", []):
            blocks.append({
                "type": "image",
                "source": {"type": "base64",
                           "media_type": image["media_type"],
                           "data": image["data"]},
            })
        return blocks

    def stream(self, messages: list[dict], system: str, tools: list[dict], *,
               model: str, max_output_tokens: int, extra_body: dict,
               timeout: float, **_openai_only) -> Iterator[tuple]:
        body = {
            "model": model,
            "max_tokens": max_output_tokens,
            # prompt caching: tools + system are cached at the system breakpoint, and the
            # conversation up to the newest message at the second — each turn re-reads the
            # history at ~10% of the input price instead of paying for it again
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": _mark_cache_tail(self._convert_messages(messages)),
            "stream": True,
            **extra_body,
        }
        if tools:
            body["tools"] = self._convert_tools(tools)
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        buf = AssistantBuffer()
        usage = {}
        truncated = False                 # a reply cut off at max_tokens is not a complete reply
        with self.client(timeout) as client:
            with client.stream("POST", f"{self.base_url}/v1/messages",
                               json=body, headers=headers) as resp:
                if resp.status_code >= 400:
                    raise_for_status(resp.status_code, resp.headers, resp.read().decode(), "anthropic")
                usage = {}
                slots: dict[int, int] = {}      # content-block index -> position in the tool-call list
                for sse in _iter_sse(resp.iter_lines()):
                    try:
                        data = json.loads(sse)
                    except json.JSONDecodeError:
                        continue  # a malformed chunk mid-stream: skip it, keep the reply
                    mtype = data.get("type", "")
                    if mtype == "message_start":
                        u = data["message"]["usage"]
                        cached = u.get("cache_read_input_tokens") or 0
                        # with caching, input_tokens only counts the uncached part
                        usage["prompt_tokens"] = (u.get("input_tokens", 0) + cached
                                                  + (u.get("cache_creation_input_tokens") or 0))
                        usage["cached_tokens"] = cached
                        usage["cache_write_tokens"] = u.get("cache_creation_input_tokens") or 0
                    elif mtype == "content_block_start":
                        block = data["content_block"]
                        if block["type"] == "tool_use":
                            # block indexes count text and thinking blocks too: a reply that says something and THEN calls
                            # a tool has the tool at index 1, which must still be the FIRST tool call, not a second one
                            slots[data["index"]] = len(buf.tool_calls)
                            buf.start_call(slots[data["index"]], block["id"], block["name"])
                    elif mtype == "content_block_delta":
                        delta = data["delta"]
                        if delta["type"] == "text_delta":
                            buf.add_text(delta["text"])
                            yield ("text", delta["text"])
                        elif delta["type"] == "input_json_delta" and data.get("index") in slots:
                            buf.add_args(slots[data["index"]], delta["partial_json"])
                    elif mtype == "message_delta":
                        if data.get("delta", {}).get("stop_reason") == "max_tokens":
                            truncated = True
                        out = data.get("usage", {}).get("output_tokens")
                        if out:
                            usage["completion_tokens"] = out
                self.meter(model, usage)
                yield ("done", usage)
        final = buf.finalize()
        if truncated:
            final["_truncated"] = True                  # cut off at max_tokens: the reply is not complete
        yield ("assistant", final)


def _local_host(base_url: str) -> bool:
    """An endpoint likely to accept Ollama fields (keep_alive, options): an Ollama server on this
    machine, or one on a private/LAN address that a NAS or another box publishes on some other
    port (e.g. the TrueNAS app on :30068). Port 11434 is the giveaway; so is a loopback address,
    a Tailscale name, or any private-range IP — none of those is a public cloud API."""
    from urllib.parse import urlparse
    url = (base_url or "").strip().lower()
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.port == 11434:
        return True
    host = (parsed.hostname or "")
    if host in ("localhost", "127.0.0.1", "::1", "host.docker.internal") \
            or host.endswith(".local") or host.endswith(".ts.net"):
        return True
    return _is_local_url(url)      # private / loopback / link-local / Tailscale CGNAT ranges


_reach: dict[str, tuple[float, bool]] = {}

# Hosts that are public APIs: they never take Ollama's keep_alive/options fields.
_CLOUD_HOSTS = ("api.openai.com", ".openai.azure.com", "api.anthropic.com", "api.deepinfra.com",
                "api.x.ai", "openrouter.ai", "generativelanguage.googleapis.com", "ollama.com")


def _reachable(url: str, timeout: float = 1.5) -> bool:
    """Does something answer a TCP connect at this URL's host:port? Cached 30 s (yes) / 10 s (no)."""
    import socket
    import time
    from urllib.parse import urlparse
    hit = _reach.get(url)
    if hit and time.monotonic() - hit[0] < (30 if hit[1] else 10):
        return hit[1]
    u = urlparse(url)
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname or "", port), timeout=timeout):
            ok = True
    except OSError:
        ok = False
    _reach[url] = (time.monotonic(), ok)
    return ok


def pick_base_url(base_url: str, alts=()) -> str:
    """The first of base_url and its alternates that answers (home LAN first, then e.g. Tailscale); the main one
    when none does, so the error names the address the profile is written with."""
    urls = [base_url.rstrip("/"), *[a.rstrip("/") for a in alts or ()]]
    if len(urls) == 1:
        return urls[0]
    for u in urls:
        if _reachable(u):
            return u
    return urls[0]


class OpenAICompatProvider(AbortableHTTP):
    """Any /chat/completions endpoint: Ollama, vLLM, OpenRouter, OpenAI itself."""

    def __init__(self, api_key: str, base_url: str, alts=()) -> None:
        self.api_key = api_key
        self.alts = tuple(alts or ())
        self.main_url = base_url.rstrip("/")
        self.base_url = pick_base_url(base_url, self.alts)

    def _local(self) -> bool:
        return _local_host(self.base_url)

    def _ollama_endpoint(self, num_ctx: int = 0, keep_alive: str = "") -> bool:
        """Does this profile send Ollama's own fields? A known cloud API never does — OpenAI and
        friends reject the extra keys (HTTP 400). Otherwise yes for an Ollama-looking host (a NAS
        on any port included), or when the profile pins num_ctx/keep_alive, which is an explicit
        request for them even on a LAN address _local_host doesn't recognise."""
        url = self.base_url or ""
        if any(h in url.lower() for h in _CLOUD_HOSTS):
            return False
        if _local_host(url) or _is_local_url(url):
            return True
        return bool((num_ctx and num_ctx > 0) or keep_alive)

    def _native_ollama(self, num_ctx: int) -> bool:
        """Speak Ollama's own /api/chat, which honours `options.num_ctx`; the OpenAI-compatible
        /v1 endpoint silently ignores it and serves whatever OLLAMA_CONTEXT_LENGTH the server was
        started with. That matters when the profile needs a bigger window than the server's default
        (e.g. a TrueNAS app stuck at 4096 that hexiel's system prompt + tool schemas already exceed).
        Only an Ollama-looking host, and only when the profile pins a context, takes this path."""
        return bool(num_ctx and num_ctx > 0 and _local_host(self.base_url))

    def _native_payload(self, messages, system, tools, *, model, max_output_tokens,
                        extra_body: dict, echo_reasoning: bool, keep_alive: str,
                        num_ctx: int) -> dict:
        """The /api/chat body. Its `options` are the real server sampler/context settings, so the
        OpenAI-only keys (`reasoning_effort` at top level, `max_tokens`) are dropped from extra_body
        and re-expressed where Ollama reads them."""
        opts = dict(extra_body.get("options") or {}) if isinstance(extra_body, dict) else {}
        # OpenAI-only keys Ollama would reject or misread at the top level of /api/chat
        extra = {k: v for k, v in (extra_body or {}).items()
                 if k not in ("options", "max_tokens", "max_completion_tokens", "reasoning_effort",
                              "stream_options", "response_format")} \
            if isinstance(extra_body, dict) else {}
        if num_ctx and num_ctx > 0:
            opts.setdefault("num_ctx", int(num_ctx))
        if max_output_tokens:
            opts.setdefault("num_predict", int(max_output_tokens))
        body = {
            "model": model,
            "messages": ([{"role": "system", "content": system}] if system else [])
                        + self._convert_native_messages(messages, echo_reasoning),
            "stream": True,
            **extra,
        }
        if opts:
            body["options"] = opts
        if keep_alive:
            body["keep_alive"] = keep_alive
        if tools:
            body["tools"] = [
                {"type": "function",
                 "function": {"name": t["name"], "description": t["description"],
                              "parameters": t["parameters"]}}
                for t in tools
            ]
        return body

    def _stream_native(self, messages, system, tools, *, model, max_output_tokens,
                       extra_body: dict, timeout: float, echo_reasoning: bool,
                       keep_alive: str, num_ctx: int) -> Iterator[tuple]:
        """Stream /api/chat: one JSON object per line (not SSE). `message.thinking` is the model's
        reasoning, `message.tool_calls[].function.arguments` arrives already parsed, and the final
        line carries prompt/eval counts — mapped onto the same ('thinking'|'text'|'done'|'assistant')
        events the OpenAI path yields."""
        body = self._native_payload(messages, system, tools, model=model,
                                    max_output_tokens=max_output_tokens, extra_body=extra_body,
                                    echo_reasoning=echo_reasoning, keep_alive=keep_alive,
                                    num_ctx=num_ctx)
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        buf = AssistantBuffer()
        usage: dict = {}
        finish = ""
        # /api/chat sits at the server root: a profile's base_url ends in /v1 for the OpenAI path
        root = self.base_url[:-3] if self.base_url.rstrip("/").endswith("/v1") else self.base_url
        with self.client(timeout) as client:
            response = client.send(client.build_request(
                "POST", f"{root.rstrip('/')}/api/chat", json=body, headers=headers), stream=True)
            if response.status_code >= 400:
                text = response.read().decode()[:500]
                response.close()
                raise_for_status(response.status_code, response.headers, text, "provider")
            try:
                for line in response.iter_lines():
                    line = line.decode() if isinstance(line, bytes) else line
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue          # a stray line: skip it, keep the reply
                    if data.get("error"):
                        raise ProviderError(f"provider 400: {data['error']}")
                    part = data.get("message") or {}
                    if part.get("thinking"):
                        yield ("thinking", part["thinking"])
                    if part.get("content"):
                        buf.add_text(part["content"])
                        yield ("text", part["content"])
                    for tc in part.get("tool_calls") or []:
                        fn = tc.get("function") or {}
                        idx = fn.get("index", 0)
                        buf.ensure_call(idx)
                        if tc.get("id"):
                            buf.tool_calls[idx]["id"] = safe_tool_id(tc["id"])
                        if fn.get("name"):
                            buf.tool_calls[idx]["name"] = fn["name"]
                        args = fn.get("arguments")
                        if isinstance(args, (dict, list)):
                            args = json.dumps(args)
                        if isinstance(args, str) and args:
                            buf.add_args(idx, args)
                    if data.get("done"):
                        finish = data.get("done_reason") or ""
                        usage = {"prompt_tokens": int(data.get("prompt_eval_count") or 0),
                                 "completion_tokens": int(data.get("eval_count") or 0),
                                 "total_tokens": int(data.get("prompt_eval_count") or 0)
                                 + int(data.get("eval_count") or 0)}
            finally:
                response.close()
        if usage:
            self.meter(model, usage)
            yield ("done", usage)
        final = buf.finalize()
        if finish == "length":
            final["_truncated"] = True                  # cut off at num_predict: the reply is not complete
        yield ("assistant", final)

    @classmethod
    def _convert_messages(cls, messages: list[dict], echo_reasoning: bool = False) -> list[dict]:
        converted = []
        later: list[dict] = []           # image user-messages wait until the run of tool results is over: strict
        for msg in messages:             # endpoints want every tool_call_id answered back to back
            if later and msg["role"] not in ("tool", "graphic"):
                converted.extend(later)
                later = []
            if echo_reasoning and msg["role"] == "assistant" and msg.get("reasoning"):
                # providers like DeepSeek/Together/Kimi require prior reasoning on tool turns
                converted.extend(cls._convert_messages([{k: v for k, v in msg.items() if k != "reasoning"}]))
                converted[-1]["reasoning_content"] = msg["reasoning"]
                continue
            if msg["role"] == "graphic":
                continue                 # a UI-only card; never a provider message
            if msg["role"] == "tool":
                converted.append({
                    "role": "tool",
                    "tool_call_id": safe_tool_id(msg["tool_call_id"]),
                    "content": msg.get("content", ""),
                })
                # OpenAI protocol carries images in user messages, not tool messages
                for image in msg.get("images", []):
                    later.append({
                        "role": "user",
                        "content": [
                            {"type": "image_url",
                             "image_url": {"url":
                                           f"data:{image['media_type']};base64,{image['data']}"}},
                            {"type": "text",
                             "text": f"(image attached from tool result {msg['tool_call_id']})"},
                        ],
                    })
            elif msg.get("tool_calls"):
                converted.append({
                    "role": "assistant",
                    "content": msg.get("content") or None,
                    "tool_calls": [
                        {
                            "id": safe_tool_id(c["id"]),
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": json.dumps(c["arguments"]),
                            },
                        }
                        for c in msg["tool_calls"]
                    ],
                })
            elif msg.get("images"):
                converted.append({"role": msg["role"], "content": [
                    {"type": "text", "text": msg.get("content", "")},
                    *({"type": "image_url", "image_url": {
                        "url": f"data:{img['media_type']};base64,{img['data']}"}}
                      for img in msg["images"]),
                ]})
            else:
                converted.append({"role": msg["role"], "content": msg.get("content", "")})
        converted.extend(later)
        return converted

    @classmethod
    def _convert_native_messages(cls, messages: list[dict], echo_reasoning: bool = False) -> list[dict]:
        """History in Ollama's own /api/chat shape. It differs from the OpenAI form in one way that
        matters: a tool call's `arguments` must be a JSON OBJECT, not a JSON string. A string makes
        the Qwen template fail with 'Value looks like object, but can't find closing \\'}\\' symbol' on
        the very next turn, once a tool result is in the history. `type: "function"` is dropped —
        Ollama's own responses carry it implicitly."""
        converted = cls._convert_messages(messages, echo_reasoning)
        for msg in converted:
            calls = msg.get("tool_calls")
            if not calls:
                continue
            native = []
            for call in calls:
                fn = call.get("function") or {}
                args = fn.get("arguments")
                # _convert_messages json.dumps()es the arguments; an already-string argument (an
                # older saved session) therefore arrives double-encoded. Unwrap until it parses.
                for _ in range(3):
                    if not isinstance(args, str):
                        break
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        break
                native.append({"id": call.get("id", ""),
                               "function": {"name": fn.get("name", ""),
                                            "arguments": args if isinstance(args, dict) else {}}})
            msg["tool_calls"] = native
        return converted

    def _payload(self, messages, system, tools, *, model, max_output_tokens,
                 max_tokens_param: str, extra_body: dict, echo_reasoning: bool = False,
                 keep_alive: str = "", num_ctx: int = 0, conversation_id: str = "") -> dict:
        """The request body. Ollama-only fields (keep_alive/options) ride only on local
        endpoints — cloud providers reject them — and OpenAI gets a stable cache key."""
        base = {
            "model": model,
            "messages": [{"role": "system", "content": system}]
                        + self._convert_messages(messages, echo_reasoning),
            "stream": True,
            max_tokens_param: max_output_tokens,
            **extra_body,
        }
        if self._ollama_endpoint(num_ctx, keep_alive):
            # resident model + pinned context: an unloaded model costs 30-120s to reload and a
            # changing context throws Ollama's local prefix cache away. extra_body always wins.
            # A profile that pins num_ctx/keep_alive is asking for Ollama fields explicitly — a NAS
            # or LAN box can publish Ollama on any port, not just 11434 — but never a cloud API.
            ollama_opts = dict(extra_body.get("options") or {}) if isinstance(extra_body, dict) else {}
            if keep_alive:
                base["keep_alive"] = keep_alive
            if num_ctx and num_ctx > 0:
                ollama_opts.setdefault("num_ctx", int(num_ctx))
            if ollama_opts:
                base["options"] = ollama_opts
        elif "api.openai.com" in self.base_url:
            if conversation_id:              # stable cache-routing key (OpenAI prompt caching)
                base["prompt_cache_key"] = conversation_id
        if tools:
            base["tools"] = [
                {"type": "function",
                 "function": {"name": t["name"], "description": t["description"],
                              "parameters": t["parameters"]}}
                for t in tools
            ]
        return base

    def stream(self, messages: list[dict], system: str, tools: list[dict], *,
               model: str, max_output_tokens: int, extra_body: dict,
               timeout: float, echo_reasoning: bool = False,
               max_tokens_param: str = "", keep_alive: str = "", num_ctx: int = 0,
               conversation_id: str = "") -> Iterator[tuple]:
        if self.alts:
            self.base_url = pick_base_url(self.main_url, self.alts)      # at home or away: whichever answers now
        if self._native_ollama(num_ctx):
            yield from self._stream_native(messages, system, tools, model=model,
                                           max_output_tokens=max_output_tokens,
                                           extra_body=extra_body, timeout=timeout,
                                           echo_reasoning=echo_reasoning,
                                           keep_alive=keep_alive, num_ctx=num_ctx)
            return
        if not max_tokens_param:   # OpenAI's newer models reject max_tokens
            host = self.base_url.lower()
            openai_style = "api.openai.com" in host or ".openai.azure.com" in host or ".azure.com/openai" in host
            max_tokens_param = "max_completion_tokens" if openai_style else "max_tokens"
        base = self._payload(messages, system, tools, model=model,
                             max_output_tokens=max_output_tokens,
                             max_tokens_param=max_tokens_param, extra_body=extra_body,
                             echo_reasoning=echo_reasoning,
                             keep_alive=keep_alive, num_ctx=num_ctx,
                             conversation_id=conversation_id)
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        buf = AssistantBuffer()
        with self.client(timeout) as client:
            response = None
            # try include_usage first; servers that reject stream_options get one retry
            for attempt in (1, 2):
                payload = dict(base)
                if attempt == 1:
                    payload["stream_options"] = {"include_usage": True}
                response = client.send(client.build_request(
                    "POST", f"{self.base_url}/chat/completions",
                    json=payload, headers=headers), stream=True)
                if response.status_code < 400:
                    break
                text = response.read().decode()[:500]
                response.close()
                if attempt == 1 and "stream_options" in text:
                    continue
                raise_for_status(response.status_code, response.headers, text, "provider")
            try:
                usage, finish = {}, ""
                for sse in _iter_sse(response.iter_lines()):
                    try:
                        data = json.loads(sse)
                    except json.JSONDecodeError:
                        continue  # a malformed chunk mid-stream: skip it, keep the reply
                    for choice in data.get("choices") or []:
                        if choice.get("finish_reason"):
                            finish = choice["finish_reason"]
                        delta = choice.get("delta") or {}
                        if delta.get("reasoning"):
                            yield ("thinking", delta["reasoning"])
                        if delta.get("content"):
                            buf.add_text(delta["content"])
                            yield ("text", delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            idx = tc.get("index", 0)
                            fn = tc.get("function") or {}
                            buf.ensure_call(idx)
                            if tc.get("id") or fn.get("id"):
                                buf.tool_calls[idx]["id"] = safe_tool_id(tc.get("id") or fn.get("id", ""))
                            if fn.get("name"):
                                buf.tool_calls[idx]["name"] = fn["name"]
                            if fn.get("arguments"):
                                buf.add_args(idx, fn["arguments"])
                    if data.get("usage"):
                        usage = data["usage"]
                self.meter(model, usage)
                yield ("done", usage)
            finally:
                response.close()
        final = buf.finalize()
        if finish == "length":
            final["_truncated"] = True                  # cut off at max_tokens: the reply is not complete
        yield ("assistant", final)


def _iter_sse(lines: Iterator[str]) -> Iterator[str]:
    """Yield the JSON payload of each SSE event, skipping comments, keep-alives and anything that is
    not JSON. A provider (or a proxy in front of one) can send a non-JSON `data:` line — a heartbeat,
    a partial chunk — and `json.loads` on it at the call site would abort a reply mid-stream; these
    lines carry no content, so they are dropped here instead."""
    for line in lines:
        line = line.decode() if isinstance(line, bytes) else line
        if line.startswith("data:"):
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            if data[0] not in '{["' and data[:4] not in ("true", "null"):  # a heartbeat, not JSON
                continue
            yield data


def warm_up(model_config, settings=None) -> None:
    """Load a local model before the first real message: a tiny request with the session's
    keep_alive keeps it resident. Silent by design — failures never block start-up, and it
    only ever fires at local Ollama-style endpoints (localhost / :11434)."""
    import httpx
    try:
        base = model_config.base_url.rstrip("/")
        if not base or not _local_host(base):
            return
        provider_key = model_config.api_key_env or ""
        api_key = os.environ.get(provider_key, "") if provider_key else ""
        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        body = {"model": model_config.model,
                "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1,
                "stream": False}
        ollama_opts = dict(model_config.extra_body.get("options") or {}) \
            if isinstance(model_config.extra_body, dict) else {}
        if model_config.num_ctx:
            ollama_opts.setdefault("num_ctx", int(model_config.num_ctx))
            body["options"] = ollama_opts
        if model_config.keep_alive:
            body["keep_alive"] = model_config.keep_alive
        timeout = httpx.Timeout(10.0, connect=10.0)
        with httpx.Client(timeout=timeout) as client:
            client.post(f"{base}/chat/completions", json=body, headers=headers)
    except Exception:                    # noqa: BLE001 - best-effort; the real call handles errors
        pass


def _is_local_url(url: str) -> bool:
    """True for localhost / private-network endpoints, which commonly take no API key."""
    import ipaddress
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost", "host.docker.internal") or host.endswith(".local") or host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip in ipaddress.ip_network("100.64.0.0/10")   # Tailscale


def make_provider(model_config, settings) -> tuple[object, str]:
    """Return (provider, system_prompt_is_separate=True) for a model profile."""
    api_key = os.environ.get(model_config.api_key_env, "") if model_config.api_key_env else ""
    if model_config.provider == "anthropic":
        if not api_key:
            api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise SystemExit(f"model '{model_config.name}': set {model_config.api_key_env or 'ANTHROPIC_API_KEY'}")
        provider = AnthropicProvider(api_key, base_url=model_config.base_url or "https://api.anthropic.com")
    else:
        if not model_config.base_url:
            raise SystemExit(f"model '{model_config.name}': openai provider needs base_url")
        if model_config.api_key_env and not api_key and not _is_local_url(model_config.base_url):
            # an unset key variable used to send an empty key and surface only as an opaque "provider 401"
            raise SystemExit(f"model '{model_config.name}': set {model_config.api_key_env} (the API key variable is empty)")
        provider = OpenAICompatProvider(api_key, base_url=model_config.base_url, alts=getattr(model_config, "alt_base_urls", ()))
    from . import spend
    provider.billing = spend.account_for(model_config)
    return provider
