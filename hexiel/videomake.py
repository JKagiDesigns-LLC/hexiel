"""op=create for the `video` tool: a finished video from a declarative list of scenes, rendered locally with ffmpeg.

A model with no video skills describes the scenes (pictures with a slow Ken Burns pan/zoom, trimmed clips, colour or
gradient cards, titles), the words on screen and what a narrator says; this module does the rest: voice-over with a
local text-to-speech engine (or a cloud one when asked), scene lengths that fit the narration, transitions, burned-in
captions plus an .srt beside the video, background music that ducks under the voice, and the size for the platform.

All text is drawn with Pillow into transparent PNGs that ffmpeg lays over the picture, so it needs neither the
drawtext nor the subtitles filter (some ffmpeg builds have neither) and never trips over quoting.

Each scene renders to a short intermediate clip, the clips are joined with xfade (or cut), and the audio is mixed
separately into one wav that is muxed in the last pass. Temporary files live in one folder that is always removed."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess  # nosec B404 - fixed argv lists, never a shell
import sys
import tempfile
import time
import wave
from pathlib import Path

from .videotools import VideoError, _run, ffmpeg_exe, probe

PRESETS = {"landscape": (1920, 1080), "youtube": (1920, 1080), "portrait": (1080, 1920), "reel": (1080, 1920),
           "short": (1080, 1920), "story": (1080, 1920), "tiktok": (1080, 1920), "square": (1080, 1080),
           "720p": (1280, 720)}
TRANSITIONS = {"fade": "fade", "crossfade": "fade", "dissolve": "dissolve", "fadeblack": "fadeblack",
               "fadewhite": "fadewhite", "slide": "slideleft", "slideleft": "slideleft", "slideright": "slideright",
               "slideup": "slideup", "slidedown": "slidedown", "wipe": "wipeleft", "wipeleft": "wipeleft",
               "wiperight": "wiperight", "circle": "circleopen", "zoom": "zoomin", "cut": None, "none": None}
MOTIONS = ("zoom-in", "zoom-out", "pan-left", "pan-right", "pan-up", "pan-down", "none")
SCENE_KEYS = {"image", "video", "color", "gradient", "title", "subtitle", "seconds", "motion", "zoom", "start", "end",
              "mute", "volume", "fit", "text", "say", "caption", "transition", "voice"}
TEXT_KEYS = {"text", "at", "size", "color", "box", "start", "end"}
CRF = {"high": 18, "good": 21, "small": 26, "tiny": 30}
VP9_CRF = {"high": 24, "good": 31, "small": 36, "tiny": 42}
MAX_SCENES = 200
MAX_TOTAL = 30 * 60.0
DEFAULT_SECONDS = 4.0
TITLE_BG = ["#141e30", "#243b55"]

HELP = """video op=create — a finished video from `scenes` (a list, played in order). Each scene is an object:
  background (one of): image:"pic.png" | video:"clip.mp4" (start, end trim; mute; volume) | color:"#102030" |
    gradient:["#ff7e5f","#feb47b"] | nothing (a dark title card)
  seconds: length (default: fits the narration, else the clip, else 4)
  motion (images): zoom-in | zoom-out | pan-left | pan-right | pan-up | pan-down | none (default: varies); zoom: 1.15
  fit (clips/images): cover (default, fills the frame) | contain (letterbox)
  title / subtitle: big centred words (title card)
  text: "words" or {text, at:top|center|bottom, size, color, box:true, start, end} or a list of them
  say: what the narrator says (voice-over; also burned in as captions unless captions:false)
  caption: on-screen caption text instead of `say` ("" for none)
  transition: to the next scene — fade (default) | dissolve | fadeblack | fadewhite | slideleft | slideright |
    slideup | slidedown | wipeleft | wiperight | circle | zoom | cut
  voice: this scene's voice (overrides the top-level one)
Top level: preset landscape (1920x1080, default) | portrait | reel | short (1080x1920) | square (1080x1080), or
  width+height; fps (30); quality high|good|small|tiny; out (.mp4 default, .webm works; format:"webm");
  music: file (looped/trimmed, faded, ducked under the voice); music_volume (0.25);
  voice: auto (local engine) | piper[:model.onnx or name] | espeak[:lang] | say[:name] | sapi | pyttsx3 |
    openai[:voice] | deepinfra[:voice] | none; transition / transition_seconds (0.6) for every scene;
  captions: true|false; fade: seconds of fade-in/out at the ends (0.5); dim: 0..1 darkens pictures behind words.
