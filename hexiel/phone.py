"""Phone control: the AI asks the user's phone, through the hexiel app, to change the volume, control media, set a
timer or alarm, open a URL or an app, and the like.

The app says it is a phone when its socket to the chat opens (a ``phone_hello`` frame: platform plus the actions it
can do). While one is connected, the session offers the ``phone`` tool; a call sends ``phone_action`` to that one
phone and waits for its ``phone_result`` (same id) — the same round-trip tool approvals use, so the relay just
passes the frames through. The phone is the enforcement point: it runs harmless actions at once and asks the user
before anything that leaves the app or changes persistent state, whatever this side says.

    hexiel → phone   {"t": "phone_action", "id": 7, "action": "timer", "args": {"seconds": 300, "label": "tea"}}
    phone  → hexiel  {"t": "phone_result", "id": 7, "status": "done|declined|unsupported|error", "text": "..."}
    hexiel → phone   {"t": "phone_cancel", "id": 7}           (gave up waiting: close the prompt)
"""

import itertools
import re
import threading
import time

ACTIONS = ("status", "volume", "media", "timer", "alarm", "alarms", "open_url", "open", "flashlight", "share")
ASKS = {"alarm", "alarms", "open_url", "open", "share"}       # the phone asks the user first: wait longer
STREAMS = ("media", "ring", "alarm", "notification", "call")
STEPS = ("up", "down", "mute", "unmute")
MEDIA = ("play", "pause", "toggle", "next", "previous", "stop")
APPS = ("gallery", "camera", "clock", "maps", "settings", "music", "browser", "calendar")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
URL_SCHEMES = ("http", "https", "geo", "mailto")
QUICK_TIMEOUT = 15.0
ASK_TIMEOUT = 60.0

_ids = itertools.count(1)


