"""`image op=design`: brief → prompt → routed model → best of n judged → finished files. All HTTP is mocked
(httpx.MockTransport; any unrouted request fails) and the text/vision models are fakes: no paid call."""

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

from hexiel import imagedesign as idz
from hexiel import imagegen as ig
from hexiel import imagetools as it
from hexiel import toolsets as TS

SECRET = "di-test-SECRETSECRETSECRET1234"  # pragma: allowlist secret
KEYS = ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY", "DEEPINFRA_API_KEY")
COLORS = ["red", "green", "blue", "orange", "purple", "teal", "gray", "pink"]


def png(size=(64, 64), color="red", bg=None) -> bytes:
    img = Image.new("RGB", size, bg or color)
    if bg:
        img.paste(Image.new("RGB", (size[0] // 2, size[1] // 2), color), (size[0] // 4, size[1] // 4))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def no_real_world(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ig, "_comfy_up", lambda url: False)
    monkeypatch.setattr(ig, "_sleep", lambda s: None)
    monkeypatch.setattr("hexiel.auth.keys", lambda: {})

    def refuse(request):
        raise AssertionError(f"unexpected request {request.method} {request.url}")
    monkeypatch.setattr(ig, "TRANSPORT", httpx.MockTransport(refuse))


def settings(**kw):
    base = dict(image_provider="auto", image_model="", comfyui_url="http://127.0.0.1:8188", comfyui_checkpoint="",
                comfyui_workflow="", request_timeout=60, image_routes={})
    base.update(kw)
    return SimpleNamespace(**base)


def deepinfra(monkeypatch, fail_first=False):
    """Mocked DeepInfra: generations return a white-background logo-ish PNG (a new colour each time), edits (Bria
    remove_background) return an RGBA PNG. Returns the list of (url, body) seen."""
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    seen = []

    def handler(request):
        url = str(request.url)
        if url.endswith("/openai/images/generations"):
            body = json.loads(request.content)
            seen.append((url, body))
            if fail_first and len(seen) == 1:
                return httpx.Response(500, json={"error": {"message": "overloaded"}})
            data = png((256, 256), COLORS[len(seen) % len(COLORS)], bg="white")
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(data).decode()}]})
        if url.endswith("/images/edits"):
            seen.append((url, request.content.decode("latin-1")))
            clear = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            buf = io.BytesIO()
            clear.save(buf, "PNG")
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(buf.getvalue()).decode()}]})
        raise AssertionError(f"unexpected request {url}")
    monkeypatch.setattr(ig, "TRANSPORT", httpx.MockTransport(handler))
    return seen


class Brain(idz.Brain):
    """A fake text+vision model: canned prompt JSON; judge rows from `rounds` (one list of totals per call)."""
    def __init__(self, rounds, prompt=True):
        self.rounds, self.prompt, self.asked, self.judged = list(rounds), prompt, [], []
        self.used, self.spent = "fake-model", 0.0

    def text(self, system, user, max_tokens=900):
        self.asked.append(user)
        if not self.prompt:
            raise RuntimeError("down")
        return '```json\n{"prompt": "PRO A: flat vector logo, the wordmark \\"Lumo\\"", "variant": "PRO B: emblem", ' \
               '"negative": "photo", "text": "Lumo", "aspect": "1:1"}\n```'

    def see(self, system, user, images, max_tokens=1200):
        self.judged.append((user, len(images)))
        totals = self.rounds.pop(0) if self.rounds else [5] * len(images)
        rows = [{"id": i + 1, **{k: t for k in idz.RUBRIC}, "critique": f"fix #{i + 1}"}
                for i, t in enumerate(totals[:len(images)])]
        return json.dumps({"candidates": rows, "best": 1})


# ---------------------------------------------------------------- reading the brief

@pytest.mark.parametrize("brief,kind,aspect", [
    ("a logo for my photo gallery app called Lumo", "logo", "1:1"),
    ("hero image for the landing page", "photo", "16:9"),
    ("a flat illustration of a fox for the blog header", "illustration", "3:1"),
    ("a poster for the jazz night that says 'Blue Notes'", "typography", "2:3"),
    ("app store screenshot mockup of a budgeting app", "ui", "9:16"),
    ("a golden retriever on a beach at sunset", "photo", "16:9"),
])
def test_kind_and_aspect_from_the_brief(brief, kind, aspect):
    assert idz.detect_kind(brief) == kind
    assert idz.detect_aspect(brief, kind) == aspect
    assert idz.detect_kind(brief, has_refs=True) == "edit"


def test_exact_text_from_quotes_or_name():
    assert idz.detect_text("a logo for my app called Lumo") == "Lumo"
    assert idz.detect_text('poster that says "Blue Notes Live"') == "Blue Notes Live"
    assert idz.detect_text("a cat on a sofa") == ""


