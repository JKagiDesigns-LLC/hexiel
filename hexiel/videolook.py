"""`see` a video without a vision model: say what is in it, in words, for a text-only model.

The shape of a clip is read from cheap local signals, none of which needs a model:

  * scene changes — ffmpeg's own `select=gt(scene,T)` on a downscaled copy, so a hard cut is found
    without decoding the full frames;
  * the frames at those changes → the `describe_image` card (`hexiel/image_desc.py`: measured
    scene kind, colours, regions, OCR text) and OCR of the frame;
  * the sound track — loudness over time (a speech/music/silence profile), and faster-whisper or
    whisper.cpp when one is installed, for a transcript (honest about what it heard, never a guess:
    an `(unintelligible)`, nothing.

Everything is bounded: at most `MAX_FRAMES` frames are taken and at most `MAX_SHEETS` contact sheets
are drawn, so a two-hour film costs the same as a two-minute one.

  describe  the whole clip in words: shot list with each frame's kind/text, contact sheets, sound
  transcript  speech → text + an .srt beside the video (faster-whisper or whisper.cpp, local only)
  sound     the sound track's profile; trim=true cuts the silence out
  audio     info | trim | join | normalize | denoise | convert for audio files
"""

from __future__ import annotations

import re
import shutil
import subprocess  # nosec B404 - fixed argv lists, never a shell
import tempfile
from pathlib import Path

from .videotools import (
    CODECS,
    TIMEOUT,
    VideoError,
    _clock,
    _resolve,
    _run,
    ffmpeg_exe,
    probe,
)

AUDIO_EXT = {
    ".mp3",
    ".wav",
    ".m4a",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
    ".wma",
    ".aiff",
    ".aif",
}
MAX_FRAMES = (
    16  # frames one pass takes: a card per frame, so this is what the model reads
)
MAX_SHEETS = 4  # contact sheets drawn from those frames
SHEET_CELL = 320  # pixel size of one cell in a contact sheet
MAX_PARTS = 40  # parts a "top" lists before it is summarised instead
SEGMENT_CAP = 200  # segments kept: a scene list must stay a summary, not a transcript
SCENE_THRESHOLD = 0.3  # ffmpeg scene score above which a frame counts as a cut


class LookError(VideoError):
    """A problem the caller can act on: said as one line, never a traceback."""


# ---------------------------------------------------------------- ffmpeg plumbing


