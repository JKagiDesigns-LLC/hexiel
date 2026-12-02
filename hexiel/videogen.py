"""op=generate for the `video` tool: a short AI-made clip from a text prompt (and optionally a first-frame image),
made by a cloud provider. Every call costs money, so the tool marks it as costly and hexiel asks the user first,
even in auto mode (see ToolDef.costly / Session._screen). The text answer always names the provider, model,
length and resolution, and the estimated price.

Providers, as checked against their documentation on 2026-12-01 (all defaults and prices live in MODELS below):

  gemini     Google's video model through the Gemini API with GEMINI_API_KEY or GOOGLE_API_KEY. The Veo models were
             shut down there on 2026-10-22; Google's replacement is Gemini Omni Flash (`gemini-omni-1.2-flash`), called
             with POST /v1beta/interactions and response_format {type: video, ...}. It answers synchronously with the
             MP4 inline (or a files/ URI that is polled until ACTIVE and then downloaded).
             https://aistudio.google.com/docs/omni.md  https://aistudio.google.com/docs/deprecations.md
  deepinfra  DeepInfra's native inference API with DEEPINFRA_API_KEY: POST /v1/inference/<model>, synchronous; the
             answer holds `video_url` (or `videos`) as a data: URL, an https URL or a path on api.deepinfra.com.
             Hosts LTX, Wan, Pixverse, Seedance and Google Veo 3.1. https://docs.deepinfra.com/apis/text-to-video.md
  sora       OpenAI shut down Sora 2 and the /v1/videos API on 2026-09-24 with no replacement; asking for it explains
             that. https://developers.openai.com/api/docs/guides/video-generation

Cloud voices for op=create's voice-over live here too (cloud_speech): OpenAI /v1/audio/speech and DeepInfra's
OpenAI-compatible /v1/openai/audio/speech (Kokoro). Keys come from the environment or `hexiel auth` and are never
echoed in any message."""

from __future__ import annotations

import base64
import mimetypes
import re
import time
from pathlib import Path

import httpx

from .videotools import TIMEOUT, VideoError

KEY_ENVS = {"gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "deepinfra": ("DEEPINFRA_API_KEY",),
            "openai": ("OPENAI_API_KEY",)}
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEEPINFRA_BASE = "https://api.deepinfra.com"

# ---- every model default, limit and price in one place. price = dollars per second of output, by resolution.
MODELS: dict[str, dict] = {
    "gemini": {"default": "gemini-omni-1.2-flash", "models": {
        "gemini-omni-1.2-flash": {"kind": "omni", "seconds": list(range(3, 16)), "default_seconds": 8,
                                  "aspects": ["16:9", "9:16"],
                                  "price": {"360p": 0.023, "720p": 0.07, "1080p": 0.104, "4k": 0.209},
                                  "image": True, "good_for": "Google's current video model, native audio, 3–15 s"},
    }},
    "deepinfra": {"default": "Lightricks/LTX-2.3-Fast", "models": {
        "Lightricks/LTX-2.3-Fast": {"kind": "ltx", "seconds": [6, 8, 10, 12, 14, 16, 18, 20], "default_seconds": 6,
                                    "aspects": ["16:9", "9:16"],
                                    "price": {"720p": 0.03, "1080p": 0.06, "1440p": 0.12, "4k": 0.24},
                                    "image": True, "good_for": "cheap, fast, with sound; image-to-video"},
        "Lightricks/LTX-2.3-Pro": {"kind": "ltx", "seconds": [6, 8, 10], "default_seconds": 6,
                                   "aspects": ["16:9", "9:16"],
                                   "price": {"720p": 0.04, "1080p": 0.08, "1440p": 0.16, "4k": 0.32},
                                   "image": True, "good_for": "higher-quality LTX"},
        "Wan-AI/Wan3.0-Video": {"kind": "wan3", "seconds": list(range(2, 31)), "default_seconds": 5,
                                "aspects": ["16:9", "9:16", "1:1", "4:3", "3:4"],
                                "price": {"480p": 0.05, "720p": 0.10, "1080p": 0.20},
                                "image": True, "good_for": "long shots up to 30 s, audio, first-frame"},
        "Wan-AI/Wan2.2-T2V-A14B": {"kind": "wan22", "seconds": [5], "default_seconds": 5, "aspects": ["16:9", "9:16"],
                                   "price": {"720p": 0.033}, "image": False, "good_for": "open model, text only, silent"},
        "google/veo-3.1-fast": {"kind": "veo", "seconds": [8], "default_seconds": 8, "aspects": ["16:9", "9:16"],
                                "price": {"720p": 0.15, "1080p": 0.15}, "image": True,
                                "good_for": "Google Veo 3.1 (fast), realistic, with audio"},
        "google/veo-3.1": {"kind": "veo", "seconds": [8], "default_seconds": 8, "aspects": ["16:9", "9:16"],
                           "price": {"720p": 0.40, "1080p": 0.40}, "image": True,
                           "good_for": "Google Veo 3.1, best realism, with audio"},
    }},
}
PROVIDER_ORDER = ("deepinfra", "gemini")          # "auto": the first one with a key
ALIASES = {"google": "gemini", "veo": "gemini", "omni": "gemini", "openai": "sora"}
SORA_GONE = ("OpenAI shut down Sora and its /v1/videos API on 2026-09-24 (no replacement) — use provider "
             "gemini or deepinfra (DeepInfra also hosts Google Veo 3.1: model google/veo-3.1-fast)")

