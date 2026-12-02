"""`image op=generate`: every provider against mocked HTTP (httpx.MockTransport) — no paid call, no real ComfyUI."""

import base64
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import imagegen as ig
from hexiel import imagetools as it

SECRET = "sk-test-SECRETSECRETSECRET1234"  # pragma: allowlist secret
KEYS = ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "DEEPINFRA_API_KEY")


def png(size=(64, 40), color="red", fmt="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture(autouse=True)
def no_real_world(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ig, "_comfy_up", lambda url: False)
    monkeypatch.setattr(ig, "_sleep", lambda s: None)

    def refuse(request):                                     # anything not routed by a test is a bug
        raise AssertionError(f"unexpected request {request.method} {request.url}")
    monkeypatch.setattr(ig, "TRANSPORT", httpx.MockTransport(refuse))


def route(monkeypatch, handler):
    calls = []

    def wrapped(request):
        calls.append(request)
        return handler(request)
    monkeypatch.setattr(ig, "TRANSPORT", httpx.MockTransport(wrapped))
    return calls


def settings(**kw):
    base = dict(image_provider="auto", image_model="", comfyui_url="http://127.0.0.1:8188", comfyui_checkpoint="",
                comfyui_workflow="", request_timeout=60)
    base.update(kw)
    return SimpleNamespace(**base)


def gen(tmp_path, st=None, **args):
    text, outs = ig.generate({"op": "generate", **args}, str(tmp_path), st or settings())
    return text, outs


# ---------------------------------------------------------------- OpenAI

def test_openai_generation_request_and_result(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={
        "data": [{"b64_json": b64(png((1536, 1024)))}], "size": "1536x1024", "quality": "high", "output_format": "png",
        "usage": {"input_tokens": 12, "output_tokens": 4160}}))
    text, outs = gen(tmp_path, prompt="A lighthouse at dusk", aspect="16:9", quality="high")
    req = calls[0]
    assert str(req.url) == "https://api.openai.com/v1/images/generations"
    assert req.headers["authorization"] == f"Bearer {SECRET}"
    body = json.loads(req.content)
    assert body["model"] == ig.DEFAULTS["openai"]["model"] and body["size"] == "1536x1024"
    assert body["quality"] == "high" and body["n"] == 1 and body["prompt"] == "A lighthouse at dusk"
    assert outs == [tmp_path / "a-lighthouse-at-dusk.png"] and Image.open(outs[0]).size == (1536, 1024)
    assert "OpenAI" in text and ig.DEFAULTS["openai"]["model"] in text and "1536×1024" in text
    assert "4160 out" in text and "KB" in text and SECRET not in text


def test_openai_custom_size_and_reference_goes_to_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    ref = tmp_path / "logo.png"
    ref.write_bytes(png())
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"b64_json": b64(png((1200, 640)))}]}))
    text, outs = gen(tmp_path, prompt="make it blue", reference="logo.png", width=1200, height=630, out="blue.png")
    req = calls[0]
    assert str(req.url).endswith("/images/edits")
    raw = req.content.decode("latin-1")
    assert 'name="image[]"; filename="logo.png"' in raw and 'name="size"' in raw and "1200x624" in raw
    assert Image.open(outs[0]).size == (1200, 630) and "cropped/scaled to 1200×630" in text
    assert "1 reference" in text


def test_error_message_never_carries_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    route(monkeypatch, lambda r: httpx.Response(401, json={"error": {"message": f"Incorrect API key provided: {SECRET}"}}))
    text, outs, err = it.run({"op": "generate", "prompt": "x", "provider": "openai"}, str(tmp_path), settings())
    assert err and "401" in text and "rejected" in text and SECRET not in text and SECRET[:12] not in text


def test_network_error_is_one_line(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)

    def boom(request):
        raise httpx.ConnectError("no route", request=request)
    route(monkeypatch, boom)
    with pytest.raises(ig.GenError, match="can't reach api.openai.com"):
        gen(tmp_path, prompt="x")


