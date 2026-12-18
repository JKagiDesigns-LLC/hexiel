"""`image op=design`: a plain brief ("a logo for my photo app called Lumo") → a finished, AI-made asset.

  1. kind      what the job is (logo, typography, photo, illustration, ui, edit), from `kind` or the brief's words
  2. prompt    a fast text model (roster: [tool_models] image_prompt) writes a professional prompt and a second
               variant (subject, style, composition, lighting, palette, mood, exact text in quotes); `raw: true`
               keeps the user's prompt as is. With no text model: a built-in recipe per kind.
  3. route     the best model for that kind on that provider: ROUTES below (one place; [image_routes] in config
               overrides it)
  4. best of n n candidates (default 4) in parallel, two prompt variants; a vision model (roster:
               [tool_models] image_judge) scores each against the brief with RUBRIC; below THRESHOLD one
               refinement round folds the judge's critique into the prompt
  5. finish    the winner, a contact sheet of every candidate with its score; logos also get a transparent PNG
               (Bria remove_background on DeepInfra, else rembg, else a local flood fill) and an SVG (vtracer,
               when installed); `set` = web|ios|android|all also makes the icon set

One approval covers the whole run (costly() shows the plan and the estimate). Nothing here talks to a network
except through imagegen (its TRANSPORT is mocked in tests) or the session's own model calls."""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import imagegen as ig

KINDS = ("logo", "typography", "photo", "illustration", "ui", "edit")

# ---------------------------------------------------------------- routing (checked 2026-12-03)
# DeepInfra catalogue and prices: https://deepinfra.com/models/text-to-image, https://deepinfra.com/flux,
#   https://deepinfra.com/Qwen/Qwen-Image-3.0-Pro, https://deepinfra.com/ByteDance/Seedream-5.5,
#   https://deepinfra.com/PrunaAI/p-image, https://deepinfra.com/black-forest-labs/FLUX-2-pro
# kind -> [first choice, alternatives the calibration script compares against]
ROUTES = {
    "deepinfra": {
        "logo": ["ByteDance/Seedream-5.5", "Qwen/Qwen-Image-3.0-Pro", "PrunaAI/p-image"],
        "typography": ["Qwen/Qwen-Image-3.0-Pro", "ByteDance/Seedream-5.5", "black-forest-labs/FLUX-2-pro"],
        "photo": ["black-forest-labs/FLUX-2-pro", "black-forest-labs/FLUX-2-max", "ByteDance/Seedream-5.5"],
        "illustration": ["ByteDance/Seedream-5.5", "black-forest-labs/FLUX-2-pro", "Qwen/Qwen-Image-3.0-Pro"],
        "ui": ["Qwen/Qwen-Image-3.0-Pro", "black-forest-labs/FLUX-2-pro"],
        "edit": ["Bria/fibo_edit-1.5", "black-forest-labs/FLUX-2-pro"],
    },
    "openai": {k: ["gpt-image-2"] for k in KINDS},
    "gemini": {k: ["gemini-3.1-flash-image"] for k in KINDS},
    "openrouter": {k: ["google/gemini-2.5-flash-image"] for k in KINDS},
    "comfyui": {k: [""] for k in KINDS},          # the configured checkpoint/workflow: local, free
}
# estimated $ per ~1 MP image (the model pages above; OpenAI gpt-image-2 medium and Gemini 1K from their pricing)
PRICES = {
    "black-forest-labs/FLUX-2-pro": 0.03, "black-forest-labs/FLUX-2-max": 0.07,
    "black-forest-labs/FLUX-2-klein-9b": 0.015, "ByteDance/Seedream-5.5": 0.023, "ByteDance/Seedream-4.5": 0.04,
    "ByteDance/Seedream-5.0-Pro": 0.0495, "Qwen/Qwen-Image-3.0-Pro": 0.0344, "PrunaAI/p-image": 0.005,
    "Bria/fibo_edit-1.5": 0.04, "Bria/Bria-3.2": 0.04, "Bria/remove_background": 0.018,
    "gpt-image-2": 0.053, "gemini-3.1-flash-image": 0.067, "google/gemini-2.5-flash-image": 0.039,
}
DEFAULT_PRICE = 0.05
NEGATIVE_OK = {"comfyui"}                         # providers whose API takes a negative prompt
TRANSPARENT_NATIVE = {"openai"}                   # providers that can return a transparent PNG themselves
JUDGE_COST = 0.003                                # a DeepInfra Qwen3-VL call with 4 thumbnails, roughly
DI_CHAT_MODEL = "Qwen/Qwen3-VL-235B-A22B-Instruct"   # https://docs.deepinfra.com/chat/vision.md ($0.20/$0.88 per M)
DI_CHAT_PRICE = (0.20, 0.88)
THRESHOLD = 7.0                                   # best score below this → one refinement round
REFINE_N = 2
ASPECTS = {"logo": "1:1", "typography": "2:3", "photo": "16:9", "illustration": "4:3", "ui": "16:10", "edit": ""}

