"""One stalled view must not stall the others. Every frame used to be awaited on each socket in turn, so a
backgrounded tab, a half-dead socket or a stalled relay tunnel held up delivery to every other view (and backed
up the session's queue). Now each view has its own bounded outbox and sender task: a view that falls behind is
dropped, reconnects, and catches up from the catch-up frame."""

import asyncio
import base64
import json
import os
import socket
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

aiohttp = pytest.importorskip("aiohttp")

from hexiel.config import ModelConfig, Settings  # noqa: E402
from hexiel.session import Session  # noqa: E402
from hexiel.webui import WebState, make_app  # noqa: E402


def make_session(tmp_path):
    session = Session(ModelConfig(name="t", provider="openai", model="m", base_url="http://127.0.0.1:9/v1"),
                      Settings(), cwd=str(tmp_path), tools=[], system_prompt="t")
    session.save = lambda: None
    return session


class FakeWS:
    """A view: `stall` makes every send hang, as on a socket whose peer stopped reading."""

    def __init__(self, stall=False):
        self.got: list[dict] = []
        self.at: list[float] = []
        self.stall = stall
        self.closed_with = None
        self.closed = False

    async def send_str(self, payload):
        if self.stall:
            await asyncio.Event().wait()
        self.got.append(json.loads(payload))
        self.at.append(time.monotonic())

    async def close(self, code=1000, message=b""):
        self.closed, self.closed_with = True, code
        if self.stall:
            await asyncio.Event().wait()


async def _settle(state, n=50):
    for _ in range(n):
        await asyncio.sleep(0.01)


def _notes(ws):
    return [f["text"] for f in ws.got if f["t"] == "note"]


def test_stalled_view_does_not_delay_a_fast_one(tmp_path):
    async def go():
        state = WebState(make_session(tmp_path))
        drain = asyncio.create_task(state.drain(None))
        stalled, fast = FakeWS(stall=True), FakeWS()
        state.attach(stalled)
        state.attach(fast)
        start = time.monotonic()
        for i in range(200):
            state.broadcast({"t": "note", "text": f"n{i}"})
        for _ in range(200):
            if len(_notes(fast)) == 200:
                break
            await asyncio.sleep(0.01)
        took = time.monotonic() - start
        state.queue.put(None)
        await drain
        return state, fast, took
    state, fast, took = asyncio.run(go())
    assert fast.got[0]["t"] == "history"                     # the catch-up comes first
    assert _notes(fast) == [f"n{i}" for i in range(200)]     # all of them, in order
    assert took < 1.0


def test_a_view_whose_outbox_overflows_is_dropped_and_can_catch_up(tmp_path, monkeypatch):
    monkeypatch.setattr(WebState, "OUTBOX_MAX", 20)

    async def go():
        state = WebState(make_session(tmp_path))
        state.session.messages.append({"role": "user", "content": "do the plan"})
        state.on_event("turn_start")
        state.busy = True
        drain = asyncio.create_task(state.drain(None))
        stalled, fast = FakeWS(stall=True), FakeWS()
        state.attach(stalled)
        state.attach(fast)
        for i in range(60):
            state.broadcast({"t": "note", "text": f"n{i}"})
        await _settle(state)
        dropped = stalled not in state.clients and fast in state.clients
        again = FakeWS()                                      # the page reconnects
        state.attach(again)
        await _settle(state, 10)
        state.queue.put(None)
        await drain
        return dropped, stalled, fast, again
    dropped, stalled, fast, again = asyncio.run(go())
    assert dropped and stalled.closed_with == WebState.BEHIND_CODE
    assert len(_notes(fast)) == 60
    first = again.got[0]
    assert first["t"] == "history"
    assert [f["text"] for f in first["replay"] if f["t"] == "note"] == [f"n{i}" for i in range(60)]


def test_a_send_that_hangs_too_long_drops_only_that_view(tmp_path, monkeypatch):
    monkeypatch.setattr(WebState, "SEND_TIMEOUT", 0.1)

    async def go():
        state = WebState(make_session(tmp_path))
        drain = asyncio.create_task(state.drain(None))
        stalled, fast = FakeWS(stall=True), FakeWS()
        state.attach(stalled)
        state.attach(fast)
        state.broadcast({"t": "note", "text": "one"})
        await asyncio.sleep(0.4)                              # the close frame hangs too: 2 s, then the abort
        state.broadcast({"t": "note", "text": "two"})
        await _settle(state, 10)
        state.queue.put(None)
        await drain
        return state, stalled, fast
    state, stalled, fast = asyncio.run(go())
    assert stalled not in state.clients and stalled.closed_with == WebState.BEHIND_CODE
    assert _notes(fast) == ["one", "two"]


