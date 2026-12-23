"""TUI behaviour: chronological turn rendering, slash menu, activity line, config screen, input recall."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from textual.widgets import Markdown

from hexiel import prompt_edit
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tui import ActivityLine, CommandMenu, HexielTUI, JumpBottom, PromptScreen, ToolLine


def make_app(tmp_path) -> HexielTUI:
    mc = ModelConfig(name="t", provider="openai", model="m", base_url="")
    s = Session(mc, Settings(), str(tmp_path), [], "sys")
    s.base_prompt = "sys"
    return HexielTUI(s, [], set())


def run(coro):
    return asyncio.run(coro)


def test_turn_renders_in_chronological_order(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 40)) as pilot:
            call = {"id": "c1", "name": "grep", "arguments": {"pattern": "x"}}
            app.handle_event("text", "Let me look first.")
            app.handle_event("tool_call", call)
            app.handle_event("tool_result", call, "hit.py:1", False, 0.1)
            app.handle_event("text", "Found it in hit.py.")
            app.handle_event("turn_end")
            await pilot.pause()
            chat = app.query_one("#chat")
            order = [type(w).__name__ for w in chat.children if isinstance(w, (Markdown, ToolLine))]
            texts = [w.source for w in chat.children if isinstance(w, Markdown)]
            return order, texts
    order, texts = run(go())
    assert order == ["Markdown", "ToolLine", "Markdown"]     # reply continues *below* the tool
    assert texts == ["Let me look first.", "Found it in hit.py."]


def test_slash_menu_filters_and_completes(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("/", "c", "o")
            await pilot.pause()
            items = [v for _, v in app.query_one(CommandMenu)._items]
            await pilot.press("tab")
            await pilot.pause()
            return items, app.query_one("#prompt").value
    items, value = run(go())
    assert items[:2] == ["config", "compact"] or set(items[:2]) <= {"config", "compact", "context"}
    assert value.startswith("/co")


def test_activity_line_lifecycle(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            act = app.query_one(ActivityLine)
            hidden_at_start = not act.display
            act.start()
            act.phase("tool", "test")
            await pilot.pause(0.2)
            shown = str(act.render())
            app.handle_event("turn_end")
            await pilot.pause()
            return hidden_at_start, shown, act.display
    hidden_at_start, shown, still_shown = run(go())
    assert hidden_at_start and "Testing" in shown and "ctrl+c" in shown
    assert not still_shown


def test_unreachable_server_countdown_does_not_say_rate_limited(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            act = app.query_one(ActivityLine)
            act.start()
            app.handle_event("model_unreachable", 62, "connection reset", 1, "15:11:37")
            await pilot.pause(0.2)
            shown = str(act.render())
            app.handle_event("turn_end")
            return shown
    shown = run(go())
    assert "Model server not responding" in shown and "retrying in" in shown
    assert "Rate limited" not in shown


def test_replayed_history_keeps_text_before_its_tool_calls(tmp_path):
    async def go():
        app = make_app(tmp_path)
        app.session.messages = [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": "Checking first.",
             "tool_calls": [{"id": "c1", "name": "grep", "arguments": {"pattern": "x"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "hit"},
            {"role": "assistant", "content": "Done."},
        ]
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            return [type(w).__name__ for w in app.query_one("#chat").children
                    if isinstance(w, (Markdown, ToolLine))]
    assert run(go()) == ["Markdown", "ToolLine", "Markdown"]


def test_web_history_order(tmp_path):
    from hexiel.webui import WebState
    app = make_app(tmp_path)
    app.session.messages = [
        {"role": "assistant", "content": "Checking first.",
         "tool_calls": [{"id": "c1", "name": "grep", "arguments": {"pattern": "x"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "hit"},
    ]
    assert [i["t"] for i in WebState(app.session).render_history()] == ["assistant", "tool"]


def test_model_menu_offers_presets(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press(*"/model add son")
            await pilot.pause()
            return [(k, v) for k, v in app.query_one(CommandMenu)._items]
    items = run(go())
    assert ("preset", "sonnet") in items


def test_model_picker_lists_live_results(tmp_path, monkeypatch):
    from hexiel import model_catalog as M
    from hexiel.tui import ModelPicker
    ep_a = M.Endpoint("Ollama @ box", "openai", "http://box:11434/v1")
    ep_b = M.Endpoint("Anthropic", "anthropic", "https://api.anthropic.com")

    def fake_discover(cfg, on_result):
        on_result(ep_b, [M.Found(ep_b, "claude-sonnet-5-5"), M.Found(ep_b, "claude-opus-5-5")], "")
        on_result(ep_a, [M.Found(ep_a, "qwen3.6:35b-a3b-coding", profile="t")], "")
        on_result(M.Endpoint("Groq", "openai", "https://api.groq.com/openai/v1"), [], "HTTP 401")
    monkeypatch.setattr(M, "discover", fake_discover)
    monkeypatch.setattr(M, "endpoints", lambda cfg: [1, 2, 3])

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(110, 34)) as pilot:
            await pilot.press("ctrl+p")
            await pilot.pause(0.3)
            pk = app.screen
            first_group = [r.model for r in pk._pk_rows if r is not None][0]
            await pilot.press(*"opus")
            await pilot.pause(0.2)
            filtered = [r.model for r in pk._pk_rows if r is not None]
            status = str(pk.query_one("#picker-status").render())
            return isinstance(pk, ModelPicker), first_group, filtered, status
    is_picker, first, filtered, status = run(go())
    assert is_picker and first == "qwen3.6:35b-a3b-coding"        # current model's group first
    assert filtered == ["claude-opus-5-5"]
    assert "3 model(s)" in status and "Groq" in status and "401" in status


def test_prompt_accepts_multiline_and_enter_submits(tmp_path):
    async def go():
        app = make_app(tmp_path)
        sent = []
        app.submit_text = sent.append
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("a", "shift+enter", "b", "ctrl+j", "c")
            await pilot.pause()
            typed = app.query_one("#prompt").value
            height = app.query_one("#prompt").outer_size.height
            await pilot.press("enter")
            await pilot.pause()
            return typed, height, sent, app.query_one("#prompt").value
    typed, height, sent, after = run(go())
    assert typed == "a\nb\nc" and height >= 5
    assert sent == ["a\nb\nc"] and after == ""


def test_paste_is_sanitized(tmp_path):
    from textual import events
    from hexiel.tui import sanitize_paste
    assert sanitize_paste("a\r\nb\rc") == "a\nb\nc"
    assert sanitize_paste("\x1b[31mred\x1b[0m \x1b]0;title\x07ok\x00\x07") == "red ok"
    assert sanitize_paste("x‮y​z") == "xyz"
    assert sanitize_paste("a\tb") == "a   b"

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            app.query_one("#prompt").focus()
            app.query_one("#prompt").post_message(events.Paste("one\r\n\x1b[1mtwo\x1b[0m\x00"))
            await pilot.pause()
            return app.query_one("#prompt").value
    assert run(go()) == "one\ntwo"


def test_history_keeps_the_last_25_inputs(tmp_path):
    app = make_app(tmp_path)
    for i in range(30):
        app._remember(f"msg {i}")
    assert len(app._history) == 25 and app._history[0] == "msg 5" and app._history[-1] == "msg 29"
    app._remember("msg 29")                       # sending the same thing again keeps it once
    assert len(app._history) == 25
    app._remember("")                             # blank sends are not remembered
    assert len(app._history) == 25


def test_arrow_keys_recall_the_session_inputs(tmp_path):
    async def go():
        from tests.test_images import PNG
        shot = tmp_path / "shot.png"
        shot.write_bytes(PNG)
        app = make_app(tmp_path)
        app._start_turn = lambda prompt: None      # record the input; no model call here
        async with app.run_test(size=(100, 30)) as pilot:
            for text in ("first idea", f"look at {shot}", "second idea"):
                await pilot.press(*text)
                await pilot.press("enter")
            await pilot.pause()
            prompt = app.query_one("#prompt")
            await pilot.press("up")
            newest = prompt.value
            await pilot.press("up")
            with_image = prompt.value
            await pilot.press("up", "up")          # already at the oldest: it stays
            oldest = prompt.value
            await pilot.press("down", "down")
            again = prompt.value
            await pilot.press("down")
            draft = prompt.value
            await pilot.press(*"while I type")
            await pilot.press("up", "down")
            kept = prompt.value
            return newest, with_image, oldest, again, draft, kept
    newest, with_image, oldest, again, draft, kept = run(go())
    assert newest == "second idea"
    assert "shot.png" in with_image                # a recalled entry carries its image path back
    assert oldest == "first idea" and again == "second idea" and draft == ""
    assert kept == "while I type"                  # ↑/↓ return to the draft being typed


def test_scrolled_up_reading_is_never_yanked_and_the_button_returns(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            chat = app.chat
            chat.anchor()
            for i in range(30):
                app.add_note(f"note {i:02d} — line")
            await pilot.pause(0.3)
            pinned = abs(chat.scroll_y - chat.max_scroll_y) < 1.0
            jump = app.query_one(JumpBottom)
            hidden_while_following = not jump.display
            chat.scroll_page_up(animate=False)     # you start reading above
            await pilot.pause(0.2)
            released = (not app._following, jump.display)
            while_reading = chat.scroll_y
            app.add_note("hexiel keeps appending quietly below")
            await pilot.pause(0.2)
            unmoved = chat.scroll_y == while_reading
            await pilot.click(jump)
            await pilot.pause(0.2)
            back = (app._following, not jump.display, abs(chat.scroll_y - chat.max_scroll_y) < 1.0)
            return pinned, hidden_while_following, released, unmoved, back
    pinned, hidden_while_following, released, unmoved, back = run(go())
    assert pinned and hidden_while_following
    assert released == (True, True)                # scrolled up: the button appears
    assert unmoved                                 # new messages do not steal the view
    assert back == (True, True, True)              # the button snaps back to the newest


def test_streamed_deltas_are_coalesced_into_one_paint(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            for _ in range(50):
                app.handle_event("text", "chunk ")
            buffered = (app._stream_wid is None, app._flush_timer is not None)
            app.handle_event("turn_end")           # paints the whole reply synchronously
            await pilot.pause()
            sources = [w.source for w in app.chat.children if isinstance(w, Markdown)]
            return buffered, sources
    buffered, sources = run(go())
    assert buffered == (True, True)                # deltas wait in the buffer; a timer paints
    assert sources == ["chunk " * 50]


def test_long_live_stream_only_redacts_the_displayed_tail(tmp_path, monkeypatch):
    """Regression: every live paint used to run the display redactor over the whole accumulated reply,
    blocking typing for 100s of ms on long streams. Only the shown tail (+ margin) is redacted now."""
    from hexiel import redact as redact_mod

    async def go():
        app = make_app(tmp_path)
        seen = []
        original = redact_mod.for_display

        def spy(text, settings=None):
            seen.append(len(text))
            return original(text, settings)

        monkeypatch.setattr(redact_mod, "for_display", spy)
        raw = ("ordinary line of streamed output\n" * 3000) + "DB_PASSWORD=hunter2\n"
        app._stream_text = raw
        shown = app._display_text()
        return seen, shown, len(raw), app

    seen, shown, total, app = run(go())
    assert total > app.LIVE_STREAM_CHARS
    assert seen and max(seen) <= app.LIVE_STREAM_KEEP + app.STREAM_REDACT_MARGIN + 100
    assert "hunter2" not in shown and "<redacted>" in shown
    assert f"~{total:,} characters so far" in shown


def test_long_live_stream_hides_a_private_key_block_that_spans_the_tail_cut(tmp_path):
    """The shown tail starts mid-text on a long stream; a PEM block that begins before the cut must
    still be redacted whole instead of exposing its body."""
    async def go():
        app = make_app(tmp_path)
        prefix = "ordinary line\n" * 900
        body = ("SECRETKEYBODY" + "A" * 40 + "\n") * 200
        begin = "-----BEGIN RSA " + "PRIVATE KEY-----\n"
        end = "-----END RSA " + "PRIVATE KEY-----\n"
        app._stream_text = prefix + begin + body + end
        return app._display_text(), len(app._stream_text), app

    shown, total, app = run(go())
    assert total > app.LIVE_STREAM_CHARS
    assert "<private key removed>" in shown and "SECRETKEYBODY" not in shown


def test_the_status_tick_does_not_repaint_an_unchanged_long_stream(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            paints = []
            app._paint_stream = lambda: paints.append(1)
            app._timers_due = lambda: None
            app._wake_if_finished = lambda: None
            app._refresh_status = lambda: None
            app._stream_wid = object()
            app._stream_text = "x" * 50_000
            app._painted_stream = app._stream_text
            app._tick()
            unchanged = list(paints)
            app._stream_text += "y"
            app._tick()
            return unchanged, list(paints)

    unchanged, changed = run(go())
    assert unchanged == [] and changed == [1]


def test_the_status_footer_reuses_its_cached_timer_summary(tmp_path, monkeypatch):
    from hexiel import timers

    calls = []
    original = timers.summary
    monkeypatch.setattr(
        timers, "summary", lambda session: (calls.append(1), original(session))[1]
    )

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.status._timers_session = None
            app.status._timers_at = 0.0
            calls.clear()
            for _ in range(5):
                app._refresh_status()
            await pilot.pause()
        return len(calls)

    assert run(go()) == 1


def test_clipboard_save_image_roundtrip(tmp_path):
    from hexiel.clipboard import save_image
    from hexiel.tools import attach_images
    from tests.test_images import PNG
    path = save_image(PNG, "image/png", str(tmp_path))
    images, _ = attach_images(f"look at {path}", str(tmp_path))
    assert len(images) == 1


def test_stopped_turn_does_not_crash_the_agent_thread():
    """Session sends turn_end with aborted=True; the TUI's hook must pass the keyword through."""
    from types import SimpleNamespace
    from hexiel import tui
    seen, notes = [], []

    class FakeSession:
        def run_turn(self, prompt):
            self.on_event("turn_end", aborted=True)

        def save(self):
            pass

        def take_pending(self):
            return []

    app_ref = SimpleNamespace(session=FakeSession(),
                              _post=lambda fn, *a, **k: fn(*a, **k),
                              handle_event=lambda event, *p, **kw: seen.append((event, p, kw)),
                              add_note=notes.append, ask_approval=None,
                              activity=SimpleNamespace(stop=lambda: None))
    tui.TurnThread(app_ref, "hi").run()
    assert seen == [("turn_end", (), {"aborted": True})] and not notes   # no "agent crashed" note


