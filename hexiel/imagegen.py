"""`image op=generate`: a text prompt (and optionally reference images) → image files in the project, made by an
image model: OpenAI Images, Google Gemini, OpenRouter, DeepInfra, or a local ComfyUI.

Which one: the `provider` argument, else `image_provider` in [settings], else the first one available — a ComfyUI
answering at `comfyui_url`, then whichever API key is set (env or `hexiel auth set NAME`). Model ids default to
DEFAULTS below (one place to update); `image_model` in [settings] or the `model` argument overrides them.

ComfyUI: a built-in txt2img workflow (checkpoint = `comfyui_checkpoint`, the `model` argument, or the server's first
checkpoint), or your own API-format workflow JSON (`comfyui_workflow`) whose string values may hold the placeholders
{{prompt}} {{negative}} {{seed}} {{width}} {{height}} {{n}}.

Keys are read from the environment or hexiel's auth store and are never echoed: errors carry the provider's
message with the key scrubbed out.
"""

from __future__ import annotations

import base64
import json
import math
import os
import random
import re
import tempfile
import time
from pathlib import Path

import httpx

# ---------------------------------------------------------------- defaults (checked 2026-12-01; see each URL)
# OpenAI:     https://developers.openai.com/api/reference/resources/images   (gpt-image-1 shut down 2026-10-23)
# Gemini:     https://aistudio.google.com/docs/image-generation + /api-reference/generate-content (Imagen is shut down)
# OpenRouter: https://openrouter.ai/docs/guides/overview/multimodal/image-generation  (POST /api/v1/images)
# DeepInfra:  https://docs.deepinfra.com/apis/image-generation.md, https://deepinfra.com/flux
DEFAULTS = {
    "comfyui": {"model": "", "url": "http://127.0.0.1:8188", "keys": ()},
    "openai": {"model": "gpt-image-2", "url": "https://api.openai.com/v1", "keys": ("OPENAI_API_KEY",)},
    "gemini": {"model": "gemini-3.1-flash-image", "url": "https://generativelanguage.googleapis.com/v1beta",
               "keys": ("GEMINI_API_KEY", "GOOGLE_API_KEY")},
    "openrouter": {"model": "google/gemini-2.5-flash-image", "url": "https://openrouter.ai/api/v1",
                   "keys": ("OPENROUTER_API_KEY",)},
    "deepinfra": {"model": "black-forest-labs/FLUX-2-pro", "edit_model": "Bria/fibo_edit-1.5",
                  "url": "https://api.deepinfra.com/v1", "keys": ("DEEPINFRA_API_KEY",)},
}
ORDER = ("comfyui", "openai", "gemini", "openrouter", "deepinfra")
NAMES = {"comfyui": "local ComfyUI", "openai": "OpenAI", "gemini": "Google Gemini", "openrouter": "OpenRouter",
         "deepinfra": "DeepInfra"}
