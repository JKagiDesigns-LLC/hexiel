"""The phone assistant's Python side: the wake frame (hello → hello_ok) and the read-only /assistant report.

Both work with no model at all, which is the point: the assistant gesture has to answer while the model on the
machine is busy, unreachable or not configured. The lock-screen rules (a locked screen never auto-approves, and
shows no chat text unless it is the person's own chat) are checked here, on the machine that holds the text.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import assist
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext, build_tools


def make_session(tmp_path: Path) -> Session:
    tools = build_tools(Toolchain())
    session = Session(
        ModelConfig(
            name="t", provider="openai", model="m", base_url="http://127.0.0.1:9/v1"
        ),
        Settings(),
        cwd=str(tmp_path),
        tools=tools,
        system_prompt="t",
    )
    session.bind_tool_ctx(ToolContext(cwd=str(tmp_path), chain=Toolchain()))
    return session


# ---------------------------------------------------------------- the wake frame


def test_the_assistant_gesture_starts_listening_and_speaks():
    """The whole point of the gesture: it opens straight into listening and speaks the answer back."""
    state = assist.voice_state("assistant")
    assert state["listen"] is True
    assert state["speak"] is True
    assert state["short_answers"] is True
    assert state["open"] == "assistant"
    assert state["write_allowed"] is True


def test_a_widget_taps_into_the_mic_but_never_talks_back_or_writes():
    """WidgetKit/widget taps deep-link into the app with the microphone open (todo), but a tapped widget is read,
    not listened to, and must never be a route to an auto-approved write."""
    state = assist.voice_state("widget")
    assert state["listen"] is True
    assert state["speak"] is False
    assert state["short_answers"] is False
    assert state["write_allowed"] is False


def test_an_automations_control_opens_the_runs_page():
    assert assist.voice_state("automations")["open"] == "automations"
    assert assist.voice_state("chat")["open"] == "chat"


def test_an_unknown_surface_is_treated_as_the_assistant():
    """A newer app build sending a surface this hexiel has never heard of must still be answered, not refused."""
    assert assist.voice_state("holo-widget")["open"] == "assistant"


def test_a_locked_screen_may_ask_but_never_write():
    state = assist.voice_state("assistant", locked=True)
    assert state["write_allowed"] is False
    assert (
        state["show_text"] is True
    )  # their own assistant: the answer is theirs to read
    widget = assist.voice_state("widget", locked=True)
    assert widget["show_text"] is False


def test_speak_false_or_a_quiet_mode_is_honoured():
    assert assist.voice_state("assistant", speak=False)["speak"] is False


def test_hello_ok_carries_only_the_six_answers():
    assert set(assist.voice_state("assistant")) == {
        "listen",
        "speak",
        "short_answers",
        "open",
        "write_allowed",
        "show_text",
    }


# ---------------------------------------------------------------- short answers and speech


def test_short_answers_drop_code_and_keep_one_paragraph():
    long = (
        "The build passed. " * 4
        + "\n\n```sh\npytest -q\n"
        + "x" * 900
        + "\n```\n\n"
        + "More detail."
    )
    said = assist.spoken(long)
    assert "pytest" not in said and "```" not in said
    assert said.startswith("The build passed.")
    assert "Code is on screen." in said
    assert len(said) <= assist.SPOKEN_LIMIT + 20  # the ellipsis it adds when it cuts


def test_spoken_keeps_a_link_s_words_not_its_url():
    said = assist.spoken("See [the docs](https://hexiel.tech/deep/link?x=1) for more.")
    assert "the docs" in said and "hexiel.tech" not in said


def test_spoken_never_returns_nothing_for_a_long_paragraph():
    """One enormous paragraph has no blank line to cut on: it must still be spoken, just shortened."""
    said = assist.spoken("word " * 400)
    assert said.strip()
    assert len(said) <= assist.SPOKEN_LIMIT + 20


def test_a_widget_reply_is_shown_but_not_spoken():
    assert assist.answer("All done.", "assistant")["speak"] == "All done."
    assert assist.answer("All done.", "widget")["speak"] == ""


def test_a_widget_reply_on_a_locked_screen_needs_an_unlock():
    frame = assist.answer("a secret from a file", "widget", locked=True)
    assert frame["needs_unlock"] is True
    assert frame["show_text"] is False


# ---------------------------------------------------------------- the read-only report


def test_the_report_answers_with_no_model_and_no_network(tmp_path):
    """The assistant has to answer while the model is busy or unreachable: this path calls no provider."""
    session = make_session(tmp_path)
    text = assist.report(session)
    assert text.startswith("assistant — ")
    assert "idle" in text or "working" in text
    assert "phone: none connected" in text


def test_the_report_says_what_is_waiting(tmp_path):
    session = make_session(tmp_path)
    session.plan_mode = True
    assert "plan mode is on" in assist.report(session)


def test_the_report_counts_a_connected_phone(tmp_path):
    from hexiel import phone

    session = make_session(tmp_path)
    phone.link(session).attach(
        "p", {"platform": "ios", "actions": ["volume", "timer"]}, lambda f: None
    )
    assert "phone: ios (2 actions)" in assist.report(session)


def test_a_broken_phone_link_does_not_lose_the_rest_of_the_report(tmp_path):
    """One part failing must leave the others: the report is what the assistant answers with, whole or not at all."""
    session = make_session(tmp_path)

    class Boom:
        def phone(self):
            raise RuntimeError("socket state is gone")

    session.__dict__["phone_link"] = Boom()
    text = assist.report(session)
    assert text.startswith("assistant — ")
    assert "phone:" not in text


def test_the_report_lists_a_scheduled_job(tmp_path, monkeypatch):
    """Automations are the thing people ask the phone about ("did last night's backup run?")."""
    monkeypatch.setenv("HEXIEL_JOBS_FILE", str(tmp_path / "jobs.json"))
    from hexiel import jobs

    jobs.add("nightly backup", "0 3 * * *", "check the backup", str(tmp_path))
    assert "automation: nightly backup" in assist.report(make_session(tmp_path))


# ---------------------------------------------------------------- dispatch


def test_is_command_only_matches_the_assistant_command():
    assert assist.is_command("/assistant")
    assert assist.is_command("/ASSISTANT status")
    assert not assist.is_command("/assistantish")
    assert not assist.is_command("ask the assistant")


def test_command_help_and_voice_are_short_and_name_the_flags():
    session = make_session(Path("/tmp"))
    assert "assistant commands" in assist.command(session, "help")
    voice = assist.command(session, "voice")
    assert "listen" in voice and "speak" in voice and "short_answers" in voice


def test_command_with_no_argument_is_the_report(tmp_path):
    session = make_session(tmp_path)
    assert assist.command(session, "") == assist.report(session)


# ---------------------------------------------------------------- the wire frame


async def _hello_roundtrip(tmp_path):
    """Drive the real websocket: the phone's wake frame in, the voice answers out, with no model called."""
    import aiohttp
    from aiohttp import web

    from hexiel.webui import make_app

    session = make_session(tmp_path)
    app = make_app(session)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    answers = []
    try:
        async with aiohttp.ClientSession() as client:  # noqa: SIM117 - the ws lives inside the session
            async with client.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
                await asyncio.wait_for(ws.receive_str(), 5)  # history hello
                for frame in (
                    {"t": "hello", "surface": "assistant"},
                    {"t": "hello", "surface": "widget", "locked": True},
                ):
                    await ws.send_str(json.dumps(frame))
                    data = json.loads(await asyncio.wait_for(ws.receive_str(), 5))
                    assert data["t"] == "hello_ok"
                    answers.append(data["voice"])
    finally:
        await runner.cleanup()
    return answers


def test_the_web_ui_answers_a_hello_frame_without_a_model(tmp_path):
    """The frame the phone sends when the gesture opens it: {"t": "hello"} → {"t": "hello_ok", voice…}."""
    pytest.importorskip("aiohttp")
    answers = asyncio.run(_hello_roundtrip(tmp_path))
    assert answers[0]["listen"] is True and answers[0]["speak"] is True
    assert answers[1]["write_allowed"] is False and answers[1]["show_text"] is False


def test_a_hello_frame_never_reaches_the_model(tmp_path, monkeypatch):
    """The whole reason this path exists: the assistant answers while the model is busy or unreachable."""
    pytest.importorskip("aiohttp")
    import hexiel.session as session_mod

    def explode(self, text):
        raise AssertionError("a hello frame launched a turn")

    monkeypatch.setattr(session_mod.Session, "_turn_body", explode)
    assert asyncio.run(_hello_roundtrip(tmp_path))[0]["speak"] is True


def test_the_assistant_slash_command_is_listed_for_both_uis():
    """A command a person can type must be in the shared table (/help, /api/commands and autocomplete read it)."""
    from hexiel.commands import BUILTIN

    assert "assistant" in [name for name, _, _ in BUILTIN]
