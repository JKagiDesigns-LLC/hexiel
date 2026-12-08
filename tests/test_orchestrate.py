"""Orchestrate mode (the default): a lead model with a small toolset plans and delegates to typed
subagents (explore, edit, run, research, media), each with its own tools, prompt, budget and model."""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import orchestrate
from hexiel.config import Settings
from hexiel.session import Session

CONFIG = '''default = "lead"
[settings]
{settings}
[models.lead]
provider = "openai"
model = "strong-model"
base_url = ""
[models.cheap]
provider = "openai"
model = "cheap-model"
base_url = ""
[models.mid]
provider = "openai"
model = "mid-model"
base_url = ""
'''


def _config(settings: str = "") -> None:
    from hexiel import config as config_mod
    config_mod.CONFIG_FILE.write_text(CONFIG.format(settings=settings))


def _lead(tmp_path, settings: str = "") -> Session:
    _config(settings)
    from hexiel.main import build_session
    return build_session(str(tmp_path), None)


def _offered(s: Session) -> set:
    return {d["name"] for d in s._tool_defs()}


def _no_provider(monkeypatch):
    monkeypatch.setattr("hexiel.llm.make_provider", lambda *a, **k: None)


def _repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "f.py").write_text("x = 1\n")
    subprocess.run(["git", "init", "-q", "-b", "main", "."], cwd=path, check=True)
    subprocess.run(["git", "add", "f.py"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one"], cwd=path, check=True)
    return str(path)


# ---------------------------------------------------------------- defaults and settings

def test_orchestrate_is_the_default():
    assert Settings().agent_mode == "orchestrate"
    _config()
    from hexiel.config import load_config
    st = load_config().settings
    assert st.agent_mode == "orchestrate" and st.subagent_profiles == {} and st.max_subagents == 4


def test_settings_parse_solo_role_profiles_and_cap():
    _config('agent_mode = "solo"\nsubagent_profiles = { explore = "cheap", Edit = "mid" }\nmax_subagents = 2')
    from hexiel.config import load_config
    st = load_config().settings
    assert st.agent_mode == "solo" and st.max_subagents == 2
    assert st.subagent_profiles == {"explore": "cheap", "edit": "mid"}


def test_role_profile_falls_back_to_subagent_profile_then_the_chat_model():
    st = Settings(subagent_profile="mid", subagent_profiles={"explore": "cheap"})
    assert orchestrate.profile_for(st, "explore") == "cheap"
    assert orchestrate.profile_for(st, "run") == "mid"
    assert orchestrate.profile_for(Settings(), "run") == ""


# ---------------------------------------------------------------- the lead: tools and prompt

def test_lead_gets_a_small_toolset_and_the_lead_prompt(tmp_path):
    s = _lead(tmp_path)
    offered = _offered(s)
    assert {"task", "todo", "read", "list", "glob", "skill", "load_tools", "edit", "write", "bash"} <= offered
    for delegated in ("grep", "map", "lsp", "test", "web_search", "web_fetch", "python", "team", "timer"):
        assert delegated not in offered, delegated
    assert "plan_exit" not in offered                         # only while planning
    s.plan_mode = True
    assert "plan_exit" in _offered(s)
    assert orchestrate.LEAD_SECTION in s.request_system()
    assert orchestrate.LEAD_SECTION not in s.system_prompt   # added per request: /mode switches it cleanly
    assert any(t.name == "grep" for t in s.tools)             # still there for the subagents


def test_lead_can_look_at_images_itself(tmp_path):
    # the user's screenshots are in the lead's chat, not a subagent's: without these it reached for a broken MCP
    offered = _offered(_lead(tmp_path))
    assert {"view_image", "describe_image", "render"} <= offered


def test_solo_mode_offers_everything_without_the_lead_prompt(tmp_path):
    s = _lead(tmp_path, 'agent_mode = "solo"')
    offered = _offered(s)
    assert {"grep", "map", "test", "web_search", "team"} <= offered
    assert orchestrate.LEAD_SECTION not in s.request_system()


def test_lead_tool_definitions_cost_far_less(tmp_path):
    s = _lead(tmp_path)
    lead_tokens = s._tool_schema_tokens()
    orchestrate.set_mode(s, "solo")
    solo_tokens = s._tool_schema_tokens()
    assert lead_tokens < solo_tokens * 0.5, (lead_tokens, solo_tokens)


def test_mode_command_toggles_and_names_a_mode(tmp_path):
    s = _lead(tmp_path)
    assert "solo" in orchestrate.set_mode(s, "")
    assert s.agent_mode == "solo" and orchestrate.LEAD_SECTION not in s.request_system()
    assert "orchestrate" in orchestrate.set_mode(s, "orchestrate")
    assert orchestrate.is_on(s)
    assert "usage" in orchestrate.set_mode(s, "bogus")


def test_mode_is_a_config_setting(tmp_path):
    from hexiel import settings_edit
    s = _lead(tmp_path)
    settings_edit.apply(s, "settings.agent_mode", "solo", "session")
    assert s.agent_mode == "solo" and not orchestrate.is_on(s)


def test_a_group_the_lead_loads_is_offered_to_it(tmp_path):
    s = _lead(tmp_path)
    load = next(t for t in s.tools if t.name == "load_tools")
    load.run({"group": "media"}, s.tool_ctx)
    assert "image" in _offered(s)


def test_pure_chat_does_not_delegate(tmp_path, monkeypatch):
    s = _lead(tmp_path)
    seen = []

    def fake(self, provider, defs):
        seen.append((self.parent_id, {d["name"] for d in defs}))
        return {"role": "assistant", "content": "Hi! What are we working on?"}
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)
    called = []
    monkeypatch.setattr(Session, "run_subagent", lambda *a, **k: called.append(a))
    s.run_turn("hi")
    assert called == [] and len(seen) == 1 and seen[0][0] == ""
    assert "task" in seen[0][1] and "grep" not in seen[0][1]
    assert s.messages[-1]["content"].startswith("Hi!")


# ---------------------------------------------------------------- roles

def _helpers_run(monkeypatch, answer: str = "done"):
    helpers = []

    def fake(self, provider, defs):
        if self.parent_id:
            helpers.append(self)
            self.record_usage(self.model_config.model, {"prompt_tokens": 100, "completion_tokens": 10})
            return {"role": "assistant", "content": answer}
        return {"role": "assistant", "content": "lead"}
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)
    return helpers