ALIASES = {"google": "gemini", "comfy": "comfyui", "or": "openrouter", "deep-infra": "deepinfra"}
GEMINI_RATIOS = ("1:1", "1:4", "4:1", "1:8", "8:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
OPENAI_SIZES = ((1024, 1024), (1536, 1024), (1024, 1536))

TRANSPORT = None          # tests put an httpx.MockTransport here; never a real call in the suite
_sleep = time.sleep


class GenError(ValueError):
    """Said to the model as one line (no traceback, never a key)."""


# ---------------------------------------------------------------- setup: keys, settings, provider choice

def _setting(settings, name: str, default=""):
    return getattr(settings, name, default) if settings is not None else default


def _key(provider: str) -> tuple[str, str]:
    """(env name, value) of the first key set for this provider, from the shell or hexiel's auth store."""
    names = DEFAULTS[provider]["keys"]
    try:
        from .auth import keys
        stored = keys()
    except Exception:  # noqa: BLE001 - a broken auth file must not break image generation
        stored = {}
    for n in names:
        v = os.environ.get(n) or stored.get(n)
        if v:
            return n, v.strip()
    return (names[0] if names else ""), ""


def _comfy_url(settings) -> str:
    return (str(_setting(settings, "comfyui_url", "")) or DEFAULTS["comfyui"]["url"]).rstrip("/")


def _comfy_up(url: str) -> bool:
    from .llm import _reachable
    return _reachable(url, timeout=0.4)


def setup_help(settings=None) -> str:
    lines = ["no image generator is set up — any one of these works:",
             f"  local ComfyUI: start it (looked for at {_comfy_url(settings)}; set comfyui_url in [settings] if elsewhere)"]
    for p in ORDER[1:]:
        lines.append(f"  {NAMES[p]}: hexiel auth set {DEFAULTS[p]['keys'][0]}")
    lines.append('then, to pick one when several are set: image_provider = "openai" (etc.) in [settings] of config.toml')
    return "\n".join(lines)


def pick_provider(arg: str, settings=None) -> str:
    want = str(arg or _setting(settings, "image_provider", "") or "").strip().lower()
    want = ALIASES.get(want, want)
    if want and want != "auto":
        if want not in DEFAULTS:
            raise GenError(f"unknown provider {want!r} — one of {', '.join(ORDER)}")
        if want == "comfyui":
            if not _comfy_up(_comfy_url(settings)):
                raise GenError(f"ComfyUI is not answering at {_comfy_url(settings)} — start it, or set comfyui_url "
                               "in [settings]")
        elif not _key(want)[1]:
            raise GenError(f"{NAMES[want]} needs {DEFAULTS[want]['keys'][0]}: hexiel auth set {DEFAULTS[want]['keys'][0]}")
        return want
    if _comfy_up(_comfy_url(settings)):
        return "comfyui"
    for p in ORDER[1:]:
        if _key(p)[1]:
            return p
    raise GenError(setup_help(settings))



def costly(args: dict, settings=None) -> str:
    """'' unless this call spends money (a cloud image model); then what it would buy, for the approval prompt.
    Local ComfyUI is free and never asks. Never raises: a provider that can't be picked fails on its own, unpaid."""
    if str(args.get("op") or "").lower() != "generate" or not args.get("prompt"):
        return ""
    try:
        prov = pick_provider(args.get("provider") or "", settings)
    except GenError:
        return ""
    except Exception:  # noqa: BLE001 - when in doubt, ask
        return "AI image generation (paid)"
    if prov == "comfyui":
        return ""
    model = args.get("model") or _setting(settings, "image_model", "") or DEFAULTS[prov].get("model", "")
    n = args.get("n") or 1
    return f"AI image generation (paid): {NAMES.get(prov, prov)} {model}, {n} image{'s' if str(n) != '1' else ''}"

# ---------------------------------------------------------------- HTTP

def _client(settings) -> httpx.Client:
    t = float(_setting(settings, "request_timeout", 300) or 300)
    return httpx.Client(timeout=httpx.Timeout(max(60.0, min(t, 600.0)), connect=10.0), transport=TRANSPORT,
                        follow_redirects=True)


def _scrub(text: str, secret: str) -> str:
    text = str(text or "")
    if secret:
        text = text.replace(secret, "…")
    return re.sub(r"(?i)(bearer\s+|key=|api[-_]?key[\"':= ]+)[A-Za-z0-9._\-]{8,}", r"\1…", text)


def _check(resp: httpx.Response, who: str, secret: str) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if resp.status_code >= 400:
        msg = ""
        if isinstance(body, dict):
            err = body.get("error") or body.get("detail") or body
            msg = err.get("message") if isinstance(err, dict) and err.get("message") else json.dumps(err)
        msg = _scrub(msg or resp.text, secret)[:400]
        hint = {401: " (the key was rejected)", 403: " (not allowed for this key/model)",
                429: " (rate limit or out of credit)"}.get(resp.status_code, "")
        raise GenError(f"{who} {resp.status_code}{hint}: {msg}")
    if not isinstance(body, dict):
        raise GenError(f"{who}: the answer was not JSON ({_scrub(resp.text, secret)[:200]})")
    return body


def _post(settings, who: str, secret: str, url: str, **kw) -> dict:
    try:
        with _client(settings) as c:
            return _check(c.post(url, **kw), who, secret)
    except httpx.TimeoutException:
        raise GenError(f"{who}: no answer in time from {httpx.URL(url).host} — try again, or a smaller size/n") from None
    except httpx.HTTPError as exc:
        raise GenError(f"{who}: can't reach {httpx.URL(url).host} ({type(exc).__name__})") from None


def _fetch(settings, who: str, url: str, params=None) -> bytes:
    try:
        with _client(settings) as c:
            r = c.get(url, params=params)
    except httpx.HTTPError as exc:
        raise GenError(f"{who}: can't download the image ({type(exc).__name__})") from None
    if r.status_code >= 400:
        raise GenError(f"{who}: downloading the image failed ({r.status_code})")
    return r.content


def _b64(s: str) -> bytes:
    s = str(s or "")
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    try:
        return base64.b64decode(s)
    except ValueError:
        raise GenError("the provider sent an image that isn't valid base64") from None


def _data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


# ---------------------------------------------------------------- sizes

def _ratio(aspect) -> float | None:
    if not aspect:
        return None
    try:
        a, b = (float(v) for v in str(aspect).replace("/", ":").replace("x", ":").split(":"))
        return a / b if a > 0 and b > 0 else None
    except ValueError:
        raise GenError(f"aspect must look like 16:9 (got {aspect!r})") from None


def _want(args: dict) -> tuple[int | None, int | None, float | None]:
    w, h = args.get("width"), args.get("height")
    w, h = (int(w) if w else None), (int(h) if h else None)
    r = _ratio(args.get("aspect")) or (w / h if w and h else None)
    return w, h, r


def _ratio_name(r: float, choices) -> str:
    return min(choices, key=lambda c: abs(math.log(_ratio(c)) - math.log(r)))


def _px(r: float | None, mp: float = 1.0, step: int = 64) -> tuple[int, int]:
    """About mp megapixels at ratio r, sides rounded to `step`."""
    r = r or 1.0
    h = (mp * 1024 * 1024 / r) ** 0.5
    w = h * r
    return max(step, round(w / step) * step), max(step, round(h / step) * step)


# ---------------------------------------------------------------- providers: each returns (images, notes)
#   images = [(bytes, mime)], notes = [short cost-relevant lines]

def _openai(req: dict, settings) -> tuple[list, list]:
    _env, key = _key("openai")
    w, h, r = req["want"]
    if w and h and req["model"].startswith("gpt-image-2"):
        size = f"{max(16, w // 16 * 16)}x{max(16, h // 16 * 16)}"     # the gpt-image-2 family takes custom sizes
    elif r:
        size = "x".join(map(str, min(OPENAI_SIZES, key=lambda s: abs(math.log(s[0] / s[1]) - math.log(r)))))
    else:
        size = "auto"
    fields = {"model": req["model"], "prompt": req["prompt"], "n": req["n"], "size": size}
    if req["quality"]:
        fields["quality"] = req["quality"]
    if req["fmt"] in ("png", "jpeg", "webp"):
        fields["output_format"] = req["fmt"]
    if req["transparent"]:
        fields["background"] = "transparent"
    base = DEFAULTS["openai"]["url"]
    head = {"Authorization": f"Bearer {key}"}
    if req["refs"]:
        files = [("image[]", (p.name, data, mime)) for p, data, mime in req["refs"]]
        body = _post(settings, "OpenAI", key, f"{base}/images/edits", headers=head, files=files,
                     data={k: str(v) for k, v in fields.items()})
    else:
        body = _post(settings, "OpenAI", key, f"{base}/images/generations", headers=head, json=fields)
    images = []
    for d in body.get("data") or []:
        if d.get("b64_json"):
            images.append((_b64(d["b64_json"]), "image/" + str(body.get("output_format") or "png")))
        elif d.get("url"):
            images.append((_fetch(settings, "OpenAI", d["url"]), ""))
    notes = [f"size {body.get('size') or size}" + (f", quality {body.get('quality')}" if body.get("quality") else "")]
    u = body.get("usage") or {}
    if u:
        notes.append(f"tokens: {u.get('input_tokens', '?')} in, {u.get('output_tokens', '?')} out")
    return images, notes


def _gemini(req: dict, settings) -> tuple[list, list]:
    _env, key = _key("gemini")
    w, h, r = req["want"]
    cfg: dict = {}
    if r:
        cfg["aspectRatio"] = _ratio_name(r, GEMINI_RATIOS)
    side = max(w or 0, h or 0) or {"low": 512, "high": 2048}.get(str(req["quality"] or "").lower(), 0)
    if side:
        cfg["imageSize"] = "512" if side <= 512 else "1K" if side <= 1024 else "2K" if side <= 2048 else "4K"
    parts: list = [{"text": req["prompt"]}]
    parts += [{"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}} for _, data, mime in req["refs"]]
    payload = {"contents": [{"role": "user", "parts": parts}],
               "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], **({"imageConfig": cfg} if cfg else {})}}
    url = f"{DEFAULTS['gemini']['url']}/models/{req['model']}:generateContent"
    images, said, tokens = [], [], 0
    for _ in range(req["n"]):                       # one image per call
        body = _post(settings, "Gemini", key, url, headers={"x-goog-api-key": key}, json=payload)
        for cand in body.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                blob = part.get("inlineData") or part.get("inline_data")
                if blob and blob.get("data"):
                    images.append((_b64(blob["data"]), blob.get("mimeType") or blob.get("mime_type") or ""))
                elif part.get("text") and not part.get("thought"):
                    said.append(part["text"].strip())
            if not images and cand.get("finishReason") not in (None, "STOP"):
                said.append(f"finish reason {cand['finishReason']}")
        block = (body.get("promptFeedback") or {}).get("blockReason")
        if block:
            said.append(f"blocked: {block}")
        tokens += int((body.get("usageMetadata") or {}).get("totalTokenCount") or 0)
    notes = [f"aspect {cfg.get('aspectRatio', 'model default')}, size {cfg.get('imageSize', '1K')}"]
    if tokens:
        notes.append(f"tokens: {tokens}")
    if not images and said:
        raise GenError("Gemini returned no image: " + " ".join(said)[:300])
    return images, notes


def _openrouter(req: dict, settings) -> tuple[list, list]:
    _env, key = _key("openrouter")
    w, h, r = req["want"]
    base = DEFAULTS["openrouter"]["url"]
    head = {"Authorization": f"Bearer {key}", "X-Title": "hexiel"}
    body_in: dict = {"model": req["model"], "prompt": req["prompt"], "n": req["n"], "response_format": "b64_json"}
    if r:
        body_in["aspect_ratio"] = _ratio_name(r, GEMINI_RATIOS)
    if w and h:
        body_in["size"] = f"{w}x{h}"
    if req["quality"]:
        body_in["quality"] = req["quality"]
    if req["refs"]:
        body_in["input_references"] = [_data_url(data, mime) for _, data, mime in req["refs"]]
    try:
        body = _post(settings, "OpenRouter", key, f"{base}/images", headers=head, json=body_in)
        items = [(d.get("b64_json"), d.get("url")) for d in body.get("data") or []]
    except GenError as exc:
        if " 404" not in str(exc) and " 405" not in str(exc):
            raise
        # an older route: image-capable chat models answer chat/completions with modalities
        content: list = [{"type": "text", "text": req["prompt"]}]
        content += [{"type": "image_url", "image_url": {"url": _data_url(data, mime)}} for _, data, mime in req["refs"]]
        chat = {"model": req["model"], "messages": [{"role": "user", "content": content}],
                "modalities": ["image", "text"]}
        if r:
            chat["image_config"] = {"aspect_ratio": body_in["aspect_ratio"]}
        body = _post(settings, "OpenRouter", key, f"{base}/chat/completions", headers=head, json=chat)
        msg = ((body.get("choices") or [{}])[0].get("message") or {})
        items = []
        for im in msg.get("images") or []:
            u = (im.get("image_url") or {}).get("url") or ""
            items.append((u, None) if u.startswith("data:") else (None, u))
    images = []
    for b64, url in items:
        if b64:
            images.append((_b64(b64), ""))
        elif url:
            images.append((_fetch(settings, "OpenRouter", url), ""))
    notes = [f"aspect {body_in.get('aspect_ratio', 'model default')}"]
    u = body.get("usage") or {}
    if u.get("cost") is not None:
        notes.append(f"cost reported: ${float(u['cost']):.4f}")
    elif u.get("total_tokens"):
        notes.append(f"tokens: {u['total_tokens']}")
    return images, notes


def _deepinfra(req: dict, settings) -> tuple[list, list]:
    _env, key = _key("deepinfra")
    w, h, r = req["want"]
    size = f"{w // 64 * 64 or 64}x{h // 64 * 64 or 64}" if w and h else "x".join(map(str, _px(r))) if r else "1024x1024"
    base = DEFAULTS["deepinfra"]["url"]
    head = {"Authorization": f"Bearer {key}"}
    n = min(4, req["n"])
    if req["refs"]:
        p, data, mime = req["refs"][0]
        body = _post(settings, "DeepInfra", key, f"{base}/images/edits", headers=head,
                     files=[("image", (p.name, data, mime))],
                     data={"model": req["model"], "prompt": req["prompt"], "n": str(n), "size": size,
                           "response_format": "b64_json"})
    else:
        body = _post(settings, "DeepInfra", key, f"{base}/openai/images/generations", headers=head,
                     json={"model": req["model"], "prompt": req["prompt"], "n": n, "size": size,
                           "response_format": "b64_json"})
    images = []
    for d in body.get("data") or []:
        if d.get("b64_json"):
            images.append((_b64(d["b64_json"]), ""))
        elif d.get("url"):
            images.append((_fetch(settings, "DeepInfra", d["url"]), ""))
    notes = [f"size {size}"]
    if req["refs"] and len(req["refs"]) > 1:
        notes.append("DeepInfra edits take one reference image: used the first")
    if req["n"] > 4:
        notes.append("DeepInfra makes at most 4 per request")
    return images, notes


# ---------------------------------------------------------------- ComfyUI

def builtin_workflow() -> dict:
    """A minimal SD/SDXL txt2img graph in ComfyUI's API format; placeholders filled by _fill."""
    return {
        "3": {"class_type": "KSampler", "inputs": {"seed": "{{seed}}", "steps": 25, "cfg": 6.5, "sampler_name": "euler",
                                                   "scheduler": "normal", "denoise": 1, "model": ["4", 0],
                                                   "positive": ["6", 0], "negative": ["7", 0], "latent_image": ["5", 0]}},
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "{{checkpoint}}"}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": "{{width}}", "height": "{{height}}", "batch_size": "{{n}}"}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{prompt}}", "clip": ["4", 1]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{negative}}", "clip": ["4", 1]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "hexiel", "images": ["8", 0]}},
    }


def _fill(node, values: dict):
    if isinstance(node, dict):
        return {k: _fill(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [_fill(v, values) for v in node]
    if isinstance(node, str):
        whole = re.fullmatch(r"\{\{(\w+)\}\}", node)
        if whole and whole.group(1) in values:
            return values[whole.group(1)]                # keeps numbers numbers
        return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), m.group(0))), node)
    return node