RUBRIC = {   # criterion: weight (text_accuracy only counts when the brief has text to render)
    "adherence": 0.25, "text_accuracy": 0.20, "artifacts": 0.15, "composition": 0.15, "aesthetics": 0.15,
    "fitness": 0.10,
}
RUBRIC_TEXT = {
    "adherence": "does it show what the brief asks (subject, style, every requested element)?",
    "text_accuracy": "is every required text spelled exactly right, complete, legible, with no extra words?",
    "artifacts": "free of garbled or fake letters, warped shapes, extra fingers, smudges, watermarks? (10 = clean)",
    "composition": "clear focal point, balance, framing, sensible use of space and the aspect ratio",
    "aesthetics": "professional quality a designer would ship: colour harmony, lighting, finish",
    "fitness": "fit for the use: a logo reads at 32px and on a plain background (no mockup, no scene); a hero "
               "leaves room for a headline; a UI is crisp and readable",
}


class DesignError(ig.GenError):
    pass


# ---------------------------------------------------------------- kind, text and aspect from the brief

_KIND_WORDS = [
    ("logo", r"\b(logo|logotype|wordmark|logomark|monogram|emblem|favicon|app[- ]icon|icon|badge|brand ?mark)s?\b"),
    ("ui", r"\b(ui|user interface|mock-?up|wireframe|screen design|app screen|dashboard design|website design|"
           r"web ?page design|store screenshot|app store screenshot)s?\b"),
    ("typography", r"\b(poster|flyer|typograph\w*|lettering|quote card|menu|book cover|album cover|signage|"
                   r"infographic|invitation|with the (?:text|words)|that says|saying)\b"),
    ("illustration", r"\b(illustrat\w*|drawing|cartoon|vector art|flat art|isometric|watercolou?r|anime|manga|"
                     r"painting|sketch|artwork|mascot|sticker|comic|pixel art|concept art|clip ?art|doodle)\b"),
    ("photo", r"\b(photo\w*|realistic|product shot|headshot|portrait|cinematic|hero image|stock image)\b"),
]
_ASPECT_WORDS = [
    (r"\b(store screenshot|phone wallpaper|story|stories|reel|tiktok|vertical)\b", "9:16"),
    (r"\b(poster|flyer|pinterest|book cover|portrait orientation)\b", "2:3"),
    (r"\b(banner|header|twitter header|linkedin banner)\b", "3:1"),
    (r"\b(hero|landing|cover image|wallpaper|desktop|thumbnail|youtube|slide|og image|social card|widescreen)\b",
     "16:9"),
    (r"\b(logo|icon|favicon|avatar|profile picture|instagram|square|sticker|album cover)\b", "1:1"),
]


def detect_kind(brief: str, has_refs: bool = False) -> str:
    if has_refs:
        return "edit"
    low = brief.lower()
    for kind, pat in _KIND_WORDS:
        if re.search(pat, low):
            return kind
    return "photo"


def detect_text(brief: str) -> str:
    """The exact text the picture must show: a quoted string, else what it is 'called'/'named'."""
    m = re.search(r"[\"“']([^\"”']{1,60})[\"”']", brief)
    if m:
        return m.group(1).strip()
    m = re.search(r"\b(?:called|named|says|saying|reads|reading|text|wordmark|brand)\s+([A-Z0-9][\w&.\-]*(?:\s+[A-Z0-9][\w&.\-]*){0,3})",
                  brief)
    return m.group(1).strip().rstrip(".") if m else ""


def detect_aspect(brief: str, kind: str) -> str:
    low = brief.lower()
    for pat, aspect in _ASPECT_WORDS:
        if re.search(pat, low):
            return aspect
    return ASPECTS.get(kind, "1:1")


# ---------------------------------------------------------------- routing and the plan

def _routes(settings) -> dict:
    """ROUTES with [image_routes] from config over it: `logo = "model"` (any provider) or
    `[image_routes.deepinfra] logo = "model"` / `logo = ["a", "b"]`."""
    out = {p: {k: list(v) for k, v in kinds.items()} for p, kinds in ROUTES.items()}
    over = getattr(settings, "image_routes", None) or {}
    for key, value in over.items():
        if isinstance(value, dict) and key in out:
            for kind, models in value.items():
                if kind in KINDS and models:
                    out[key][kind] = [models] if isinstance(models, str) else [str(m) for m in models]
        elif key in KINDS and value:
            for p in out:
                if p != "comfyui":
                    out[p][key] = [value] if isinstance(value, str) else [str(m) for m in value]
    return out


def _route_setting(settings, name: str, default):
    over = getattr(settings, "image_routes", None) or {}
    try:
        return type(default)(over.get(name, default))
    except (TypeError, ValueError):
        return default


def price(model: str, provider: str) -> float:
    if provider == "comfyui":
        return 0.0
    return PRICES.get(model, DEFAULT_PRICE)