def test_note_ends_the_streaming_block_so_text_after_it_appears_below():
    """/delegate emits notes between steps; reply text after a note must start a new block under it."""
    async def go():
        app = make_app(Path("/tmp"))
        async with app.run_test(size=(100, 40)) as pilot:
            app.handle_event("text", "step one report")
            app.handle_event("note", "✓ step 1/2 done")
            app.handle_event("text", "step two report")
            app.handle_event("turn_end")
            await pilot.pause()
            chat = app.query_one("#chat")
            return [(type(w).__name__, getattr(w, "source", None)) for w in chat.children
                    if isinstance(w, Markdown) or ("note" in w.classes and type(w).__name__ == "Static")]
    seen = run(go())
    assert [kind for kind, _ in seen] == ["Markdown", "Static", "Markdown"]
    assert seen[0][1] == "step one report" and seen[2][1] == "step two report"


def test_status_line_shows_the_model_that_is_working_now(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(140, 30)) as pilot:
            app.session.on_event = lambda event, *p, **k: app.handle_event(event, *p, **k)   # as TurnThread wires it
            app.session.set_active_model(app.session.model_config, "planning")
            await pilot.pause()
            during = str(app.sidebar._body.content)      # the sidebar's MODEL block names the working model
            app.session.active_model = ""
            app.handle_event("model_active")
            await pilot.pause()
            return during, str(app.sidebar._body.content)
    during, after = run(go())
    assert "m · planning" in during and "planning" not in after


