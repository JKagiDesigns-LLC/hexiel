"""The phone assistant's Python side: everything the phone asks for that a model should not have to guess.

The phone app talks to one reserved chat on this machine (``remote.assistant_sid``), and the ws frame language is
``{"t": "send" | "stop" | "approve" | "assistant" | "hello"}``. Two kinds of question arrive that are answerable
without a model at all, and both are answered here, instantly and offline:

* ``/assistant`` — a read-only report on the machine: what is running, how busy it is, what is waiting for
  approval, the automations and their last runs, timers, and the state of the connection. This is why the
  assistant can be summoned when the model is busy, unreachable or not configured at all.
* ``hello`` — the wake frame: the app has been opened by the assistant gesture (or a widget), so it wants a
  session in voice mode, reading replies aloud, with the microphone open and a spoken-length answer. ``greet()``
  decides all six answers (start listening, speak, short answers, which page to open, whether the lock screen may
  show the answer, and what to say back).

Nothing here is a new dependency: the platform probes are stdlib, everything else is asked of the parts of hexiel
that already know (``digest``, ``timers``, ``jobs``, ``permissions``, ``remote``).

    phone → hexiel   {"t": "hello", "surface": "assistant", "locked": true}
    hexiel → phone   {"t": "hello_ok", "voice": <voice_state()>}
"""

from __future__ import annotations

import re

SURFACES = ("assistant", "widget", "shortcut", "quick_ask", "chat", "automations")
# Summoned by the person to ask something, so the microphone opens on arrival.
LISTEN_SURFACES = ("assistant", "widget", "shortcut", "quick_ask")
# Where the answer is read aloud by default ("spoken answer by default when launched by voice"): the surfaces that
# were launched *as* voice. A widget is listened to by a person holding a phone who tapped it, not a voice launch.
VOICE_SURFACES = ("assistant", "quick_ask", "shortcut")
# Surfaces that show a *new* answer on a locked screen. A chat you opened yourself may show its own text; a widget
# or the lock-screen control is a spectator, and the bullet "no chat text on the lock screen unless the user opts
# in" is enforced here, on the machine that has the text.
LOCK_SHOWABLE = ("assistant", "chat")
SPOKEN_LIMIT = 600  # characters read aloud; the rest is on screen
SHORT_LIMIT = 400  # "short answers mode": how much of a reply the phone keeps to speak
VOICE_FLAGS = ("listen", "speak", "short_answers")


def _surface(kind: str) -> str:
    kind = str(kind or "").strip().lower()
    return kind if kind in SURFACES else "assistant"


def greet(kind: str = "assistant", locked: bool = False, speak: bool = True) -> dict:
    """What to do when the phone wakes hexiel: start listening, speak the answer, keep it short, where to go.

    ``locked`` is the phone saying the screen is locked and this ask came from a surface that may run without an
    unlock (the lock-screen widget, the assistant gesture on a locked phone). A question from a locked screen is
    always answerable in words and never a write: ``write_allowed`` is False, and the phone is told so it can
    refuse an approval before hexiel ever sees one.
    """
    kind = _surface(kind)
    listening = kind in LISTEN_SURFACES
    speaking = listening and kind in VOICE_SURFACES
    return {
        "surface": kind,
        "listen": listening,
        "speak": bool(speak) and speaking,
        "short_answers": bool(speaking),
        "open": "assistant"
        if kind in LISTEN_SURFACES
        else "automations"
        if kind == "automations"
        else "chat",
        "write_allowed": not locked and kind != "widget",
        "show_text": (not locked) or kind in LOCK_SHOWABLE,
        "say": "What can I do?" if listening else "",
    }


def voice_state(
    kind: str = "assistant", locked: bool = False, speak: bool = True
) -> dict:
    """``greet`` as the frame the app reads (same six answers, named for the wire)."""
    asked = greet(kind, locked, speak)
    return {
        key: asked[key] for key in VOICE_FLAGS + ("open", "write_allowed", "show_text")
    }


def spoken(text: str, limit: int = SPOKEN_LIMIT) -> str:
    """A reply reduced to what is worth saying out loud: code blocks dropped, one paragraph, capped.

    The phone's own ``Voice.say`` cleans emphasis marks; this is the shorter step *before* it, so a long answer
    with a stack of code in the middle becomes one or two sentences a person can listen to on a walk.
    """
    body = re.sub(r"```[\s\S]*?```", " Code is on screen. ", str(text or ""))
    body = re.sub(r"`([^`]*)`", r"\1", body)  # inline code reads fine
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", body)  # images: nothing to say
    body = re.sub(
        r"\[([^\]]*)\]\([^)]*\)", r"\1", body
    )  # links: say the words, not the URL
    body = re.sub(
        r"^\s{0,3}#{1,6}\s*", "", body, flags=re.MULTILINE
    )  # headings keep their words, lose the hashes
    body = re.sub(r"^\s*[-*+]\s+", "", body, flags=re.MULTILINE)
    paragraphs = [" ".join(p.split()) for p in body.split("\n\n")]
    spoken_text = ""
    for paragraph in paragraphs:
        if not paragraph:
            continue
        candidate = f"{spoken_text} {paragraph}".strip()
        if len(candidate) > limit:
            break
        spoken_text = candidate
    if not spoken_text:
        spoken_text = " ".join(body.split())
    if len(spoken_text) > limit:
        cut = spoken_text[:limit]
        spoken_text = cut[: cut.rfind(" ")] + " …" if " " in cut else cut
    return spoken_text


