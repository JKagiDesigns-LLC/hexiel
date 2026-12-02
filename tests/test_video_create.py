"""video op=create (scenes → finished video) and op=generate (paid AI clips, mocked: no request leaves the machine)."""

import base64
import json
import subprocess
import sys
import wave
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import videogen, videomake, videotools
from hexiel.config import ModelConfig, Settings
from hexiel.session import Session
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext

KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPINFRA_API_KEY", "OPENAI_API_KEY")
TINY = {"width": 160, "height": 120, "fps": 10, "voice": "none"}


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(videogen, "_transport", httpx.MockTransport(lambda r: pytest.fail(f"unexpected request {r.url}")))


def _png(path: Path, color="teal") -> Path:
    from PIL import Image
    Image.new("RGB", (200, 150), color).save(path)
    return path


def _tone(path: Path, seconds: float) -> Path:
    subprocess.run([videotools.ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=f=330:d={seconds}", str(path)], check=True)
    return path


def _clip(path: Path) -> Path:
    subprocess.run([videotools.ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=160x120:d=1:r=10",
                    "-f", "lavfi", "-i", "sine=d=1", "-shortest", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


# ---------------------------------------------------------------- create: format + validation

def test_no_scenes_returns_the_scene_format():
    text, outs, err = videotools.run({"op": "create"}, ".")
    assert not err and outs == [] and "scenes" in text and "transition" in text and "preset" in text


@pytest.mark.parametrize("scenes, words", [
    ([{"image": "missing.png"}], "no such file"),
    ([{"color": "red", "image": "a.png"}], "pick one background"),
    ([{"title": "x", "colour": "red"}], "unknown key"),
    ([{"title": "x", "transition": "spin"}], "transition must be"),
    ([{"color": "not-a-colour"}], "unknown colour"),
    ([{"title": "x", "motion": "wobble"}], "motion must be"),
    ([{"title": "x", "text": {"text": "hi", "at": "left"}}], "top, center or bottom"),
    ([{"title": "x", "seconds": -1}], "seconds must be between"),
])
def test_bad_scenes_fail_before_any_rendering(tmp_path, scenes, words):
    _png(tmp_path / "a.png")
    text, outs, err = videotools.run({"op": "create", "scenes": scenes, **TINY}, str(tmp_path))
    assert err and words in text and outs == []
    assert not list(tmp_path.glob("*.mp4"))


def test_bad_top_level_options_are_explained(tmp_path):
    for extra, words in (({"preset": "cinema"}, "preset must be"), ({"music": "none.mp3"}, "no such file"),
                         ({"out": "x.avi"}, "create writes"), ({"quality": "best"}, "quality must be")):
        args = {"op": "create", "scenes": [{"title": "x"}], **TINY, **extra}
        if "preset" in extra:
            args.pop("width"), args.pop("height")
        text, _, err = videotools.run(args, str(tmp_path))
        assert err and words in text, (extra, text)


def test_no_local_voice_gives_install_hints(tmp_path, monkeypatch):
    monkeypatch.setattr(videomake, "local_engines", lambda: [])
    text, _, err = videotools.run({"op": "create", "scenes": [{"title": "x", "say": "hello"}],
                                   **{**TINY, "voice": "auto"}}, str(tmp_path))
    assert err and "piper" in text and "espeak" in text and "openai" in text


def test_cloud_voice_without_key_is_refused_up_front(tmp_path):
    text, _, err = videotools.run({"op": "create", "scenes": [{"title": "x", "say": "hi"}],
                                   **{**TINY, "voice": "openai"}}, str(tmp_path))
    assert err and "OPENAI_API_KEY" in text


def test_caption_chunks_stay_short():
    chunks = videomake._caption_chunks("One. " + "word " * 30 + "end!", 20)
    assert chunks[0] == "One." and all(len(c) <= 20 for c in chunks) and chunks[-1].endswith("end!")


# ---------------------------------------------------------------- create: real (tiny) renders

def test_a_small_video_with_every_kind_of_scene(tmp_path):
    _png(tmp_path / "a.png")
    _clip(tmp_path / "clip.mp4")
    _tone(tmp_path / "music.mp3", 3)
    scenes = [{"title": "Hello", "subtitle": "world", "seconds": 1, "say": "Captions only."},
              {"image": "a.png", "seconds": 1, "text": "teal", "transition": "slideleft"},
              {"gradient": ["#000", "#fff"], "seconds": 0.6, "transition": "cut"},
              {"video": "clip.mp4", "start": 0.2, "end": 0.9}]
    text, outs, err = videotools.run({"op": "create", "scenes": scenes, "music": "music.mp3", "out": "promo.mp4",
                                      **TINY}, str(tmp_path))
    assert not err, text
    info = videotools.probe(outs[0])
    assert (info["width"], info["height"]) == (160, 120) and info["acodec"] == "aac"
    assert 3.0 <= info["duration"] <= 3.6                         # 1 + 1 + 0.6 + 0.7 s
    assert "4 scenes" in text and "160×120" in text and "music" in text
    srt = (tmp_path / "promo.srt").read_text()
    assert "Captions only." in srt and "00:00:00,000 -->" in srt
    assert not list(Path(videomake.tempfile.gettempdir()).glob("hexiel-create-*"))   # temp files cleaned


def test_narration_sets_scene_length_and_is_mixed_in(tmp_path, monkeypatch):
    spoken = []

    def fake_speak(text, engine, voice, out):
        spoken.append((text, engine, voice))
        return _tone(out, 1.5)
    monkeypatch.setattr(videomake, "speak", fake_speak)
    monkeypatch.setattr(videomake, "local_engines", lambda: ["espeak"])
    monkeypatch.setattr(videomake.shutil, "which", lambda name: "/bin/true" if "espeak" in name else None)
    scenes = [{"color": "navy", "say": "First line."}, {"color": "maroon", "seconds": 0.5, "say": "Second."}]
    text, outs, err = videotools.run({"op": "create", "scenes": scenes, **{**TINY, "voice": "auto"},
                                      "captions": False, "format": "webm"}, str(tmp_path))
    assert not err, text
    assert [s[0] for s in spoken] == ["First line.", "Second."] and spoken[0][1] == "espeak"
    assert outs[0].suffix == ".webm"
    info = videotools.probe(outs[0])
    assert info["acodec"] == "opus" and 3.6 <= info["duration"] <= 4.4    # 2.2 s auto-fit + 2.0 s lengthened
    assert "scene 2 lengthened" in text and "voice-over: espeak" in text
    assert not (tmp_path / "video.srt").exists()                   # captions off: no burn-in, no sidecar


def test_portrait_preset_size():
    assert videomake.PRESETS["reel"] == (1080, 1920) and videomake.PRESETS["square"] == (1080, 1080)


# ---------------------------------------------------------------- cloud voices (mocked)

def _wav_bytes() -> bytes:
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
        w.writeframes(b"\0\0" * 800)
    return buf.getvalue()


@pytest.mark.parametrize("engine, env, url, model", [
    ("openai", "OPENAI_API_KEY", "https://api.openai.com/v1/audio/speech", "gpt-4o-mini-tts"),
    ("deepinfra", "DEEPINFRA_API_KEY", "https://api.deepinfra.com/v1/openai/audio/speech", "hexgrad/Kokoro-82M"),
])
def test_cloud_speech_request_shape(monkeypatch, engine, env, url, model):
    monkeypatch.setenv(env, "sk-test-123")
    seen = {}

    def handler(req):
        seen["url"], seen["auth"], seen["body"] = str(req.url), req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, content=_wav_bytes(), headers={"content-type": "audio/wav"})
    monkeypatch.setattr(videogen, "_transport", httpx.MockTransport(handler))
    data = videogen.cloud_speech(engine, "Hello there", "")
    assert data.startswith(b"RIFF") and seen["url"] == url and seen["auth"] == "Bearer sk-test-123"
    assert seen["body"]["model"] == model and seen["body"]["input"] == "Hello there"
    assert seen["body"]["response_format"] == "wav" and seen["body"]["voice"]


# ---------------------------------------------------------------- generate (mocked)

def _mp4_bytes(tmp_path) -> bytes:
    return _clip(tmp_path / "src.mp4").read_bytes()


def test_generate_without_prompt_lists_models_and_prices():
    text, outs, err = videotools.run({"op": "generate"}, ".")
    assert not err and "Lightricks/LTX-2.3-Fast" in text and "gemini-omni-1.2-flash" in text and "$" in text
    assert "DEEPINFRA_API_KEY" in text


def test_generate_needs_a_key():
    text, _, err = videotools.run({"op": "generate", "prompt": "a cat"}, ".")
    assert err and "DEEPINFRA_API_KEY" in text


def test_sora_is_explained_as_shut_down(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    text, _, err = videotools.run({"op": "generate", "prompt": "a cat", "provider": "sora"}, ".")
    assert err and "shut down" in text


def test_generate_deepinfra_ltx_image_to_video(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-secret-key")
    _png(tmp_path / "first.png")
    mp4 = _mp4_bytes(tmp_path)
    seen = {}

    def handler(req):
        seen["url"], seen["auth"], seen["body"] = str(req.url), req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, json={"video_url": "data:video/mp4;base64," + base64.b64encode(mp4).decode(),
                                         "inference_status": {"status": "succeeded", "cost": 0.24}})
    monkeypatch.setattr(videogen, "_transport", httpx.MockTransport(handler))
    text, outs, err = videotools.run({"op": "generate", "prompt": "a lamp glowing", "seconds": 7, "aspect": "portrait",
                                      "image": "first.png", "out": "lamp.mp4"}, str(tmp_path))
    assert not err, text
    assert seen["url"] == "https://api.deepinfra.com/v1/inference/Lightricks/LTX-2.3-Fast"
    assert seen["auth"] == "Bearer di-secret-key"
    body = seen["body"]
    assert body["resolution"] == "720x1280" and body["duration"] == 8 and body["image_url"].startswith("data:image/png;base64,")
    assert outs == [tmp_path / "lamp.mp4"] and (tmp_path / "lamp.mp4").read_bytes() == mp4
    for word in ("deepinfra", "Lightricks/LTX-2.3-Fast", "8 s", "720p", "$0.24", "using 8 s", '"video": "lamp.mp4"'):
        assert word in text, word
    assert "di-secret-key" not in text


def test_generate_deepinfra_downloads_a_returned_path(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "k")
    mp4 = _mp4_bytes(tmp_path)

    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, json={"videos": ["/model/inference/out.mp4"], "inference_status": {}})
        assert str(req.url) == "https://api.deepinfra.com/model/inference/out.mp4"
        return httpx.Response(200, content=mp4)
    monkeypatch.setattr(videogen, "_transport", httpx.MockTransport(handler))
    text, outs, err = videotools.run({"op": "generate", "prompt": "waves", "model": "google/veo-3.1-fast"}, str(tmp_path))
    assert not err, text
    assert outs[0].name == "waves.mp4" and "google/veo-3.1-fast" in text and "8 s" in text and "$1.20" in text


def test_generate_gemini_omni_inline_and_uri(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    monkeypatch.setattr(videogen, "_POLL", 0)
    mp4 = _mp4_bytes(tmp_path)
    calls = []

    def handler(req):
        calls.append((req.method, str(req.url)))
        assert req.headers["x-goog-api-key"] == "g-key"
        if req.method == "POST":
            body = json.loads(req.content)
            assert body["model"] == "gemini-omni-1.2-flash"
            assert body["response_format"] == {"type": "video", "aspect_ratio": "16:9", "resolution": "1080p",
                                               "duration": "4s"}
            assert body["input"][-1] == {"type": "text", "text": "a fox"}
            return httpx.Response(200, json={"id": "i1", "status": "completed", "steps": [
                {"type": "model_output", "content": [{"type": "video", "uri": "https://x/v1beta/files/abc123"}]}]})
        if req.url.path.endswith("files/abc123"):
            return httpx.Response(200, json={"state": "PROCESSING" if len(calls) < 3 else "ACTIVE"})
        assert req.url.path.endswith("files/abc123:download") and req.url.params["alt"] == "media"
        return httpx.Response(200, content=mp4)
    monkeypatch.setattr(videogen, "_transport", httpx.MockTransport(handler))
    text, outs, err = videotools.run({"op": "generate", "prompt": "a fox", "provider": "google", "seconds": 4,
                                      "resolution": "1080p"}, str(tmp_path))
    assert not err, text
    assert outs[0].read_bytes() == mp4 and "gemini" in text and "4 s" in text and "1080p" in text and "$0.42" in text
    assert [c[0] for c in calls].count("GET") == 3               # still processing, ready, download


def test_generate_reports_provider_errors_without_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "di-secret")
    monkeypatch.setattr(videogen, "_transport", httpx.MockTransport(
        lambda r: httpx.Response(402, json={"error": {"message": "insufficient balance"}})))
    text, outs, err = videotools.run({"op": "generate", "prompt": "a cat"}, str(tmp_path))
    assert err and "no credit" in text and "insufficient balance" in text and "di-secret" not in text and outs == []


def test_bad_generate_values_are_explained(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "k")
    for extra, words in (({"aspect": "4:3"}, "makes 16:9 or 9:16"), ({"resolution": "8k"}, "resolution must be"),
                         ({"model": "Wan-AI/Wan2.2-T2V-A14B", "image": "x.png"}, "takes no image"),
                         ({"model": "Some/Other"}, "does not know")):
        text, _, err = videotools.run({"op": "generate", "prompt": "a cat", **extra}, ".")
        assert err and words in text, (extra, text)


# ---------------------------------------------------------------- approval: paid calls always ask

def test_costly_names_what_the_call_buys(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "k")
    tool = videotools.tool_def()
    ctx = ToolContext(cwd=".", chain=Toolchain())
    what = tool.costly({"op": "generate", "prompt": "a cat", "resolution": "1080p"}, ctx)
    assert "deepinfra" in what and "LTX-2.3-Fast" in what and "6 s" in what and "$0.36" in what
    assert tool.costly({"op": "create", "scenes": []}, ctx) == ""
    assert tool.costly({"op": "generate"}, ctx) == ""             # the price list costs nothing


def _auto_session(tmp_path, monkeypatch, args, verdict="no"):
    ran, asked, events = [], [], []
    tool = videotools.tool_def()
    real = tool.run
    tool.run = lambda a, c: (ran.append(a), real({"op": "info", "path": "nothing"}, c))[1]
    s = Session(ModelConfig(name="t", provider="openai", model="m", base_url="http://x"),
                Settings(auto_approve=True), str(tmp_path), [tool], "sys")
    s.bind_tool_ctx(ToolContext(cwd=str(tmp_path), chain=Toolchain()))
    s.save = lambda: None
    s.rules.allow.append("video")
    s.on_approve = lambda name, a: (asked.append(a), verdict)[1]
    s.on_event = lambda e, *p, **k: events.append((e, *p))
    replies = iter([{"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "video", "arguments": args}]},
                    {"role": "assistant", "content": "ok"}])
    monkeypatch.setattr(Session, "_stream_once", lambda self, provider, defs: next(replies))
    monkeypatch.setattr("hexiel.llm.make_provider", lambda *a, **k: object())
    s.run_turn("go")
    return s, ran, asked, events


def test_generation_asks_even_in_auto_mode_and_past_allow_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "k")
    s, ran, asked, events = _auto_session(tmp_path, monkeypatch, {"op": "generate", "prompt": "a cat"}, verdict="no")
    assert len(asked) == 1 and ran == []
    assert any(e[0] == "note" and "≈ $" in e[1] and "asking first" in e[1] for e in events)


def test_always_does_not_unlock_future_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "k")
    s, ran, asked, _ = _auto_session(tmp_path, monkeypatch, {"op": "generate", "prompt": "a cat"}, verdict="always")
    assert len(asked) == 1 and len(ran) == 1 and s.rules.allow == ["video"]


def test_local_ops_still_run_without_asking_in_auto_mode(tmp_path, monkeypatch):
    _, ran, asked, _ = _auto_session(tmp_path, monkeypatch, {"op": "create"})
    assert asked == [] and len(ran) == 1