def plan(args: dict, settings=None, cwd: str = "") -> dict:
    """Everything decided before any money is spent: kind, provider, model, n, aspect, estimate. Never calls a model."""
    from .helpers import as_bool, as_bool_flag, HelperError

    brief = str(args.get("prompt") or args.get("brief") or "").strip()
    if not brief:
        raise DesignError("design needs a prompt: the brief in plain words (e.g. 'a logo for my app called Lumo')")
    refs = args.get("reference") or []
    refs = [refs] if isinstance(refs, str) else list(refs)
    kind = str(args.get("kind") or "").strip().lower() or detect_kind(brief, bool(refs))
    if kind not in KINDS:
        raise DesignError(f"kind must be one of {', '.join(KINDS)}")
    provider = ig.pick_provider(str(args.get("provider") or ""), settings)
    if kind == "edit" and not refs:
        raise DesignError("kind=edit needs the image to change in reference")
    # image_model in [settings] is generate's; design routes by kind ([image_routes] or `model` override it)
    model = str(args.get("model") or "") or _routes(settings)[provider].get(kind, [""])[0]
    n = max(1, min(int(args.get("n") or _route_setting(settings, "candidates", 4)), 6))
    text = str(args.get("text") or "").strip() or (detect_text(brief) if kind in ("logo", "typography", "ui") else "")
    aspect = str(args.get("aspect") or "")
    preset = args.get("preset")
    width, height = args.get("width"), args.get("height")
    if preset:
        from . import imagetools as it
        width, height = it.preset_size(preset)
    if not aspect and not (width and height):
        aspect = detect_aspect(brief, kind)
    try:
        refine = as_bool(args.get("refine"), default=True) and n > 1
    except HelperError:
        refine = n > 1
    transparent = kind == "logo" and str(args.get("background") or "transparent").lower() == "transparent"
    each = price(model, provider)
    remover = ""
    if transparent and provider not in TRANSPARENT_NATIVE:
        remover = "Bria/remove_background" if ig._key("deepinfra")[1] else "local"
    est = n * each + (REFINE_N * each if refine else 0) + (PRICES[remover] if remover in PRICES else 0)
    judged = n > 1
    if judged:
        est += JUDGE_COST * (2 if refine else 1)
    return {"brief": brief, "kind": kind, "provider": provider, "model": model, "n": n, "text": text,
            "aspect": aspect, "width": int(width) if width else None, "height": int(height) if height else None,
            "refine": refine, "raw": as_bool_flag(args.get("raw"), default=False), "transparent": transparent, "remover": remover,
            "refs": refs, "each": each, "estimate": round(est, 3), "judged": judged,
            "threshold": _route_setting(settings, "threshold", THRESHOLD)}


def plan_note(p: dict) -> str:
    """The approval line: what the whole run buys."""
    if p["provider"] == "comfyui":
        return ""
    parts = [f"AI image design (paid): {ig.NAMES.get(p['provider'], p['provider'])} · {p['kind']} · {p['model']}",
             f"{p['n']} candidate{'s' if p['n'] != 1 else ''} × ${p['each']:.3f}"]
    if p["judged"]:
        parts.append("vision judge picks the best")
    if p["refine"]:
        parts.append(f"+ up to {REFINE_N} refinement image(s) if the best scores under {p['threshold']:g}/10")
    if p["remover"] == "Bria/remove_background":
        parts.append("+ background removal $0.018")
    return " · ".join(parts) + f" · est. up to ${p['estimate']:.2f} in all"


# ---------------------------------------------------------------- the brain: text and vision model calls

class Brain:
    """Who writes prompts and judges pictures. `text`/`see` return the reply or raise; `name` says who answered."""
    def text(self, system: str, user: str, max_tokens: int = 900) -> str:
        raise NotImplementedError

    def see(self, system: str, user: str, images: list[bytes], max_tokens: int = 1200) -> str:
        raise NotImplementedError

    spent = 0.0
    used = ""