ROLE_CASES = {
    "explore": ({"grep", "read", "map", "lsp"}, {"write", "edit", "bash", "web_search", "image"}),
    "run": ({"bash", "test", "read"}, {"write", "edit", "image", "web_search"}),
    "research": ({"web_search", "web_fetch", "research"}, {"write", "edit", "bash", "image"}),
    "media": ({"image", "video", "view_image"}, {"write", "edit", "bash", "grep"}),
}


@pytest.mark.parametrize("role", list(ROLE_CASES))
def test_each_role_gets_its_toolset_profile_and_prompt(tmp_path, monkeypatch, role):
    s = _lead(tmp_path, 'subagent_profile = "mid"\nsubagent_profiles = { explore = "cheap", media = "cheap" }')
    helpers = _helpers_run(monkeypatch)
    result = s.run_subagent({"role": role, "description": f"{role} job", "prompt": "do it"})
    assert not result.is_error, result.text
    h = helpers[0]
    names = {t.name for t in h.tools}
    must, never = ROLE_CASES[role]
    assert must <= names, (role, must - names)
    assert not (never & names), (role, never & names)
    assert not ({"task", "team", "todo", "load_tools"} & names)          # no nesting, never the lead's plan
    assert h.system_prompt.startswith(orchestrate.ROLES[role].prompt)
    assert h.model_config.name == ("cheap" if role in ("explore", "media") else "mid")
    assert h.max_steps == orchestrate.ROLES[role].steps
    assert h.agent_mode == "solo" and not orchestrate.is_on(h)
    assert f"[{role} subagent on {h.model_config.name}" in result.text


def test_media_role_insists_on_the_ai_image_generator():
    text = orchestrate.ROLES["media"].prompt
    assert "AI image generator" in text and "never draw them from shapes" in text