def test_plan_routes_by_kind_and_shows_the_whole_cost(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    p = idz.plan({"prompt": "a logo for my photo app called Lumo"}, settings())
    assert (p["kind"], p["provider"], p["model"], p["n"]) == ("logo", "deepinfra", idz.ROUTES["deepinfra"]["logo"][0], 4)
    assert p["transparent"] and p["remover"] == "Bria/remove_background" and p["text"] == "Lumo"
    each = idz.PRICES[p["model"]]
    assert p["estimate"] == round(4 * each + idz.REFINE_N * each + 0.018 + 2 * idz.JUDGE_COST, 3)
    note = idz.costly({"op": "design", "prompt": "a logo for my photo app called Lumo"}, settings())
    assert "logo" in note and p["model"] in note and "4 candidates" in note and "judge" in note
    assert "refinement" in note and f"${p['estimate']:.2f}" in note
    photo = idz.plan({"prompt": "product photo of a red sneaker"}, settings())
    assert photo["model"] == "black-forest-labs/FLUX-2-pro" and not photo["transparent"] and photo["remover"] == ""


def test_config_overrides_the_routing_table(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    st = settings(image_routes={"deepinfra": {"logo": "PrunaAI/p-image"}, "photo": ["x/any-provider"],
                                "candidates": 2, "threshold": 9})
    assert idz.plan({"prompt": "a logo for Lumo"}, st)["model"] == "PrunaAI/p-image"
    p = idz.plan({"prompt": "a photo of a lake"}, st)
    assert p["model"] == "x/any-provider" and p["n"] == 2 and p["threshold"] == 9.0
    assert idz.plan({"prompt": "a photo of a lake", "model": "mine/model"}, st)["model"] == "mine/model"


def test_local_comfyui_needs_no_approval(monkeypatch):
    monkeypatch.setattr(ig, "_comfy_up", lambda url: True)
    assert idz.costly({"op": "design", "prompt": "a logo for Lumo"}, settings()) == ""


# ---------------------------------------------------------------- the whole run

def test_design_makes_four_judges_and_finishes_a_logo(tmp_path, monkeypatch):
    seen = deepinfra(monkeypatch)
    brain = Brain([[6, 9, 7, 8]])
    text, outs = idz.design({"prompt": "a logo for my photo gallery app called Lumo"}, str(tmp_path), settings(),
                            brain=brain)
    gens = [b for u, b in seen if u.endswith("/generations")]
    assert len(gens) == 4 and all(b["model"] == "ByteDance/Seedream-5.5" and b["n"] == 1 for b in gens)
    assert [b["prompt"][:5] for b in gens].count("PRO A") == 2 and [b["prompt"][:5] for b in gens].count("PRO B") == 2
    assert gens[0]["size"] == "1024x1024"
    assert any(u.endswith("/images/edits") and "Bria/remove_background" in b for u, b in seen)
    assert brain.judged and brain.judged[0][1] == 4 and '"Lumo"' in brain.judged[0][0]
    winner, transparent, sheet = outs[0], outs[1], outs[-1]
    assert winner.name == "photo-gallery-lumo-logo.png" and winner.is_file()
    assert transparent.name.endswith("-transparent.png") and Image.open(transparent).mode == "RGBA"
    assert sheet.name.endswith("-sheet.png") and Image.open(sheet).width > 1000
    report = json.loads((tmp_path / "photo-gallery-lumo-logo-candidates" / "scores.json").read_text())
    assert report["winner"] == 2 and len(report["candidates"]) == 4
    assert report["candidates"][1]["score"] == 9.0
    assert "winner #2 of 4, score 9.0/10" in text and "judged by fake-model" in text and "refined" not in text
    assert Image.open(winner).tobytes() == Image.open(tmp_path / "photo-gallery-lumo-logo-candidates" /
                                                      "candidate-2.png").tobytes()
    assert SECRET not in text


def test_low_scores_get_one_refinement_round_with_the_critique(tmp_path, monkeypatch):
    seen = deepinfra(monkeypatch)
    brain = Brain([[3, 5, 4, 2], [5, 8, 6]])
    text, outs = idz.design({"prompt": "a product photo of a teapot", "out": "teapot.jpg"}, str(tmp_path),
                            settings(), brain=brain)
    gens = [b for u, b in seen if u.endswith("/generations")]
    assert len(gens) == 4 + idz.REFINE_N
    assert "fix #2" in brain.asked[-1]                          # the critique of the best went back to the writer
    assert brain.judged[1][1] == 1 + idz.REFINE_N               # the round-1 winner rescored beside the new ones
    assert "refined once" in text and "winner #5 of 6" in text and "8.0/10" in text
    assert outs[0].name == "teapot.jpg" and Image.open(outs[0]).format == "JPEG"
    assert not any(u.endswith("/images/edits") for u, _ in seen)  # photos keep their background


def test_raw_prompt_passes_through_and_no_judge_still_delivers(tmp_path, monkeypatch):
    seen = deepinfra(monkeypatch)
    brain = Brain([], prompt=False)
    brain.see = lambda *a, **k: "I like them all"                  # an answer that isn't JSON: unjudged, not an error
    text, outs = idz.design({"prompt": "EXACT PROMPT", "raw": True, "kind": "illustration", "n": 2},
                            str(tmp_path), settings(), brain=brain)
    gens = [b for u, b in seen if u.endswith("/generations")]
    assert [b["prompt"] for b in gens] == ["EXACT PROMPT", "EXACT PROMPT"] and not brain.asked
    assert "not scored" in text and outs[0].is_file() and "refined" not in text


def test_without_a_text_model_the_recipe_writes_the_prompt(tmp_path, monkeypatch):
    seen = deepinfra(monkeypatch)
    idz.design({"prompt": "a logo for my app called Lumo", "n": 2, "refine": False, "background": "white"},
               str(tmp_path), settings(), brain=Brain([[7, 8]], prompt=False))
    prompts = [b["prompt"] for u, b in seen if u.endswith("/generations")]
    assert len(prompts) == 2 and prompts[0] != prompts[1]
    assert all('"Lumo"' in p and "plain white background" in p.replace("solid plain", "plain") for p in prompts)
    assert "logo for a logo" not in prompts[0].lower()
    assert not any(u.endswith("/images/edits") for u, _ in seen)        # background=white: no transparent copy


def test_a_failed_candidate_is_reported_not_fatal(tmp_path, monkeypatch):
    deepinfra(monkeypatch, fail_first=True)
    text, outs = idz.design({"prompt": "a photo of a lake", "refine": False}, str(tmp_path), settings(),
                            brain=Brain([[6, 7, 8]]))
    assert "1 candidate(s) failed" in text and "overloaded" in text and "of 3" in text


def test_deepinfra_vision_model_is_the_fallback_brain(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    chats = []

    def handler(request):
        url = str(request.url)
        if url.endswith("/openai/chat/completions"):
            body = json.loads(request.content)
            chats.append(body)
            has_image = isinstance(body["messages"][1]["content"], list)
            reply = (json.dumps({"candidates": [{"id": i, **{k: 5 + i for k in idz.RUBRIC}} for i in (1, 2)]})
                     if has_image else json.dumps({"prompt": "pro prompt", "variant": "pro variant"}))
            return httpx.Response(200, json={"choices": [{"message": {"content": reply}}],
                                             "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})
        if url.endswith("/openai/images/generations"):
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})
        raise AssertionError(url)
    monkeypatch.setattr(ig, "TRANSPORT", httpx.MockTransport(handler))
    text, outs = idz.design({"prompt": "a photo of a lake", "n": 2, "refine": False}, str(tmp_path), settings())
    assert all(c["model"] == idz.DI_CHAT_MODEL for c in chats) and len(chats) == 2
    vision = chats[1]["messages"][1]["content"]
    assert sum(1 for part in vision if part["type"] == "image_url") == 2
    assert vision[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "winner #2" in text and "DeepInfra" in text


def test_session_brain_uses_the_image_judge_roster(monkeypatch):
    from hexiel import planner
    profiles = {"judge-a": SimpleNamespace(name="judge-a", api_key_env="", provider="openai"),
                "writer": SimpleNamespace(name="writer", api_key_env="", provider="openai")}
    monkeypatch.setattr(planner, "_config_profile", lambda s, name: profiles.get(name))
    calls = []

    def complete(session, mc, system, user, max_tokens=0, budget=None, images=None, cloud=False):
        calls.append((mc.name, len(images or [])))
        return "ok from " + mc.name, {}
    monkeypatch.setattr(planner, "complete", complete)
    session = SimpleNamespace(settings=SimpleNamespace(tool_models={"image_judge": ["judge-a"],
                                                                    "image_prompt": "writer"}),
                              model_config=None)
    brain = idz.SessionBrain(session)
    assert brain.see("s", "u", [png()]) == "ok from judge-a" and brain.used == "judge-a"
    assert brain.text("s", "u") == "ok from writer"
    assert calls == [("judge-a", 1), ("writer", 0)]


# ---------------------------------------------------------------- finishing pieces

def test_flood_fill_clears_a_plain_background():
    out = Image.open(io.BytesIO(idz.flood_transparent(png((80, 80), "navy", bg="white"))))
    assert out.mode == "RGBA" and out.getpixel((0, 0))[3] == 0 and out.getpixel((40, 40))[3] == 255


def test_svg_is_skipped_quietly_without_vtracer(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "vtracer", None)
    src = tmp_path / "a.png"
    src.write_bytes(png())
    assert idz.vectorize(src, tmp_path / "a.svg") == ""


def test_contact_sheet_labels_every_candidate(tmp_path):
    cands = [{"index": i, "data": png(color=c), "score": s, "critique": "ok"} for i, (c, s) in
             enumerate([("red", 6.0), ("blue", 8.5)], 1)] + [{"index": 3, "error": "boom"}]
    out = idz.contact_sheet(cands, "logo · test", tmp_path / "sheet.png", winner=2)
    img = Image.open(out)
    assert img.size[0] > 3 * 384 and img.getpixel((16 + 384 + 16 - 2, 56 + 16 + 100))[:3] == (16, 150, 72)


# ---------------------------------------------------------------- the tool and the toolset

def test_tool_routes_design_and_asks_once_with_the_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    d = it.tool_def()
    assert "design" in d.parameters["properties"]["op"]["enum"] and "kind" in d.parameters["properties"]
    ctx = SimpleNamespace(cwd=str(tmp_path), session=SimpleNamespace(settings=settings()))
    note = d.costly({"op": "design", "prompt": "hero image for the landing page"}, ctx)
    assert "photo" in note and "FLUX-2-pro" in note and "est. up to $" in note
    text, outs, err = it.run({"op": "design"}, str(tmp_path), settings())
    assert err and "needs a prompt" in text


def test_description_sends_pictures_to_design_and_stays_compact():
    desc = it.DESCRIPTION
    assert desc.index("op=design") < desc.index("Pillow")
    assert "logo" in desc and "never draw logos" in desc
    assert len(desc) < 1300                             # it was 1,421 characters before design existed
    assert "AI design of any picture" in TS.GROUPS["media"] and "logo" in TS.GROUPS["media"]


@pytest.mark.parametrize("text,want", [
    ("make me a logo for my photo app", True),
    ("Can you design an app icon for Lumo?", True),
    ("a hero image for the landing page", True),
    ("generate a banner for the release post", True),
    ("I need a picture of a fox for the readme", True),
    ("fix the failing test in image_utils.py", False),
    ("build the docker image and push it", False),
    ("why is the logo misaligned in the navbar?", False),
    ("create a docker image for the api", False),
])
def test_picture_requests_are_recognised(text, want):
    assert TS.wants_media(text) is want


def test_autoload_only_in_auto_mode_and_once(tmp_path):
    session = SimpleNamespace(tools=[], cwd=str(tmp_path), loaded_toolsets=set(),
                              settings=SimpleNamespace(toolsets="auto"))
    assert TS.autoload(session, "what does main.py do?") == "" and not session.tools
    assert "image" in TS.autoload(session, "make a logo for Lumo")
    assert "media" in session.loaded_toolsets and TS.autoload(session, "make a logo") == ""
    fixed = SimpleNamespace(tools=[], cwd=str(tmp_path), loaded_toolsets=set(), settings=SimpleNamespace(toolsets=["data"]))
    assert TS.autoload(fixed, "make a logo for Lumo") == ""


def test_calibration_dry_run_makes_no_request(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import image_calibrate
    monkeypatch.setattr(image_calibrate.ig, "TRANSPORT", None)       # the script installs its own refusing transport
    assert image_calibrate.main(["--budget", "3", "--dry-run", "--out", str(tmp_path), "--per-model", "1"]) == 0
    report = json.loads((tmp_path / "results.json").read_text())
    assert report["dry_run"] and report["spent"] == 0 and set(report["kinds"]) == {"logo", "photo", "illustration"}
    for kind in report["kinds"]:
        assert (tmp_path / f"{kind}-sheet.png").is_file()
        assert len(report["kinds"][kind]["models"]) >= 2


def test_edit_kind_needs_a_reference_and_uses_the_edit_model(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", SECRET)
    with pytest.raises(idz.DesignError, match="reference"):
        idz.plan({"prompt": "make the sky purple", "kind": "edit"}, settings())
    (tmp_path / "shot.png").write_bytes(png())
    seen = []

    def handler(request):
        seen.append(request)
        assert str(request.url).endswith("/v1/images/edits")
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})
    monkeypatch.setattr(ig, "TRANSPORT", httpx.MockTransport(handler))
    text, outs = idz.design({"prompt": "make the sky purple", "reference": "shot.png", "n": 2, "refine": False},
                            str(tmp_path), settings(), brain=Brain([[6, 7]]))
    assert len(seen) == 2 and all(b"Bria/fibo_edit-1.5" in r.content and b'filename="shot.png"' in r.content
                                  for r in seen)
    assert "kind edit" in text