def answer(text: str, kind: str = "assistant", locked: bool = False) -> dict:
    """One assistant reply as the wire frame: what to speak, what may be shown, and whether it needs an unlock.

    ``needs_unlock`` is set when the phone must not show this on a locked screen — a reply that quotes files, a
    command's output or a key. The app uses it to hold the text back behind one tap; the text itself is never
    withheld (the person did ask), only its display. Only a surface that was launched as voice gets a ``speak``
    line: a widget tapped on a home screen shows its answer, it does not talk to the room.
    """
    kind = _surface(kind)
    body = str(text or "")
    said = spoken(body) if kind in VOICE_SURFACES else ""
    return {
        "t": "assistant",
        "text": body,
        "speak": said,
        "show_text": (not locked) or kind in LOCK_SHOWABLE,
        "needs_unlock": bool(locked) and kind not in LOCK_SHOWABLE,
    }


# ---------------------------------------------------------------- the read-only report


def report(session) -> str:
    """``/assistant``: what this machine is doing, in plain text, with no model and no network.

    Every part is optional: a session that has never run a turn, has no timers and no jobs still gets a useful
    answer ("nothing is running"), and a missing piece never raises.
    """
    lines = ["assistant — " + _what(session)]
    lines += _busy_lines(session)
    lines += _waiting_lines(session)
    lines += _schedule_lines(session)
    lines += _link_lines(session)
    return "\n".join(done for done in lines if done)


def _what(session) -> str:
    """The machine in four words: its name and whether it is connected to the relay."""
    try:
        from . import remote

        cfg = remote.load_config()
        name = cfg.get("name") or "this machine"
        linked = (
            "linked to Hexiel Remote"
            if cfg.get("device_token")
            else "not linked to Hexiel Remote"
        )
        return f"{name} — {linked}"
    except Exception:  # noqa: BLE001 - a missing config is not an error here
        return "this machine"


def _busy_lines(session) -> list[str]:
    """Running or idle, on which model, and how much context is used."""
    out = []
    try:
        busy = (
            bool(session.busy_probe())
            if getattr(session, "busy_probe", None)
            else False
        )
        model = getattr(getattr(session, "model_config", None), "name", "") or "?"
        where = getattr(session, "active_model", "") or getattr(
            getattr(session, "model_config", None), "model", ""
        )
        state = "working" if busy else "idle"
        out.append(f"{state} · {model} ({where})" if where else f"{state} · {model}")
    except Exception:  # noqa: BLE001,S110 - this part of the report is simply left out
        pass
    try:
        used, window = session.tokens_now(), session.model_config.context_window
        out.append(
            f"context {used:,} of {window:,} tokens ({min(100, 100 * used // max(window, 1))}%)"
        )
    except Exception:  # noqa: BLE001,S110 - this part of the report is simply left out
        pass
    return out


def _waiting_lines(session) -> list[str]:
    """Work that is waiting on a person: queued messages, plan holds, and the project's open todo steps."""
    out = []
    try:
        if getattr(session, "plan_mode", False):
            out.append("plan mode is on — nothing is changed until you approve a plan")
    except Exception:  # noqa: BLE001,S110 - this part of the report is simply left out
        pass
    try:
        from . import todo as todo_mod

        line = todo_mod.summary_line(getattr(session, "cwd", "."))
        if line:
            out.append(line)
    except Exception:  # noqa: BLE001,S110 - this part of the report is simply left out
        pass
    return out


def _schedule_lines(session) -> list[str]:
    """Timers running here, and the automations with when each last ran."""
    out = []
    try:
        from . import timers as timers_mod

        running = timers_mod.active(getattr(session, "cwd", ".")) or []
        for timer in running[:4]:
            out.append(
                f"timer: {timer.get('label') or 'timer'} — {timer.get('left') or timer.get('ends', '')}"
            )
    except Exception:  # noqa: BLE001,S110 - this part of the report is simply left out
        pass
    try:
        from . import jobs as jobs_mod

        for job in jobs_mod.load()[:5]:
            out.append(
                f"automation: {job.get('name', '?')} — {job.get('schedule', '')}"
            )
    except Exception:  # noqa: BLE001,S110 - this part of the report is simply left out
        pass
    return out


def _link_lines(session) -> list[str]:
    """Whether a phone is connected, and which actions it will take without asking."""
    try:
        from . import phone as phone_mod

        found = phone_mod.link(session).phone()
        if found is None:
            return ["phone: none connected"]
        return [f"phone: {found['platform']} ({len(found['actions'])} actions)"]
    except Exception:  # noqa: BLE001 - this part of the report is simply left out
        return []


def is_command(text: str) -> bool:
    """True for ``/assistant`` and its ``status``/``help`` arguments (the tool of the same name stays usable)."""
    word = str(text or "").strip().lower()
    return word == "/assistant" or word.startswith("/assistant ")


def command(session, arg: str = "") -> str:
    """``/assistant`` typed in a chat: ``status`` (default), ``voice`` (what the phone would be told) or ``help``."""
    arg = str(arg or "").strip().lower()
    if arg == "voice":
        state = voice_state()
        flags = ", ".join(name for name in VOICE_FLAGS if state[name])
        return f"phone voice: {flags or 'nothing'} · opens {state['open']}"
    if arg == "help":
        return (
            "assistant commands: /assistant (what this machine is doing), /assistant voice (what the phone is "
            "told when it wakes hexiel), /assistant help. The phone app sends a hello frame and gets these back; "
            "nothing here needs a model, so the assistant still answers while it is busy."
        )
    return report(session)
