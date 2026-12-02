"""Ticket evidence for phone control: what the AI's `phone` tool returns for each outcome (a fake phone answers the
way the app does over the chat socket), plus tests/test_phone.py.

    .venv/bin/python scripts/screenshot_phone.py   → /tmp/opencode/tickets/phone-tool-results.png
"""
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tests"))
import hexiel  # noqa: E402
from hexiel import phone  # noqa: E402
from screenshot_170 import _shot  # noqa: E402
from test_phone import call, make_session  # noqa: E402

ANSWERS = {"volume": ("done", "media volume is now 30%"), "timer": ("done", "timer set for 10 min (tea)"),
           "open_url": ("declined", "the user declined on the phone"),
           "status": ("done", "battery 81% (charging); volume media 30%, ring 60%, alarm 70%; ringer normal")}


def fake(link, platform, actions):
    def send(frame):
        if frame["t"] == "phone_action" and frame["action"] in ANSWERS:
            status, text = ANSWERS[frame["action"]]
            threading.Timer(0.05, link.resolve, args=({"id": frame["id"], "status": status, "text": text},)).start()
    link.attach("phone", {"platform": platform, "actions": actions}, send)


phone.ASK_TIMEOUT = 1.0                       # the "nobody answered" case without a minute's wait
lines = ["phone tool — only offered while the hexiel app is connected to the chat", ""]
session = make_session()
lines.append(f"  no phone connected: tool offered = {'phone' not in session._absent_tools()}")
lines.append("  → " + call(session, action="volume", level=30).text)
fake(phone.link(session), "android", list(phone.ACTIONS))
lines += [f"  android app connected: tool offered = {'phone' not in session._absent_tools()}", ""]
for args in ({"action": "volume", "level": 30}, {"action": "timer", "seconds": 600, "label": "tea"},
             {"action": "status"}, {"action": "open_url", "url": "https://example.org"},
             {"action": "open", "app": "gallery"}):
    shown = " ".join(f"{k}={v}" for k, v in args.items())
    lines += [f"  phone {shown}", f"  → {call(session, **args).text}", ""]
ios = make_session()
fake(phone.link(ios), "ios", ["status", "volume", "media", "timer", "open_url", "open", "flashlight", "share"])
lines += ["  phone action=alarm time=07:30 (iPhone before iOS 26)",
          "  → " + call(ios, action="alarm", time="07:30").text, ""]
tests = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_phone.py"],
                       cwd=ROOT, capture_output=True, text=True).stdout.strip().splitlines()
lines.append("tests/test_phone.py: " + tests[-1].strip("= "))
_shot("phone-tool-results", f"hexiel {hexiel.__version__} — the AI controls the phone through the app", lines)