# ---------------------------------------------------------------- Gemini

def test_gemini_generate_content_two_images(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", SECRET)
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": "Here you go"},
                                              {"inlineData": {"mimeType": "image/png", "data": b64(png((1024, 576)))}}]},
                        "finishReason": "STOP"}],
        "usageMetadata": {"totalTokenCount": 1300}}))
    text, outs = gen(tmp_path, prompt="a cat", aspect="16:9", n=2, out="cat.png")
    assert len(calls) == 2
    req = calls[0]
    assert str(req.url) == (f"https://generativelanguage.googleapis.com/v1beta/models/"
                            f"{ig.DEFAULTS['gemini']['model']}:generateContent")
    assert req.headers["x-goog-api-key"] == SECRET and "key=" not in str(req.url)
    body = json.loads(req.content)
    assert body["generationConfig"]["responseModalities"] == ["TEXT", "IMAGE"]
    assert body["generationConfig"]["imageConfig"]["aspectRatio"] == "16:9"
    assert [o.name for o in outs] == ["cat-1.png", "cat-2.png"] and "tokens: 2600" in text


def test_gemini_reference_inline_and_refusal_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    (tmp_path / "me.jpg").write_bytes(png(fmt="JPEG"))
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": "I can't make that."}]}, "finishReason": "IMAGE_SAFETY"}]}))
    with pytest.raises(ig.GenError, match="no image.*can't make that.*IMAGE_SAFETY"):
        gen(tmp_path, prompt="edit", reference=["me.jpg"])
    part = json.loads(calls[0].content)["contents"][0]["parts"][1]["inlineData"]
    assert part["mimeType"] == "image/jpeg" and base64.b64decode(part["data"]).startswith(b"\xff\xd8")


# ---------------------------------------------------------------- OpenRouter

def test_openrouter_images_endpoint_with_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={
        "data": [{"b64_json": b64(png()), "media_type": "image/png"}], "usage": {"cost": 0.039}}))
    text, outs = gen(tmp_path, prompt="robot", aspect="1:1")
    body = json.loads(calls[0].content)
    assert str(calls[0].url) == "https://openrouter.ai/api/v1/images"
    assert body["response_format"] == "b64_json" and body["aspect_ratio"] == "1:1"
    assert body["model"] == ig.DEFAULTS["openrouter"]["model"] and "$0.0390" in text


def test_openrouter_falls_back_to_chat_modalities(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)

    def handler(r):
        if r.url.path.endswith("/images"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "", "images": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64(png())}}]}}]})
    calls = route(monkeypatch, handler)
    text, outs = gen(tmp_path, prompt="robot", model="some/chat-image-model")
    chat = json.loads(calls[1].content)
    assert calls[1].url.path.endswith("/chat/completions") and chat["modalities"] == ["image", "text"]
    assert outs[0].exists()


# ---------------------------------------------------------------- DeepInfra

def test_deepinfra_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={
        "created": 1, "data": [{"b64_json": b64(png((1344, 768), fmt="JPEG"))}]}))
    text, outs = gen(tmp_path, prompt="mountains", aspect="16:9", out="m.png")
    body = json.loads(calls[0].content)
    assert str(calls[0].url) == "https://api.deepinfra.com/v1/openai/images/generations"
    assert body["model"] == ig.DEFAULTS["deepinfra"]["model"] and body["size"] == "1344x768"
    assert Image.open(outs[0]).format == "PNG"                      # a JPEG answer saved as the .png asked for


def test_deepinfra_edit_and_configured_model(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    (tmp_path / "a.png").write_bytes(png())
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"b64_json": b64(png())}]}))
    st = settings(image_provider="deepinfra", image_model="black-forest-labs/FLUX-2-klein-4b")
    gen(tmp_path, st, prompt="remove the hat", reference="a.png")
    assert str(calls[0].url) == "https://api.deepinfra.com/v1/images/edits"
    raw = calls[0].content.decode("latin-1")
    assert 'name="image"; filename="a.png"' in raw and "FLUX-2-klein-4b" in raw


