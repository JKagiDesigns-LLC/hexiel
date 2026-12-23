"""Ollama's native /api/chat path: the only endpoint that honours `options.num_ctx`.

The OpenAI-compatible /v1 endpoint ignores num_ctx and serves whatever
OLLAMA_CONTEXT_LENGTH the server started with. A TrueNAS Ollama app stuck at 4096
tokens cannot fit hexiel's system prompt + tool schemas (~7k), so a profile that
pins num_ctx must go through /api/chat instead. These tests also pin the host
detection: a NAS can publish Ollama on any port, not just 11434.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import llm


# ---------------------------------------------------------------- host detection

def test_local_host_recognises_ollama_on_any_port():
    """A NAS publishing Ollama on :30068 is as local as one on :11434 (regression:
    the TrueNAS app sent no keep_alive/num_ctx because the port didn't match)."""
    assert llm._local_host("http://192.168.3.10:30068/v1")
    assert llm._local_host("http://192.168.3.10:11434/v1")
    assert llm._local_host("http://localhost:9999/v1")
    assert llm._local_host("http://gmktec.tailec2240.ts.net:30068/v1")
    assert not llm._local_host("https://api.deepinfra.com/v1/openai")
    assert not llm._local_host("https://ollama.com/v1")


def test_payload_sends_ollama_fields_for_explicit_profiles():
    """A profile that pins num_ctx asks for Ollama fields even on a LAN address/port."""
    p = llm.OpenAICompatProvider("", "http://192.168.3.10:30068/v1")
    body = p._payload([{"role": "user", "content": "hi"}], "sys", [], model="qwen4:35b-a3b",
                      max_output_tokens=8, max_tokens_param="max_tokens", extra_body={},
                      keep_alive="1h", num_ctx=16384)
    assert body["keep_alive"] == "1h"
    assert body["options"]["num_ctx"] == 16384

    # an unpinned cloud profile still sends neither
    cloud = llm.OpenAICompatProvider("", "https://api.deepinfra.com/v1/openai")
    body = cloud._payload([{"role": "user", "content": "hi"}], "sys", [], model="m",
                          max_output_tokens=8, max_tokens_param="max_tokens", extra_body={})
    assert "keep_alive" not in body and "options" not in body


def test_cloud_hosts_never_get_ollama_fields_even_when_pinned():
    """A pinned profile on a public API must still not send keep_alive/options: OpenAI and
    friends reject the extra keys (HTTP 400), which would break every cloud call."""
    for url in ("https://api.openai.com/v1", "https://ollama.com/v1",
                "https://api.deepinfra.com/v1/openai", "https://api.anthropic.com"):
        p = llm.OpenAICompatProvider("", url)
        assert not p._ollama_endpoint(16384, "1h"), url
        assert not p._native_ollama(16384), url
    # a LAN Ollama on a non-11434 port is not a cloud host
    assert llm.OpenAICompatProvider("", "http://192.168.3.10:30068/v1")._ollama_endpoint(16384, "1h")


# ---------------------------------------------------------------- routing

def test_native_path_needs_a_pinned_context_and_an_ollama_host():
    local = llm.OpenAICompatProvider("", "http://127.0.0.1:30068/v1")
    assert local._native_ollama(16384)                 # pinned + Ollama host -> /api/chat
    assert not local._native_ollama(0)                 # no pinned context -> /v1 as before
    cloud = llm.OpenAICompatProvider("", "https://api.deepinfra.com/v1/openai")
    assert not cloud._native_ollama(16384)             # never on a cloud host


def test_native_payload_maps_options_and_tools():
    p = llm.OpenAICompatProvider("", "http://192.168.3.10:30068/v1")
    tools = [{"name": "bash", "description": "run", "parameters": {"type": "object"}}]
    body = p._native_payload([{"role": "user", "content": "hi"}], "SYS", tools,
                             model="qwen4:35b-a3b", max_output_tokens=512,
                             extra_body={"reasoning_effort": "none", "options": {"temperature": 0.2}},
                             echo_reasoning=False, keep_alive="1h", num_ctx=16384)
    # OpenAI-only keys must not leak into the native body, or Ollama rejects them
    assert "max_tokens" not in body and "reasoning_effort" not in body
    assert body["options"]["num_ctx"] == 16384          # the pinned window is honoured
    assert body["options"]["num_predict"] == 512        # max_output_tokens -> num_predict
    assert body["options"]["temperature"] == 0.2        # user extras survive
    assert body["keep_alive"] == "1h"
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["tools"][0]["function"]["name"] == "bash"


def test_every_turn_taking_call_forwards_the_pinned_context():
    """Compaction and the planner make their own stream() calls. They must forward
    num_ctx/keep_alive too, or they fall back to the OpenAI /v1 path, which ignores
    num_ctx and rejects a prompt over the server's small default window (regression:
    a 12k-token compaction summary failed with 'prompt is longer than the context
    length' on a TrueNAS Ollama app whose default was ~4096)."""
    import inspect
    from hexiel import planner, session

    src_compact = inspect.getsource(session.Session.compact)
    assert "num_ctx=mc.num_ctx" in src_compact, "Session.compact must forward num_ctx"
    assert "keep_alive=mc.keep_alive" in src_compact, "Session.compact must forward keep_alive"

    src_planner = inspect.getsource(planner)
    assert "num_ctx=mc.num_ctx" in src_planner, "the planner call must forward num_ctx"


def test_native_history_uses_object_arguments():
    """/api/chat wants a tool call's `arguments` as a JSON OBJECT. Sending the OpenAI
    form (a JSON string) makes the Qwen template fail on the next turn with
    "Value looks like object, but can't find closing '}' symbol" (regression)."""
    history = [
        {"role": "user", "content": "list files"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "name": "bash", "arguments": {"command": "ls"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
    ]
    p = llm.OpenAICompatProvider("", "http://192.168.3.10:30068/v1")
    body = p._native_payload(history, "SYS", [], model="qwen4:35b-a3b",
                             max_output_tokens=64, extra_body={}, echo_reasoning=False,
                             keep_alive="1h", num_ctx=32768)
    # messages[0] is the system prompt, so the assistant tool call is [2] and its result [3]
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool"]
    call = body["messages"][2]["tool_calls"][0]
    assert isinstance(call["function"]["arguments"], dict), "native arguments must be an object"
    assert call["function"]["arguments"] == {"command": "ls"}
    assert "type" not in call, "Ollama's native shape has no tool-call 'type' field"
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"}

    # a string argument from an older saved session is still normalised to an object
    history2 = [
        {"role": "user", "content": "list files"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "name": "bash", "arguments": '{"command": "ls"}'}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"},
    ]
    body = p._native_payload(history2, "SYS", [], model="m", max_output_tokens=64,
                             extra_body={}, echo_reasoning=False, keep_alive="", num_ctx=32768)
    assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == {"command": "ls"}


# ---------------------------------------------------------------- a real stream

class _FakeOllama(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):        # keep pytest output clean
        pass

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        _FakeOllama.seen.append((self.path, body))
        self.send_response(200)
        self.send_header("content-type", "application/x-ndjson")
        self.end_headers()
        chunks = [
            {"message": {"role": "assistant", "content": "", "thinking": "pondering"}, "done": False},
            {"message": {"role": "assistant", "content": "Hello", "thinking": ""}, "done": False},
            {"message": {"role": "assistant", "content": "",
                         "tool_calls": [{"id": "call_1",
                                         "function": {"index": 0, "name": "bash",
                                                      "arguments": {"command": "ls"}}}]}, "done": False},
            {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
             "prompt_eval_count": 1234, "eval_count": 56},
        ]
        for c in chunks:
            self.wfile.write((json.dumps(c) + "\n").encode())
            self.wfile.flush()


def test_native_stream_parses_thinking_text_tools_and_usage():
    _FakeOllama.seen.clear()
    srv = HTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        p = llm.OpenAICompatProvider("", f"http://127.0.0.1:{port}/v1")
        events = list(p.stream([{"role": "user", "content": "hi"}], "SYS", [],
                               model="qwen4:35b-a3b", max_output_tokens=256, extra_body={},
                               timeout=30, keep_alive="1h", num_ctx=16384))
    finally:
        srv.shutdown()
        srv.server_close()

    path, sent = _FakeOllama.seen[0]
    assert path == "/api/chat"                        # not /v1/chat/completions
    assert sent["options"]["num_ctx"] == 16384

    kinds = [e[0] for e in events]
    assert kinds == ["thinking", "text", "done", "assistant"]
    assert events[0][1] == "pondering"
    assert events[2][1]["prompt_tokens"] == 1234 and events[2][1]["completion_tokens"] == 56
    final = events[3][1]
    assert final["content"] == "Hello"
    assert final["tool_calls"][0]["name"] == "bash"
    assert final["tool_calls"][0]["arguments"] == {"command": "ls"}   # parsed from an object, not JSON text


def test_native_stream_surfaces_an_inline_error():
    class _Err(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(200)
            self.end_headers()
            self.wfile.write((json.dumps({"error": "model 'x' not found"}) + "\n").encode())

    srv = HTTPServer(("127.0.0.1", 0), _Err)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        p = llm.OpenAICompatProvider("", f"http://127.0.0.1:{srv.server_address[1]}/v1")
        try:
            list(p.stream([{"role": "user", "content": "hi"}], "", [], model="x",
                          max_output_tokens=8, extra_body={}, timeout=30, num_ctx=8192))
            assert False, "an inline error must raise"
        except llm.ProviderError as exc:
            assert "not found" in str(exc)
    finally:
        srv.shutdown()
        srv.server_close()