# ---------------------------------------------------------------- square brackets in text must never crash the UI

NASTY = ('python3 -c "import json; streams = [s for s in data.get(\'streams\', []) if s.get(\'codec_type\') == \'video\']; '
         'cmd = [\'ffprobe\', \'-of\', \'json\', str(f)]; x = d[0]" [/b] [bold')


def test_approval_dialog_shows_code_with_square_brackets_literally(tmp_path):
    """Regression: approving a command containing Python like ['ffprobe', '-of', ...] raised MarkupError and
    took the whole terminal UI down."""
    import json
    from hexiel.tui import ApproveScreen

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(110, 40)) as pilot:
            app.push_screen(ApproveScreen("bash", json.dumps({"command": NASTY}, indent=2), "Bash(python3:*)"))
            await pilot.pause(0.4)
            text = str(app.screen.query_one("#approve-args").content)
            app.screen.action_no()
            await pilot.pause(0.2)
            return text
    shown = run(go())
    assert "ffprobe" in shown and "streams = [s for s in" in shown and "[/b]" in shown


def test_plan_approval_text_with_brackets_is_literal(tmp_path):
    from hexiel.tui import ApproveScreen

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(110, 40)) as pilot:
            app.push_screen(ApproveScreen("delegate-plan", "1. fix [x]\n   check: grep -q '[a-z]' f", "for this session"))
            await pilot.pause(0.4)
            return str(app.screen.query_one("#approve-args").content)
    assert "fix [x]" in run(go()) and "\\[" not in run(go())