def _payload(data: bytes, side: int = 512) -> dict:
    """A small JPEG for a vision model: enough to judge, few tokens."""
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
        img = bg
    img = img.convert("RGB")
    img.thumbnail((side, side), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return {"media_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}


class DeepInfraBrain(Brain):
    """DeepInfra's OpenAI-compatible chat with a strong vision model: used by the calibration script and as a fallback
    when the user is on DeepInfra and no roster model answers."""
    def __init__(self, settings=None, model: str = DI_CHAT_MODEL):
        self.settings, self.model, self.spent, self.used = settings, model, 0.0, ""
        self.key = ig._key("deepinfra")[1]

    def _chat(self, system, content, max_tokens):
        if not self.key:
            raise DesignError("no DEEPINFRA_API_KEY")
        body = ig._post(self.settings, "DeepInfra chat", self.key, "https://api.deepinfra.com/v1/openai/chat/completions",
                        headers={"Authorization": f"Bearer {self.key}"},
                        json={"model": self.model, "max_tokens": max_tokens, "temperature": 0.4,
                              "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]})
        u = body.get("usage") or {}
        self.spent += (int(u.get("prompt_tokens") or 0) * DI_CHAT_PRICE[0]
                       + int(u.get("completion_tokens") or 0) * DI_CHAT_PRICE[1]) / 1e6
        self.used = f"DeepInfra {self.model}"
        return str((((body.get("choices") or [{}])[0].get("message") or {}).get("content")) or "")

    def text(self, system, user, max_tokens=900):
        return self._chat(system, user, max_tokens)

    def see(self, system, user, images, max_tokens=1200):
        content = [{"type": "text", "text": user}]
        for data in images:
            p = _payload(data)
            content.append({"type": "image_url", "image_url": {"url": f"data:{p['media_type']};base64,{p['data']}"}})
        return self._chat(system, content, max_tokens)


PROMPT_DEFAULT = ("glm-flash",)                   # [tool_models] image_prompt: a fast text model
JUDGE_DEFAULT = ("gemma4", "anthropic-sonnet")    # [tool_models] image_judge: a vision model (describe_image's defaults)


class SessionBrain(Brain):
    """The session's rosters: [tool_models] image_prompt / image_judge (lists of model profiles, first usable wins),
    then DeepInfra's vision model when its key is set, then the session's own model."""
    def __init__(self, session, settings=None):
        self.session, self.settings, self.spent, self.used = session, settings, 0.0, ""
        self.di = DeepInfraBrain(settings)

    def _profiles(self, key: str, default) -> list:
        from . import digest, planner
        rule = digest.rules(self.session.settings).get(key) or {}
        names = list(rule.get("models") or default)
        out = []
        for name in names:
            mc = planner._config_profile(self.session, name)
            if mc is None or (mc.api_key_env and not os.environ.get(mc.api_key_env) and mc.provider != "anthropic"):
                continue
            try:
                from . import availability
                if availability.unusable(mc):
                    continue
            except Exception:  # noqa: BLE001
                pass
            out.append(mc)
        return out

    def _run(self, key, default, system, user, max_tokens, images=None):
        from . import planner, vision
        mcs = self._profiles(key, default)
        main = getattr(self.session, "model_config", None)
        failures = []
        for mc in mcs:
            try:
                text, _u = planner.complete(self.session, mc, system, user, max_tokens=max_tokens + 2000, budget=180,
                                            images=[_payload(d) for d in images] if images else None)
                if text.strip():
                    self.used = mc.name
                    return text
            except Exception as exc:  # noqa: BLE001 - the next one
                failures.append(f"{mc.name}: {str(exc)[:80] or type(exc).__name__}")
        if self.di.key:
            try:
                text = self.di.see(system, user, images, max_tokens) if images else self.di.text(system, user, max_tokens)
                self.spent += self.di.spent
                self.di.spent = 0.0
                self.used = self.di.used
                return text
            except ig.GenError as exc:
                failures.append(str(exc)[:80])
        if main is not None and (not images or vision.sees_images(main)):
            text, _u = planner.complete(self.session, main, system, user, max_tokens=max_tokens + 2000, budget=240,
                                        images=[_payload(d) for d in images] if images else None)
            self.used = main.name
            return text
        raise DesignError("no model could " + ("judge the images" if images else "write the prompt")
                          + (": " + "; ".join(failures) if failures else ""))

    def text(self, system, user, max_tokens=900):
        return self._run("image_prompt", PROMPT_DEFAULT, system, user, max_tokens)

    def see(self, system, user, images, max_tokens=1200):
        return self._run("image_judge", JUDGE_DEFAULT, system, user, max_tokens, images)


def _json(text: str):
    from .planner import _json_from
    try:
        return _json_from(text or "")
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 2. prompt writing

RECIPES = {  # kind: (variant A, variant B) — the no-model fallback, and the style the writer is asked for
    "logo": ("Professional minimalist vector logo for {subject}.{text} Flat design, one bold simple symbol built from "
             "clean geometric shapes, 2-3 colour palette, crisp edges, perfectly centred on a plain white background "
             "with generous padding, high contrast, readable at 32 pixels. Flat 2D graphic, no mockup, no shadows.",
             "Modern flat logo for {subject}.{text} Clever negative-space symbol paired with a clean sans-serif "
             "wordmark, balanced lockup, limited harmonious colour palette, vector style, solid plain white "
             "background, centred, no texture, no scene, no 3D."),
    "typography": ("Professional graphic design poster: {subject}.{text} Bold clean typography with a clear hierarchy, "
                   "every word legible and correctly spelled, balanced grid layout, limited colour palette, "
                   "print-ready, crisp vector finish.",
                   "Striking editorial poster design: {subject}.{text} Large expressive headline type, strong "
                   "contrast, generous whitespace, one supporting visual, Swiss-style layout, sharp and legible."),
    "photo": ("{subject}. Professional photograph, full-frame camera, 50mm lens, soft natural key light with a gentle "
              "rim light, shallow depth of field, true-to-life colour, high detail, sharp focus on the subject, "
              "clean uncluttered background, editorial quality.",
              "{subject}. High-end commercial photo, studio softbox lighting, subtle reflections, rich contrast, "
              "carefully styled set, rule-of-thirds composition, crisp detail, magazine quality."),
    "illustration": ("{subject}. Polished flat vector illustration, clean confident shapes, cohesive harmonious "
                     "colour palette, subtle grain texture, balanced composition, modern editorial style.",
                     "{subject}. Charming contemporary digital illustration, soft gradients and simple shapes, "
                     "limited warm palette, clear focal point, friendly and professional."),
    "ui": ("{subject}.{text} High-fidelity UI design, clean modern interface seen flat and straight on, consistent "
           "8px spacing, crisp readable labels with realistic content, clear hierarchy, light theme, professional "
           "product design, no device frame.",
           "{subject}.{text} Polished app interface design, dark theme, accent colour used sparingly, card layout, "
           "sharp typography, realistic data, flat screenshot style, no device photo."),
    "edit": ("{subject}. Keep everything else in the image unchanged.", "{subject}. Change only what is asked; keep "
             "the rest identical, same lighting and style."),
}
NEGATIVES = {
    "logo": "photo, realistic, 3d render, mockup, scene, busy background, misspelled text, extra text, watermark, blurry",
    "typography": "misspelled text, gibberish letters, extra words, watermark, blurry, cluttered",
    "photo": "blurry, low quality, oversaturated, cartoon, distorted hands, extra fingers, watermark, text",
    "illustration": "photo, blurry, messy lines, watermark, text artifacts, deformed",
    "ui": "device photo, perspective, blurry text, gibberish text, lorem ipsum, watermark",
    "edit": "",
}

WRITER = ("You are an art director who writes prompts for state-of-the-art image models (FLUX 2, Seedream, Qwen-Image, "
          "gpt-image). Turn the brief into two strong, different prompt variants. Each prompt is 50-110 words of "
          "plain descriptive sentences covering: subject, style or medium, composition and framing, lighting, colour "
          "palette, mood, background. For any text that must appear, put the exact text in double quotes and say it "
          "must be spelled exactly. For logos and icons: flat vector style, a simple bold symbol, plain solid "
          "background, centred, no mockup, no photo, no 3D scene. Never invent brand names or text the brief did not "
          "ask for. Reply with JSON only: {\"prompt\": \"...\", \"variant\": \"...\", \"negative\": \"short comma "
          "list of things to avoid\", \"text\": \"exact text to render or empty\", \"aspect\": \"one of 1:1 4:3 3:2 "
          "16:9 2:3 3:4 9:16 3:1\"}")


_ASKING = re.compile(r"^\s*(?:please\s+)?(?:(?:make|create|design|draw|generate|render|give)\s+(?:me\s+|us\s+)?)?"
                     r"(?:an?\s+|the\s+|some\s+)?(?:new\s+)?(?:(?:flat|simple|modern|minimal|minimalist|cool|nice|"
                     r"good)\s+)*(?:logo|icon|app icon|illustration|photo|photograph|picture|image|poster|banner|"
                     r"hero image|mock-?up|drawing)s?\s+(?:for|of|showing|with)\s+", re.I)


def _subject(brief: str) -> str:
    """'a logo for my photo app called Lumo' → 'my photo app called Lumo' (the recipe says what it is)."""
    s = _ASKING.sub("", brief.strip(), count=1).rstrip(". ")
    return s or brief.strip().rstrip(". ")


def _recipe(kind: str, subject: str, text: str, which: int) -> str:
    t = f' The text reads exactly "{text}", spelled correctly, in a clean modern typeface.' if text else ""
    body = _subject(subject)
    recipe = RECIPES[kind][which]
    if recipe.startswith("{subject}"):
        body = body[:1].upper() + body[1:]
    return recipe.format(subject=body, text=t)


def write_prompts(p: dict, brain: Brain | None, critique: str = "") -> dict:
    """{prompts: [a, b], negative, text, aspect, by} — from the brain, else the recipe."""
    brief, kind, text = p["brief"], p["kind"], p["text"]
    if p["raw"] and not critique:
        return {"prompts": [brief, brief], "negative": "", "text": text, "aspect": "", "by": "your prompt (raw)"}
    if brain is not None:
        ask = (f"Brief: {brief}\nKind of image: {kind}\nUse: {p['aspect'] or 'as given'} aspect\n"
               + (f"Exact text to render: \"{text}\"\n" if text else "")
               + (f"Recipe to build on: {_recipe(kind, '<subject>', text, 0)}\n")
               + (f"\nThe last round scored low. Judge's critique to fix: {critique}\nPrevious prompt: "
                  f"{p.get('last_prompt', '')}\n" if critique else ""))
        try:
            got = _json(brain.text(WRITER, ask))
            if isinstance(got, dict) and str(got.get("prompt") or "").strip():
                a = str(got["prompt"]).strip()
                b = str(got.get("variant") or "").strip() or a
                return {"prompts": [a, b], "negative": str(got.get("negative") or NEGATIVES[kind]),
                        "text": str(got.get("text") or text).strip(), "aspect": str(got.get("aspect") or ""),
                        "by": brain.used or "a text model"}
        except Exception:  # noqa: BLE001 - the recipe below never fails
            pass
    a, b = _recipe(kind, brief, text, 0), _recipe(kind, brief, text, 1)
    if critique:
        a, b = f"{a} Fix: {critique}", f"{b} Fix: {critique}"
    if p["raw"]:
        a = b = f"{brief} Fix: {critique}"
    return {"prompts": [a, b], "negative": NEGATIVES[kind], "text": text, "aspect": "", "by": "built-in recipe"}


# ---------------------------------------------------------------- 3. generating candidates

def _size(aspect: str, w, h) -> tuple:
    if w and h:
        return (int(w), int(h), int(w) / int(h))
    r = ig._ratio(aspect) or 1.0
    pw, ph = ig._px(r, 1.0, 64)
    if max(pw, ph) > 1440:                            # FLUX 2 takes sides up to 1440
        k = 1440 / max(pw, ph)
        pw, ph = max(64, int(pw * k) // 64 * 64), max(64, int(ph * k) // 64 * 64)
    return (pw, ph, r)


def render(provider: str, model: str, prompt: str, negative: str, want: tuple, settings, refs=(), n: int = 1,
           transparent: bool = False, quality: str = "") -> list[bytes]:
    """One provider call → image bytes (no files written)."""
    req = {"prompt": prompt, "n": n, "model": model, "quality": quality, "fmt": "png", "refs": list(refs),
           "want": want, "negative": negative if provider in NEGATIVE_OK else "", "transparent": transparent}
    images, _notes = ig.PROVIDERS[provider](req, settings)
    return [data for data, _mime in images]


def _many(p: dict, jobs: list[tuple[str, str]], settings, refs) -> list[dict]:
    """Run each (prompt, negative) as one n=1 request, in parallel. Failures are kept as notes, not raised."""
    want = _size(p["aspect"], p["width"], p["height"])
    native = p["transparent"] and p["provider"] in TRANSPARENT_NATIVE

    def one(job):
        prompt, negative = job
        try:
            got = render(p["provider"], p["model"], prompt, negative, want, settings, refs, 1, native)
            return {"prompt": prompt, "data": got[0]} if got else {"prompt": prompt, "error": "no image"}
        except ig.GenError as exc:
            return {"prompt": prompt, "error": str(exc)}
    workers = 1 if p["provider"] == "comfyui" else min(6, len(jobs))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(one, jobs))


# ---------------------------------------------------------------- 4. judging

JUDGE = ("You are a strict art director judging AI-generated candidates for a client brief. Score every candidate 0-10 "
         "on each criterion:\n" + "\n".join(f"- {k}: {v}" for k, v in RUBRIC_TEXT.items())
         + "\nBe harsh about garbled or misspelled text and visual artifacts: one wrong letter means text_accuracy <= 3. "
         "Reply with JSON only: {\"candidates\": [{\"id\": 1, \"adherence\": 0, \"text_accuracy\": 0, \"artifacts\": 0, "
         "\"composition\": 0, \"aesthetics\": 0, \"fitness\": 0, \"critique\": \"one sentence: the main thing to "
         "fix\"}], \"best\": 1}")


def score_of(c: dict, has_text: bool) -> float:
    weights = {k: w for k, w in RUBRIC.items() if has_text or k != "text_accuracy"}
    total = sum(weights.values())
    s = 0.0
    for k, w in weights.items():
        try:
            v = float(c.get(k, 0))
        except (TypeError, ValueError):
            v = 0.0
        s += max(0.0, min(10.0, v)) * w
    return round(s / total, 2)


def judge(p: dict, cands: list[dict], brain: Brain | None, text: str) -> str:
    """Fills each good candidate's `score`, `scores` and `critique`. Returns who judged ('' when nobody could)."""
    good = [c for c in cands if c.get("data")]
    if brain is None or len(good) < 2:
        return ""
    ask = (f"Brief: {p['brief']}\nKind: {p['kind']}\n"
           + (f"Required text, exactly: \"{text}\"\n" if text else "Required text: none (any text is a flaw)\n")
           + f"There are {len(good)} candidates, attached in order as ids 1-{len(good)}.")
    try:
        got = _json(brain.see(JUDGE, ask, [c["data"] for c in good]))
    except Exception:  # noqa: BLE001 - unjudged is better than failing the run
        return ""
    rows = (got or {}).get("candidates") if isinstance(got, dict) else None
    if not isinstance(rows, list):
        return ""
    by_id = {}
    for i, row in enumerate(rows):
        if isinstance(row, dict):
            try:
                by_id[int(row.get("id", i + 1))] = row
            except (TypeError, ValueError):
                by_id[i + 1] = row
    for i, c in enumerate(good, 1):
        row = by_id.get(i)
        if row:
            c["scores"] = {k: row.get(k) for k in RUBRIC}
            c["score"] = score_of(row, bool(text))
            c["critique"] = str(row.get("critique") or "")[:240]
    return brain.used or "a vision model"


# ---------------------------------------------------------------- 5. finishing

def remove_background(data: bytes, p: dict, settings) -> tuple[bytes, str]:
    """A transparent PNG of a logo: Bria on DeepInfra (when that key is set), else rembg, else a flood fill from the
    corners (fine for the plain backgrounds the logo prompt asks for)."""
    if p.get("remover") == "Bria/remove_background":
        try:
            _env, key = ig._key("deepinfra")
            body = ig._post(settings, "DeepInfra", key, f"{ig.DEFAULTS['deepinfra']['url']}/images/edits",
                            headers={"Authorization": f"Bearer {key}"},
                            files=[("image", ("logo.png", data, "image/png"))],
                            data={"model": "Bria/remove_background", "prompt": "remove the background",
                                  "response_format": "b64_json"})
            item = (body.get("data") or [{}])[0]
            if item.get("b64_json"):
                return ig._b64(item["b64_json"]), "Bria remove_background"
        except ig.GenError:
            pass
    try:
        from rembg import remove  # type: ignore[import-not-found]
        return remove(data), "rembg"
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        pass
    return flood_transparent(data), "local flood fill"


def flood_transparent(data: bytes, tolerance: int = 40) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.open(io.BytesIO(data)).convert("RGBA")
    w, h = img.size
    for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        if img.getpixel(xy)[3] == 0:
            continue
        ImageDraw.floodfill(img, xy, (0, 0, 0, 0), thresh=tolerance)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def vectorize(png: Path, out: Path) -> str:
    """An SVG via vtracer when installed ('' when not)."""
    try:
        import vtracer  # type: ignore[import-not-found]
    except ImportError:
        return ""
    try:
        vtracer.convert_image_to_svg_py(str(png), str(out), colormode="color", mode="spline", filter_speckle=4)
    except TypeError:
        vtracer.convert_image_to_svg_py(str(png), str(out))
    except Exception:  # noqa: BLE001
        return ""
    return str(out) if out.is_file() else ""


def contact_sheet(cands: list[dict], title: str, out: Path, winner: int | None, cell: int = 384) -> Path:
    """All candidates side by side, each labelled with its score; the winner framed."""
    from PIL import Image, ImageDraw
    from . import imagetools as it
    shown = [c for c in cands if c.get("data") or c.get("error")]
    cols = min(len(shown), 4) or 1
    rows = math.ceil(len(shown) / cols) or 1
    pad, label_h, head_h = 16, 64, 56
    W = cols * cell + (cols + 1) * pad
    H = head_h + rows * (cell + label_h) + (rows + 1) * pad
    sheet = Image.new("RGB", (W, H), (246, 246, 244))
    d = ImageDraw.Draw(sheet)
    d.text((pad, 14), title[:110], font=it._font(20), fill=(30, 30, 30))
    small, big = it._font(15), it._font(19)
    for k, c in enumerate(shown):
        r, col = divmod(k, cols)
        x = pad + col * (cell + pad)
        y = head_h + pad + r * (cell + label_h + pad)
        d.rectangle([x, y, x + cell, y + cell], fill=(255, 255, 255))
        if c.get("data"):
            im = Image.open(io.BytesIO(c["data"])).convert("RGBA")
            im.thumbnail((cell, cell), Image.LANCZOS)
            checker = Image.new("RGBA", im.size, (255, 255, 255, 255))
            checker.alpha_composite(im)
            sheet.paste(checker.convert("RGB"), (x + (cell - im.width) // 2, y + (cell - im.height) // 2))
        else:
            d.text((x + 12, y + cell // 2), "failed: " + str(c.get("error", ""))[:40], font=small, fill=(180, 40, 40))
        win = winner is not None and c.get("index") == winner
        if win:
            d.rectangle([x - 4, y - 4, x + cell + 4, y + cell + 4], outline=(16, 150, 72), width=5)
        score = f"{c['score']:.1f}/10" if c.get("score") is not None else "not scored"
        label = f"#{c.get('index', k + 1)}  {score}" + ("   ★ winner" if win else "") + \
                (f"   (refined)" if c.get("round") == 2 else "")
        d.text((x, y + cell + 8), label, font=big, fill=(16, 120, 60) if win else (40, 40, 40))
        sub = c.get("label") or c.get("critique")
        if sub:
            d.text((x, y + cell + 34), str(sub)[:cell // 8], font=small, fill=(90, 90, 90))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, "PNG", optimize=True)
    return out


# ---------------------------------------------------------------- the op

def _slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    stop = {"a", "an", "the", "for", "my", "of", "to", "and", "with", "called", "named", "make", "me", "please",
            "create", "design", "i", "need", "want", "some", "our", "app"}
    words = [w for w in words if w not in stop][:5]
    return "-".join(words)[:40] or "design"


def design(args: dict, cwd: str, settings=None, session=None, brain: Brain | None = None) -> tuple[str, list]:
    from . import imagetools as it
    started = time.monotonic()
    p = plan(args, settings, cwd)
    if brain is None:
        brain = SessionBrain(session, settings) if session is not None else (
            DeepInfraBrain(settings) if ig._key("deepinfra")[1] else None)
    refs = []
    for r in p["refs"][:4]:
        path = it._resolve(r, cwd)
        if not path.is_file():
            raise DesignError(f"no such reference image: {path}")
        ext = path.suffix.lower().lstrip(".")
        refs.append((path, path.read_bytes(), "image/" + ("jpeg" if ext in ("jpg", "jpeg") else ext or "png")))
    written = write_prompts(p, brain)
    text = written["text"] or p["text"]
    if written["aspect"] and not args.get("aspect") and not (p["width"] and p["height"]) \
            and p["aspect"] == ASPECTS.get(p["kind"]) and ig._ratio(written["aspect"]) and p["kind"] != "logo":
        p["aspect"] = written["aspect"]                   # the writer may pick the shape when the brief didn't
    jobs = [(written["prompts"][i % 2], written["negative"]) for i in range(p["n"])]
    cands = _many(p, jobs, settings, refs)
    for i, c in enumerate(cands, 1):
        c["index"], c["round"] = i, 1
    if not any(c.get("data") for c in cands):
        raise DesignError("no candidate was made: " + (cands[0].get("error") or "the provider sent no image"))
    judged_by = judge(p, cands, brain, text) if p["judged"] else ""
    best = _best(cands)
    refined = ""
    if judged_by and p["refine"] and (best.get("score") or 0) < p["threshold"]:
        critique = best.get("critique") or "sharper, cleaner and closer to the brief"
        p["last_prompt"] = best["prompt"]
        again = write_prompts(p, brain, critique)
        more = _many(p, [(again["prompts"][i % 2], again["negative"]) for i in range(REFINE_N)], settings, refs)
        for i, c in enumerate(more, len(cands) + 1):
            c["index"], c["round"] = i, 2
        pool = [best] + [c for c in more if c.get("data")]
        if len(pool) > 1:
            prior = dict(best)
            judge(p, pool, brain, text)               # rescored side by side with the round-1 winner
            if best.get("score") is None:
                best.update({k: prior.get(k) for k in ("score", "scores", "critique")})
        cands += more
        refined = f"refined once (best was {(best.get('score') or 0):.1f} < {p['threshold']:g}: {critique[:100]})"
        best = _best(cands)
    # files: winner, candidates, sheet, finishing
    base = it._resolve(args["out"], cwd) if args.get("out") else Path(cwd) / f"{_slug(_subject(p['brief']))}-{p['kind']}.png"
    if base.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        base = base.with_suffix(".png")
    folder = base.with_name(f"{base.stem}-candidates")
    folder.mkdir(parents=True, exist_ok=True)
    for c in cands:
        if c.get("data"):
            c["path"] = folder / f"candidate-{c['index']}.png"
            _write_png(c["data"], c["path"])
    winner = base
    _write_png(best["data"], winner, keep=base.suffix.lower())
    outputs = [winner]
    extra = []
    if p["transparent"]:
        clear, how = remove_background(best["data"], p, settings) if p["provider"] not in TRANSPARENT_NATIVE \
            else (best["data"], "the model")
        tp = winner.with_name(f"{winner.stem}-transparent.png")
        _write_png(clear, tp)
        outputs.append(tp)
        extra.append(f"transparent: {tp} ({how})")
        svg = vectorize(tp, winner.with_suffix(".svg")) if args.get("svg", True) is not False else ""
        if svg:
            outputs.append(Path(svg))
            extra.append(f"svg: {svg} (vtracer)")
        elif args.get("svg"):
            extra.append("svg: skipped — pip install vtracer to get one")
    if args.get("set"):
        icon_text, icon_out = it.icons({"path": str(outputs[1] if p["transparent"] else winner), "set": args["set"]}, cwd)
        extra.append(icon_text)
        outputs += icon_out[:1]
    sheet = contact_sheet(cands, f"{p['kind']} · {p['model'] or p['provider']} · {p['brief']}",
                          base.with_name(f"{base.stem}-sheet.png"), best.get("index"))
    outputs.append(sheet)
    report = {"brief": p["brief"], "kind": p["kind"], "provider": p["provider"], "model": p["model"],
              "prompt_by": written["by"], "judge": judged_by, "winner": best.get("index"),
              "candidates": [{k: (str(v) if isinstance(v, Path) else v) for k, v in c.items() if k != "data"}
                             for c in cands]}
    (folder / "scores.json").write_text(json.dumps(report, indent=1))
    made = sum(1 for c in cands if c.get("data"))
    spent = made * p["each"] + getattr(brain, "spent", 0.0) if brain is not None else made * p["each"]
    score = f"{best['score']:.1f}/10" if best.get("score") is not None else "not scored (no vision model answered)"
    lines = [f"★ design: {winner}  — winner #{best.get('index')} of {made}, score {score}",
             f"  kind {p['kind']} · {ig.NAMES.get(p['provider'], p['provider'])} {p['model']} · prompt by {written['by']}"
             + (f" · judged by {judged_by}" if judged_by else "") + f" · ~${spent:.2f} · {time.monotonic() - started:.0f}s"]
    if best.get("critique"):
        lines.append(f"  judge: {best['critique']}")
    if refined:
        lines.append(f"  {refined}")
    lines += [f"  {e}" for e in extra]
    lines.append(f"  all candidates with scores: {sheet} (files in {folder})")
    fails = [c["error"] for c in cands if c.get("error")]
    if fails:
        lines.append(f"  {len(fails)} candidate(s) failed: {fails[0][:160]}")
    lines.append(f"  prompt: {best['prompt'][:400]}")
    lines.append("  next: show the user; to adjust, call design again with the change in the brief "
                 "(or raw=true with an exact prompt)")
    return "\n".join(lines), outputs


def _best(cands: list[dict]) -> dict:
    good = [c for c in cands if c.get("data")]
    scored = [c for c in good if c.get("score") is not None]
    return max(scored, key=lambda c: c["score"]) if scored else good[0]


def _write_png(data: bytes, path: Path, keep: str = ".png") -> None:
    from PIL import Image
    from . import imagetools as it
    img = Image.open(io.BytesIO(data))
    img.load()
    path.parent.mkdir(parents=True, exist_ok=True)
    if keep in (".jpg", ".jpeg") and img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGB")
    it._save(img, path)


def costly(args: dict, settings=None) -> str:
    try:
        return plan_note(plan(args, settings))
    except ig.GenError:
        return ""
    except Exception:  # noqa: BLE001 - when in doubt, ask
        return "AI image design (paid): several images and a vision judge"