# ---------------------------------------------------------------- ComfyUI

def comfy_handler(seen, history_after=1):
    state = {"polls": 0}

    def h(r):
        p = r.url.path
        if p == "/object_info/CheckpointLoaderSimple":
            return httpx.Response(200, json={"CheckpointLoaderSimple": {"input": {"required": {
                "ckpt_name": ["COMBO", {"options": ["sdxl_base.safetensors", "other.ckpt"]}]}}}})
        if p == "/prompt":
            seen["graph"] = json.loads(r.content)["prompt"]
            return httpx.Response(200, json={"prompt_id": "abc", "number": 1})
        if p == "/history/abc":
            state["polls"] += 1
            if state["polls"] <= history_after:
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"abc": {"status": {"status_str": "success", "completed": True},
                                                      "outputs": {"9": {"images": [
                                                          {"filename": "hexiel_0001.png", "subfolder": "", "type": "output"}]}}}})
        if p == "/view":
            seen["view"] = dict(r.url.params)
            return httpx.Response(200, content=png((512, 512)), headers={"content-type": "image/png"})
        return httpx.Response(404)
    return h


def test_comfyui_builtin_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr(ig, "_comfy_up", lambda url: True)
    seen = {}
    route(monkeypatch, comfy_handler(seen, history_after=2))
    text, outs = gen(tmp_path, prompt="a fox", negative="ugly", width=512, height=512)
    g = seen["graph"]
    assert g["4"]["inputs"]["ckpt_name"] == "sdxl_base.safetensors"
    assert g["6"]["inputs"]["text"] == "a fox" and g["7"]["inputs"]["text"] == "ugly"
    assert g["5"]["inputs"]["width"] == 512 and isinstance(g["3"]["inputs"]["seed"], int)
    assert seen["view"]["filename"] == "hexiel_0001.png"
    assert "local ComfyUI" in text and "no cost" in text and outs[0].exists()


def test_comfyui_custom_workflow_placeholders(tmp_path, monkeypatch):
    monkeypatch.setattr(ig, "_comfy_up", lambda url: True)
    wf = tmp_path / "wf.json"
    wf.write_text(json.dumps({"1": {"class_type": "X", "inputs": {"text": "style: {{prompt}}!", "w": "{{width}}"}},
                              "9": {"class_type": "SaveImage", "inputs": {}}}))
    seen = {}
    route(monkeypatch, comfy_handler(seen))
    text, outs = gen(tmp_path, settings(comfyui_workflow=str(wf)), prompt="neon", aspect="1:1")
    assert seen["graph"]["1"]["inputs"] == {"text": "style: neon!", "w": 1024}
    assert "custom workflow" in text


def test_comfyui_reports_execution_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ig, "_comfy_up", lambda url: True)

    def h(r):
        if r.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "abc"})
        if r.url.path == "/history/abc":
            return httpx.Response(200, json={"abc": {"status": {"status_str": "error", "messages": [
                ["execution_error", {"exception_message": "out of VRAM"}]]}, "outputs": {}}})
        return httpx.Response(404)
    route(monkeypatch, h)
    with pytest.raises(ig.GenError, match="out of VRAM"):
        gen(tmp_path, settings(comfyui_checkpoint="x.safetensors"), prompt="a")


# ---------------------------------------------------------------- choosing a provider, files

def test_nothing_set_up_says_what_to_do(tmp_path):
    text, outs, err = it.run({"op": "generate", "prompt": "x"}, str(tmp_path), settings())
    assert err and outs == []
    for name in ("ComfyUI", "comfyui_url", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
                 "DEEPINFRA_API_KEY", "image_provider"):
        assert name in text