def test_commit_approval_hides_the_diff_until_asked(tmp_path):
    from hexiel.tui import ApproveScreen

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(110, 40)) as pilot:
            screen = ApproveScreen("bash", "git commit in /repo\n1 changed file(s):\n  M  a.txt",
                                   "Bash(git commit:*)",
                                   diff="staged changes (git diff --cached)\n\n+added line")
            app.push_screen(screen)
            await pilot.pause(0.4)
            before = str(app.screen.query_one("#approve-args").content)
            await pilot.press("d")
            await pilot.pause(0.2)
            during = str(app.screen.query_one("#approve-args").content)
            label = str(app.screen.query_one("#btn-diff").label)
            await pilot.press("d")
            await pilot.pause(0.2)
            after = str(app.screen.query_one("#approve-args").content)
            app.screen.action_no()
            await pilot.pause(0.2)
            return before, during, after, label
    before, during, after, label = run(go())
    assert "M  a.txt" in before and "added line" not in before
    assert "+added line" in during
    assert "M  a.txt" in after
    assert "Summary" in label


def test_notes_and_errors_with_brackets_do_not_crash(tmp_path):
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(110, 40)) as pilot:
            app.add_note(NASTY)                                   # not valid markup: shown literally
            app.add_note("[b]bold[/b] still works")               # valid markup stays formatted
            app.handle_event("turn_end", {"error": "provider said: " + NASTY})
            app.handle_event("ship_done", "merged " + NASTY)
            await pilot.pause(0.5)
            return len(list(app.query_one("#chat").children))
    assert run(go()) >= 4                                         # mounted and rendered without raising


