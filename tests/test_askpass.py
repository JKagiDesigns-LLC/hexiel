"""Ticket 55b991e6273d: a command that needs a password (sudo / ssh / git) asks the person through a
masked prompt, gets the answer over a private socket, and the model never sees the password."""

import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import askpass
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext, build_tools

pytestmark = pytest.mark.skipif(not askpass.available(), reason="needs Unix sockets")

MC = ModelConfig(name="t", provider="openai", model="m", base_url="http://x")
PW = "Correct-Horse-9"  # pragma: allowlist secret (test fixture)

# a stand-in for sudo: like `sudo -A`, it runs $SUDO_ASKPASS and checks the answer
FAKE_SUDO = """#!/bin/sh
echo "args: $*"
[ "$1" = "-A" ] || { echo "sudo: a terminal is required" >&2; exit 1; }
shift
for i in 1 2 3; do
  pw=$("$SUDO_ASKPASS" "[sudo] password for tester:") || { echo "sudo: no password was provided" >&2; exit 1; }
  [ "$pw" = "@PW@" ] && { echo "ran as root: $*"; exit 0; }
  echo "Sorry, try again." >&2
done
exit 1
""".replace("@PW@", PW)


@pytest.fixture
def fake_sudo(tmp_path, monkeypatch):
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text(FAKE_SUDO)
    sudo.chmod(sudo.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return sudo


def _session(tmp_path, answers):
    tools = [t for t in build_tools(Toolchain()) if t.name == "bash"]
    s = Session(MC, Settings(), str(tmp_path), tools, "sys")
    s.bind_tool_ctx(ToolContext(cwd=str(tmp_path), chain=Toolchain()))
    s.auto_approve = True
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return answers.pop(0) if answers else None
    s.ask_secret = ask
    return s, asked


def _result(s):
    return [m for m in s.messages if m.get("role") == "tool"][-1]["content"]


def test_sudo_asks_the_user_and_continues(tmp_path, fake_sudo):
    s, asked = _session(tmp_path, [PW])
    s._execute_tool({"id": "c1", "name": "bash", "arguments": {"command": "sudo -u root whoami"}})
    out = _result(s)
    assert "ran as root: -u root whoami" in out
    assert asked and "[sudo] password" in asked[0]
    assert PW not in out and PW not in str(s.messages)          # never in the chat
    assert "asked the user for a password" in out


def test_session_remembers_sudo_password_once_per_command(tmp_path, fake_sudo):
    s, asked = _session(tmp_path, [PW])
    s._execute_tool({"id": "c1", "name": "bash", "arguments": {"command": "sudo true"}})
    s._execute_tool({"id": "c2", "name": "bash", "arguments": {"command": "sudo true"}})
    assert len(asked) == 1 and "ran as root" in _result(s)


def test_wrong_cached_password_is_dropped_and_user_asked(tmp_path, fake_sudo):
    s, asked = _session(tmp_path, ["wrong-one", PW])
    s._execute_tool({"id": "c1", "name": "bash", "arguments": {"command": "sudo true"}})
    assert "ran as root" in _result(s) and len(asked) == 2 and "not accepted" in asked[1]


def test_cancel_fails_cleanly_and_tells_the_model(tmp_path, fake_sudo):
    s, asked = _session(tmp_path, [])
    s._execute_tool({"id": "c1", "name": "bash", "arguments": {"command": "sudo true"}})
    out = _result(s)
    assert len(asked) == 1 and "they cancelled" in out and "Do not retry" in out


def test_without_a_ui_nothing_is_installed(tmp_path, fake_sudo):
    s, _ = _session(tmp_path, [])
    s.ask_secret = None
    s._execute_tool({"id": "c1", "name": "bash", "arguments": {"command": "sudo true"}})
    assert "a terminal is required" in _result(s)


def test_helper_files_are_private_and_cleaned_up():
    with askpass.Askpass(lambda p: None) as gate:
        d = Path(gate._helper).parent
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert not d.exists()


def test_tui_secret_screen_is_masked_and_returns_the_value():
    import asyncio

    from textual.app import App
    from textual.widgets import Input

    from hexiel.tui import SecretScreen

    got = []

    class Host(App):
        def on_mount(self):
            self.push_screen(SecretScreen("[sudo] password for tester:", "sudo pacman -Syu"), callback=got.append)

    async def drive():
        app = Host()
        async with app.run_test() as pilot:
            await pilot.pause()
            field = app.screen.query_one("#secret-input", Input)
            assert field.password
            await pilot.press(*"Correct-Horse-9")
            await pilot.press("enter")
            await pilot.pause()
            app.push_screen(SecretScreen("again:"), callback=got.append)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
    asyncio.run(drive())
    assert got == [PW, None]


def test_an_open_prompt_counts_as_waiting_so_the_command_is_not_parked_under_it():
    import threading as th
    import time
    started, release = th.Event(), th.Event()

    def ask(prompt):
        started.set()
        release.wait(5)
        return "pw"
    with askpass.Askpass(ask) as gate:
        t = th.Thread(target=gate._answer, args=("[sudo] password for me:",))
        t.start()
        started.wait(5)
        time.sleep(0.3)
        assert gate.waited >= 0.25            # counted while the dialog is still open
        release.set()
        t.join(5)
    assert gate.waited >= 0.25 and not gate.unanswered


def test_an_unanswered_prompt_gives_up_and_says_the_user_is_away(monkeypatch):
    monkeypatch.setattr(askpass, "PROMPT_TIMEOUT", 0)
    with askpass.Askpass(lambda p: None) as gate:
        assert gate._answer("[sudo] password for me:") is None
    assert gate.unanswered and "nobody answered" in gate.note()


def test_leaving_the_gate_signals_an_open_prompt_to_close():
    with askpass.Askpass(lambda p: None) as gate:
        assert not gate.gone.is_set()
    assert gate.gone.is_set()