class Link:
    """The phones connected to one session's chat, and the actions waiting for their answer."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.phones: dict = {}           # key -> {"platform", "actions", "send", "at"}
        self.pending: dict = {}          # id -> {"event", "reply"}

    def attach(self, key, hello: dict, send) -> None:
        platform = str(hello.get("platform", ""))[:20] or "phone"
        actions = [a for a in hello.get("actions") or [] if a in ACTIONS]
        with self.lock:
            self.phones[key] = {"platform": platform, "actions": actions, "send": send, "at": time.monotonic()}

    def detach(self, key) -> None:
        with self.lock:
            self.phones.pop(key, None)

    def phone(self) -> dict | None:
        """The phone that connected last and can do something (a web build of the app can't)."""
        with self.lock:
            able = [p for p in self.phones.values() if p["actions"]]
        return max(able, key=lambda p: p["at"]) if able else None

    def resolve(self, frame: dict) -> bool:
        try:
            rid = int(frame.get("id", 0))
        except (TypeError, ValueError):
            return False
        with self.lock:
            holder = self.pending.get(rid)
        if holder is None:
            return False
        holder["reply"] = frame
        holder["event"].set()
        return True

    def request(self, action: str, args: dict, stop=None, timeout: float | None = None) -> tuple[str, str]:
        """(status, text): status is done | declined | unsupported | error | offline | timeout | stopped."""
        phone = self.phone()
        if phone is None:
            return "offline", "no phone is connected — open the hexiel app on the phone (the Assistant or this chat)"
        if action not in phone["actions"]:
            return "unsupported", f"{action} isn't possible on this phone ({phone['platform']})"
        rid = next(_ids)
        holder = {"event": threading.Event(), "reply": None}
        with self.lock:
            self.pending[rid] = holder
        wait = timeout if timeout is not None else (ASK_TIMEOUT if action in ASKS else QUICK_TIMEOUT)
        try:
            try:
                phone["send"]({"t": "phone_action", "id": rid, "action": action, "args": args})
            except Exception as exc:  # noqa: BLE001 - a socket that just closed
                return "offline", f"couldn't reach the phone ({type(exc).__name__})"
            deadline = time.monotonic() + wait
            while not holder["event"].wait(min(0.25, max(deadline - time.monotonic(), 0))):
                if stop is not None and stop.is_set():
                    self._cancel(phone, rid)
                    return "stopped", "stopped before the phone answered"
                if time.monotonic() >= deadline:
                    self._cancel(phone, rid)
                    asked = " (it may still be waiting for the user to confirm)" if action in ASKS else ""
                    return "timeout", f"the phone didn't answer within {int(wait)} s{asked}"
        finally:
            with self.lock:
                self.pending.pop(rid, None)
        reply = holder["reply"] or {}
        status = str(reply.get("status", "error"))
        if status not in ("done", "declined", "unsupported", "error"):
            status = "error"
        text = str(reply.get("text", "") or status)[:500]
        return status, text

    @staticmethod
    def _cancel(phone: dict, rid: int) -> None:
        try:
            phone["send"]({"t": "phone_cancel", "id": rid})
        except Exception:  # noqa: BLE001 - it's gone anyway
            pass


def link(session) -> Link:
    """The session's phone link (made on first use; every view of the chat shares it)."""
    return session.__dict__.setdefault("phone_link", Link())


def connected(session) -> bool:
    found = session.__dict__.get("phone_link")
    return found is not None and found.phone() is not None


def clean_args(action: str, args: dict) -> tuple[dict, str]:
    """(args for the phone, error). Only what the action uses, checked and normalised."""
    if action == "status":
        return {}, ""
    if action == "volume":
        out = {"stream": str(args.get("stream") or "media").lower()}
        if out["stream"] not in STREAMS:
            return {}, f"stream must be one of {', '.join(STREAMS)}"
        if args.get("level") is not None:
            try:
                out["level"] = max(0, min(100, int(round(float(args["level"])))))
            except (TypeError, ValueError):
                return {}, "level is a percentage 0-100"
        elif args.get("step"):
            out["step"] = str(args["step"]).lower()
            if out["step"] not in STEPS:
                return {}, f"step must be one of {', '.join(STEPS)}"
        return out, ""
    if action == "media":
        command = str(args.get("command") or "").lower()
        return ({"command": command}, "") if command in MEDIA else ({}, f"command must be one of {', '.join(MEDIA)}")
    if action == "timer":
        try:
            seconds = int(float(args.get("seconds") or 0))
        except (TypeError, ValueError):
            seconds = 0
        if not 1 <= seconds <= 86400:
            return {}, "seconds must be 1-86400"
        return {"seconds": seconds, "label": str(args.get("label") or "")[:60]}, ""
    if action == "alarm":
        match = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", str(args.get("time") or ""))
        if not match or int(match[1]) > 23 or int(match[2]) > 59:
            return {}, "time must be HH:MM (24-hour)"
        days = [str(d).lower()[:3] for d in (args.get("days") or [])]
        if any(d not in DAYS for d in days):
            return {}, f"days are {', '.join(DAYS)}"
        return {"hour": int(match[1]), "minute": int(match[2]), "label": str(args.get("label") or "")[:60],
                "days": sorted(set(days), key=DAYS.index)}, ""
    if action == "alarms":
        return {}, ""
    if action == "open_url":
        url = str(args.get("url") or "").strip()
        scheme = url.split(":", 1)[0].lower() if ":" in url else ""
        if scheme not in URL_SCHEMES or len(url) > 2000:
            return {}, f"url must be {'/'.join(URL_SCHEMES)}"
        return {"url": url}, ""
    if action == "open":
        app = str(args.get("app") or "").lower()
        return ({"app": app}, "") if app in APPS else ({}, f"app must be one of {', '.join(APPS)}")
    if action == "flashlight":
        return {"on": args.get("on") is not False}, ""
    if action == "share":
        text = str(args.get("text") or "").strip()
        return ({"text": text[:4000]}, "") if text else ({}, "share needs text")
    return {}, f"action must be one of {', '.join(ACTIONS)}"


DESCRIPTION = ("Control the user's phone through the hexiel app (offered only while it is connected). action: "
               "status (battery, volume); volume (stream media|ring|alarm|notification, level 0-100 or step "
               "up|down|mute|unmute, neither = read); media (command play|pause|toggle|next|previous|stop); timer "
               "(seconds, label); alarm (time HH:MM, label, days mon..sun); alarms (show list); open_url (url); open "
               "(app gallery|camera|clock|maps|settings|music|browser|calendar); flashlight (on); share (text). "
               "Opening things, alarms and share ask the user on the phone first.")

PARAMS = {"type": "object", "properties": {
    "action": {"type": "string", "enum": list(ACTIONS)},
    "stream": {"type": "string", "enum": list(STREAMS)},
    "level": {"type": "integer"}, "step": {"type": "string", "enum": list(STEPS)},
    "command": {"type": "string", "enum": list(MEDIA)},
    "seconds": {"type": "integer"}, "label": {"type": "string"},
    "time": {"type": "string"}, "days": {"type": "array", "items": {"type": "string", "enum": list(DAYS)}},
    "url": {"type": "string"}, "app": {"type": "string", "enum": list(APPS)},
    "on": {"type": "boolean"}, "text": {"type": "string"},
}, "required": ["action"]}


def run(args: dict, session, stop=None) -> tuple[str, bool]:
    """(text, is_error) for the tool."""
    action = str(args.get("action") or "").lower()
    if action not in ACTIONS:
        return f"error: action must be one of {', '.join(ACTIONS)}", True
    clean, problem = clean_args(action, args)
    if problem:
        return f"error: {problem}", True
    if session is None:
        return "no phone is connected — open the hexiel app on the phone", True
    status, text = link(session).request(action, clean, stop)
    if status == "done":
        return f"phone: {text}", False
    if status == "declined":
        return ("phone: the user declined on the phone" if "declin" in text.lower()
                else f"phone: the user declined on the phone ({text})"), False
    return f"phone {status}: {text}", True


def tool_def():
    from .tools import ToolDef, ToolResult

    def run_tool(args, ctx):
        text, is_error = run(args, getattr(ctx, "session", None), getattr(ctx, "stop_event", None))
        return ToolResult(text=text, is_error=is_error)

    # always_ok: the phone itself asks before anything that leaves the app (it never trusts this side to have asked)
    return ToolDef("phone", DESCRIPTION, PARAMS, always_ok=True, run=run_tool)