def test_safe_markup_keeps_valid_markup_and_escapes_the_rest():
    from hexiel.tui import safe_markup
    assert safe_markup("[b]ok[/b] and [green]fine[/green]") == "[b]ok[/b] and [green]fine[/green]"
    assert safe_markup(NASTY).startswith("python3 -c") and "\\[s for s" in safe_markup(NASTY)


def test_footer_counts_down_a_timer_and_says_when_it_is_up(tmp_path):
    import time
    from hexiel.tui import StatusLine

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            app.session.timers = [{"id": "a", "label": "test suite", "started": time.time(), "ends": time.time() + 1800}]
            app.handle_event("timers", app.session.timers)
            await pilot.pause()
            footer = str(app.query_one(StatusLine).render())
            app.session.timers[0]["ends"] = time.time() - 5
            app._tick()
            app._tick()                                   # says so once, not every second
            await pilot.pause()
            notes = [str(w.render()) for w in app.query(".note")]
            return footer, notes
    footer, notes = run(go())
    assert "⏱ test suite · 30:00 left" in footer or "⏱ test suite · 29:59 left" in footer
    assert sum("test suite: the " in n for n in notes) == 1


def test_quitting_ends_a_step_still_waiting_for_an_approval(tmp_path):
    # a plan step blocked on the terminal's prompt used to keep Python from exiting until Ctrl+C
    import threading
    app = make_app(tmp_path)
    got = []

    async def go():
        async with app.run_test(size=(100, 30)) as pilot:
            t = threading.Thread(target=lambda: got.append(app.ask_approval("bash", {"command": "mkdir docs"})),
                                 daemon=True)
            t.start()
            await pilot.pause(0.5)
            app.exit()
        return t
    t = asyncio.run(go())
    t.join(5)
    assert not t.is_alive() and got == ["no"]


