"""#/sidequest — a throwaway detour context: the live chat is stashed and replayed untouched,
the detour starts empty, and neither its messages nor a session file survive the return."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from tests.test_tui import make_app, run


def fake_session(tmp_path: Path, messages: list[dict], **attrs) -> Session:
    mc = ModelConfig(name="t", provider="openai", model="m", base_url="")
    s = Session(mc, Settings(), str(tmp_path), [], "sys")
    s.messages = messages
    for key, value in attrs.items():
        setattr(s, key, value)
    return s


def chat_texts(app) -> str:
    return json.dumps([str(getattr(w, "visual", getattr(w, "source", "")))
                       for w in app.query_one("#chat").children])


# ---------------------------------------------------------------- persistence

def test_ephemeral_session_is_never_saved(tmp_path):
    from hexiel.config import home_data_dir
    s = fake_session(tmp_path, [{"role": "user", "content": "detour"}], ephemeral=True)
    s.save()
    assert not (home_data_dir() / "sessions" / f"{s.id}.json").exists()
    # the same session, once no longer throwaway, persists normally
    s.ephemeral = False
    s.save()
    assert json.loads((home_data_dir() / "sessions" / f"{s.id}.json").read_text())["messages"] == s.messages


# ---------------------------------------------------------------- TUI end to end

def test_sidequest_stashes_and_restores_the_main_chat(tmp_path, monkeypatch):
    main = fake_session(tmp_path, [{"role": "user", "content": "main conversation"},
                                   {"role": "assistant", "content": "main answer"}],
                        id="main12")
    aside = fake_session(tmp_path, [], id="aside13")
    built: list[dict] = []

    def build(cwd, model, resumed=None, reuse=None, **_kw):
        built.append({"cwd": cwd, "model": model, "reuse": reuse})
        return aside

    import hexiel.main as main_mod
    monkeypatch.setattr(main_mod, "build_session", build)

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 40)) as pilot:
            app.session = main
            app.cmd_sidequest("")
            await pilot.pause()
            split = (app.session is aside, aside.ephemeral,
                     list(main.messages), "sidequest" in chat_texts(app).lower())
            app.cmd_sidequest("")                 # again = come back
            await pilot.pause()
            joined = (app.session is main, app._sidequest,
                      "main conversation" in chat_texts(app),
                      "back to your chat" in chat_texts(app))
        return split, joined

    split, joined = run(go())
    assert split == (True, True, [{"role": "user", "content": "main conversation"},
                                  {"role": "assistant", "content": "main answer"}], True)
    assert joined[0] is True and joined[1] is None and joined[2] is True and joined[3] is True
    assert built and built[0] == {"cwd": str(tmp_path), "model": None, "reuse": main}

    from hexiel.config import home_data_dir
    sessions = home_data_dir() / "sessions"
    assert json.loads((sessions / "main12.json").read_text())["messages"] == main.messages
    assert not (sessions / "aside13.json").exists()


def test_sidequest_keeps_model_and_working_mode(tmp_path, monkeypatch):
    main = fake_session(tmp_path, [], plan_mode=True, auto_approve=True, guard_commits=True)
    aside = fake_session(tmp_path, [], model_config=ModelConfig(
        name="other", provider="openai", model="other", base_url=""))
    monkeypatch.setattr("hexiel.main.build_session",
                        lambda *a, **k: aside)

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 40)) as pilot:
            app.session = main
            app.cmd_sidequest("")
            await pilot.pause()
            return app.session

    got = run(go())
    assert got is aside
    assert got.model_config is main.model_config
    assert (got.plan_mode, got.auto_approve, got.guard_commits) == (True, True, True)


def test_sidequest_with_a_request_asks_it_immediately(tmp_path, monkeypatch):
    monkeypatch.setattr("hexiel.main.build_session",
                        lambda *a, **k: fake_session(tmp_path, []))
    started: list[str] = []

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 40)) as pilot:
            app._start_turn = lambda text: started.append(text)
            app.cmd_sidequest("how do I centre a div?")
            await pilot.pause()
            return chat_texts(app)

    text = run(go())
    assert started == ["how do I centre a div?"]
    assert "centre a div" in text


def test_sidequest_refuses_while_a_turn_is_running(tmp_path):
    class Alive:
        def is_alive(self) -> bool:
            return True

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 40)) as pilot:
            app._thread = Alive()
            app.cmd_sidequest("")
            await pilot.pause()
            return app._sidequest, chat_texts(app)

    stash, text = run(go())
    assert stash is None
    assert "finish or Ctrl+C" in text
