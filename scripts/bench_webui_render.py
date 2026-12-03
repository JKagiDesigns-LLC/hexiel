"""Streaming-render cost of the web UI: a ~20k-character markdown reply arrives in 5-character `text` frames (one
browser task each, like websocket messages) and the real app.js + md.js render it in headless Chromium.

Prints how many times the markdown renderer ran, the main-thread time spent in frame handling + render
callbacks, and whether the streamed DOM matches a single full render of the same text.

    .venv/bin/python scripts/bench_webui_render.py            # the working tree
    .venv/bin/python scripts/bench_webui_render.py --rev HEAD # a committed version, for a before/after
    --pace N spaces the frames N ms apart (a model streaming at a steady rate) instead of back to back;
    add --json for machine-readable output
"""
import asyncio
import functools
import http.server
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "hexiel" / "web"
DELTA = 5

# No server behind the page: the socket and fetches never connect, so only the streamed frames drive it.
STUB = """
window.WebSocket = class { constructor() { this.readyState = 0; } send() {} close() {} };
window.fetch = () => new Promise(() => {});
"""

BENCH = r"""
async function hexielBench(text, step, pace) {
  const orig = renderMarkdown;
  let renders = 0, ms = 0, depth = 0;              // count top-level renders (blockquotes recurse)
  renderMarkdown = (s) => { if (!depth) renders++; depth++; try { return orig(s); } finally { depth--; } };
  const raf = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = (cb) => raf((t) => { const a = performance.now(); cb(t); ms += performance.now() - a; });
  const ch = new MessageChannel();
  const nextTask = () => new Promise((r) => { ch.port1.onmessage = () => r(); ch.port2.postMessage(0); });
  const frame = (f) => { const a = performance.now(); handleFrame(f); ms += performance.now() - a; };
  const t0 = performance.now();
  for (let i = 0; i < text.length; i += step) { frame({ t: "text", delta: text.slice(i, i + step) }); await (pace ? new Promise((r) => setTimeout(r, pace)) : nextTask()); }
  await new Promise((r) => raf(() => raf(r)));          // let a coalesced render land
  const streamed = { renders, ms, wall: performance.now() - t0 };
  const body = document.querySelector("#chat .msg.assistant .body");
  depth++; const matches = body.innerHTML === orig(text); depth--;
  frame({ t: "turn_end" });                            // the one full render when the reply is complete
  return { renders_streaming: streamed.renders, render_ms_streaming: Math.round(streamed.ms),
           wall_ms: Math.round(streamed.wall), renders_total: renders, render_ms_total: Math.round(ms),
           frames: Math.ceil(text.length / step), chars: text.length, dom_matches_full_render: matches };
}
"""


def sample_reply(target: int = 20_000) -> str:
    parts, n = [], 0
    while n < target:
        k = len(parts)
        block = [
            f"## Step {k}\n\nThis paragraph explains **what changed** in `module_{k}.py` and *why* it matters; "
            "see [the docs](https://example.com/docs) for the full story. It runs on for a while so that the "
            "renderer has real inline work to do on every pass.\n",
            "- first point with `code`\n- second point, **bold**\n- third point\n",
            f"```python\ndef handler_{k}(request):\n    data = request.json()\n    for item in data:\n"
            "        print(item)\n\n    return {'ok': True}\n```\n",
            "| name | value |\n|---|---|\n| alpha | 1 |\n| beta | 2 |\n",
            "> a quoted remark that spans\n> two lines\n",
        ][k % 5]
        parts.append(block)
        n += len(block) + 1
    return "\n".join(parts)