def test_closing_the_window_mid_turn_is_quiet(tmp_path, monkeypatch):
    """Workers fed the UI by call_from_thread used to raise while the app was exiting — a traceback
    on the screen when the window was closed mid-turn. Events are now dropped quietly."""
    import threading
    import time
    threading_problems = []
    monkeypatch.setattr(threading, "excepthook", lambda args: threading_problems.append(args.exc_value))

    async def go():
        app = make_app(tmp_path)
        session = app.session

        def slow_stream(prompt):
            for i in range(1000):
                if session._stop.is_set():
                    return
                session.on_event("text", "chunk ")
                time.sleep(0.003)

        session.run_turn = slow_stream
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._start_turn("stream for a while")
            await pilot.pause(0.15)
            assert app._thread and app._thread.is_alive()
            app.exit()                     # the window closes mid-stream
        app._thread.join(10)
        return app._thread.is_alive()
    alive = asyncio.run(go())
    assert not alive and not threading_problems


def test_worker_arrivals_after_the_window_is_gone_are_dropped(tmp_path):
    """The update-checker, heal, remote threads and friends kept calling call_from_thread after the
    app was gone; each raised out of its thread at shutdown. _post drops those instead."""
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(80, 24)):
            app.add_note("working normally")
        # outside: the loop is gone; these calls used to raise RuntimeError
        app._post(app.add_note, "late note")
        app._post(app.handle_event, "text", "late chunk")
        app._post(app._offer_restart, "9.9.9")
    run(go())          # returns without raising — that is the whole point