# ---- cloud voices (op=create voice-over). OpenAI's /v1/audio/speech models are scheduled to shut down 2027-01-06.
TTS = {"openai": {"url": "https://api.openai.com/v1/audio/speech", "model": "gpt-4o-mini-tts", "voice": "marin"},
       "deepinfra": {"url": f"{DEEPINFRA_BASE}/v1/openai/audio/speech", "model": "hexgrad/Kokoro-82M",
                     "voice": "af_bella"}}

_transport = None            # tests swap in an httpx.MockTransport: no request ever leaves the machine there


def _client(timeout: float) -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=30.0), transport=_transport, follow_redirects=True)


def _key(provider: str) -> str:
    from .videomake import _key as find
    return find(*KEY_ENVS[provider])


def _setting(name: str) -> str:
    from .videomake import _setting as get
    return get(name, "")


def _fail(provider: str, resp: httpx.Response) -> VideoError:
    try:
        body = resp.json()
        msg = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("error")
        msg = msg or body.get("detail") or body.get("message") or ""
        if isinstance(msg, (dict, list)):
            msg = str(msg)
    except ValueError:
        msg = resp.text
    msg = " ".join(str(msg).split())[:300]
    if resp.status_code in (401, 403):
        return VideoError(f"{provider} rejected the API key ({resp.status_code}){': ' + msg if msg else ''}")
    if resp.status_code == 402:
        return VideoError(f"{provider} says the account has no credit left (402){': ' + msg if msg else ''}")
    return VideoError(f"{provider} answered {resp.status_code}{': ' + msg if msg else ''}")


# ---------------------------------------------------------------- planning (validation + price, no network)

def _norm_res(value: str) -> str:
    v = str(value or "").lower().replace(" ", "")
    return {"2160p": "4k", "uhd": "4k", "fhd": "1080p", "hd": "720p", "sd": "480p"}.get(v, v)


def _norm_aspect(value: str) -> str:
    v = str(value or "16:9").lower()
    return {"landscape": "16:9", "wide": "16:9", "portrait": "9:16", "reel": "9:16", "short": "9:16",
            "story": "9:16", "vertical": "9:16", "square": "1:1"}.get(v, v)