A clip from op=generate works as a video scene. Example:
  {"op":"create","preset":"reel","music":"bed.mp3","scenes":[
    {"title":"Meet Lumo","subtitle":"the pocket lamp","gradient":["#0f2027","#2c5364"],"say":"Meet Lumo."},
    {"image":"lamp.jpg","text":"3 brightness levels","say":"Three brightness levels, one tap."},
    {"video":"demo.mp4","start":2,"end":6,"transition":"slideleft"}]}"""


# ---------------------------------------------------------------- small helpers

def _num(value, name: str, lo: float | None = None, hi: float | None = None) -> float:
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise VideoError(f"{name} must be a number, not {value!r}") from None
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise VideoError(f"{name} must be between {lo:g} and {hi:g}, not {x:g}")
    return x


def _color(value, name: str) -> tuple:
    from PIL import ImageColor
    try:
        c = ImageColor.getrgb(str(value).strip())
    except ValueError:
        raise VideoError(f"{name}: unknown colour {value!r} — use a name (navy), #rrggbb or rgb(…)") from None
    return c if len(c) == 4 else (*c, 255)


def _path(value, cwd: str, name: str) -> Path:
    if not value or not isinstance(value, str):
        raise VideoError(f"{name} must be a file path")
    p = Path(value).expanduser()
    p = p if p.is_absolute() else Path(cwd) / p
    if not p.is_file():
        raise VideoError(f"{name}: no such file: {value}")
    return p


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    from .imagetools import _font as base_font
    if bold:
        for name in ("DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf",
                     "/usr/share/fonts/noto/NotoSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/Library/Fonts/Arial Bold.ttf",
                     "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "C:/Windows/Fonts/arialbd.ttf"):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
    return base_font(size)


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in str(text).splitlines() or [""]:
        line = ""
        for word in para.split():
            trial = f"{line} {word}".strip()
            if line and draw.textlength(trial, font=font) > max_w:
                lines.append(line)
                line = word
            else:
                line = trial
        lines.append(line)
    return lines


def _wav_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except (wave.Error, EOFError, OSError):
        return probe(path)["duration"] or 0.0


# ---------------------------------------------------------------- text → transparent PNG

def _text_layer(W: int, H: int, blocks: list[dict], path: Path) -> Path:
    """Draw text blocks (each: lines, font, colour, box, y anchor) onto one transparent W×H image."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for b in blocks:
        font, size = b["font"], b["size"]
        lines = _wrap(draw, b["text"], font, int(W * 0.86))
        gap = int(size * 0.25)
        heights = [max(1, draw.textbbox((0, 0), ln or " ", font=font)[3]) for ln in lines]
        widths = [int(draw.textlength(ln, font=font)) for ln in lines]
        block_h = sum(heights) + gap * (len(lines) - 1)
        y = b["y"](block_h)
        pad = int(size * 0.35)
        if b.get("box"):
            bw = max(widths) + 2 * pad
            x0 = (W - bw) // 2
            draw.rounded_rectangle((x0, y - pad, x0 + bw, y + block_h + pad), radius=int(size * 0.3),
                                   fill=b.get("box_color", (0, 0, 0, 150)))
        for ln, w, h in zip(lines, widths, heights):
            draw.text(((W - w) // 2, y), ln, font=font, fill=b["color"],
                      stroke_width=0 if b.get("box") else max(1, size // 16), stroke_fill=(0, 0, 0, 200))
            y += h + gap
    img.save(path)
    return path


def _anchor(at: str, W: int, H: int, portrait: bool):
    margin = int(H * (0.14 if portrait else 0.08))
    if at == "top":
        return lambda h: margin
    if at == "center":
        return lambda h: (H - h) // 2
    return lambda h: H - margin - h


def _caption_chunks(text: str, max_chars: int) -> list[str]:
    """Split narration into short on-screen pieces: by sentence, then by words."""
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?;:])\s+", " ".join(str(text).split())):
        piece = ""
        for word in sentence.split():
            if piece and len(piece) + 1 + len(word) > max_chars:
                out.append(piece)
                piece = word
            else:
                piece = f"{piece} {word}".strip()
        if piece:
            out.append(piece)
    return out


# ---------------------------------------------------------------- backgrounds

def _cover(img, W: int, H: int, contain: bool = False):
    from PIL import Image
    img = img.convert("RGB")
    scale = (min if contain else max)(W / img.width, H / img.height)
    resized = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    canvas = Image.new("RGB", (W, H), (0, 0, 0))
    canvas.paste(resized, ((W - resized.width) // 2, (H - resized.height) // 2))
    return canvas


def _gradient(colors: list[tuple], W: int, H: int):
    from PIL import Image
    if len(colors) == 1:
        return Image.new("RGB", (W, H), colors[0][:3])
    column = Image.new("RGB", (1, H))
    px = column.load()
    segs = len(colors) - 1
    for y in range(H):
        t = y / max(1, H - 1) * segs
        k = min(int(t), segs - 1)
        f = t - k
        a, b = colors[k], colors[k + 1]
        px[0, y] = tuple(int(a[c] + (b[c] - a[c]) * f) for c in range(3))
    return column.resize((W, H))


# ---------------------------------------------------------------- text to speech

def _key(*names: str) -> str:
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    try:
        from . import auth
        stored = auth.keys()
    except Exception:  # noqa: BLE001 - no auth file is fine
        stored = {}
    return next((stored[n] for n in names if stored.get(n)), "")


def _voice_dirs() -> list[Path]:
    from .config import CONFIG_FILE
    dirs = [CONFIG_FILE.parent / "voices"]
    home = Path.home()
    return dirs + [home / ".local" / "share" / "piper", home / ".local" / "share" / "piper-voices", home / "piper-voices"]


def _piper_cmd() -> list[str] | None:
    exe = shutil.which("piper")
    if exe:
        return [exe]
    try:
        import importlib.util
        if importlib.util.find_spec("piper"):
            return [sys.executable, "-m", "piper"]
    except (ImportError, ValueError):
        pass
    return None


def _piper_model(name: str) -> Path | None:
    if name:
        p = Path(name).expanduser()
        if p.suffix == ".onnx" and p.is_file():
            return p
        for d in _voice_dirs():
            hit = d / f"{name}.onnx"
            if hit.is_file():
                return hit
        return None
    env = os.environ.get("PIPER_VOICE") or os.environ.get("HEXIEL_PIPER_VOICE")
    if env and Path(env).expanduser().is_file():
        return Path(env).expanduser()
    for d in _voice_dirs():
        found = sorted(d.glob("*.onnx")) if d.is_dir() else []
        if found:
            return found[0]
    return None


def local_engines() -> list[str]:
    """The text-to-speech engines this machine can use right now, best first."""
    found = []
    if _piper_cmd() and _piper_model(""):
        found.append("piper")
    if sys.platform == "darwin" and shutil.which("say"):
        found.append("say")
    if os.name == "nt" and shutil.which("powershell"):
        found.append("sapi")
    if shutil.which("espeak-ng") or shutil.which("espeak"):
        found.append("espeak")
    try:
        import importlib.util
        if importlib.util.find_spec("pyttsx3"):
            found.append("pyttsx3")
    except (ImportError, ValueError):
        pass
    return found


NO_TTS = ("no text-to-speech engine found for `say`. Local (free): `pip install piper-tts` then "
          "`python -m piper.download_voices --data-dir ~/.config/hexiel/voices en_US-lessac-medium`, or install "
          "espeak-ng (macOS `say` and Windows voices work as they are). Cloud: voice:'openai' (OPENAI_API_KEY) "
          "or voice:'deepinfra' (DEEPINFRA_API_KEY). Or voice:'none' for no narration")


def _setting(name: str, default: str = "") -> str:
    try:
        from .config import load_config
        return str(getattr(load_config().settings, name, default) or default)
    except BaseException:  # noqa: BLE001 - SystemExit on a broken config: fall back to the default
        return default


def resolve_voice(spec) -> tuple[str, str]:
    """'auto' | 'engine' | 'engine:voice' → (engine, voice). Checks the engine is usable, with a hint when not."""
    spec = str(spec or _setting("tts", "auto") or "auto").strip()
    engine, _, voice = spec.partition(":")
    engine = engine.lower()
    if engine in ("", "auto"):
        engines = local_engines()
        if not engines:
            raise VideoError(NO_TTS)
        engine = engines[0]
        voice = voice or _setting("tts_voice")
    if engine == "none":
        return "none", ""
    if engine == "piper":
        if not _piper_cmd():
            raise VideoError("piper is not installed — `pip install piper-tts` (or pick another voice)")
        model = _piper_model(voice or _setting("tts_voice"))
        if not model:
            raise VideoError(f"no piper voice model{' ' + repr(voice) if voice else ''} found — download one: "
                             "`python -m piper.download_voices --data-dir ~/.config/hexiel/voices en_US-lessac-medium` "
                             "(or give piper:/path/to/voice.onnx)")
        return "piper", str(model)
    if engine == "espeak":
        if not (shutil.which("espeak-ng") or shutil.which("espeak")):
            raise VideoError("espeak-ng is not installed (apt/dnf/pacman install espeak-ng, brew install espeak-ng)")
        return engine, voice
    if engine == "say":
        if not shutil.which("say"):
            raise VideoError("`say` exists on macOS only — pick another voice")
        return engine, voice
    if engine == "sapi":
        if not (os.name == "nt" and shutil.which("powershell")):
            raise VideoError("sapi (Windows voices) works on Windows only — pick another voice")
        return engine, voice
    if engine == "pyttsx3":
        return engine, voice
    if engine in ("openai", "deepinfra"):
        from . import videogen
        if not _key(*videogen.KEY_ENVS[engine]):
            raise VideoError(f"voice {engine} needs {videogen.KEY_ENVS[engine][0]} — `hexiel auth set "
                             f"{videogen.KEY_ENVS[engine][0]}` (or use a local voice)")
        return engine, voice
    raise VideoError(f"unknown voice engine {engine!r} — auto, piper, espeak, say, sapi, pyttsx3, openai, deepinfra, none")


def speak(text: str, engine: str, voice: str, out: Path) -> Path:
    """Narration for one scene → a wav (or aiff) file. Raises VideoError with the engine's complaint."""
    text = " ".join(str(text).split())
    try:
        if engine == "piper":
            subprocess.run([*(_piper_cmd() or ["piper"]), "-m", voice, "-f", str(out)], input=text, text=True,  # nosec B603
                           capture_output=True, timeout=300, check=True)
        elif engine == "espeak":
            exe = shutil.which("espeak-ng") or shutil.which("espeak") or "espeak-ng"
            subprocess.run([exe, *(["-v", voice] if voice else []), "-s", "165", "-w", str(out), text],  # nosec B603
                           capture_output=True, timeout=300, check=True)
        elif engine == "say":
            out = out.with_suffix(".aiff")
            subprocess.run(["say", *(["-v", voice] if voice else []), "-o", str(out), text],  # nosec B603 B607
                           capture_output=True, timeout=300, check=True)
        elif engine == "sapi":
            script = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                      "if($env:HX_VOICE){$s.SelectVoice($env:HX_VOICE)}; $s.SetOutputToWaveFile($env:HX_OUT); "
                      "$s.Speak($env:HX_TEXT); $s.Dispose()")
            env = {**os.environ, "HX_TEXT": text, "HX_OUT": str(out), "HX_VOICE": voice}
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env=env,  # nosec B603 B607
                           capture_output=True, timeout=300, check=True)
        elif engine == "pyttsx3":
            import pyttsx3
            tts = pyttsx3.init()
            if voice:
                tts.setProperty("voice", voice)
            tts.save_to_file(text, str(out))
            tts.runAndWait()
        elif engine in ("openai", "deepinfra"):
            from . import videogen
            out.write_bytes(videogen.cloud_speech(engine, text, voice))
        else:
            raise VideoError(f"unknown voice engine {engine!r}")
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or b"")
        tail = tail.decode(errors="replace") if isinstance(tail, bytes) else str(tail)
        raise VideoError(f"the {engine} voice failed: {' '.join(tail.split())[-200:] or exc}") from None
    except subprocess.TimeoutExpired:
        raise VideoError(f"the {engine} voice took longer than 5 minutes for one scene") from None
    except ImportError:
        raise VideoError(f"{engine} is not installed") from None
    if not out.is_file() or out.stat().st_size < 100:
        raise VideoError(f"the {engine} voice made no audio")
    return out