def test_esc_twice_stops_the_current_task(tmp_path):
    async def go():
        import threading
        app = make_app(tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            gate = threading.Event()

            def fake_turn():
                gate.wait(10)

            app._thread = threading.Thread(target=fake_turn, daemon=True)
            app._thread.start()
            await pilot.press("escape")
            await pilot.pause(0.15)
            armed_not_stopped = not app.session._stop.is_set()
            await pilot.press("escape")
            await pilot.pause(0.15)
            stopped = app.session._stop.is_set()
            gate.set()
            app._thread.join(2)
            # a stray Esc with nothing running does nothing
            await pilot.press("escape")
            return armed_not_stopped, stopped
    armed_not_stopped, stopped = run(go())
    assert armed_not_stopped and stopped


def test_a_second_escape_after_the_window_only_does_nothing(tmp_path):
    """Esc arms for 1.5s; a late second press must not stop a task that started later."""
    async def go():
        import threading
        import time
        app = make_app(tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            gate = threading.Event()
            app._thread = threading.Thread(target=lambda: gate.wait(10), daemon=True)
            app._thread.start()
            app._esc_armed_at = time.time() - 5          # armed long ago: stale
            await pilot.press("escape")
            await pilot.pause(0.15)
            stopped = app.session._stop.is_set()
            re_armed = app._esc_armed_at > 0
            gate.set()
            app._thread.join(2)
            return stopped, re_armed
    stopped, re_armed = run(go())
    assert not stopped and re_armed                      # stale arming expired: Esc asks again


def test_prompt_modal_saves_and_resets(tmp_path):
    """/prompt: edit the text, save it for this directory; reset rebuilds the default."""
    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(110, 30)) as pilot:
            notes = []
            app.add_note = lambda text, *a, **kw: (notes.append(text), None) and None
            app.cmd_prompt("")
            await pilot.pause(0.2)
            screen = app.screen
            assert isinstance(screen, PromptScreen)
            assert screen.query_one("#prompt-edit").text == "sys"
            screen.query_one("#prompt-edit").text = "DIR-PROMPT"
            screen.action_save("directory")
            await pilot.pause(0.3)
            assert app.session.system_prompt == "DIR-PROMPT"
            assert prompt_edit.dir_path(str(tmp_path)).read_text().strip() == "DIR-PROMPT"

            app.cmd_prompt("")
            await pilot.pause(0.2)
            app.screen.action_reset()
            await pilot.pause(0.3)
            assert app.session.system_prompt == "sys" and app.session.prompt_override is None
            assert not prompt_edit.dir_path(str(tmp_path)).exists()
    run(go())


def test_a_stream_repaint_after_the_window_is_gone_is_dropped(tmp_path):
    """The flush timer can fire while the window is closing — the chat still says it is mounted but is no longer
    attached (a slow CI runner hits this): painting then raised MountError("Can't mount widget(s) before
    ChatScroll is mounted"). It is dropped instead."""
    from unittest import mock

    async def go():
        app = make_app(tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._stream_text = "late reply text"
            app._stream_wid = None
            with mock.patch.object(type(app.chat), "is_attached", new_callable=mock.PropertyMock, return_value=False):
                app._paint_stream()               # closing: must not raise
                app._flush_stream()
            assert app._stream_wid is None        # nothing was mounted
    asyncio.run(go())


# ---------------------------------------------------------------- the 1 Hz tick must not re-read the disk

def test_the_status_tick_reads_todo_and_spend_from_disk_only_when_they_change(tmp_path):
    """Regression: every second the footer and the rail parsed todo.md and walked the whole spend ledger again,
    which made the UI stutter while a turn streamed. The disk-derived state is now keyed on (mtime, size) of
    those files, and an edit — by hexiel, by the todo tool, by another process — still shows up at once."""
    from hexiel import spend as spend_mod
    from hexiel import todo as todo_mod

    async def go():
        (tmp_path / "todo.md").write_text("# todo — caching\n\n- [x] one\n- [ ] two\n")
        app = make_app(tmp_path)
        seen = {"todo": 0, "spend": 0}
        original_todo, original_spend = todo_mod.summary_line, spend_mod.snapshot
        todo_mod.summary_line = lambda cwd: (seen.__setitem__("todo", seen["todo"] + 1), original_todo(cwd))[1]
        spend_mod.snapshot = lambda settings: (seen.__setitem__("spend", seen["spend"] + 1), [])[1]
        try:
            async with app.run_test(size=(140, 30)) as pilot:
                await pilot.pause()
                app.session.accounts_in_use = lambda: {"ollama"}      # a paid model, so spend_rows has work to do
                app._status_cache = None
                app._refresh_status()
                await pilot.pause()
                first = dict(seen)
                for _ in range(10):                                   # ten ticks with nothing changing
                    app._refresh_status()
                    await pilot.pause()
                cached = dict(seen)
                (tmp_path / "todo.md").write_text("# todo — caching\n\n- [x] one\n- [x] two\n")
                app._refresh_status()
                await pilot.pause()
                edited = dict(seen)
                return first, cached, edited, str(app.sidebar._todo.content)
        finally:
            todo_mod.summary_line, spend_mod.snapshot = original_todo, original_spend
    first, cached, edited, todo_row = run(go())
    assert cached == first                  # ten ticks, no disk reads at all
    assert edited["todo"] == first["todo"] + 1 and edited["spend"] == first["spend"] + 1   # a change is picked up
    assert "todo 2/2 done" in todo_row      # and the rail shows the new line