def test_edit_role_works_in_its_own_worktree_and_commits(tmp_path, monkeypatch):
    cwd = _repo(tmp_path / "repo")
    s = _lead(Path(cwd))
    helpers = _helpers_run(monkeypatch)
    result = s.run_subagent({"role": "edit", "description": "rename x", "prompt": "rename x to y"})
    h = helpers[0]
    assert h.cwd != cwd and {"write", "edit", "bash"} <= {t.name for t in h.tools}
    assert "commit it" in h.system_prompt and "git merge" in result.text
    assert h.auto_approve and not h.guard_commits                       # autonomous inside its box


def test_edit_role_in_place_follows_the_chats_approvals(tmp_path, monkeypatch):
    s = _lead(tmp_path)
    s.auto_approve = False
    helpers = _helpers_run(monkeypatch)
    s.run_subagent({"role": "edit", "prompt": "fix", "worktree": False})
    h = helpers[0]
    assert h.cwd == str(tmp_path) and not h.auto_approve
    assert "Do not commit" in h.system_prompt


def test_unknown_role_is_an_error(tmp_path):
    s = _lead(tmp_path)
    r = s.run_subagent({"role": "wizard", "prompt": "x"})
    assert r.is_error and "explore" in r.text


def test_plan_mode_allows_only_read_only_subagents(tmp_path, monkeypatch):
    s = _lead(tmp_path)
    s.plan_mode = True
    _helpers_run(monkeypatch)
    assert s.run_subagent({"role": "edit", "prompt": "x", "worktree": False}).is_error
    assert not s.run_subagent({"role": "explore", "prompt": "x"}).is_error


def test_subagent_tokens_count_in_the_chats_usage(tmp_path, monkeypatch):
    s = _lead(tmp_path, 'subagent_profiles = { explore = "cheap" }')
    _helpers_run(monkeypatch)
    s.run_subagent({"role": "explore", "prompt": "x"})
    assert s.usage_by_model["cheap-model"]["prompt"] == 100
    assert s.usage_totals["requests"] >= 0


def test_progress_lines_name_role_model_and_status(tmp_path, monkeypatch):
    s = _lead(tmp_path, 'subagent_profiles = { explore = "cheap" }')
    notes = []
    s.on_event = lambda e, *p, **k: notes.append(p[0]) if e == "note" else None
    _helpers_run(monkeypatch)
    s.run_subagent({"role": "explore", "description": "find config", "prompt": "x"})
    assert any("explore · cheap: find config — started" in n for n in notes)
    assert any(n.startswith("✓ explore · cheap: find config — done") for n in notes)


def test_a_subagent_stops_at_its_step_budget(tmp_path, monkeypatch):
    import dataclasses
    monkeypatch.setitem(orchestrate.ROLES, "explore", dataclasses.replace(orchestrate.ROLES["explore"], steps=2))
    s = _lead(tmp_path)
    (tmp_path / "a.txt").write_text("a\n")
    defs_seen = []

    def fake(self, provider, defs):
        if not self.parent_id:
            return {"role": "assistant", "content": "lead"}
        defs_seen.append(len(defs))
        if defs:
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{len(defs_seen)}", "name": "list", "arguments": {"path": "."}}]}
        return {"role": "assistant", "content": "best answer so far"}
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)
    r = s.run_subagent({"role": "explore", "prompt": "look"})
    assert "best answer so far" in r.text
    assert defs_seen[-1] == 0 and len(defs_seen) == 3          # 2 tool rounds, then no tools: answer


# ---------------------------------------------------------------- parallel, cap, approvals, headless

def _two_tasks():
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "t1", "name": "task", "arguments": {"role": "explore", "description": "one", "prompt": "a"}},
        {"id": "t2", "name": "task", "arguments": {"role": "explore", "description": "two", "prompt": "b"}}]}


def test_independent_subagents_run_in_parallel(tmp_path, monkeypatch):
    s = _lead(tmp_path)
    barrier = threading.Barrier(2, timeout=10)
    lead_replies = iter([_two_tasks(), {"role": "assistant", "content": "both done"}])

    def fake(self, provider, defs):
        if self.parent_id:
            barrier.wait()                       # both helpers must be running at the same time
            return {"role": "assistant", "content": f"found in {threading.current_thread().name}"}
        return next(lead_replies)
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)
    s.run_turn("look into a and b")
    results = [m for m in s.messages if m.get("role") == "tool"]
    assert len(results) == 2 and all("found in" in m["content"] for m in results)
    assert s.messages[-1]["content"] == "both done"