# ---------------------------------------------------------------- validation

def _scene(raw, n: int, cwd: str, image_index: int) -> dict:
    where = f"scene {n}"
    if isinstance(raw, str):
        raw = {"title": raw}
    if not isinstance(raw, dict):
        raise VideoError(f"{where} must be an object like {{\"image\":\"a.png\",\"say\":\"…\"}}")
    unknown = sorted(set(raw) - SCENE_KEYS)
    if unknown:
        raise VideoError(f"{where}: unknown key(s) {', '.join(unknown)} — allowed: {', '.join(sorted(SCENE_KEYS))}")
    kinds = [k for k in ("image", "video", "color", "gradient") if raw.get(k)]
    if len(kinds) > 1:
        raise VideoError(f"{where}: pick one background — {' or '.join(kinds)}")
    s = {"n": n, "kind": kinds[0] if kinds else "gradient", "raw": raw}
    if s["kind"] == "image":
        s["src"] = _path(raw["image"], cwd, f"{where} image")
        from PIL import Image
        try:
            with Image.open(s["src"]) as im:
                im.verify()
        except Exception:  # noqa: BLE001 - any decoder failure means the same thing to the caller
            raise VideoError(f"{where}: {raw['image']} is not an image Pillow can read") from None
        motion = str(raw.get("motion") or ("zoom-in", "pan-right", "zoom-out", "pan-left")[image_index % 4]).lower()
    elif s["kind"] == "video":
        s["src"] = _path(raw["video"], cwd, f"{where} video")
        info = probe(s["src"])
        if not info["vcodec"]:
            raise VideoError(f"{where}: {raw['video']} has no picture (use music: for audio files)")
        s["has_audio"] = bool(info["acodec"])
        from .videotools import _seconds
        start = _seconds(raw.get("start"), f"{where} start") or 0.0
        end = _seconds(raw.get("end"), f"{where} end")
        length = info["duration"] or 0.0
        if end is not None and end <= start:
            raise VideoError(f"{where}: end must be after start")
        if length and start >= length:
            raise VideoError(f"{where}: start {start:g} s is past the clip's end ({length:.1f} s)")
        s["start"] = start
        s["clip_len"] = max(0.1, (min(end, length) if end and length else end or length or DEFAULT_SECONDS) - start)
        motion = "none"
    elif s["kind"] == "color":
        s["colors"] = [_color(raw["color"], f"{where} color")]
        motion = str(raw.get("motion") or "none").lower()
    else:
        grad = raw.get("gradient") or TITLE_BG
        grad = [g.strip() for g in grad.split(",")] if isinstance(grad, str) else list(grad)
        if not 1 <= len(grad) <= 5:
            raise VideoError(f"{where}: gradient takes 2–5 colours")
        s["colors"] = [_color(g, f"{where} gradient") for g in grad]
        motion = str(raw.get("motion") or "none").lower()
    if motion not in MOTIONS:
        raise VideoError(f"{where}: motion must be one of {', '.join(MOTIONS)}")
    s["motion"] = motion
    s["zoom"] = _num(raw.get("zoom", 1.15), f"{where} zoom", 1.0, 2.0)
    s["fit"] = str(raw.get("fit") or "cover").lower()
    if s["fit"] not in ("cover", "contain"):
        raise VideoError(f"{where}: fit must be cover or contain")
    s["seconds"] = _num(raw["seconds"], f"{where} seconds", 0.2, 600) if raw.get("seconds") is not None else None
    s["volume"] = _num(raw.get("volume", 1.0), f"{where} volume", 0, 4)
    s["mute"] = bool(raw.get("mute"))
    if raw.get("transition") is not None and str(raw["transition"]).lower() not in TRANSITIONS:
        raise VideoError(f"{where}: transition must be one of {', '.join(TRANSITIONS)}")
    texts = raw.get("text")
    texts = [] if texts in (None, "") else texts if isinstance(texts, list) else [texts]
    s["texts"] = []
    for t in texts:
        t = {"text": t} if isinstance(t, (str, int, float)) else t
        if not isinstance(t, dict) or not str(t.get("text", "")).strip():
            raise VideoError(f"{where}: text must be a string or {{text, at, size, color, box, start, end}}")
        bad = sorted(set(t) - TEXT_KEYS)
        if bad:
            raise VideoError(f"{where}: text has unknown key(s) {', '.join(bad)} — allowed: {', '.join(sorted(TEXT_KEYS))}")
        if str(t.get("at", "bottom")).lower() not in ("top", "center", "centre", "bottom"):
            raise VideoError(f"{where}: text at must be top, center or bottom")
        _color(t.get("color", "white"), f"{where} text color")
        if t.get("size") is not None:
            _num(t["size"], f"{where} text size", 8, 400)
        s["texts"].append(t)
    s["say"] = " ".join(str(raw.get("say") or "").split())
    s["caption"] = s["say"] if raw.get("caption") is None else " ".join(str(raw["caption"]).split())
    return s


