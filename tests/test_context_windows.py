"""Per-model context windows and guaranteed compaction progress: a local model's small window
must compact sooner than a cloud model's large one, and compaction/overflow recovery must never
silently no-op when one tool result or a parallel batch is larger than the split budget."""

import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import config as config_mod
from hexiel import llm
from hexiel import model_catalog as M
from hexiel import settings_edit as SE
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session


class Writer:
    def __init__(self, text="SUMMARY kept"):
        self.text = text
        self.calls = []

    def stream(self, messages, system, tools, **kw):
        self.calls.append({"messages": messages, "system": system, "kw": kw})
        yield ("text", self.text)
        yield ("done", {})
        yield ("assistant", None)


def local_model(**kw):
    return ModelConfig(name="truenas-llm-9b", provider="openai",
                       model="qwen3.5:9b-q4_K_M",
                       base_url="http://192.168.3.10:30068/v1",
                       context_window=16384, num_ctx=16384, max_output_tokens=2048, **kw)


def spendera_like_session(tmp_path, baseline_tokens=7000):
    s = Session(local_model(), Settings(True), cwd=str(tmp_path), tools=[],
                system_prompt="system " + "s" * (baseline_tokens * 4))
    s.save = lambda: None
    s.on_event = lambda *a, **k: None
    s.messages.append({"role": "user", "content": "<auto-compaction>\n\nprevious summary\n</auto-compaction>"})
    for i in range(8):
        s.messages.append({"role": "assistant", "content": f"step {i}",
                           "tool_calls": [{"id": f"c{i}", "name": "bash", "arguments": {"command": "ls"}}]})
        s.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i}"})
    s.messages.append({"role": "assistant", "content": "",
                       "tool_calls": [
                           {"id": "c19", "name": "read", "arguments": {"path": "es.json"}},
                           {"id": "c20", "name": "read", "arguments": {"path": "fr.json"}},
                       ]})
    s.messages.append({"role": "tool", "tool_call_id": "c19", "content": "es\n" + "x" * 30_000})
    s.messages.append({"role": "tool", "tool_call_id": "c20", "content": "fr\n" + "y" * 30_000})
    return s


# ---------------------------------------------------------------- compaction progress

def test_one_huge_tool_round_compacts_instead_of_silently_no_opping(tmp_path):
    """The spendera window: one user (auto-compaction) message + two 30k reads (7.5k tokens each)
    against a 16k local window. Old code returned from both compact() and _mech_trim_overflow()
    without changing anything because the newest round alone exceeded the budget."""
    s = spendera_like_session(tmp_path)
    assert s.compaction_needed()
    assert s._turn_split(s.messages) == 0
    writer = Writer()
    s.settings.compaction_engine = "ai"        # explicitly exercise the AI-summary fallback
    s.compact(writer)
    assert writer.calls, "compaction should have summarized older messages"
    assert s.messages[0]["content"].startswith("<auto-compaction>")
    assert "SUMMARY kept" in s.messages[0]["content"]
    assert not s.compaction_needed()
    assert s.estimate_tokens() <= int(s.prompt_window() * 0.82)


def test_deterministic_compaction_handles_the_spendera_window_without_a_model(tmp_path):
    s = spendera_like_session(tmp_path)
    before = s.estimate_tokens()
    writer = Writer()
    s.compact(writer)                          # default engine auto: Python first, no model call
    assert writer.calls == []
    assert s.estimate_tokens() < before
    assert not s.compaction_needed()
    assert s.messages[0]["content"].startswith("<deterministic-compaction>")
    assert "fr.json" in s.messages[-1]["content"]
    assert s._context_manifest


def test_deterministic_trim_always_makes_progress_when_split_budget_is_smaller_than_newest_round(tmp_path):
    s = spendera_like_session(tmp_path)
    before = s.estimate_tokens()
    s._mech_trim_overflow()
    assert s.estimate_tokens() < before
    assert not s.compaction_needed()
    assert s.messages[-1]["role"] == "tool"


def test_split_by_budget_keeps_newest_assistant_round_even_over_budget(tmp_path):
    s = spendera_like_session(tmp_path)
    split = s._split_by_budget(s.messages, 500)
    assert split > 0 and s.messages[split]["role"] == "assistant"
    assert s.messages[split].get("tool_calls")