def stage(rev: str | None, into: Path) -> None:
    static = into / "static"
    static.mkdir(parents=True)
    for name in ("index.html", "md.js", "app.js", "style.css", "logo.svg"):
        if rev:
            data = subprocess.run(["git", "show", f"{rev}:hexiel/web/{name}"], cwd=ROOT, check=True,
                                  capture_output=True).stdout
        else:
            data = (WEB / name).read_bytes()
        (into / name if name == "index.html" else static / name).write_bytes(data)
    (static / "stub.js").write_text(STUB)
    (static / "bench.js").write_text(BENCH)
    html = (into / "index.html").read_text()
    html = html.replace('<script src="static/md.js"></script>',
                        '<script src="static/stub.js"></script>\n<script src="static/md.js"></script>')
    html = html.replace('<script src="static/app.js"></script>',
                        '<script src="static/app.js"></script>\n<script src="static/bench.js"></script>')
    (into / "index.html").write_text(html)


async def cdp_run(url: str, text: str, pace: int) -> dict:
    prof = tempfile.mkdtemp(prefix="hexiel-bench-")
    proc = subprocess.Popen([shutil.which("chromium") or "chromium", "--headless=new", "--disable-gpu",
                             "--remote-debugging-port=0", f"--user-data-dir={prof}", "--window-size=1280,900",
                             "about:blank"], stderr=subprocess.PIPE, text=True)
    try:
        ws_url = ""
        while not ws_url:
            line = proc.stderr.readline()
            if not line:
                raise RuntimeError("chromium exited before the debugger came up")
            if "DevTools listening on" in line:
                ws_url = line.split("on ", 1)[1].strip()
        port = ws_url.split(":")[2].split("/")[0]
        async with aiohttp.ClientSession() as http:
            pages = await (await http.get(f"http://127.0.0.1:{port}/json/list")).json()
            page = next(p for p in pages if p["type"] == "page")
            async with http.ws_connect(page["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                ids = iter(range(1, 10_000))

                async def call(method, **params):
                    mid = next(ids)
                    await ws.send_json({"id": mid, "method": method, "params": params})
                    while True:
                        msg = await ws.receive_json()
                        if msg.get("id") == mid:
                            if "error" in msg:
                                raise RuntimeError(msg["error"])
                            return msg["result"]

                await call("Page.enable")
                await call("Page.navigate", url=url)
                for _ in range(100):
                    ready = await call("Runtime.evaluate", expression="typeof hexielBench === 'function'",
                                       returnByValue=True)
                    if ready["result"].get("value"):
                        break
                    await asyncio.sleep(0.1)
                res = await call("Runtime.evaluate", expression=f"hexielBench({json.dumps(text)}, {DELTA}, {pace})",
                                 awaitPromise=True, returnByValue=True)
                if "exceptionDetails" in res:
                    raise RuntimeError(res["exceptionDetails"])
                return res["result"]["value"]
    finally:
        proc.kill()
        proc.wait()
        shutil.rmtree(prof, ignore_errors=True)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass


def main() -> None:
    rev = sys.argv[sys.argv.index("--rev") + 1] if "--rev" in sys.argv else None
    pace = int(sys.argv[sys.argv.index("--pace") + 1]) if "--pace" in sys.argv else 0
    with tempfile.TemporaryDirectory() as tmp:
        stage(rev, Path(tmp))
        handler = functools.partial(Quiet, directory=tmp)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            out = asyncio.run(cdp_run(f"http://127.0.0.1:{srv.server_address[1]}/index.html", sample_reply(), pace))
        finally:
            srv.shutdown()
    out["version"] = rev or "working tree"
    if "--json" in sys.argv:
        print(json.dumps(out))
    else:
        how = f"one every {pace} ms" if pace else "back to back"
        print(f"{out['version']}: {out['chars']} chars in {out['frames']} frames ({how}) -> {out['renders_streaming']} renders, "
              f"{out['render_ms_streaming']} ms render time while streaming (wall {out['wall_ms']} ms); "
              f"+ final: {out['renders_total']} renders, {out['render_ms_total']} ms; "
              f"streamed DOM == full render: {out['dom_matches_full_render']}")


if __name__ == "__main__":
    main()