def plan(args: dict, cwd: str) -> dict:
    """Everything a generate call would do and cost, checked up front. Raises VideoError with a fix."""
    provider = str(args.get("provider") or _setting("video_provider") or "auto").lower()
    provider = ALIASES.get(provider, provider)
    model = str(args.get("model") or "")
    if provider == "sora" or model.startswith("sora"):
        raise VideoError(SORA_GONE)
    if provider == "auto":
        # a model name decides the provider; otherwise the configured model, else the first provider with a key
        owner = next((p for p, spec in MODELS.items() if model in spec["models"]), None) if model else None
        if not owner and not model and _setting("video_model"):
            model = _setting("video_model")
            owner = next((p for p, spec in MODELS.items() if model in spec["models"]), None)
        provider = owner or next((p for p in PROVIDER_ORDER if _key(p)), "")
        if not provider:
            raise VideoError("no video provider key found — set DEEPINFRA_API_KEY or GEMINI_API_KEY "
                             "(`hexiel auth set DEEPINFRA_API_KEY`). op=generate with no prompt lists models and prices")
    if provider not in MODELS:
        raise VideoError(f"provider must be {', '.join(MODELS)} (or auto)")
    spec = MODELS[provider]
    model = model or (_setting("video_model") if _setting("video_model") in spec["models"] else "") or spec["default"]
    info = spec["models"].get(model)
    if info is None:
        if provider == "deepinfra" and "/" in model:
            raise VideoError(f"hexiel does not know the inputs of DeepInfra model {model} — pick one of: "
                             f"{', '.join(spec['models'])}")
        raise VideoError(f"{provider} has no model {model!r} — use one of {', '.join(spec['models'])}")
    if not _key(provider):
        raise VideoError(f"{provider} needs {KEY_ENVS[provider][0]} — `hexiel auth set {KEY_ENVS[provider][0]}`")
    prompt = " ".join(str(args.get("prompt") or "").split())
    if not prompt:
        raise VideoError("prompt is required — describe the shot: subject, action, camera, light, sound")
    notes = []
    secs = args.get("seconds")
    if secs is None or secs == "":
        seconds = info["default_seconds"]
    else:
        try:
            want = float(secs)
        except (TypeError, ValueError):
            raise VideoError(f"seconds must be a number, not {secs!r}") from None
        allowed = info["seconds"]
        seconds = next((s for s in allowed if s >= want), allowed[-1])
        if seconds != want:
            notes.append(f"{model} makes {', '.join(map(str, allowed)) if len(allowed) < 6 else f'{allowed[0]}–{allowed[-1]}'} s "
                         f"clips: using {seconds} s")
    aspect = _norm_aspect(args.get("aspect"))
    if aspect not in info["aspects"]:
        raise VideoError(f"{model} makes {' or '.join(info['aspects'])} video, not {aspect}")
    res = _norm_res(args.get("resolution") or ("720p" if "720p" in info["price"] else next(iter(info["price"]))))
    if res not in info["price"]:
        raise VideoError(f"{model} resolution must be {', '.join(info['price'])}")
    image = None
    if args.get("image"):
        if not info["image"]:
            raise VideoError(f"{model} takes no image — pick one of "
                             f"{', '.join(m for p in MODELS.values() for m, i in p['models'].items() if i['image'])}")
        from .videomake import _path
        image = _path(args["image"], cwd, "image")
        if image.stat().st_size > 7 * 1024 * 1024:
            raise VideoError("image is over 7 MB — shrink it first (image tool, op=convert max_kb)")
    cost = round(info["price"][res] * seconds, 2)
    return {"provider": provider, "model": model, "info": info, "prompt": prompt, "seconds": seconds,
            "aspect": aspect, "resolution": res, "image": image, "cost": cost, "notes": notes}


def summary(p: dict) -> str:
    return (f"{p['provider']} {p['model']}, {p['seconds']} s, {p['resolution']} {p['aspect']}"
            f"{', from ' + p['image'].name if p['image'] else ''}, ≈ ${p['cost']:.2f}")


def costly(args: dict, cwd: str) -> str:
    """'' unless this call spends money; then what it would buy, for the approval prompt. Never raises."""
    if str(args.get("op") or "").lower() != "generate" or not args.get("prompt"):
        return ""
    try:
        return "AI video generation (paid): " + summary(plan(args, cwd))
    except VideoError:
        return ""                              # the call fails its own checks without spending anything
    except Exception:  # noqa: BLE001 - when in doubt, ask
        return "AI video generation (paid)"


def models_help() -> str:
    lines = ["video op=generate — an AI clip from `prompt` (+ optional first-frame `image`). Costs money; hexiel asks "
             "first. Args: prompt, seconds, aspect 16:9|9:16 (some 1:1), resolution, provider, model, image, out.",
             "provider auto picks the first with a key (" + " > ".join(PROVIDER_ORDER) + "); [settings] video_provider / "
             "video_model in config.toml change the default. Sora is gone (OpenAI shut it down 2026-09-24)."]
    for prov, spec in MODELS.items():
        key = "key set" if _key(prov) else f"needs {KEY_ENVS[prov][0]}"
        lines.append(f"{prov} ({key}), default {spec['default']}:")
        for name, i in spec["models"].items():
            secs = i["seconds"]
            span = f"{secs[0]}–{secs[-1]} s" if len(secs) > 3 else "/".join(map(str, secs)) + " s"
            price = ", ".join(f"{r} ${v:g}/s" for r, v in i["price"].items())
            lines.append(f"  {name}: {span}; {'/'.join(i['aspects'])}; {price}; "
                         f"{'image ok; ' if i['image'] else ''}{i['good_for']}")
    lines.append("The clip plays in the chat and works as a scene in op=create: {\"video\": \"clip.mp4\"}.")
    return "\n".join(lines)