def test_compaction_summarizer_uses_the_summarizer_models_window_and_does_not_duplicate_prompt(tmp_path, monkeypatch):
    from hexiel.session import COMPACT_MAX_TOKENS, COMPACT_PROMPT
    local = ModelConfig(name="local", provider="openai", model="small", base_url="http://x",
                        context_window=200000, max_output_tokens=8192)
    tiny = ModelConfig(name="tiny", provider="openai", model="tiny", base_url="http://y",
                       context_window=4000, max_output_tokens=512)
    s = Session(local, Settings(compact_profile="tiny"), str(tmp_path), [], "sys")
    s.save = lambda: None
    s.on_event = lambda *a, **k: None
    for i in range(8):
        s.messages.append({"role": "user", "content": f"request {i} " + "w" * 2000})
        s.messages.append({"role": "assistant", "content": f"did {i} " + "a" * 1000})
    writer = Writer()
    monkeypatch.setattr(llm, "make_provider", lambda mc, settings: writer)
    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: SimpleNamespace(
        model=lambda name: {"tiny": tiny, "local": local}[name],
        models={"tiny": tiny, "local": local}, default_model="local", settings=Settings()))
    s.compact(object(), manual=True)
    call = writer.calls[0]
    text = call["messages"][0]["content"]
    assert call["system"] == COMPACT_PROMPT
    assert not text.startswith("Your conversation is being auto-compacted")   # not sent twice
    out_cap = min(tiny.max_output_tokens, COMPACT_MAX_TOKENS)
    avail = s.prompt_window(tiny) - out_cap - llm.est_tokens(COMPACT_PROMPT) - 256
    assert len(text) <= avail * 4 + 200


# ---------------------------------------------------------------- model switching / effective window

def test_effective_window_respects_num_ctx_and_reserves_output():
    mc = ModelConfig(name="m", provider="openai", model="m", context_window=32768,
                     num_ctx=16384, max_output_tokens=2048)
    s = Session(mc, Settings(True), cwd="/tmp", tools=[], system_prompt="s")
    assert s.effective_window() == 16384
    assert s.prompt_window() == 16384 - 2048


def test_switching_from_cloud_to_small_local_compacts_before_retrying(tmp_path, monkeypatch):
    cloud = ModelConfig(name="cloud", provider="openai", model="big", base_url="http://cloud",
                        context_window=200000, fallbacks=["local"])
    local = ModelConfig(name="local", provider="openai", model="small", base_url="http://x",
                        context_window=1000, max_output_tokens=256)
    s = Session(cloud, Settings(auto_resume=True), str(tmp_path), [], "sys")
    s.save = lambda: None
    s.on_event = lambda *a, **k: None
    s.messages = [{"role": "user", "content": "x" * 8000}]     # ~2k tokens: over local's window
    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: SimpleNamespace(
        model=lambda name: {"cloud": cloud, "local": local}[name],
        models={"cloud": cloud, "local": local}, default_model="cloud", settings=Settings()))
    monkeypatch.setattr(llm, "make_provider", lambda mc, settings: object())
    calls = []

    def fake_once(self, provider, defs):
        calls.append(self.model_config.name)
        if len(calls) == 1:
            raise llm.RateLimitError("monthly usage limit reached", long_term=True)
        return {"role": "assistant", "content": "answered locally"}

    fitted = []
    monkeypatch.setattr(Session, "_stream_once", fake_once)
    monkeypatch.setattr(Session, "compact", lambda self, prov, manual=False: fitted.append(self.model_config.name))
    monkeypatch.setattr(Session, "_force_fit", lambda self, *a, **k: True)
    out = s._stream_assistant(object(), [])
    assert out["content"] == "answered locally"
    assert calls == ["cloud", "local"]
    assert s.model_config.name == "local"
    assert fitted == ["local"]                                # compacted for the new smaller window before retry


# ---------------------------------------------------------------- tool output caps

def test_tool_output_is_capped_by_model_window_and_spilled_for_ranges(tmp_path):
    s = Session(local_model(), Settings(True), cwd=str(tmp_path), tools=[], system_prompt="s")
    s.save = lambda: None
    big = "line\n" * 6000                                     # 30k chars
    out = s._cap_tool_output(big, batch=2)
    assert "output clipped" in out and len(out) < len(big)
    m = re.search(r"saved at (\S+)", out)
    assert m and Path(m.group(1)).exists()
    assert s._cap_tool_output("short", batch=2) == "short"
    wide = ModelConfig(name="wide", provider="openai", model="m", context_window=200000)
    s2 = Session(wide, Settings(True), cwd=str(tmp_path), tools=[], system_prompt="s")
    assert s2._cap_tool_output(big, batch=1) == big           # a big cloud window keeps the whole output


# ---------------------------------------------------------------- model catalog

def test_catalog_does_not_copy_per_model_fields_between_models(tmp_path):
    cloud = ModelConfig(name="cloud", provider="openai", base_url="http://192.168.3.10:30068/v1",
                        model="big", api_key_env="X", context_window=200000,
                        max_output_tokens=16384, extra_body={"reasoning_effort": "none"})
    cfg = SimpleNamespace(models={"cloud": cloud})
    eps = M.endpoints(cfg)
    assert eps and "context_window" not in eps[0].template
    assert "max_output_tokens" not in eps[0].template
    assert "extra_body" not in eps[0].template

    ep = M.Endpoint("LAN", "openai", "http://192.168.3.10:30068/v1")
    found = M.Found(ep, "qwen3.5:9b-q4_K_M", context_window=16384)
    name, fields = M.profile_for(found)
    assert name == "qwen3.5-9b-q4_k_m" or fields["model"] == "qwen3.5:9b-q4_K_M"
    assert fields["context_window"] == 16384
    assert fields["num_ctx"] == 16384
    assert fields["max_output_tokens"] < 16384
    assert "context_window" not in ep.template