def _at(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXT


def _bounded(name: str, value, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise LookError(f"{name} must be a whole number") from None
    return max(lo, min(n, hi))


def _frames_dir(out, cwd: str, stem: str) -> Path:
    """Where the stills go: `out` when the caller named a folder, else <stem>-look beside the video."""
    if not out:
        return Path(cwd) / f"{stem}-look"
    p = Path(str(out)).expanduser()
    p = p if p.is_absolute() else Path(cwd) / p
    return p if p.suffix == "" else p.parent / p.stem


def _grab(video: Path, times: list[float], folder: Path) -> list[Path]:
    """One still per timestamp, in a single ffmpeg pass; a timestamp past the end is simply skipped."""
    folder.mkdir(parents=True, exist_ok=True)
    if not times:
        return []
    # -ss before -i seeks by keyframe (fast) and is accurate enough for a card; each output is tiled
    # by its own -ss so one pass still lands every frame in its own file.
    made: list[Path] = []
    for n, t in enumerate(times):
        p = folder / f"{folder.name}-{n + 1:02d}-{round(t)}s.jpg"
        try:
            _run(
                [
                    "-ss",
                    f"{max(0.0, t)}",
                    "-i",
                    str(video),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    str(p),
                ],
                "take a frame",
            )
        except VideoError:
            continue
        if p.exists() and p.stat().st_size:
            made.append(p)
    return made


def _grab_sheet(video: Path, folder: Path, every: float, limit: int) -> list[Path]:
    """Frames at a fixed interval, downscaled, for a contact sheet of a clip with no detectable cuts."""
    folder.mkdir(parents=True, exist_ok=True)
    pattern = folder / f"{folder.name}-sheet-%03d.jpg"
    _run(
        [
            "-i",
            str(video),
            "-vf",
            f"fps=1/{max(0.5, every):g},scale=640:-1",
            "-frames:v",
            str(limit),
            "-q:v",
            "4",
            str(pattern),
        ],
        "take the frames",
    )
    return sorted(folder.glob(f"{folder.name}-sheet-*.jpg"))[:limit]


def scene_times(
    video: Path,
    info: dict | None = None,
    threshold: float = SCENE_THRESHOLD,
    most: int = MAX_FRAMES,
) -> list[float]:
    """The seconds a cut happens at (`showinfo` lines out of ffmpeg's scene filter), most `most` of them.

    A cut every second is not a shot list, so when the clip is dense the times are thinned evenly —
    what the model reads stays a summary of the film, never a frame dump."""
    info = info or probe(video)
    dur = info["duration"] or 0.0
    if not info["vcodec"] or dur <= 0:
        return []
    proc = subprocess.run(  # nosec B603 - fixed argv, check=False on purpose
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-loglevel",
            "info",
            "-i",
            str(video),
            "-an",
            "-vf",
            f"scale=160:-2,select='gt(scene,{threshold:g})',showinfo",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )
    seen: list[float] = []
    for m in re.finditer(r"pts_time:([\d.]+)", proc.stderr or ""):
        t = float(m[1])
        if t > 0.4 and (not seen or t - seen[-1] >= 0.5):
            seen.append(t)
    if len(seen) > most:  # thin evenly: keep the spread, drop the detail
        step = len(seen) / most
        seen = [seen[min(len(seen) - 1, int(i * step))] for i in range(most)]
    return seen


def loudness_profile(video: Path, info: dict | None = None) -> dict:
    """What the ear does over time: silence, loudness in dB, and where the loud music is.

    Read from ffmpeg's own `volumedetect`/`silencedetect` output — no numpy, no model. An audio file
    or a clip with a voice track gets a speech-ish profile; a clip with no audio gets `{}`."""
    info = info or probe(video)
    if not info["acodec"]:
        return {}
    dur = info["duration"] or 0.0
    proc = subprocess.run(  # nosec B603
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-nostats",
            "-i",
            str(video),
            "-vn",
            "-af",
            "silencedetect=noise=-35dB:d=0.6,volumedetect",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )
    text = proc.stderr or ""
    out: dict = {"silence": [], "music": []}
    starts = [float(m) for m in re.findall(r"silence_start:\s*([\d.-]+)", text)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([\d.-]+)", text)]
    out["silence"] = [(s, e) for s, e in zip(starts, ends)]
    mean = re.search(r"mean_volume:\s*(-?[\d.]+) dB", text)
    peak = re.search(r"max_volume:\s*(-?[\d.]+) dB", text)
    if mean:
        out["mean_db"] = float(mean[1])
    if peak:
        out["peak_db"] = float(peak[1])
    if dur:
        silent = sum(e - s for s, e in out["silence"])
        out["silence_share"] = round(min(1.0, silent / dur), 2)
    return out


def _loud_spans(video: Path, dur: float, most: int = 12) -> list[tuple[float, float]]:
    """Spans where the level steps up against the clip's own average: the music under the talking."""
    if dur <= 1:
        return []
    bins = 20
    step = dur / bins
    proc = subprocess.run(  # nosec B603
        [
            ffmpeg_exe(),
            "-hide_banner",
            "-nostats",
            "-i",
            str(video),
            "-vn",
            "-af",
            f"astats=metadata=1:reset={int(max(1, step))},ametadata=print:key=lavfi.astats.Overall.RMS_level",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )
    levels = [
        float(v)
        for v in re.findall(r"RMS_level=(-?[\d.]+|-inf)", proc.stderr or "")
        if v != "-inf"
    ]
    if len(levels) < 4:
        return []
    average = sum(levels) / len(levels)
    loud = [i for i, v in enumerate(levels) if v > average + 4]
    spans, run = [], []
    for i in loud:
        if run and i != run[-1] + 1:
            spans.append((run[0] * step, min(dur, (run[-1] + 1) * step)))
            run = []
        run.append(i)
    if run:
        spans.append((run[0] * step, min(dur, (run[-1] + 1) * step)))
    return [(round(a, 1), round(b, 1)) for a, b in spans[:most]]


# ---------------------------------------------------------------- speech to text (optional)


def whisper_cmd() -> list[str] | None:
    """A local speech-to-text engine: the whisper CLI, whisper.cpp, or faster-whisper in Python."""
    for name in ("whisper", "whisper-cli", "main"):
        exe = shutil.which(name)
        if exe:
            return [exe]
    try:
        import importlib.util

        if importlib.util.find_spec("faster_whisper"):
            return ["faster-whisper"]
    except (ImportError, ValueError):
        pass
    return None


NO_STT = (
    "no speech-to-text engine here — `pip install faster-whisper` (local, no account), or install "
    "whisper.cpp / openai-whisper so `whisper` is on PATH"
)


def _srt_time(t: float) -> str:
    t = max(0.0, t)
    h, rest = divmod(t, 3600)
    m, s = divmod(rest, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", ",")


def _segments_to_srt(segments: list[tuple[float, float, str]]) -> str:
    out = []
    for i, (start, end, text) in enumerate(segments, 1):
        out.append(f"{i}\n{_srt_time(start)} --> {_srt_time(end)}\n{text.strip()}\n")
    return "\n".join(out)


def _faster_whisper(
    audio: Path, model: str, language: str | None
) -> tuple[list[tuple[float, float, str]], str]:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise LookError(NO_STT) from None
    try:
        engine = WhisperModel(model or "base", device="cpu", compute_type="int8")
    except Exception as exc:  # noqa: BLE001 - no weights, no disk: the model names what to do
        raise LookError(
            f"faster-whisper could not load the {model or 'base'} model ({exc}) — pick "
            f"another with model= (tiny, base, small, medium, large-v3)"
        ) from None
    pieces, info = engine.transcribe(
        str(audio), language=language or None, vad_filter=True
    )
    segments = [(float(s.start), float(s.end), s.text) for s in pieces]
    return segments, getattr(info, "language", "") or ""


def _whisper_cli(
    audio: Path, exe: list[str], model: str, language: str, folder: Path
) -> tuple[list[tuple[float, float, str]], str]:
    cmd = [
        *exe,
        str(audio),
        "--model",
        model or "base",
        "--output_format",
        "srt",
        "--output_dir",
        str(folder),
    ]
    if language:
        cmd += ["--language", language]
    proc = subprocess.run(  # nosec B603 - fixed argv
        cmd, capture_output=True, text=True, timeout=TIMEOUT, check=False
    )
    srt = next(iter(sorted(folder.glob("*.srt"))), None)
    if proc.returncode != 0 or srt is None:
        tail = " ".join((proc.stderr or proc.stdout or "").split())[-200:]
        raise LookError(
            f"the whisper command failed: {tail or 'no subtitle file was written'}"
        )
    return _parse_srt(srt.read_text(errors="replace")), ""


def _parse_srt(text: str) -> list[tuple[float, float, str]]:
    out: list[tuple[float, float, str]] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        stamp = lines[1] if "-->" in lines[1] else lines[0]
        m = re.search(r"(\d+):(\d+):([\d.,]+)\s*-->\s*(\d+):(\d+):([\d.,]+)", stamp)
        if not m:
            continue
        g = [float(x.replace(",", ".")) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2]
        end = g[3] * 3600 + g[4] * 60 + g[5]
        said = " ".join(lines[2:]) if "-->" in lines[1] else " ".join(lines[1:])
        out.append((start, end, said.strip()))
    return out


def transcribe(
    video: Path, args: dict, cwd: str, info: dict | None = None
) -> tuple[str, list, list[tuple[float, float, str]], str]:
    """(text, outputs, segments, language). The engine is only looked for when this is actually asked for —
    `describe` never needs it."""
    info = info or probe(video)
    if not info["acodec"]:
        raise LookError(f"{video.name} has no sound track to transcribe")
    exe = whisper_cmd()
    if exe is None:
        raise LookError(NO_STT)
    model = str(args.get("model") or "base")
    language = str(args.get("language") or "").strip()
    folder = Path(tempfile.mkdtemp(prefix="hexiel-look-"))
    outputs: list[Path] = []
    try:
        if exe == ["faster-whisper"]:
            wav = folder / "audio.wav"
            _run(
                ["-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                "take the sound track",
            )
            segments, found = _faster_whisper(wav, model, language)
            language = language or found
        else:
            src = video if _at(video) else folder / "audio.wav"
            if src is video and src.suffix.lower() not in (
                ".wav",
                ".mp3",
                ".m4a",
                ".flac",
                ".ogg",
                ".opus",
            ):
                src = folder / "audio.wav"
                _run(
                    ["-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(src)],
                    "take the sound track",
                )
            elif src is not video:
                _run(
                    ["-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(src)],
                    "take the sound track",
                )
            segments, found = _whisper_cli(src, exe, model, language, folder)
            language = language or found
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    segments = segments[:SEGMENT_CAP]
    total = video.with_name(f"{video.stem}.srt")
    if args.get("srt", True) and segments:
        total.write_text(_segments_to_srt(segments), encoding="utf8")
        outputs.append(total)
    said = " ".join(t for _, _, t in segments).strip()
    head = f"{len(segments)} segment(s), {len(said.split())} words" + (
        f", detected {language}" if language else ""
    )
    out = args.get("out")
    if out:
        target = _resolve(out, cwd)
        target.parent.mkdir(parents=True, exist_ok=True)
        body = (
            target.read_text(encoding="utf8")
            if target.exists() and args.get("append")
            else ""
        )
        text = body + "\n".join(t for _, _, t in segments) + "\n"
        target.write_text(text, encoding="utf8")
        outputs.append(target)
        return f"{head} → {target.name}", outputs, segments, language
    return head, outputs, segments, language


# ---------------------------------------------------------------- the sound track


def _silent_plan(profile: dict, dur: float, trim: bool) -> list[tuple[float, float]]:
    """The spans worth keeping: everything but the silence (as (start, end) pairs over the whole clip)."""
    if not profile.get("silence"):
        return []
    keep, at = [], 0.0
    for start, end in profile["silence"]:
        if start > at + 0.25:
            keep.append((at, start))
        at = max(at, end)
    if dur and at + 0.25 < dur:
        keep.append((at, dur))
    if not keep:
        return []
    total = sum(e - s for s, e in keep)
    if trim and dur and total < 1.0:  # all silence: nothing worth keeping
        return []
    return [(round(s, 2), round(e, 2)) for s, e in keep]


def _cut_spans(video: Path, keep: list[tuple[float, float]], out: Path) -> None:
    """Keep just `keep`: one atrim per span, joined in one ffmpeg pass. The picture rides along when
    there is one (the spans are cut out of the whole clip, not only its sound)."""
    info = probe(video)
    has_video = bool(info["vcodec"])
    parts, labels = [], []
    for n, (start, end) in enumerate(keep):
        parts.append(f"[0:a]atrim={start}:{end},asetpts=PTS-STARTPTS[a{n}]")
        if has_video:
            parts.append(f"[0:v]trim={start}:{end},setpts=PTS-STARTPTS[v{n}]")
            labels.append(f"[v{n}][a{n}]")
        else:
            labels.append(f"[a{n}]")
    out_labels = "[v][a]" if has_video else "[a]"
    parts.append(
        "".join(labels)
        + f"concat=n={len(keep)}:v={1 if has_video else 0}:a=1{out_labels}"
    )
    maps = ["-map", "[v]", "-map", "[a]"] if has_video else ["-map", "[a]"]
    _run(
        [
            "-i",
            str(video),
            "-filter_complex",
            ";".join(parts),
            *maps,
            *_codec(out),
            str(out),
        ],
        "cut the silent parts out",
    )


def _codec(out: Path) -> list[str]:
    """The output options for a cut: the source's own codecs (CODECS), or plain PCM when unknown."""
    return list(CODECS.get(out.suffix.lower(), []))


def sound(args: dict, cwd: str) -> tuple[str, list]:
    """Info about the sound track, and one undoable change: cut the silence out."""
    path = _resolve(args.get("path"), cwd)
    if not path.is_file():
        raise LookError(f"no such file: {path}")
    info = probe(path)
    if not info["acodec"]:
        raise LookError(f"{path.name} has no sound track")
    profile = loudness_profile(path, info)
    lines = [
        f"sound: {info['acodec']}"
        + (f" {info['rate'] // 1000} kHz" if info["rate"] else "")
        + (f", {info['channels']}" if info["channels"] else "")
    ]
    if "mean_db" in profile:
        lines.append(
            f"level: mean {profile['mean_db']:g} dB, peak {profile.get('peak_db', 0):g} dB"
        )
    if profile.get("silence_share"):
        spans = ", ".join(f"{_clock(s)}–{_clock(e)}" for s, e in profile["silence"][:8])
        lines.append(
            f"silence: {profile['silence_share'] * 100:.0f}% of the clip ({spans}"
            + (", …" if len(profile["silence"]) > 8 else "")
            + ")"
        )
    else:
        lines.append("silence: none found (threshold -35 dB)")
    if info["duration"]:
        spans = _loud_spans(path, info["duration"])
        if spans:
            lines.append(
                "loudest parts: "
                + ", ".join(f"{_clock(a)}–{_clock(b)}" for a, b in spans)
            )
    if not args.get("trim"):
        return "\n".join(lines), []
    keep = _silent_plan(profile, info["duration"] or 0.0, True)
    if not keep:
        return "\n".join(
            lines
        ) + "\n(no silence worth cutting — nothing would be left)", []
    out = _cut_out(args, cwd, path)
    _cut_spans(path, keep, out)
    span_list = " ".join(f"{s:.2f},{e:.2f}" for s, e in keep)
    note = _record_change(path, out, cwd, span_list)
    return (
        "\n".join(lines)
        + f"\ncut {len(profile['silence'])} silent span(s): {_clock(probe(path)['duration'])} → "
        + _describe_out(out)
        + note,
        [out],
    )


def _cut_out(args: dict, cwd: str, path: Path) -> Path:
    """Where the silence-cut copy goes: `out` when given, else <stem>-nosilence<ext> beside the source."""
    if args.get("out"):
        p = Path(str(args["out"])).expanduser()
        return p if p.is_absolute() else Path(cwd) / p
    return path.with_name(f"{path.stem}-nosilence{path.suffix or '.mp4'}")


def _describe_out(out: Path) -> str:
    i = probe(out)
    return f"{out.name} {_clock(i['duration'])}"


def _record_change(src: Path, out: Path, cwd: str, spec: str) -> str:
    """One undo record for what this tool changed, in the `.files` journal's own shape.

    Returns a note when the record could not be written — a cut the user cannot undo is worth saying
    out loud, not hiding in a log."""
    try:
        from . import files as files_mod

        files_mod.record_undo(
            cwd, out, f"hexiel __audio-cut {spec} --keep", source=str(src)
        )
        return ""
    except Exception as exc:  # noqa: BLE001 - only the note is lost, never the file
        return f"\n(could not write the undo record: {exc})"


def audio_assets(args: dict, cwd: str) -> tuple[str, list]:
    """Trim, join, normalise and convert audio, and remove the silence — the ops the video tool lacks.

    `op=audio` in videotools covers extract/normalize/replace; this adds a real trim (start/end or the
    silent parts), a join of several files into one track, and a convert with a size/quality choice."""
    action = str(args.get("action") or "info").lower()
    paths = args.get("paths") or ([args["path"]] if args.get("path") else [])
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        raise LookError("give `path` (or `paths` for join)")
    ins = [_resolve(p, cwd) for p in paths]
    for p in ins:
        if not p.is_file():
            raise LookError(f"no such file: {p}")
    if action == "info":
        lines = [_describe_out(p) for p in ins]
        return "audio asset(s): " + "; ".join(lines), []
    if action == "join":
        out = _out_audio(args, cwd, ins[0], "joined")
        cmd: list[str] = []
        for p in ins:
            cmd += ["-i", str(p)]
        labels = "".join(f"[{n}:a]" for n in range(len(ins)))
        chain = f"{labels}concat=n={len(ins)}:v=0:a=1[a]"
        _run(
            [
                *cmd,
                "-filter_complex",
                chain,
                "-map",
                "[a]",
                *_audio_codec(out),
                str(out),
            ],
            "join the audio",
        )
        return f"joined {len(ins)} file(s) → {_describe_out(out)}", [out]
    if action == "normalize":
        out = _out_audio(args, cwd, ins[0], "normalized")
        _run(
            [
                "-i",
                str(ins[0]),
                "-af",
                "loudnorm=I=-16:TP=-1.5:LRA=11",
                *_audio_codec(out),
            ],
            "normalise the loudness",
        )
        return f"normalised loudness (−16 LUFS) → {_describe_out(out)}", [out]
    if action == "convert":
        fmt = str(args.get("format") or "mp3").lstrip(".")
        out = _out_audio(args, cwd, ins[0], "converted", f".{fmt}")
        _run(["-i", str(ins[0]), *_audio_codec(out), str(out)], "convert the audio")
        return f"converted → {_describe_out(out)}", [out]
    if action == "trim":
        start = args.get("start")
        end = args.get("end")
        if start is None and end is None:
            raise LookError("trim needs start and/or end")
        out = _out_audio(args, cwd, ins[0], "trimmed")
        cmd = (["-ss", str(start)] if start is not None else ["-ss", "0"]) + [
            "-i",
            str(ins[0]),
        ]
        if end is not None:
            cmd += [
                "-to",
                str(float(end) - (float(start or 0) if start is not None else 0)),
            ]
        _run([*cmd, *_audio_codec(out), str(out)], "trim the audio")
        return f"trimmed → {_describe_out(out)}", [out]
    if action == "denoise":
        out = _out_audio(args, cwd, ins[0], "denoised")
        strength = float(args.get("strength") or 0.21)
        _run(
            [
                "-i",
                str(ins[0]),
                "-af",
                f"afftdn=nr={max(0.01, min(0.97, strength))}:nf=-25,highpass=f=80",
                *_audio_codec(out),
                str(out),
            ],
            "clean up the noise",
        )
        return f"denoised (fft nr={strength:g}) → {_describe_out(out)}", [out]
    raise LookError("action must be info, trim, join, normalize, convert or denoise")


def _audio_codec(out: Path) -> list[str]:
    return list(CODECS.get(out.suffix.lower(), ["-c:a", "libmp3lame", "-q:a", "2"]))


def _out_audio(
    args: dict, cwd: str, src: Path, suffix: str, ext: str | None = None
) -> Path:
    if args.get("out"):
        p = Path(str(args["out"])).expanduser()
        p = p if p.is_absolute() else Path(cwd) / p
    else:
        p = src.with_name(f"{src.stem}-{suffix}{ext or src.suffix or '.mp3'}")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------- describe: what is in this video?


def _named_colours(detail: str) -> str:
    for line in detail.splitlines():
        if re.match(r"\s*(colours|dominant colours)\s*:", line, re.IGNORECASE):
            return line.split(":", 1)[1].strip()[:80]
    return ""


def describe(args: dict, cwd: str) -> tuple[str, list]:
    """Frames at the scene changes → a card per frame (kind, colours, text) + contact sheets, plus the sound.

    This is a video *described in words a text-only model can act on*: the shots in order, what each
    one is, the words on screen, and what is said. No vision model is involved."""
    path = _resolve(args.get("path"), cwd)
    if not path.is_file():
        raise LookError(f"no such file: {path}")
    info = probe(path)
    every = _bounded("every", args.get("every") or 0, 0, 3600)
    wants = _bounded("frames", args.get("frames") or MAX_FRAMES, 1, MAX_FRAMES)
    folder = _frames_dir(args.get("out"), cwd, path.stem)
    cut = bool(info["vcodec"])
    stills = _grab(path, scene_times(path, info), folder) if cut else []
    if (
        not stills
    ):  # no cuts found (a talking head, a screen recording): sample it evenly
        cut = False
        span = max(0.0, (info["duration"] or 0.0) - 0.2)
        step = every or (max(1.0, span / max(1, wants - 1)) if span else 1.0)
        n = min(wants, int(span / step) + 1) if step else 1
        stills = _grab(path, [min(span, i * step) for i in range(max(1, n))], folder)
    sheet = _sheet(path, stills, args, cwd, info, every)
    from . import image_desc

    cards = [image_desc.describe_image(p) for p in stills]
    heard, _segments, _language = _heard(path, args, cwd, info)
    body = _story(
        path, info, sheets=sheet, cards=cards, stills=stills, heard=heard, cut=cut
    )
    outputs = [*sheet, *stills[:4]]
    return body, outputs


def _sheet(
    video: Path, stills: list[Path], args: dict, cwd: str, info: dict, every: int
) -> list[Path]:
    """Contact sheets: the frames side by side, so one look covers the whole clip."""
    if not stills or args.get("sheet") is False:
        return []
    from . import imagetools

    made: list[Path] = []
    folder = stills[0].parent
    per = 8
    for n in range(min(MAX_SHEETS, (len(stills) + per - 1) // per)):
        batch = stills[n * per : (n + 1) * per]
        if len(batch) < 2:
            continue
        out = folder / f"{video.stem}-contact-sheet-{n + 1}.png"
        _text, outs, err = imagetools.run(
            {
                "op": "combine",
                "paths": [str(p) for p in batch],
                "labels": False,
                "cell": SHEET_CELL,
                "columns": 4,
                "out": str(out),
                "background": "#101010",
            },
            cwd,
        )
        if not err:
            made += [Path(o) for o in outs]
    return made


def _heard(path: Path, args: dict, cwd: str, info: dict) -> tuple[str, list, str]:
    """The transcript, when transcription was asked for and an engine is installed. Never fatal."""
    if not args.get("transcribe"):
        return "", [], ""
    if not info["acodec"]:
        return "(no sound track to transcribe)", [], ""
    try:
        _head, outs, segments, language = transcribe(path, args, cwd, info)
    except (LookError, VideoError, OSError) as exc:
        return f"(could not transcribe: {exc})", [], ""
    words = " ".join(t for _, _, t in segments).strip()
    return (words[:1400] or "(nothing intelligible was said)"), outs, language


def _story(
    path: Path,
    info: dict,
    sheets: list,
    cards: list,
    stills: list,
    heard: str,
    cut: bool = True,
) -> str:
    """The description: what kind of clip it is, how it is cut, then each shot in order."""
    parts = [
        f"{path.name}: {_clock(info['duration'])}"
        + (f" {info['width']}×{info['height']}" if info["width"] else "")
        + f" {info['vcodec'] or 'no picture'}"
        + (f" + {info['acodec']} audio" if info["acodec"] else ", silent")
        + f", {info['size'] / 1024 / 1024:.1f} MB"
    ]
    if stills and cut:
        parts.append(f"{len(stills)} shot(s) sampled at the scene changes")
    elif stills:
        parts.append(
            f"one continuous shot (no cuts found) — {len(stills)} even sample(s)"
        )
    if sheets:
        parts.append(f"contact sheet(s): {', '.join(s.name for s in sheets)}")
    if heard:
        parts.append("said: " + heard)
    if info["acodec"]:
        profile = loudness_profile(path, info)
        if profile.get("silence_share") is not None:
            parts.append(
                f"sound: {profile['silence_share'] * 100:.0f}% silence"
                + (f", mean {profile['mean_db']:g} dB" if "mean_db" in profile else "")
            )
    for n, card in enumerate(cards, 1):
        when = ""
        still = stills[n - 1] if n <= len(stills) else None
        m = re.search(r"-(\d+)s\.jpg$", str(still or ""))
        if m:
            when = f"at {_clock(float(m[1]))}: "
        parts.append(f"  {n}. {when}{summary(card)}")
    return "\n".join(parts)


def summary(card: str) -> str:
    """One line out of an image card: what the picture is, the words on it, and its colours."""
    kind = colours = text = ""
    for line in card.splitlines():
        low = line.strip().lower()
        if not kind and re.match(r"(this (looks|is)|scene)\b", low):
            kind = line.strip().rstrip(".")
        elif not colours and low.startswith("colours:"):
            colours = line.split(":", 1)[1].strip()[:70]
        elif not text and re.match(r"(text|it says):", low):
            said = line.split(":", 1)[1].strip()
            text = (
                "" if said.lower().startswith("no text") else f'it says: "{said[:110]}"'
            )
    bits = [kind or card.splitlines()[0][:110], text]
    if colours:
        bits.append(f"colours {colours}")
    return " — ".join(b for b in bits if b)


# ---------------------------------------------------------------- the ops and the tool


def run(args: dict, cwd: str) -> tuple[str, list, bool]:
    """(text, outputs, is_error) for the tool."""
    op = str(args.get("op") or "describe").lower()
    fn = OPS.get(op)
    if fn is None:
        return f"error: op must be one of {', '.join(OPS)}", [], True
    try:
        text, outputs = fn(args, cwd)
    except LookError as exc:
        return f"error: {exc}", [], True
    except VideoError as exc:
        return f"error: {exc}", [], True
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return f"error: {type(exc).__name__}: {exc}", [], True
    return text, outputs, False


def _transcript(args: dict, cwd: str) -> tuple[str, list]:
    """The words in the clip: text back to the model, an .srt beside the video (or wherever `out` says)."""
    path = _resolve(args.get("path"), cwd)
    if not path.is_file():
        raise LookError(f"no such file: {path}")
    head, outputs, segments, _language = transcribe(path, args, cwd)
    if not segments:
        return "nothing intelligible was said in " + path.name, outputs
    body = "\n".join(f"[{_clock(s)}] {t.strip()}" for s, _e, t in segments[:80])
    more = f"\n… {len(segments) - 80} more segment(s)" if len(segments) > 80 else ""
    return f"{head}\n{body}{more}", outputs


def tool_def():
    from .tools import ToolDef, ToolResult

    params = {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": list(OPS)},
            "path": {"type": "string", "description": "the video or audio file"},
            "paths": {
                "description": "audio join: the files, in order",
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
            },
            "action": {
                "type": "string",
                "enum": ["info", "trim", "join", "normalize", "denoise", "convert"],
            },
            "transcribe": {
                "type": "boolean",
                "description": "describe: also transcribe the speech",
            },
            "model": {
                "type": "string",
                "description": "speech model: tiny, base, small, medium, large-v3",
            },
            "language": {
                "type": "string",
                "description": "spoken language (auto when omitted)",
            },
            "trim": {
                "type": "boolean",
                "description": "sound: cut the silent parts out",
            },
            "start": {"type": ["string", "number"]},
            "end": {"type": ["string", "number"]},
            "format": {"type": "string"},
            "strength": {"type": "number"},
            "frames": {
                "type": "integer",
                "description": "describe: how many frames to take (default 16, cap 16)",
            },
            "every": {
                "type": "number",
                "description": "describe: seconds between frames when there are no cuts",
            },
            "sheet": {
                "type": "boolean",
                "description": "describe: draw contact sheets (default true)",
            },
            "srt": {
                "type": "boolean",
                "description": "transcript: write an .srt next to the video (default true)",
            },
            "append": {"type": "boolean"},
            "out": {"type": "string"},
        },
        "required": ["op"],
    }

    def run_tool(args, ctx):
        text, outputs, is_error = run(args, ctx.cwd)
        return ToolResult(text=text, is_error=is_error, outputs=outputs)

    return ToolDef("look", DESCRIPTION, params, run=run_tool)


OPS = {
    "describe": describe,
    "transcript": _transcript,
    "sound": sound,
    "audio": audio_assets,
}

DESCRIPTION = (
    "Understand a video or audio file with no vision model: op=describe writes what is in the clip in "
    "words — shot list (each frame's kind, text and colours), contact sheet(s), sound profile — from "
    "frames at the scene changes; op=transcript turns the speech into text and an .srt subtitle file "
    "(faster-whisper or whisper.cpp when installed, local only); op=sound profiles the sound track and "
    "trim=true cuts the silence out; op=audio works on audio files (info, trim start/end, join, "
    "normalize, denoise, convert). Everything runs locally and needs no model key; the media viewer "
    "shows the sheets. `frames`, `every` and `out` shape the output."
)