# ---------------------------------------------------------------- providers

def _b64_image(path: Path) -> tuple[str, str]:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    return mime, base64.b64encode(path.read_bytes()).decode()


def _find_video(obj) -> dict | None:
    """The first {"type": "video", data|uri} item anywhere in an Interactions answer."""
    if isinstance(obj, dict):
        if obj.get("type") == "video" and (obj.get("data") or obj.get("uri")):
            return obj
        for v in obj.values():
            hit = _find_video(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _find_video(v)
            if hit:
                return hit
    return None


def _gemini(p: dict, progress) -> tuple[bytes, str]:
    key = _key("gemini")
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    content: list = []
    if p["image"]:
        mime, data = _b64_image(p["image"])
        content.append({"type": "image", "data": data, "mime_type": mime})
    content.append({"type": "text", "text": p["prompt"]})
    body = {"model": p["model"], "input": content, "store": False,
            "response_format": {"type": "video", "aspect_ratio": p["aspect"], "resolution": p["resolution"],
                                "duration": f"{p['seconds']}s"}}
    with _client(TIMEOUT) as client:
        resp = client.post(f"{GEMINI_BASE}/interactions", headers=headers, json=body)
        if resp.status_code >= 400:
            raise _fail("gemini", resp)
        answer = resp.json()
        if str(answer.get("status", "completed")).lower() in ("failed", "cancelled", "incomplete"):
            err = answer.get("error") or {}
            raise VideoError(f"gemini could not make the video: {err.get('message') if isinstance(err, dict) else err or answer.get('status')}")
        video = _find_video(answer)
        if not video:
            raise VideoError("gemini answered without a video (the prompt may have been blocked — rephrase it)")
        if video.get("data"):
            return base64.b64decode(video["data"]), "completed"
        m = re.search(r"files/([^/:?]+)", str(video["uri"]))
        if not m:
            raise VideoError(f"gemini returned an unknown video location: {str(video['uri'])[:120]}")
        fid = m.group(1)
        deadline = time.time() + TIMEOUT
        while True:
            st = client.get(f"{GEMINI_BASE}/files/{fid}", headers=headers)
            if st.status_code >= 400:
                raise _fail("gemini", st)
            state = str(st.json().get("state", "")).upper()
            if state == "ACTIVE":
                break
            if state == "FAILED":
                raise VideoError("gemini made the video but its file failed to process")
            if time.time() > deadline:
                raise VideoError(f"gemini's video file was not ready after {TIMEOUT // 60} minutes")
            progress("waiting for the video file")
            time.sleep(_POLL)
        dl = client.get(f"{GEMINI_BASE}/files/{fid}:download", params={"alt": "media"}, headers=headers)
        if dl.status_code >= 400:
            raise _fail("gemini", dl)
        return dl.content, "completed"


_POLL = 5.0


def _deepinfra_body(p: dict) -> dict:
    kind, res, aspect = p["info"]["kind"], p["resolution"], p["aspect"]
    body: dict = {"prompt": p["prompt"]}
    image = None
    if p["image"]:
        mime, data = _b64_image(p["image"])
        image = f"data:{mime};base64,{data}"
    if kind == "ltx":
        w, h = {"720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440), "4k": (3840, 2160)}[res]
        body.update(duration=p["seconds"], resolution=f"{w}x{h}" if aspect == "16:9" else f"{h}x{w}", generate_audio=True)
        if image:
            body["image_url"] = image
    elif kind == "wan3":
        body.update(duration=p["seconds"], resolution=res.upper(), ratio=aspect, audio=True)
        if image:
            body["media"] = [{"type": "first_frame", "url": image}]
    elif kind == "wan22":
        body.update(seconds=5, resolution="720p", orientation="portrait" if aspect == "9:16" else "landscape")
    elif kind == "veo":
        body.update(resolution=res, aspect_ratio=aspect, generate_audio=True)
        if image:
            body["image"] = image
    return body


def _deepinfra(p: dict, progress) -> tuple[bytes, str]:
    headers = {"Authorization": f"Bearer {_key('deepinfra')}"}
    with _client(TIMEOUT) as client:
        resp = client.post(f"{DEEPINFRA_BASE}/v1/inference/{p['model']}", headers=headers, json=_deepinfra_body(p))
        if resp.status_code >= 400:
            raise _fail("deepinfra", resp)
        answer = resp.json()
        status = answer.get("inference_status") or {}
        if str(status.get("status", "")).lower() == "failed":
            raise VideoError(f"deepinfra could not make the video: {answer.get('error') or 'failed'}")
        url = answer.get("video_url") or next(iter(answer.get("videos") or []), None)
        if not url:
            raise VideoError("deepinfra answered without a video (the prompt may have been refused — rephrase it)")
        billed = f"billed ${float(status['cost']):.2f}" if status.get("cost") not in (None, "") else ""
        if url.startswith("data:"):
            return base64.b64decode(url.split(",", 1)[1]), billed
        if url.startswith("/"):
            url = DEEPINFRA_BASE + url
        dl = client.get(url, headers=headers if url.startswith(DEEPINFRA_BASE) else None)
        if dl.status_code >= 400:
            raise _fail("deepinfra", dl)
        return dl.content, billed


def generate(args: dict, cwd: str, progress=None) -> tuple[str, list]:
    progress = progress or (lambda _msg: None)
    if not args.get("prompt"):
        return models_help(), []
    p = plan(args, cwd)
    if args.get("out"):
        out = Path(str(args["out"])).expanduser()
        out = out if out.is_absolute() else Path(cwd) / out
        out = out if out.suffix else out.with_suffix(".mp4")
    else:
        slug = re.sub(r"[^a-z0-9]+", "-", p["prompt"].lower()).strip("-")[:40].rstrip("-") or "clip"
        out, k = Path(cwd) / f"{slug}.mp4", 2
        while out.exists():
            out, k = Path(cwd) / f"{slug}-{k}.mp4", k + 1
    out.parent.mkdir(parents=True, exist_ok=True)
    progress(f"generating with {p['provider']} {p['model']} — this usually takes 1–5 minutes")
    started = time.time()
    try:
        data, extra = (_gemini if p["provider"] == "gemini" else _deepinfra)(p, progress)
    except VideoError:
        raise
    except httpx.TimeoutException:
        raise VideoError(f"{p['provider']} took longer than {TIMEOUT // 60} minutes — try a shorter or smaller clip") from None
    except httpx.HTTPError as exc:
        raise VideoError(f"could not reach {p['provider']}: {type(exc).__name__}") from None
    except (ValueError, KeyError) as exc:
        raise VideoError(f"{p['provider']} sent an answer hexiel could not read ({type(exc).__name__})") from None
    if len(data) < 1000:
        raise VideoError(f"{p['provider']} sent {len(data)} bytes instead of a video")
    out.write_bytes(data)
    from .videotools import _describe
    try:
        desc = _describe(out)
    except VideoError:
        out.unlink(missing_ok=True)
        raise VideoError(f"{p['provider']} sent a file that is not a playable video") from None
    lines = [f"generated with {p['provider']} model {p['model']}: {p['seconds']} s, {p['resolution']} {p['aspect']}, "
             f"≈ ${p['cost']:.2f}{' (' + extra + ')' if extra and extra.startswith('billed') else ''}, "
             f"{time.time() - started:.0f} s → {desc}",
             f"use it in op=create as {{\"video\": \"{out.name}\"}}", *p["notes"]]
    return "\n".join(lines), [out]


# ---------------------------------------------------------------- cloud voices

def cloud_speech(engine: str, text: str, voice: str = "") -> bytes:
    """WAV bytes of `text` spoken by a cloud voice (openai or deepinfra)."""
    cfg = TTS[engine]
    key = _key(engine)
    if not key:
        raise VideoError(f"voice {engine} needs {KEY_ENVS[engine][0]}")
    body = {"model": cfg["model"], "input": text[:4000], "voice": voice or cfg["voice"], "response_format": "wav"}
    try:
        with _client(300) as client:
            resp = client.post(cfg["url"], headers={"Authorization": f"Bearer {key}"}, json=body)
    except httpx.HTTPError as exc:
        raise VideoError(f"could not reach {engine} for the voice: {type(exc).__name__}") from None
    if resp.status_code >= 400:
        raise _fail(f"{engine} voice", resp)
    data = resp.content
    if resp.headers.get("content-type", "").startswith("application/json"):
        audio = resp.json().get("audio") or ""
        data = base64.b64decode(audio.split(",", 1)[-1]) if audio else b""
    if len(data) < 100:
        raise VideoError(f"the {engine} voice sent no audio")
    return data
