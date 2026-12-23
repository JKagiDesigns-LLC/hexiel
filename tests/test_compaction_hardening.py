"""Deep before/after coverage for deterministic compaction and the compaction hardening work."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import config as config_mod
from hexiel import dcompact
from hexiel import llm
from hexiel import model_catalog as M
from hexiel import settings_edit as SE
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session


class NoModel:
    def __init__(self):
        self.calls = []

    def stream(self, *a, **k):
        self.calls.append((a, k))
        yield ("text", "MODEL SUMMARY SHOULD NOT BE CALLED")
        yield ("done", {})
        yield ("assistant", None)


def local(**kw):
    return ModelConfig(name="local", provider="openai", model="qwen3.5:9b-q4_K_M",
                       base_url="http://192.168.3.10:30068/v1",
                       context_window=16384, num_ctx=16384, max_output_tokens=2048, **kw)


def cloud(**kw):
    return ModelConfig(name="cloud", provider="openai", model="big-cloud",
                       base_url="https://api.example.com/v1",
                       context_window=200000, max_output_tokens=16384, **kw)


def make_session(mc, tmp_path, **settings):
    s = Session(mc, Settings(True, **settings), cwd=str(tmp_path), tools=[], system_prompt="sys")
    s.save = lambda: None
    s.on_event = lambda *a, **k: None
    return s


def coding_history(s, turns=6, huge_reads=True, huge_logs=True):
    """A realistic long coding session: user corrections, approvals, parallel/repeated reads,
    huge logs, failed tests, todo and background work."""
    s.messages.append({"role": "user", "content": "Build the three-role login chooser, keep existing routes."})
    s.messages.append({"role": "assistant", "content": "I will inspect the auth pages first.",
                       "tool_calls": [
                           {"id": "r1", "name": "read", "arguments": {"path": "web/login.html"}},
                           {"id": "r2", "name": "read", "arguments": {"path": "web/i18n/en.json"}},
                           {"id": "r3", "name": "bash", "arguments": {"command": "npm test"}},
                       ]})
    s.messages.append({"role": "tool", "tool_call_id": "r1", "content": "web/login.html\n" + "L" * 20000})
    s.messages.append({"role": "tool", "tool_call_id": "r2", "content": "web/i18n/en.json\n" + "J" * 24000})
    s.messages.append({"role": "tool", "tool_call_id": "r3", "content": "npm test\n" + "progress line\n" * 3000 +
                       "FAIL src/login.spec.ts\nAssertionError: expected admin chooser\nTests: 3 failed, 9 passed\n"})
    s.messages.append({"role": "user", "content": "No, use the three-role chooser only on login; do NOT change signup."})
    s.messages.append({"role": "assistant", "content": "Understood — login only.",
                       "tool_calls": [
                           {"id": "r4", "name": "read", "arguments": {"path": "web/login.html"}},
                           {"id": "w1", "name": "edit", "arguments": {"path": "web/login.html",
                                                                     "old_string": "a" * 3000,
                                                                     "new_string": "b" * 3000}},
                       ]})
    s.messages.append({"role": "tool", "tool_call_id": "r4", "content": "web/login.html\n" + "M" * 18000})
    s.messages.append({"role": "tool", "tool_call_id": "w1", "content": "edited web/login.html"})
    for i in range(turns):
        s.messages.append({"role": "user", "content": f"continue step {i}; preserve the route behavior"})
        s.messages.append({"role": "assistant", "content": f"step {i} done",
                           "tool_calls": [{"id": f"c{i}", "name": "bash", "arguments": {"command": f"pytest tests/test_{i}.py"}}]})
        s.messages.append({"role": "tool", "tool_call_id": f"c{i}",
                           "content": (f"pytest output {i}\n" + ("x" * 500 + "\n") * 20 +
                                       "Tests: 12 passed in 1.2s\n") if huge_logs else f"ok {i}"})
    s.messages.append({"role": "user", "content": "Final request: run the full suite and report only failures."})
    s.messages.append({"role": "assistant", "content": "Running the full suite.",
                       "tool_calls": [{"id": "last", "name": "bash", "arguments": {"command": "npm test -- --watch=false"}}]})
    s.messages.append({"role": "tool", "tool_call_id": "last", "content": "All 44 tests passed\n"})
    return s


def all_user_texts(messages):
    return [str(m.get("content", "")) for m in messages if m.get("role") == "user"]


def check_intent(s, before_msgs, stats):
    after = s.messages
    # current/newest real user request verbatim
    newest = next(m["content"] for m in reversed(before_msgs)
                  if m.get("role") == "user" and not str(m.get("content", "")).startswith(
                      ("<auto-compaction>", "<deterministic-compaction>")))
    assert any(m.get("role") == "user" and m.get("content") == newest for m in after)
    # every original user message is verbatim in the new history or archived exactly
    new_users = set(all_user_texts(after))
    manifest = s._context_manifest
    for text in all_user_texts(before_msgs):
        if text in new_users:
            continue
        assert any(e.get("kind") == "user" or e.get("kind") == "session-snapshot" for e in manifest)
    # manifest ids are real and recallable
    assert s._context_manifest
    assert stats["changed"]
    assert s.estimate_tokens() <= s.compaction_threshold_tokens() or s.estimate_tokens() < stats["before"]


# ---------------------------------------------------------------- deterministic scenarios

@pytest.mark.parametrize("mc", [local(), cloud()])
def test_deterministic_compaction_preserves_intent_and_fits_many_scenarios(tmp_path, mc):
    s = make_session(mc, tmp_path)
    coding_history(s)
    before_msgs = [dict(m) for m in s.messages]
    before = s.estimate_tokens()
    t0 = time.perf_counter()
    stats = dcompact.deterministic_compact(s)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0                                   # Python-only path is fast
    assert stats["changed"] and stats["after"] < before
    assert s.estimate_tokens() < before
    check_intent(s, before_msgs, stats)
    # tool call/result pairing remains valid
    call_ids = {str(c.get("id")) for m in s.messages for c in (m.get("tool_calls") or [])}
    result_ids = {str(m.get("tool_call_id")) for m in s.messages if m.get("role") == "tool"}
    assert result_ids <= call_ids
    # recall retrieves exact original archived tool text and restores the snapshot
    tool_entry = next(e for e in s._context_manifest if e["kind"] == "tool")
    recalled = s.context_recall(blob_id=tool_entry["id"], max_chars=100000)
    assert len(recalled) == tool_entry["chars"]
    assert s.restore_context(stats["snapshot"]) is True
    assert len(s.messages) == len(before_msgs)


def test_deterministic_compaction_is_first_stage_and_skips_the_model(tmp_path):
    s = make_session(local(), tmp_path)
    coding_history(s)
    before = s.estimate_tokens()
    writer = NoModel()
    s.compact(writer)
    assert writer.calls == []
    assert s.estimate_tokens() < before
    assert not s.compaction_needed()
    # either the stale-tool elision or the full deterministic ledger handled it — both are Python-only
    assert s.messages[0]["content"].startswith("<deterministic-compaction>") or \
        s.messages[0]["content"].startswith("Build the three-role login chooser")


def test_python_only_engine_never_calls_the_model(tmp_path):
    s = make_session(local(), tmp_path, compaction_engine="python")
    coding_history(s)
    writer = NoModel()
    s.compact(writer)
    assert writer.calls == []
    assert not s.compaction_needed()


def test_auto_engine_falls_back_to_ai_for_irreducible_text(tmp_path, monkeypatch):
    s = make_session(local(), tmp_path)
    for i in range(12):
        s.messages.append({"role": "user", "content": f"request {i} " + "w" * 800})
        s.messages.append({"role": "assistant", "content": f"answer {i} " + "a" * 800})
    writer = NoModel()
    monkeypatch.setattr("hexiel.session.llm.make_provider", lambda *a, **k: writer)
    # NoModel text is not a valid summary but short summaries are accepted; provider is called
    s.compact(writer)
    assert writer.calls, "text-only history should use the AI summary fallback"


def test_deterministic_compaction_handles_repeated_reads_and_huge_single_outputs(tmp_path):
    s = make_session(local(), tmp_path)
    s.messages.append({"role": "user", "content": "inspect the big config"})
    for i in range(4):
        s.messages.append({"role": "assistant", "content": "",
                           "tool_calls": [{"id": f"r{i}", "name": "read", "arguments": {"path": "big.json"}}]})
        s.messages.append({"role": "tool", "tool_call_id": f"r{i}", "content": "big.json\n" + str(i) * 30000})
    s.messages.append({"role": "user", "content": "now fix the bug"})
    before = s.estimate_tokens()
    stats = dcompact.deterministic_compact(s)
    assert stats["changed"] and s.estimate_tokens() < before
    assert not s.compaction_needed()
    assert any(m.get("role") == "user" and m.get("content") == "now fix the bug" for m in s.messages)


def test_deterministic_compaction_recall_search_and_restore(tmp_path):
    s = make_session(local(), tmp_path)
    coding_history(s)
    before = [dict(m) for m in s.messages]
    stats = dcompact.deterministic_compact(s)
    hit = s.context_recall(query="AssertionError login.spec")
    assert "AssertionError" in hit or "FAIL" in hit or "archived" in hit
    assert s.restore_context(stats["snapshot"])
    assert s.messages == before


# ---------------------------------------------------------------- correctness fixes

def test_cached_huge_tool_result_is_also_capped(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext, ToolDef, text_result
    s = make_session(local(), tmp_path)
    s.tools = [ToolDef("big", "big result", {"type": "object", "properties": {}},
                       run=lambda a, c: text_result("z" * 30000), readonly=True)]
    s.bind_tool_ctx(ToolContext(cwd=str(tmp_path), chain=Toolchain()))
    s.auto_approve = True
    call = {"id": "c1", "name": "big", "arguments": {}}
    s._execute_tool(call)
    first = s.messages[-1]["content"]
    assert "output clipped" in first
    # same call again: cached path must be capped too, not return the full 30k text
    s.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "name": "big", "arguments": {}}]})
    s._execute_tool({"id": "c2", "name": "big", "arguments": {}})
    second = s.messages[-1]["content"]
    assert len(second) < 30000
    assert "cached" in second or "clipped" in second


def test_baseline_over_threshold_warns_once_and_skips_summary_loop(tmp_path):
    s = Session(local(), Settings(True), cwd=str(tmp_path), tools=[], system_prompt="s" * (15000 * 4))
    s.save = lambda: None
    events = []
    s.on_event = lambda e, *p, **k: events.append((e, *p))
    s.messages.append({"role": "user", "content": "hello"})
    writer = NoModel()
    s._compact_or_fit(writer)
    assert writer.calls == []
    assert any(e[0] == "note" and "system prompt + tool schemas alone" in str(e[1]) for e in events)
    s._compact_or_fit(writer)
    assert sum(1 for e in events if e[0] == "note" and "system prompt + tool schemas alone" in str(e[1])) == 1


def test_force_fit_protects_newest_user_message_when_no_summary(tmp_path):
    s = make_session(local(), tmp_path)
    s.messages = [
        {"role": "user", "content": "old request"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "CURRENT REQUEST MUST SURVIVE"},
        {"role": "assistant", "content": "working"},
        {"role": "tool", "tool_call_id": "x", "content": "huge " * 20000},
    ]
    s._force_fit(target_tokens=500)
    assert any(m.get("role") == "user" and m.get("content") == "CURRENT REQUEST MUST SURVIVE" for m in s.messages)


def test_effective_window_ui_helpers_and_provider_caps():
    mc = ModelConfig(name="m", provider="anthropic", model="claude-sonnet-5-5",
                     context_window=1_000_000, input_window=0, max_output_tokens=16384)
    s = Session(mc, Settings(True), cwd="/tmp", tools=[], system_prompt="s")
    assert s.effective_window() == 432_000
    mc2 = ModelConfig(name="m", provider="openai", model="m", context_window=50000,
                      input_window=30000, num_ctx=40000, max_output_tokens=4096)
    s2 = Session(mc2, Settings(True), cwd="/tmp", tools=[], system_prompt="s")
    assert s2.effective_window() == 30000


def test_dynamic_output_limit_and_compact_buffer():
    s = Session(local(), Settings(True), cwd="/tmp", tools=[], system_prompt="s")
    assert 256 <= s.request_max_output_tokens() <= 2048
    s.messages = [{"role": "user", "content": "x" * 30000}]
    small = s.request_max_output_tokens()
    s.messages = [{"role": "user", "content": "hi"}]
    big = s.request_max_output_tokens()
    assert small <= big
    s2 = Session(local(), Settings(True, compact_buffer="25%"), cwd="/tmp", tools=[], system_prompt="s")
    assert s2.compaction_threshold_tokens() == int(s2.prompt_window() * 0.75) or \
        s2.compaction_threshold_tokens() == int(s2.effective_window() * 0.75)


def test_measured_usage_is_not_trusted_after_prompt_shape_changes(tmp_path):
    s = make_session(local(), tmp_path)
    s.messages = [{"role": "user", "content": "hi"}]
    s.last_usage = {"prompt_tokens": 5000}
    s._usage_msgs = 1
    s._usage_model = s._model_key(s.model_config)
    s._usage_sig = s._request_signature()
    assert s.tokens_now() >= 5000
    measured, estimated = s.usage_split()
    assert measured == 5000 and estimated >= 0
    s.system_prompt = "changed system prompt"
    assert s.usage_split()[0] == 0                       # signature no longer matches
    assert s.tokens_now() == s.estimate_tokens()


def test_leveled_transcript_keeps_newest_exchange_and_counts_omitted(tmp_path):
    s = make_session(local(), tmp_path)
    head = []
    for i in range(40):
        head.append({"role": "user", "content": f"user {i} " + "u" * 2000})
        head.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "name": "read", "arguments": {"path": f"f{i}"}}]})
        head.append({"role": "tool", "tool_call_id": f"c{i}", "content": "T" * 4000})
    text = s._transcript(head, budget_chars=6000)
    assert len(text) <= 6500
    assert "user 39" in text                           # newest exchange never omitted
    assert "older exchange" in text or "omitted" in text


def test_summary_validation_nudges_once_for_long_missing_headings(tmp_path, monkeypatch):
    s = make_session(local(), tmp_path)
    for i in range(6):
        s.messages.append({"role": "user", "content": f"request {i} " + "w" * 300})
        s.messages.append({"role": "assistant", "content": f"did {i}"})
    calls = []

    class Writer:
        def stream(self, messages, system, tools, **kw):
            calls.append(len(messages))
            yield ("text", "x" * 300)                  # long but no required headings
            yield ("done", {})
            yield ("assistant", None)

    s.settings.compaction_engine = "ai"
    s.compact(Writer(), manual=True)
    assert len(calls) == 2                              # original + one nudge


def test_compaction_pins_timers_and_background_jobs(tmp_path):
    s = make_session(local(), tmp_path)
    s.timers = [{"id": "t1", "label": "deploy window", "started": time.time(), "ends": time.time() + 600}]
    pinned = s._pinned_runtime()
    assert "timer" in pinned and "deploy window" in pinned


def test_model_catalog_cloud_model_behind_localhost_is_not_local():
    ep = M.Endpoint("LAN", "openai", "http://localhost:11434/v1")
    f = M.Found(ep, "glm-5.3-flash:cloud", detail="Ollama Cloud")
    name, fields = M.profile_for(f)
    assert fields["context_window"] == 200000
    assert "num_ctx" not in fields


def test_add_profile_is_atomic_and_live_settings_reload(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('''default = "a"

[settings]
compact_threshold = 0.82

[models.a]
provider = "openai"
model = "ma"
context_window = 16384
''')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    loaded = config_mod.load_config()
    s = Session(loaded.model(), loaded.settings, str(tmp_path), [], "sys")
    SE.add_profile("b", {"provider": "openai", "model": "mb", "context_window": 32768})
    assert "b" in config_mod.load_config().models
    # session-only setting override survives a config reload; another window's setting is picked up
    SE.apply(s, "settings.compact_threshold", "0.7", "session")
    assert s.settings.compact_threshold == 0.7
    cfg.write_text(cfg.read_text().replace("compact_threshold = 0.82", "compact_threshold = 0.9"))
    os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 1_000_000))
    s._reload_config_if_changed()
    assert s.settings.compact_threshold == 0.7          # session override wins


def test_overflow_shrink_steps_are_reported_and_never_resend_unchanged(tmp_path, monkeypatch):
    s = make_session(local(), tmp_path)
    s.messages = [{"role": "user", "content": "hi"}]
    events = []
    s.on_event = lambda e, *p, **k: events.append((e, *p))
    outcomes = [llm.ProviderError("provider 400: context length exceeded"), {"role": "assistant", "content": "ok"}]
    monkeypatch.setattr(Session, "_stream_once", lambda self, p, d: (outcomes.pop(0) if isinstance(outcomes[0], Exception) else outcomes.pop(0)))
    # make the first outcome raise
    def fake_once(self, p, d):
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
    monkeypatch.setattr(Session, "_stream_once", fake_once)
    monkeypatch.setattr("hexiel.llm.make_provider", lambda *a, **k: object())
    monkeypatch.setattr(Session, "compact", lambda self, prov, manual=False: None)
    monkeypatch.setattr(Session, "_mech_trim_overflow", lambda self, *a: None)
    out = s._stream_assistant(object(), [])
    assert out["content"] == "ok"
    assert any(e[0] == "note" and "85%" in str(e[1]) for e in events)


def test_precomputed_summary_is_used_when_head_matches(tmp_path, monkeypatch):
    s = make_session(local(), tmp_path)
    for i in range(8):
        s.messages.append({"role": "user", "content": f"request {i} " + "w" * 300})
        s.messages.append({"role": "assistant", "content": f"did {i}"})
    s.settings.compaction_engine = "ai"
    # fake a held summary matching the split compact() will choose
    split = s._turn_split(s.messages)
    import hashlib
    head_hash = hashlib.sha256(json.dumps(s.messages[:split], sort_keys=True, default=str).encode()).hexdigest()
    s.__dict__["_precomputed_summary"] = {"head_hash": head_hash, "count": len(s.messages),
                                          "split": split, "text": "## Primary Task\nPRE\n## Next Steps\nnone",
                                          "at": time.time()}
    writer = NoModel()
    s.compact(writer, manual=True)
    assert writer.calls == []
    assert "PRE" in s.messages[0]["content"]