def _checkpoints(info: dict) -> list[str]:
    spec = (((info.get("CheckpointLoaderSimple") or {}).get("input") or {}).get("required") or {}).get("ckpt_name") or []
    if spec and isinstance(spec[0], list):
        return [str(c) for c in spec[0]]
    if len(spec) > 1 and isinstance(spec[1], dict):              # newer: ["COMBO", {"options": [...]}]
        return [str(c) for c in spec[1].get("options") or []]
    return []


def _comfyui(req: dict, settings) -> tuple[list, list]:
    url = _comfy_url(settings)
    w, h, r = req["want"]
    if not (w and h):
        w, h = _px(r)
    w, h = max(64, w // 8 * 8), max(64, h // 8 * 8)
    if req["refs"]:
        raise GenError("the built-in ComfyUI workflow is text-to-image only — for edits use a workflow of your own "
                       "(comfyui_workflow) or another provider")
    wf_path = str(_setting(settings, "comfyui_workflow", "") or "")
    seed = random.randint(1, 2**31 - 1)
    values = {"prompt": req["prompt"], "negative": req["negative"] or "blurry, low quality, watermark, text artifacts",
              "seed": seed, "width": w, "height": h, "n": req["n"]}
    try:
        with _client(settings) as c:
            if wf_path:
                try:
                    graph = json.loads(Path(os.path.expanduser(wf_path)).read_text())
                except (OSError, ValueError) as exc:
                    raise GenError(f"can't read comfyui_workflow {wf_path} ({exc})") from None
                if "nodes" in graph and "links" in graph:
                    raise GenError("comfyui_workflow is a UI-format file — in ComfyUI use 'Export (API)' and point at that")
                model = "custom workflow"
            else:
                graph = builtin_workflow()
                model = req["model"] or str(_setting(settings, "comfyui_checkpoint", "") or "")
                if not model:
                    have = _checkpoints(_check(c.get(f"{url}/object_info/CheckpointLoaderSimple"), "ComfyUI", ""))
                    if not have:
                        raise GenError("ComfyUI has no checkpoints — put a model in ComfyUI/models/checkpoints")
                    model = have[0]
                values["checkpoint"] = model
            graph = _fill(graph, values)
            queued = _check(c.post(f"{url}/prompt", json={"prompt": graph, "client_id": "hexiel"}), "ComfyUI", "")
            if queued.get("error") or not queued.get("prompt_id"):
                raise GenError(f"ComfyUI refused the workflow: {json.dumps(queued.get('node_errors') or queued.get('error'))[:300]}")
            pid = queued["prompt_id"]
            deadline = time.monotonic() + float(_setting(settings, "request_timeout", 900) or 900)
            outputs = None
            while time.monotonic() < deadline:
                hist = _check(c.get(f"{url}/history/{pid}"), "ComfyUI", "").get(pid)
                if hist:
                    status = hist.get("status") or {}
                    if status.get("status_str") == "error":
                        msgs = [m for m in status.get("messages") or [] if m and m[0] == "execution_error"]
                        detail = (msgs[0][1].get("exception_message") if msgs and isinstance(msgs[0][1], dict) else "") or ""
                        raise GenError(f"ComfyUI failed running the workflow {detail.strip()[:300]}".strip())
                    if hist.get("outputs") and (status.get("completed", True)):
                        outputs = hist["outputs"]
                        break
                _sleep(1.0)
            if outputs is None:
                raise GenError(f"ComfyUI did not finish in time (prompt {pid} is still queued or running)")
            images = []
            for node in outputs.values():
                for im in node.get("images") or []:
                    if im.get("type", "output") != "output":
                        continue
                    rr = c.get(f"{url}/view", params={"filename": im["filename"], "subfolder": im.get("subfolder", ""),
                                                      "type": im.get("type", "output")})
                    if rr.status_code < 400:
                        images.append((rr.content, rr.headers.get("content-type", "")))
    except httpx.HTTPError as exc:
        raise GenError(f"ComfyUI at {url}: {type(exc).__name__} — is it still running?") from None
    req["model"] = model
    return images, [f"{w}×{h}, seed {seed}, local (no cost)"]


PROVIDERS = {"openai": _openai, "gemini": _gemini, "openrouter": _openrouter, "deepinfra": _deepinfra,
             "comfyui": _comfyui}


# ---------------------------------------------------------------- the op

def _slug(prompt: str) -> str:
    words = re.findall(r"[a-z0-9]+", prompt.lower())[:6]
    return "-".join(words)[:48] or "generated"


def _unique(p: Path) -> Path:
    if not p.exists():
        return p
    for i in range(2, 10_000):
        q = p.with_name(f"{p.stem}-{i}{p.suffix}")
        if not q.exists():
            return q
    raise GenError(f"too many files named like {p.name}")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def generate(args: dict, cwd: str, settings=None) -> tuple[str, list]:
    from . import imagetools as it
    prompt = str(args.get("prompt") or args.get("text") or "").strip()
    if not prompt:
        raise GenError("generate needs a prompt describing the image")
    if args.get("preset"):
        args = {**args, **dict(zip(("width", "height"), it.preset_size(args["preset"])))}
    n = max(1, min(int(args.get("n") or 1), 8))
    provider = pick_provider(str(args.get("provider") or ""), settings)
    model = str(args.get("model") or "")
    if not model and _setting(settings, "image_model", "") and \
            str(_setting(settings, "image_provider", "") or provider).lower() in (provider, "auto"):
        model = str(_setting(settings, "image_model", ""))
    refs_in = args.get("reference") or []
    refs_in = [refs_in] if isinstance(refs_in, str) else list(refs_in)
    refs = []
    for r in refs_in[:16]:
        p = it._resolve(r, cwd)
        if not p.is_file():
            raise GenError(f"no such reference image: {p}")
        ext = p.suffix.lower().lstrip(".")
        refs.append((p, p.read_bytes(), "image/" + ("jpeg" if ext in ("jpg", "jpeg") else ext or "png")))
    if not model:
        model = DEFAULTS[provider].get("edit_model" if refs else "model", "") or DEFAULTS[provider]["model"]
    out_arg = args.get("out")
    first = it._resolve(out_arg, cwd) if out_arg else Path(cwd) / f"{_slug(prompt)}.png"
    if first.suffix.lower() not in it.FORMATS:
        first = first.with_suffix(".png")
    fmt = {"JPEG": "jpeg", "PNG": "png", "WEBP": "webp"}.get(it.FORMATS[first.suffix.lower()], "png")
    q = args.get("quality")
    want = _want(args)
    req = {"prompt": prompt, "n": n, "model": model, "quality": str(q) if isinstance(q, str) else "",
           "fmt": fmt, "refs": refs, "want": want, "negative": str(args.get("negative") or ""),
           "transparent": str(args.get("background") or "").lower() == "transparent"}
    started = time.monotonic()
    images, notes = PROVIDERS[provider](req, settings)
    if not images:
        raise GenError(f"{NAMES[provider]} answered but sent no image (model {req['model']}) — try another prompt or model")
    Image = it._pil()
    import io
    w, h, _ = want
    lines, outs = [], []
    for i, (data, _mime) in enumerate(images[:n] if provider != "comfyui" else images):
        if out_arg and len(images) == 1:
            path = first                                   # named explicitly: written there, even over a file
        else:
            path = _unique(first.with_name(f"{first.stem}-{i + 1}{first.suffix}") if len(images) > 1 else first)
        try:
            img = Image.open(io.BytesIO(data))
            img.load()
        except Exception:  # noqa: BLE001
            raise GenError(f"{NAMES[provider]} sent something that isn't an image ({len(data)} bytes)") from None
        fitted = ""
        if w and h and img.size != (w, h):
            from PIL import ImageOps
            fitted = f" (made {img.size[0]}×{img.size[1]}, cropped/scaled to {w}×{h})"
            img = ImageOps.fit(img, (w, h), Image.LANCZOS)
        if fitted or (img.format or "").upper() != it.FORMATS[path.suffix.lower()]:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.stem}.{os.getpid()}.part{path.suffix}")
            try:
                it._save(img, tmp)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
            size = path.stat().st_size
        else:
            _atomic_write(path, data)
            size = len(data)
        outs.append(path)
        lines.append(f"  {path} ({img.size[0]}×{img.size[1]}, {it._human(size)}){fitted}")
    head = (f"generated {len(outs)} image(s) with {NAMES[provider]} · model {req['model']}"
            + (f" · {', '.join(notes)}" if notes else "") + f" · {time.monotonic() - started:.0f}s")
    if refs:
        head += f" · from {len(refs)} reference image(s)"
    return head + "\n" + "\n".join(lines), outs
