"""Ticket evidence for 1.7.2: remote chats are titled by what the person asked, not the per-turn environment note;
password prompts and the relay tunnel no longer hang; and old write/edit bodies, grep and polling cost fewer tokens.
Numbers in the token shot are measured over the saved sessions in ~/.local/share/hexiel/sessions (counts only —
no session content is shown).

    .venv/bin/python scripts/screenshot_172.py
    → /tmp/opencode/tickets/remote-title.png, remote-reliability.png, token-savings.png
"""
import asyncio
import copy
import glob
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["HEXIEL_NO_REPORTS"] = "1"
import hexiel  # noqa: E402
from hexiel import askpass, masking, remote, tools  # noqa: E402
from hexiel.tooling import Toolchain  # noqa: E402
from screenshot_170 import _shot  # noqa: E402


def title_shot() -> None:
    class S:
        messages = [{"role": "user", "content": "[environment — fresh facts for this turn only]\nToday's date: "
                     "2026-11-30\nbranch: main · HEAD: 0123456789ab · working tree: dirty (13 uncommitted file(s))"
                     "\n\nadd a dark mode toggle to settings"}]
    before = " ".join(S.messages[0]["content"].split())[:80]
    lines = ["what the phone and the account page list a remote chat as", "",
             f"  1.7.1 title:  {before}", f"  {hexiel.__version__} title:  {remote.chat_title(S)}", "",
             "and the phone app now heads each chat with the folder hexiel works in:", "",
             "  storefront", "    add a dark mode toggle to settings", "    terminal · code/storefront"]
    _shot("remote-title", f"hexiel {hexiel.__version__} — remote chats show the project and the request", lines)


def reliability_shot() -> None:
    lines = []
    with askpass.Askpass(lambda p: (time.sleep(0.6), "pw")[1]) as gate:
        import threading
        t = threading.Thread(target=gate._answer, args=("[sudo] password for me:",))
        t.start()
        time.sleep(0.4)
        lines.append(f"password dialog open 0.4 s: counted as waiting = {gate.waited:.1f} s "
                     "(1.7.1: 0.0 s — the command was parked under the open dialog)")
        t.join()
    askpass.PROMPT_TIMEOUT, saved = 0, askpass.PROMPT_TIMEOUT
    with askpass.Askpass(lambda p: None) as gate:
        gate._answer("[sudo] password for me:")
    askpass.PROMPT_TIMEOUT = saved
    lines += ["", f"nobody answers within {saved // 60} min — the model is told:", *("  " + l for l in
              __import__("textwrap").wrap(gate.note().strip(), 110)), ""]

    class Sent:
        frames = []

        async def send_json(self, f):
            self.frames.append(f)

    async def go():
        import aiohttp
        tun = remote.Tunnel({"relay": "http://127.0.0.1:9", "device_token": "t", "name": "x"},
                            "http://127.0.0.1:9", tempfile.gettempdir(), None)
        ws = Sent()
        async with aiohttp.ClientSession() as http:
            await tun._ws_open(ws, http, {"sid": "s1"})
        return ws.frames
    lines += ["local web UI unreachable when the phone opens a chat — the tunnel replies:",
              f"  {asyncio.run(go())}   (1.7.1: nothing; the phone's messages were silently dropped)", "",
              f"relay closes at once: retry delays 1, 2, 4, 8 … s (1.7.1: every 1 s); "
              f"slash commands from the phone run off the event loop", "",
              "shell commands get stdin=/dev/null instead of the TUI's terminal"]
    _shot("remote-reliability", f"hexiel {hexiel.__version__} — passwords, tunnel and commands don't hang", lines)


def token_shot() -> None:
    files = glob.glob(os.path.expanduser("~/.local/share/hexiel/sessions/*.json"))
    carried_before = carried_after = 0

    def carried(msgs):
        reqs = [i for i, m in enumerate(msgs) if m.get("role") == "assistant"]
        total = 0
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant":
                for c in masking._calls(m):
                    if c.get("name") in ("write", "edit"):
                        total += masking._toks(c.get("arguments") or {}) * sum(1 for r in reqs if r > i)
        return total

    for f in files:
        try:
            msgs = json.load(open(f))["messages"]
        except (OSError, ValueError, KeyError):
            continue
        carried_before += carried(msgs)
        work = copy.deepcopy(msgs)
        for n in range(1, len(work) + 1):            # replay: stub as the session loop would before each request
            if work[n - 1].get("role") == "assistant":
                masking.stub_args_in_place(work[:n])
        carried_after += carried(work)
    with tempfile.TemporaryDirectory() as d:
        for i in range(20):
            Path(d, f"m{i}.py").write_text("\n".join(f"value_{j} = compute({j})" for j in range(40)))
        ctx = tools.ToolContext(cwd=d, chain=Toolchain())
        new = tools._grep({"pattern": "value_"}, ctx).text
        old_len = sum(len(f"{d}/m{i}.py:{j + 1}:value_{j} = compute({j})\n") for i in range(20) for j in range(40))
    pct = 100 * (1 - carried_after / max(carried_before, 1))
    lines = [f"old write/edit bodies re-sent on later requests, over your {len(files)} saved sessions:", "",
             f"  1.7.1  {carried_before / 1e6:6.1f} M token-reads",
             f"  {hexiel.__version__}  {carried_after / 1e6:6.1f} M token-reads   ({pct:.0f}% less; the files are on disk)", "",
             "grep over 20 files × 40 matches:", "",
             f"  1.7.1  {old_len:6d} chars (absolute path on every line, every match)",
             f"  {hexiel.__version__}  {len(new):6d} chars (project-relative paths, 150 lines + per-file summary)", "",
             "tasks wait match='listening on' — one call waits in Python instead of the model polling",
             "todo list — open steps + a done count, not every finished step"]
    _shot("token-savings", f"hexiel {hexiel.__version__} — fewer tokens per request", lines)


if __name__ == "__main__":
    title_shot()
    reliability_shot()
    token_shot()