def test_direct_frames_keep_their_place_among_broadcasts(tmp_path):
    """The phone's requests go through the view's outbox: in order, and the sender learns when it's written."""
    async def go():
        state = WebState(make_session(tmp_path))
        drain = asyncio.create_task(state.drain(None))
        view = FakeWS()
        state.attach(view)
        state.broadcast({"t": "note", "text": "before"})
        await _settle(state, 5)
        await state.send_to(view, json.dumps({"t": "phone_action", "id": 1}))
        state.broadcast({"t": "note", "text": "after"})
        await _settle(state, 5)
        state.detach(view)
        with pytest.raises(ConnectionError):
            await state.send_to(view, json.dumps({"t": "phone_action", "id": 2}))
        state.queue.put(None)
        await drain
        return view
    view = asyncio.run(go())
    assert [f["t"] for f in view.got] == ["history", "note", "phone_action", "note"]


def test_detach_stops_the_sender(tmp_path):
    async def go():
        state = WebState(make_session(tmp_path))
        viewer = state.attach(FakeWS())
        await asyncio.sleep(0.01)
        state.detach(viewer.ws)
        await asyncio.sleep(0.01)
        return viewer.task
    assert asyncio.run(go()).cancelled()


def test_streamed_text_in_one_burst_is_sent_as_one_frame():
    batch = [json.dumps({"t": "text", "delta": "Hel"}), json.dumps({"t": "text", "delta": "lo"}),
             json.dumps({"t": "note", "text": "x"}), json.dumps({"t": "text", "delta": "!"}), None]
    out = WebState._merge_text(batch)
    assert [json.loads(p) if p else p for p in out] == [{"t": "text", "delta": "Hello"}, {"t": "note", "text": "x"},
                                                         {"t": "text", "delta": "!"}, None]


# -- over real sockets: a raw websocket that completes the handshake and then never reads


def _stalled_socket(port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", port))
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    s.settimeout(5)
    s.recv(1024)
    return s


def test_real_stalled_socket_does_not_hold_up_a_real_tab(tmp_path, monkeypatch):
    monkeypatch.setattr(WebState, "SEND_TIMEOUT", 1.0)
    from aiohttp import web

    async def go():
        app = make_app(make_session(tmp_path))
        state = app["state"]
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        slow = None
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(f"http://127.0.0.1:{port}/ws", max_msg_size=0) as fast:
                    assert json.loads(await fast.receive_str())["t"] == "history"
                    slow = await asyncio.to_thread(_stalled_socket, port)
                    await asyncio.sleep(0.1)
                    assert len(state.clients) == 2
                    pad = "x" * 16000                         # enough to fill the stalled socket's buffers
                    for i in range(300):
                        state.broadcast({"t": "note", "text": pad, "i": i})
                    got = []
                    while len(got) < 300:
                        frame = json.loads(await asyncio.wait_for(fast.receive_str(), 5))
                        if frame["t"] == "note":
                            got.append(frame["i"])
                    for _ in range(100):
                        if len(state.clients) == 1:
                            break
                        await asyncio.sleep(0.05)
                    return got, len(state.clients)
        finally:
            if slow is not None:
                slow.close()
            await runner.cleanup()
    got, left = asyncio.run(go())
    assert got == list(range(300))
    assert left == 1                                          # the stalled one was dropped


def test_views_get_a_tick_while_a_turn_runs_and_none_when_idle(tmp_path, monkeypatch):
    monkeypatch.setattr(WebState, "TICK_SECONDS", 0.02)

    async def go():
        state = WebState(make_session(tmp_path))
        ws = FakeWS()
        state.attach(ws)
        keep = asyncio.create_task(state.keepalive(None))
        await asyncio.sleep(0.1)
        idle_ticks = sum(f["t"] == "tick" for f in ws.got)
        state.busy = True
        await asyncio.sleep(0.12)
        busy_ticks = sum(f["t"] == "tick" for f in ws.got)
        keep.cancel()
        return idle_ticks, busy_ticks
    idle_ticks, busy_ticks = asyncio.run(go())
    assert idle_ticks == 0
    assert busy_ticks >= 2