def _out_path(args: dict, cwd: str) -> Path:
    fmt = str(args.get("format") or "").lower().lstrip(".")
    if args.get("out"):
        p = Path(str(args["out"])).expanduser()
        p = p if p.is_absolute() else Path(cwd) / p
        if fmt and p.suffix.lower() != f".{fmt}":
            p = p.with_suffix(f".{fmt}")
        if not p.suffix:
            p = p.with_suffix(".mp4")
    else:
        p = Path(cwd) / f"video.{fmt or 'mp4'}"
        k = 2
        while p.exists():
            p = Path(cwd) / f"video-{k}.{fmt or 'mp4'}"
            k += 1
    if p.suffix.lower() not in (".mp4", ".webm", ".mov", ".mkv", ".m4v"):
        raise VideoError("create writes .mp4 (default), .webm, .mov, .mkv or .m4v")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------- render

class _Ctx:
    def __init__(self, W, H, fps, tmp: Path, progress):
        self.W, self.H, self.fps, self.tmp, self.progress = W, H, fps, tmp, progress
        self.portrait = H > W


def _overlay_layers(c: _Ctx, s: dict, captions: bool, length: float, speech: float) -> list[tuple[Path, float, float]]:
    """(png, start, end) layers for one scene: title/subtitle/text in one image, then caption chunks."""
    W, H = c.W, c.H
    short = min(W, H)
    layers: list[tuple[Path, float, float]] = []
    raw = s["raw"]
    blocks = []
    if raw.get("title"):
        size = int(short / 9)
        title_lines = str(raw["title"])
        sub = str(raw.get("subtitle") or "")
        sub_size = int(short / 20)
        blocks.append({"text": title_lines, "font": _font(size, True), "size": size, "color": (255, 255, 255, 255),
                       "y": (lambda h, sub=sub, sub_size=sub_size: (H - h - (int(sub_size * 2.2) if sub else 0)) // 2)})
        if sub:
            blocks.append({"text": sub, "font": _font(sub_size), "size": sub_size, "color": (235, 235, 235, 255),
                           "y": (lambda h, size=size: H // 2 + int(size * 0.55))})
    timed = []
    for t in s["texts"]:
        at = str(t.get("at") or ("top" if (captions and s["caption"]) else "bottom")).lower().replace("centre", "center")
        size = int(float(t.get("size") or short / 16))
        block = {"text": str(t["text"]), "font": _font(size, True), "size": size,
                 "color": _color(t.get("color", "white"), "text color"), "box": t.get("box", True),
                 "y": _anchor(at, W, H, c.portrait)}
        if t.get("start") is not None or t.get("end") is not None:
            timed.append((block, float(t.get("start") or 0), float(t.get("end") or length)))
        else:
            blocks.append(block)
    if blocks:
        layers.append((_text_layer(W, H, blocks, c.tmp / f"s{s['n']}-text.png"), 0.0, length))
    for k, (block, a, b) in enumerate(timed):
        layers.append((_text_layer(W, H, [block], c.tmp / f"s{s['n']}-t{k}.png"), a, b))
    if captions and s["caption"]:
        size = int(short / 22)
        chunks = _caption_chunks(s["caption"], 34 if c.portrait else 60)
        span = min(length, speech) if speech > 0 else length
        total = sum(len(ch) for ch in chunks) or 1
        t0 = 0.0
        for k, ch in enumerate(chunks):
            t1 = t0 + span * len(ch) / total
            layers.append((_text_layer(W, H, [{"text": ch, "font": _font(size, True), "size": size,
                                               "color": (255, 255, 255, 255), "box": True,
                                               "y": _anchor("bottom", W, H, c.portrait)}],
                                       c.tmp / f"s{s['n']}-c{k}.png"), t0, t1 if k < len(chunks) - 1 else length))
            s.setdefault("srt", []).append((t0, t1, ch))
            t0 = t1
    return layers


def _render_scene(c: _Ctx, s: dict, length: float, captions: bool, dim: float) -> Path:
    from PIL import Image, ImageEnhance
    W, H, fps = c.W, c.H, c.fps
    frames = max(1, round(length * fps))
    inputs: list[str] = []
    if s["kind"] == "video":
        need = min(s["clip_len"], length)
        inputs += ["-ss", f"{s['start']:.3f}", "-t", f"{need:.3f}", "-i", str(s["src"])]
        fit = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2"
               if s["fit"] == "contain" else f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}")
        base = (f"[0:v]{fit},setsar=1,fps={fps},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={length:.3f},"
                f"trim=duration={length:.3f}")
        if dim:
            base += f",colorchannelmixer=rr={1 - dim}:gg={1 - dim}:bb={1 - dim}"
    else:
        moving = s["motion"] != "none"
        scale = 2 if moving else 1
        bw, bh = min(W * scale, 4096), min(H * scale, 4096)
        if s["kind"] == "image":
            with Image.open(s["src"]) as im:
                from PIL import ImageOps
                bg = _cover(ImageOps.exif_transpose(im), bw, bh, contain=s["fit"] == "contain")
        else:
            bg = _gradient(s["colors"], bw, bh)
        if dim:
            bg = ImageEnhance.Brightness(bg).enhance(1 - dim)
        still = c.tmp / f"s{s['n']}-bg.png"
        bg.save(still)
        if moving:
            z, last = s["zoom"], max(1, frames - 1)
            p = f"(on/{last})"
            cx, cy = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
            zexpr, x, y = {
                "zoom-in": (f"1+{z - 1}*{p}", cx, cy), "zoom-out": (f"{z}-{z - 1}*{p}", cx, cy),
                "pan-right": (f"{z}", f"(iw-iw/zoom)*{p}", cy), "pan-left": (f"{z}", f"(iw-iw/zoom)*(1-{p})", cy),
                "pan-down": (f"{z}", cx, f"(ih-ih/zoom)*{p}"), "pan-up": (f"{z}", cx, f"(ih-ih/zoom)*(1-{p})"),
            }[s["motion"]]
            inputs += ["-i", str(still)]
            base = (f"[0:v]zoompan=z='{zexpr}':x='{x}':y='{y}':d={frames}:s={W}x{H}:fps={fps},setsar=1,"
                    f"trim=duration={length:.3f}")
        else:
            inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{length:.3f}", "-i", str(still)]
            base = f"[0:v]scale={W}:{H},setsar=1,fps={fps},trim=duration={length:.3f}"
    layers = _overlay_layers(c, s, captions, length, s.get("speech", 0.0))
    parts = [base + ",format=yuv420p[b0]"]
    for k, (png, a, b) in enumerate(layers, start=1):
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{length:.3f}", "-i", str(png)]
        fade = f",fade=t=in:st={a + 0.15:.3f}:d=0.35:alpha=1" if k == 1 and a == 0 and s["raw"].get("title") else ""
        parts.append(f"[{k}:v]format=rgba{fade}[o{k}]")
        parts.append(f"[b{k - 1}][o{k}]overlay=0:0:enable='between(t,{a:.3f},{b:.3f})':eof_action=pass[b{k}]")
    seg = c.tmp / f"seg{s['n']:03d}.mp4"
    _run([*inputs, "-filter_complex", ";".join(parts), "-map", f"[b{len(layers)}]", "-frames:v", str(frames),
          "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(fps), str(seg)],
         f"render scene {s['n']}")
    return seg


def _mix_audio(c: _Ctx, scenes: list[dict], starts: list[float], total: float, music: Path | None,
               music_volume: float, fade: float) -> Path:
    inputs: list[str] = []
    parts: list[str] = []
    voice_labels, clip_labels = [], []
    k = 0
    for s, st in zip(scenes, starts):
        ms = int(st * 1000)
        if s.get("wav"):
            inputs += ["-i", str(s["wav"])]
            parts.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={ms}|{ms}[v{k}]")
            voice_labels.append(f"[v{k}]")
            k += 1
        if s["kind"] == "video" and s.get("has_audio") and not s["mute"] and s["volume"] > 0:
            length = s["len"]
            inputs += ["-ss", f"{s['start']:.3f}", "-t", f"{min(s['clip_len'], length):.3f}", "-i", str(s["src"])]
            parts.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo,volume={s['volume']},"
                         f"afade=t=out:st={max(0, min(s['clip_len'], length) - 0.3):.3f}:d=0.3,adelay={ms}|{ms}[c{k}]")
            clip_labels.append(f"[c{k}]")
            k += 1
    finals = []

    def mix(labels: list[str], name: str) -> None:
        if len(labels) == 1:
            parts.append(f"{labels[0]}apad=whole_dur={total:.3f}[{name}]")
        else:
            parts.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:dropout_transition=0,"
                         f"apad=whole_dur={total:.3f}[{name}]")
    if voice_labels:
        mix(voice_labels, "voice")
    if clip_labels:
        mix(clip_labels, "clips")
        finals.append("[clips]")
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        mf = min(2.0, total / 4)
        parts.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo,atrim=0:{total:.3f},asetpts=PTS-STARTPTS,"
                     f"volume={music_volume},afade=t=in:st=0:d={mf:.2f},afade=t=out:st={max(0, total - mf):.3f}:d={mf:.2f}[mus]")
        k += 1
        if voice_labels:
            parts.append("[voice]asplit=2[voice1][voicesc]")
            parts.append("[mus][voicesc]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=350:makeup=1[duck]")
            finals += ["[voice1]", "[duck]"]
        else:
            finals.append("[mus]")
    elif voice_labels:
        finals.append("[voice]")
    out = c.tmp / "audio.wav"
    if not finals:
        _run(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{total:.3f}", str(out)], "make silence")
        return out
    tail = f",afade=t=in:st=0:d={fade:.2f},afade=t=out:st={max(0, total - fade):.3f}:d={fade:.2f}" if fade else ""
    if len(finals) == 1:
        parts.append(f"{finals[0]}atrim=0:{total:.3f},alimiter=limit=0.95{tail}[a]")
    else:
        parts.append(f"{''.join(finals)}amix=inputs={len(finals)}:normalize=0:dropout_transition=0,"
                     f"atrim=0:{total:.3f},alimiter=limit=0.95{tail}[a]")
    _run([*inputs, "-filter_complex", ";".join(parts), "-map", "[a]", "-t", f"{total:.3f}", "-c:a", "pcm_s16le",
          str(out)], "mix the audio")
    return out


def _srt_time(t: float) -> str:
    ms = round(t * 1000)
    return f"{ms // 3600000:02d}:{ms % 3600000 // 60000:02d}:{ms % 60000 // 1000:02d},{ms % 1000:03d}"


def create(args: dict, cwd: str, progress=None) -> tuple[str, list]:
    progress = progress or (lambda _msg: None)
    scenes_raw = args.get("scenes")
    if isinstance(scenes_raw, str):
        try:
            scenes_raw = json.loads(scenes_raw)
        except ValueError:
            raise VideoError("scenes must be a list of objects (JSON), see op=create with no scenes for the format") from None
    if not scenes_raw:
        raise VideoError("scenes is empty.\n" + HELP)
    if not isinstance(scenes_raw, list):
        raise VideoError("scenes must be a list of scene objects.\n" + HELP)
    if len(scenes_raw) > MAX_SCENES:
        raise VideoError(f"at most {MAX_SCENES} scenes in one video")

    # -------- validate everything before any work
    preset = str(args.get("preset") or "landscape").lower()
    if args.get("width") or args.get("height"):
        if not (args.get("width") and args.get("height")):
            raise VideoError("give both width and height (or a preset)")
        W, H = int(_num(args["width"], "width", 64, 4096)), int(_num(args["height"], "height", 64, 4096))
    elif preset in PRESETS:
        W, H = PRESETS[preset]
    else:
        raise VideoError(f"preset must be one of {', '.join(PRESETS)} (or give width and height)")
    W, H = W - W % 2, H - H % 2
    fps = int(_num(args.get("fps") or 30, "fps", 1, 120))
    quality = str(args.get("quality") or "good").lower()
    if quality not in CRF and not str(quality).isdigit():
        raise VideoError("quality must be high, good, small or tiny")
    default_trans = str(args.get("transition") or "fade").lower()
    if default_trans not in TRANSITIONS:
        raise VideoError(f"transition must be one of {', '.join(TRANSITIONS)}")
    tsec = _num(args.get("transition_seconds", 0.6), "transition_seconds", 0, 5)
    fade = _num(args.get("fade", 0.5), "fade", 0, 10)
    dim = _num(args.get("dim", 0), "dim", 0, 0.9)
    music = _path(args["music"], cwd, "music") if args.get("music") else None
    if music and not probe(music)["acodec"]:
        raise VideoError(f"music: {args['music']} has no sound")
    music_volume = _num(args.get("music_volume", 0.25), "music_volume", 0, 2)
    out = _out_path(args, cwd)
    images = 0
    scenes = []
    for n, raw in enumerate(scenes_raw, start=1):
        s = _scene(raw, n, cwd, images)
        images += s["kind"] == "image"
        scenes.append(s)
    captions = args.get("captions", True) not in (False, "false", "off", "no", 0)
    voices: dict[str, tuple[str, str]] = {}
    for s in scenes:
        if s["say"]:
            spec = str(s["raw"].get("voice") or args.get("voice") or "")
            if spec not in voices:
                try:
                    voices[spec] = resolve_voice(spec)
                except VideoError as exc:
                    raise VideoError(f"scene {s['n']}: {exc}") from None
            s["voice"] = voices[spec]

    ffmpeg_exe()
    tmp = Path(tempfile.mkdtemp(prefix="hexiel-create-"))
    c = _Ctx(W, H, fps, tmp, progress)
    notes: list[str] = []
    started = time.time()
    try:
        # -------- narration first: it decides the lengths
        spoken = [s for s in scenes if s["say"] and s["voice"][0] != "none"]
        for k, s in enumerate(spoken, start=1):
            progress(f"voice-over {k}/{len(spoken)}")
            engine, voice = s["voice"]
            s["wav"] = speak(s["say"], engine, voice, tmp / f"say{s['n']:03d}.wav")
            s["speech"] = _wav_seconds(s["wav"])
        for s in scenes:
            want = s["seconds"]
            speech = s.get("speech", 0.0)
            if want is None:
                want = (speech + 0.7) if speech else (s["clip_len"] if s["kind"] == "video" else DEFAULT_SECONDS)
            elif speech and want < speech + 0.3:
                notes.append(f"scene {s['n']} lengthened {want:g} → {speech + 0.5:.1f} s to fit its narration")
                want = speech + 0.5
            s["dur"] = max(0.5, want)
        trans: list[tuple[str | None, float]] = []
        for i, s in enumerate(scenes[:-1]):
            name = TRANSITIONS[str(s["raw"].get("transition") or default_trans).lower()]
            d = min(tsec, s["dur"] / 2, scenes[i + 1]["dur"] / 2) if name else 0.0
            trans.append((name, d) if name and d >= 0.05 else (None, 0.0))
        trans.append((None, 0.0))
        starts, t = [], 0.0
        for s in scenes:
            starts.append(t)
            t += s["dur"]
        total = t
        if total > MAX_TOTAL:
            raise VideoError(f"the video would run {total / 60:.0f} minutes — at most {MAX_TOTAL / 60:.0f}")

        # -------- picture
        segs = []
        for (s, (_name, d)) in zip(scenes, trans):
            progress(f"rendering scene {s['n']}/{len(scenes)}")
            s["len"] = s["dur"] + d
            segs.append(_render_scene(c, s, s["len"], captions, dim))

        # -------- sound
        progress("mixing the audio")
        audio = _mix_audio(c, scenes, starts, total, music, music_volume, fade)

        # -------- join + encode
        progress("encoding")
        inputs: list[str] = []
        parts: list[str] = []
        for i, seg in enumerate(segs):
            inputs += ["-i", str(seg)]
            parts.append(f"[{i}:v]settb=AVTB,fps={fps},format=yuv420p,setsar=1[s{i}]")
        cur = "[s0]"
        for i in range(1, len(segs)):
            name, d = trans[i - 1]
            nxt = f"[j{i}]"
            if name:
                parts.append(f"{cur}[s{i}]xfade=transition={name}:duration={d:.3f}:offset={starts[i]:.3f}{nxt}")
            else:
                parts.append(f"{cur}[s{i}]concat=n=2:v=1:a=0{nxt}")
            cur = nxt
        vfade = (f"fade=t=in:st=0:d={fade:.2f},fade=t=out:st={max(0, total - fade):.3f}:d={fade:.2f},"
                 if fade and total > 2 * fade else "")
        parts.append(f"{cur}{vfade}trim=duration={total:.3f},format=yuv420p[v]")
        inputs += ["-i", str(audio)]
        if out.suffix.lower() == ".webm":
            crf = VP9_CRF.get(quality, quality)
            codec = ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", str(crf), "-deadline", "good", "-cpu-used", "4",
                     "-row-mt", "1", "-pix_fmt", "yuv420p", "-c:a", "libopus", "-b:a", "128k"]
        else:
            crf = CRF.get(quality, quality)
            codec = ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "192k"] + (["-movflags", "+faststart"] if out.suffix.lower() in (".mp4", ".m4v", ".mov") else [])
        _run([*inputs, "-filter_complex", ";".join(parts), "-map", "[v]", "-map", f"{len(segs)}:a", "-r", str(fps),
              *codec, "-t", f"{total:.3f}", str(out)], "encode the video")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    outputs: list = [out]
    srt_lines = []
    for s, st in zip(scenes, starts):
        for a, b, text in s.get("srt", []):
            srt_lines.append((st + a, st + b, text))
    srt = None
    if srt_lines:
        srt = out.with_suffix(".srt")
        srt.write_text("\n".join(f"{k}\n{_srt_time(a)} --> {_srt_time(b)}\n{text}\n"
                                 for k, (a, b, text) in enumerate(srt_lines, start=1)), encoding="utf-8")
    from .videotools import _describe
    used = sorted({f"{e}{' ' + Path(v).stem if e == 'piper' and v else (':' + v if v else '')}"
                   for e, v in (s["voice"] for s in scenes if s.get("wav"))})
    bits = [f"{len(scenes)} scenes", f"{W}×{H} {fps} fps", f"{total:.1f} s"]
    if used:
        bits.append(f"voice-over: {', '.join(used)}")
    if music:
        bits.append("music" + (" ducked under the voice" if used else ""))
    if srt:
        bits.append(f"captions burned in + {srt.name}" if captions else f"subtitles {srt.name}")
    text = f"created video ({'; '.join(bits)}) in {time.time() - started:.0f} s → {_describe(out)}"
    if notes:
        text += "\n" + "\n".join(notes)
    return text, outputs