def test_catalog_detects_lan_ollama_and_reads_per_model_context():
    assert M.looks_local("http://192.168.3.10:30068/v1")
    assert M.default_context_window("http://192.168.3.10:30068/v1") == 32768
    assert M.default_context_window("https://api.openai.com/v1") == 200000

    class Resp:
        def __init__(self, data): self._d = data
        def raise_for_status(self): pass
        def json(self): return self._d

    class Client:
        def get(self, url):
            assert url.endswith("/api/ps")
            return Resp({"models": [{"name": "loaded", "context_length": 16384}]})
        def post(self, url, json):
            assert url.endswith("/api/show")
            return Resp({"model_info": {"general.architecture": "qwen3", "qwen3.context_length": 32768}})

    got = M._ollama_contexts(Client(), "http://192.168.3.10:30068", ["loaded", "unloaded"])
    assert got == {"loaded": 16384, "unloaded": 32768}


# ---------------------------------------------------------------- settings / live reload

def test_session_only_profile_window_survives_switching_away_and_back(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('''default = "local"

[models.local]
provider = "openai"
base_url = "http://192.168.3.10:30068/v1"
model = "qwen"
context_window = 16384

[models.cloud]
provider = "openai"
model = "big"
context_window = 200000
''')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    loaded = config_mod.load_config()
    s = Session(loaded.model(), loaded.settings, str(tmp_path), [], "sys")
    SE.apply(s, "model.context_window", "32768", "session")
    assert s.model_config.context_window == 32768
    SE.apply(s, "profile", "cloud", "session")
    assert s.model_config.name == "cloud" and s.model_config.context_window == 200000
    SE.apply(s, "profile", "local", "session")
    assert s.model_config.name == "local" and s.model_config.context_window == 32768


def test_live_reload_updates_fallback_chain_even_when_window_is_unchanged(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('''default = "local"

[models.local]
provider = "openai"
base_url = "http://192.168.3.10:30068/v1"
model = "qwen"
context_window = 16384

[models.backup]
provider = "openai"
model = "backup"
''')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    loaded = config_mod.load_config()
    s = Session(loaded.model(), loaded.settings, str(tmp_path), [], "sys")
    events = []
    s.on_event = lambda e, *p, **k: events.append((e, *p))
    cfg.write_text(cfg.read_text().replace("context_window = 16384", "context_window = 16384\nfallbacks = [\"backup\"]"))
    os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 1_000_000))
    s._reload_config_if_changed()
    assert s.model_config.fallbacks == ("backup",)
    assert any(e[0] == "note" and "fallbacks: backup" in str(e[1]) for e in events)


def test_another_windows_profile_edit_is_picked_up_at_turn_boundary(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('''default = "local"

[models.local]
provider = "openai"
base_url = "http://192.168.3.10:30068/v1"
model = "qwen"
context_window = 16384
num_ctx = 16384
''')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    loaded = config_mod.load_config()
    s = Session(loaded.model(), loaded.settings, str(tmp_path), [], "sys")
    events = []
    s.on_event = lambda e, *p, **k: events.append((e, *p))
    cfg.write_text(cfg.read_text().replace("context_window = 16384", "context_window = 32768")
                   .replace("num_ctx = 16384", "num_ctx = 32768"))
    os.utime(cfg, ns=(cfg.stat().st_atime_ns, cfg.stat().st_mtime_ns + 1_000_000))
    s._reload_config_if_changed()
    assert s.model_config.context_window == 32768 and s.model_config.num_ctx == 32768
    assert any(e[0] == "note" and "reloaded profile" in str(e[1]) for e in events)


def test_permanent_edits_to_two_profiles_do_not_clobber_each_other(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('''default = "a"

[models.a]
provider = "openai"
model = "ma"
context_window = 16384

[models.b]
provider = "openai"
model = "mb"
context_window = 32768
''')
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    loaded = config_mod.load_config()
    sa = Session(loaded.model("a"), loaded.settings, str(tmp_path), [], "sys")
    sb = Session(loaded.model("b"), loaded.settings, str(tmp_path), [], "sys")
    SE.apply(sa, "model.context_window", "65536", "permanent")
    SE.apply(sb, "model.context_window", "131072", "permanent")
    parsed = config_mod.load_config()
    assert parsed.models["a"].context_window == 65536
    assert parsed.models["b"].context_window == 131072
