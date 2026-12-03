"""Web UI fan-out under a stalled viewer: how late does a healthy tab get each frame while another socket
(a backgrounded phone tab, a half-dead relay tunnel) has stopped reading?

A real server (make_app) on a loopback port; one fast aiohttp client that reads everything; one raw TCP
websocket that completes the handshake with a tiny receive buffer and then never reads. The session broadcasts
FRAMES tool-output-sized frames; the script prints how many reached the fast client and how late.

    .venv/bin/python scripts/bench_webui_fanout.py [--json]
"""
import asyncio
import base64
import json
import os
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

from hexiel.config import ModelConfig, Settings  # noqa: E402
from hexiel.session import Session  # noqa: E402
from hexiel.webui import make_app  # noqa: E402

FRAMES = 400
SIZE = 16_000          # bytes of preview per frame, like a tool_done with output
GAP = 0.005            # seconds between broadcasts
WAIT = 15.0            # give up waiting for the fast client after this long


def stalled_socket(port: int) -> socket.socket:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", port))
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    s.recv(1024)        # the 101; from here on it never reads again
    return s


async def run(stalled: bool) -> dict:
    session = Session(ModelConfig(name="t", provider="openai", model="m", base_url="http://127.0.0.1:9/v1"),
                      Settings(), cwd=str(ROOT), tools=[], system_prompt="t")
    session.save = lambda: None
    app = make_app(session)
    state = app["state"]
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    delays: list[float] = []
    try:
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(f"http://127.0.0.1:{port}/ws", max_msg_size=0) as fast:
                assert json.loads(await fast.receive_str())["t"] == "history"
                slow = await asyncio.to_thread(stalled_socket, port) if stalled else None
                await asyncio.sleep(0.2)

                async def reader():
                    while len(delays) < FRAMES:
                        frame = json.loads(await fast.receive_str())
                        if frame.get("t") == "note" and "sent" in frame:
                            delays.append(time.monotonic() - frame["sent"])

                task = asyncio.create_task(reader())
                pad = "x" * SIZE
                for i in range(FRAMES):
                    state.broadcast({"t": "note", "text": pad, "sent": time.monotonic(), "i": i})
                    await asyncio.sleep(GAP)
                try:
                    await asyncio.wait_for(task, WAIT)
                except asyncio.TimeoutError:
                    pass
                if slow is not None:
                    slow.close()
    finally:
        try:
            await asyncio.wait_for(runner.cleanup(), 5)
        except Exception:  # noqa: BLE001
            pass
    delays.sort()
    pct = (lambda p: round(delays[min(len(delays) - 1, int(p * len(delays)))] * 1000, 1)) if delays else (lambda p: None)
    return {"stalled_viewer": stalled, "sent": FRAMES, "delivered": len(delays),
            "p50_ms": pct(0.5), "max_ms": round(delays[-1] * 1000, 1) if delays else None}


def main() -> None:
    results = [asyncio.run(run(False)), asyncio.run(run(True))]
    if "--json" in sys.argv:
        print(json.dumps(results))
        return
    for r in results:
        print(f"stalled viewer present: {r['stalled_viewer']!s:5}  delivered to fast tab {r['delivered']}/{r['sent']}"
              f"  p50 {r['p50_ms']} ms  max {r['max_ms']} ms")


if __name__ == "__main__":
    main()