def test_provider_order(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    assert ig.pick_provider("", settings()) == "openrouter"               # first key in ORDER
    assert ig.pick_provider("", settings(image_provider="deepinfra")) == "deepinfra"   # setting
    assert ig.pick_provider("openrouter", settings(image_provider="deepinfra")) == "openrouter"   # argument wins
    monkeypatch.setattr(ig, "_comfy_up", lambda url: True)
    assert ig.pick_provider("", settings()) == "comfyui"                  # a running ComfyUI comes first
    with pytest.raises(ig.GenError, match="hexiel auth set OPENAI_API_KEY"):
        ig.pick_provider("openai", settings())
    with pytest.raises(ig.GenError, match="unknown provider"):
        ig.pick_provider("dalle", settings())


def test_key_from_hexiel_auth_store(tmp_path, monkeypatch):
    from hexiel import auth
    auth.save_key("DEEPINFRA_API_KEY", SECRET)
    calls = route(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"b64_json": b64(png())}]}))
    gen(tmp_path, prompt="x")
    assert calls[0].headers["authorization"] == f"Bearer {SECRET}"


def test_never_overwrites_unless_out_names_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    route(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"b64_json": b64(png())}]}))
    (tmp_path / "sunset.png").write_bytes(b"keep me")
    _, outs = gen(tmp_path, prompt="sunset")
    assert outs[0].name == "sunset-2.png" and (tmp_path / "sunset.png").read_bytes() == b"keep me"
    _, outs = gen(tmp_path, prompt="sunset", out="sunset.png")
    assert outs[0].name == "sunset.png" and Image.open(outs[0]).format == "PNG"
    assert not list(tmp_path.glob("*.part*"))                            # no temp files left behind


def test_non_image_answer_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    route(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"b64_json": b64(b"<html>nope</html>")}]}))
    with pytest.raises(ig.GenError, match="isn't an image"):
        gen(tmp_path, prompt="x")
    assert not list(tmp_path.iterdir())


def test_preset_sets_exact_size(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    route(monkeypatch, lambda r: httpx.Response(200, json={"data": [{"b64_json": b64(png((1536, 1024)))}]}))
    _, outs = gen(tmp_path, prompt="hero", preset="og", model="gpt-image-1.5")
    assert Image.open(outs[0]).size == (1200, 630)


def test_settings_parse_image_fields():
    from hexiel.config import _settings_from
    s = _settings_from({"image_provider": "DeepInfra", "image_model": "black-forest-labs/FLUX-2-pro",
                        "comfyui_url": "http://box:8188"})
    assert (s.image_provider, s.image_model, s.comfyui_url) == ("deepinfra", "black-forest-labs/FLUX-2-pro", "http://box:8188")
    assert _settings_from({}).image_provider == "auto"


def test_paid_generation_asks_first_but_local_comfyui_and_other_ops_do_not(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    s = settings()
    note = ig.costly({"op": "generate", "prompt": "a lamp"}, s)
    assert note.startswith("AI image generation (paid): DeepInfra") or "deepinfra" in note.lower()
    assert "FLUX-2-pro" in note and SECRET not in note
    assert ig.costly({"op": "generate", "prompt": "a lamp", "model": "black-forest-labs/FLUX-1-schnell", "n": 2},
                     s).endswith("FLUX-1-schnell, 2 images")
    assert ig.costly({"op": "create", "prompt": "x"}, s) == ""
    monkeypatch.setattr(ig, "_comfy_up", lambda url: True)
    assert ig.costly({"op": "generate", "prompt": "a lamp"}, s) == ""        # local ComfyUI is free
    tool = it.tool_def()
    ctx = SimpleNamespace(session=SimpleNamespace(settings=s), cwd=".")
    assert tool.costly({"op": "edit"}, ctx) == ""


def test_nothing_set_up_is_not_costly():
    assert ig.costly({"op": "generate", "prompt": "a lamp"}, settings()) == ""   # fails unpaid with setup help