def test_max_subagents_caps_how_many_run_at_once(tmp_path, monkeypatch):
    s = _lead(tmp_path, "max_subagents = 1")
    running, peak, lock = [0], [0], threading.Lock()
    lead_replies = iter([_two_tasks(), {"role": "assistant", "content": "ok"}])

    def fake(self, provider, defs):
        if self.parent_id:
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.3)
            with lock:
                running[0] -= 1
            return {"role": "assistant", "content": "x"}
        return next(lead_replies)
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)
    s.run_turn("go")
    assert peak[0] == 1


def test_a_subagents_command_approval_reaches_the_user(tmp_path, monkeypatch):
    s = _lead(tmp_path)
    s.auto_approve = False
    asked = []
    s.on_approve = lambda name, args: asked.append((name, args.get("command"))) or "no"
    replies = iter([{"role": "assistant", "content": "", "tool_calls": [
        {"id": "b1", "name": "bash", "arguments": {"command": "echo hi"}}]},
        {"role": "assistant", "content": "the command was declined"}])
    monkeypatch.setattr(Session, "_stream_assistant", lambda self, p, d: next(replies))
    _no_provider(monkeypatch)
    r = s.run_subagent({"role": "run", "prompt": "run echo hi"})
    assert asked == [("bash", "echo hi")]
    assert "declined" in r.text


def test_headless_print_mode_works_in_orchestrate_mode(tmp_path, monkeypatch, capsys):
    from hexiel import main as main_mod
    s = _lead(tmp_path)
    lead_replies = iter([{"role": "assistant", "content": "", "tool_calls": [
        {"id": "t1", "name": "task", "arguments": {"role": "explore", "description": "find", "prompt": "where"}}]},
        {"role": "assistant", "content": "It lives in f.py."}])

    def fake(self, provider, defs):
        if self.parent_id:
            return {"role": "assistant", "content": "f.py:1"}
        self.on_event("text", "It lives in f.py." if any(m.get("role") == "tool" for m in self.messages) else "")
        return next(lead_replies)
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)
    assert main_mod.headless_loop(s, ["where is x?"]) is True
    out = capsys.readouterr()
    assert "It lives in f.py." in out.out
    assert "explore" in out.err and "done" in out.err          # progress on stderr, the answer on stdout


def test_acp_editor_sees_subagent_progress_and_its_permission_request(tmp_path, monkeypatch):
    """An editor over ACP: the lead delegates to a run subagent whose bash call asks the editor."""
    import os
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_acp import Editor
    from hexiel import acp
    _config()
    script = iter([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t1", "name": "task", "arguments": {"role": "run", "description": "run checks",
                                                       "prompt": "run make check"}}]},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "b1", "name": "bash", "arguments": {"command": "make check"}}]},
        {"role": "assistant", "content": "make check was declined"},
        {"role": "assistant", "content": "The checks could not run."}])

    def fake(self, provider, defs):
        reply = next(script)
        if reply.get("content"):
            self.on_event("text", reply["content"])
        return reply
    monkeypatch.setattr(Session, "_stream_assistant", fake)
    _no_provider(monkeypatch)

    def build(cwd, resumed):
        from hexiel.main import build_session
        s = build_session(cwd, None)
        s.save = lambda: None
        return s
    a_r, a_w = os.pipe()
    b_r, b_w = os.pipe()
    server = acp.Server(open(a_r, "rb"), open(b_w, "wb"), build=build)
    ed = Editor(server, open(a_w, "wb"), open(b_r, "rb"), answer="reject")
    sid = ed.call("session/new", {"cwd": str(tmp_path), "mcpServers": []})["result"]["sessionId"]
    res = ed.call("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "run the checks"}]})
    assert res["result"] == {"stopReason": "end_turn"}
    assert [p["toolCall"]["rawInput"].get("command") for p in ed.permissions] == ["make check"]
    thoughts = "".join(u["content"]["text"] for u in ed.updates if u["sessionUpdate"] == "agent_thought_chunk")
    assert "run · lead: run checks — started" in thoughts and "done" in thoughts
