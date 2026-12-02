"""The phone tool: offered only while the hexiel phone app is connected, and a round-trip over the chat's socket
(phone_hello → phone_action → phone_result), with the not-connected, timeout, declined and unsupported answers."""

import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import phone
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext, build_tools

aiohttp = pytest.importorskip("aiohttp")


def make_session() -> Session:
    tools = build_tools(Toolchain())
    session = Session(ModelConfig(name="t", provider="openai", model="m", base_url="http://127.0.0.1:9/v1"),
                      Settings(), cwd=str(Path(__file__).parent), tools=tools, system_prompt="t")
    session.bind_tool_ctx(ToolContext(cwd=str(Path(__file__).parent), chain=Toolchain()))
    return session


def call(session, **args):
    tool = next(t for t in session.tools if t.name == "phone")
    return tool.run(args, session.tool_ctx)


class FakePhone:
    """Answers each phone_action on a thread, the way the app does over the socket."""

    def __init__(self, link, answer, actions=phone.ACTIONS, platform="android"):
        self.link, self.answer, self.sent = link, answer, []
        link.attach("fake", {"platform": platform, "actions": list(actions)}, self.send)

    def send(self, frame):
        self.sent.append(frame)
        if frame["t"] == "phone_action":
            reply = self.answer(frame)
            if reply is not None:
                threading.Timer(0.05, self.link.resolve, args=({"t": "phone_result", "id": frame["id"], **reply},)).start()


def test_tool_offered_only_while_a_phone_is_connected():
    session = make_session()
    assert "phone" in session._absent_tools()
    link = phone.link(session)
    link.attach("web", {"platform": "web", "actions": []}, lambda f: None)       # a browser build can do nothing
    assert "phone" in session._absent_tools()
    link.attach("p", {"platform": "ios", "actions": ["volume"]}, lambda f: None)
    assert "phone" not in session._absent_tools()
    assert "phone" in [d["name"] for d in session._tool_defs()]
    link.detach("p")
    assert "phone" in session._absent_tools()


def test_not_connected():
    session = make_session()
    result = call(session, action="volume", level=30)
    assert result.is_error and "no phone is connected" in result.text


def test_round_trip_sends_clean_args_and_returns_the_phone_text():
    session = make_session()
    fake = FakePhone(phone.link(session), lambda f: {"status": "done", "text": "media volume set to 30%"})
    result = call(session, action="volume", level=29.6, stream="media", junk="x")
    assert not result.is_error and result.text == "phone: media volume set to 30%"
    action = fake.sent[0]
    assert action["action"] == "volume" and action["args"] == {"stream": "media", "level": 30}


def test_declined_and_unsupported():
    session = make_session()
    FakePhone(phone.link(session), lambda f: {"status": "declined", "text": "declined"})
    result = call(session, action="open_url", url="https://example.org")
    assert not result.is_error and "declined" in result.text

    other = make_session()
    FakePhone(phone.link(other), lambda f: {"status": "unsupported", "text": "iOS doesn't let apps set alarms"})
    result = call(other, action="alarm", time="7:30", days=["Monday", "fri"])
    assert result.is_error and "unsupported" in result.text and "iOS" in result.text


def test_action_the_phone_did_not_offer_is_refused_without_asking():
    session = make_session()
    fake = FakePhone(phone.link(session), lambda f: {"status": "done", "text": "?"}, actions=["volume"], platform="ios")
    result = call(session, action="flashlight", on=True)
    assert result.is_error and "isn't possible on this phone (ios)" in result.text and not fake.sent


def test_timeout_cancels_the_prompt_on_the_phone():
    session = make_session()
    fake = FakePhone(phone.link(session), lambda f: None)                      # the user never answers
    status, text = phone.link(session).request("open", {"app": "gallery"}, timeout=0.3)
    assert status == "timeout" and "didn't answer" in text and "confirm" in text
    assert [f["t"] for f in fake.sent] == ["phone_action", "phone_cancel"]
    assert not phone.link(session).pending


def test_stop_gives_up_at_once():
    session = make_session()
    FakePhone(phone.link(session), lambda f: None)
    stop = threading.Event()
    stop.set()
    status, _ = phone.link(session).request("timer", {"seconds": 5}, stop=stop, timeout=30)
    assert status == "stopped"


@pytest.mark.parametrize("args,problem", [
    ({"action": "timer", "seconds": 0}, "seconds"),
    ({"action": "alarm", "time": "25:00"}, "HH:MM"),
    ({"action": "open_url", "url": "javascript:alert(1)"}, "url must be"),
    ({"action": "open", "app": "contacts"}, "app must be"),
    ({"action": "media", "command": "rewind"}, "command must be"),
    ({"action": "volume", "stream": "bass"}, "stream must be"),
    ({"action": "share"}, "needs text"),
    ({"action": "reboot"}, "action must be"),
])
def test_bad_arguments_never_reach_the_phone(args, problem):
    session = make_session()
    fake = FakePhone(phone.link(session), lambda f: {"status": "done", "text": "x"})
    result = call(session, **args)
    assert result.is_error and problem in result.text and not fake.sent


def test_alarm_args_are_normalised():
    clean, problem = phone.clean_args("alarm", {"time": "6.05", "label": "gym", "days": ["fri", "Monday", "mon"]})
    assert not problem and clean == {"hour": 6, "minute": 5, "label": "gym", "days": ["mon", "fri"]}


def test_tool_never_asks_on_the_computer():
    """The phone is the enforcement point: the computer-side approval gate is not run for it."""
    tool = phone.tool_def()
    assert tool.always_ok and not tool.readonly
    assert len(tool.description) < 600


# -- over the real web UI socket, as the app connects through the relay tunnel


async def _socket_round_trip(session):
    from aiohttp import web
    from hexiel.webui import make_app
    runner = web.AppRunner(make_app(session))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    loop = asyncio.get_running_loop()
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
                assert json.loads(await ws.receive_str())["t"] == "history"
                await ws.send_str(json.dumps({"t": "phone_hello", "platform": "android", "actions": ["timer"]}))
                for _ in range(50):
                    if phone.connected(session):
                        break
                    await asyncio.sleep(0.02)
                assert phone.connected(session)
                pending = loop.run_in_executor(None, lambda: call(session, action="timer", seconds=300, label="tea"))
                while True:
                    frame = json.loads(await asyncio.wait_for(ws.receive_str(), 5))
                    if frame["t"] == "phone_action":
                        break
                assert frame["action"] == "timer" and frame["args"] == {"seconds": 300, "label": "tea"}
                await ws.send_str(json.dumps({"t": "phone_result", "id": frame["id"], "status": "done",
                                              "text": "5-minute timer “tea” started"}))
                result = await asyncio.wait_for(pending, 5)
            for _ in range(50):                            # the socket closed: the tool goes away again
                if not phone.connected(session):
                    break
                await asyncio.sleep(0.02)
            assert not phone.connected(session)
            return result
    finally:
        await runner.cleanup()


def test_round_trip_over_the_web_ui_socket():
    session = make_session()
    result = asyncio.run(_socket_round_trip(session))
    assert not result.is_error and result.text == "phone: 5-minute timer “tea” started"
