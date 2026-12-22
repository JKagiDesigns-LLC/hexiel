"""`look`: see a video without a vision model (scene changes → cards + sheets), sound profile, audio ops.

Real ffmpeg, tiny generated clips, no network and no model. The speech-to-text engine is optional, so
that path is checked with a fake engine rather than skipped silently."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import videolook as V
from hexiel import videotools as vt

try:
    FFMPEG = vt.ffmpeg_exe()
except vt.VideoError:  # pragma: no cover - ffmpeg is a hard dependency of the package
    FFMPEG = None
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="no ffmpeg")


def _ff(*args):
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def silent_clip(
    tmp_path, name="cuts.mp4", colours=("blue", "green", "yellow"), seconds=2
):
    """A clip of solid-colour scenes with a word drawn on each: real cuts, real text."""
    parts = []
    for i, colour in enumerate(colours):
        p = tmp_path / f"part-{i}.mp4"
        _ff(
            "-f",
            "lavfi",
            "-i",
            f"color={colour}:size=480x270:duration={seconds}",
            "-vf",
            f"drawtext=text='scene {i + 1}':fontsize=40:fontcolor=white:x=20:y=20",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(p),
        )
        parts.append(p)
    out = tmp_path / name
    args = ["-i", str(parts[0])]
    for p in parts[1:]:
        args += ["-i", str(p)]
    chain = (
        "".join(f"[{i}:v]" for i in range(len(parts)))
        + f"concat=n={len(parts)}:v=1:a=0[v]"
    )
    _ff(
        *args,
        "-filter_complex",
        chain,
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(out),
    )
    return out


def talking_clip(tmp_path, name="talk.mp4"):
    """A clip with a tone, a silence in the middle and a tone again: the silence cut has something to find."""
    out = tmp_path / name
    _ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x180:rate=15:duration=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(tmp_path / "loud.mp4"),
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=black:size=320x180:rate=15:duration=2",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=mono:d=2",
        "-shortest",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(tmp_path / "quiet.mp4"),
    )
    _ff(
        "-i",
        str(tmp_path / "loud.mp4"),
        "-i",
        str(tmp_path / "quiet.mp4"),
        "-i",
        str(tmp_path / "loud.mp4"),
        "-filter_complex",
        "[0:v][0:a][1:v][1:a][2:v][2:a]concat=n=3:v=1:a=1[v][a]",
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(out),
    )
    return out


def _with_a_silent_gap(tmp_path, name="gap.mp3"):
    """A 6-second mp3 that is loud, silent, loud: the silence cut has something real to find."""
    for n, src in (
        (1, "sine=frequency=440:duration=2"),
        (2, "anullsrc=r=44100:cl=mono:d=2"),
        (3, "sine=frequency=440:duration=2"),
    ):
        _ff(
            "-f",
            "lavfi",
            "-i",
            src,
            "-t",
            "2",
            "-c:a",
            "libmp3lame",
            str(tmp_path / f"g{n}.mp3"),
        )
    out = tmp_path / name
    _ff(
        "-i",
        str(tmp_path / "g1.mp3"),
        "-i",
        str(tmp_path / "g2.mp3"),
        "-i",
        str(tmp_path / "g3.mp3"),
        "-filter_complex",
        "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
        "-map",
        "[a]",
        str(out),
    )
    return out


def run(tmp_path, **args):
    text, outputs, err = V.run(args, str(tmp_path))
    assert not err, text
    return text, outputs


# ---------------------------------------------------------------- scene detection


def test_scene_times_find_the_cuts(tmp_path):
    clip = silent_clip(tmp_path)
    times = V.scene_times(clip)
    assert 1.5 < times[0] < 2.5 and 3.5 < times[1] < 4.5, times


def test_scene_times_are_bounded(tmp_path):
    clip = silent_clip(
        tmp_path, colours=tuple(f"#{n:02x}0000" for n in range(4, 20)), seconds=1
    )
    assert len(V.scene_times(clip, most=5)) <= 5


def test_no_cuts_is_an_even_sample(tmp_path, monkeypatch):
    clip = silent_clip(tmp_path, name="one.mp4", colours=("blue",), seconds=3)
    monkeypatch.setattr(V, "scene_times", lambda *a, **k: [])
    text, outputs = run(tmp_path, op="describe", path=str(clip), frames=3)
    assert "one continuous shot" in text
    assert sum(1 for _ in (tmp_path / "one-look").glob("*.jpg")) == 3
    assert outputs[0].suffix == ".jpg" or outputs[0].name.endswith(".png")


# ---------------------------------------------------------------- describe


def test_describe_names_each_shot_and_its_colour(tmp_path):
    clip = silent_clip(tmp_path)
    text, outputs = run(tmp_path, op="describe", path=str(clip))
    assert "2 shot(s) sampled at the scene changes" in text
    assert "at 0:02:" in text and "at 0:04:" in text
    assert "green" in text.split("at 0:02:")[1][:200].lower()
    sheets = [o for o in outputs if o.name.endswith(".png")]
    assert sheets and sheets[0].name == "cuts-contact-sheet-1.png"


def test_describe_says_silent_and_needs_no_transcript(tmp_path):
    clip = silent_clip(tmp_path)
    text, _ = run(tmp_path, op="describe", path=str(clip), transcribe=True)
    assert "silent" in text
    assert "no sound track to transcribe" in text


def test_summary_is_one_line_per_shot():
    assert V.summary("stub") == "stub"
    assert V.summary("this looks like a chart.\ncolours: blue 80% 12%") == (
        "this looks like a chart — colours blue 80% 12%"
    )
    assert (
        V.summary(
            "320x180 px png\ntext: hello world\nthis looks like a screenshot of a terminal"
        )
        == 'this looks like a screenshot of a terminal — it says: "hello world"'
    )


def test_describe_reads_the_letters_in_a_frame(tmp_path):
    """Big black words on white: OCR reads them when tesseract is here, and the card says honestly when not."""
    from hexiel import image_desc

    frame = tmp_path / "words.png"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=white:size=640x200:duration=1",
        "-vf",
        "drawtext=text='INVOICE 42':fontsize=64:fontcolor=black:x=40:y=60",
        "-frames:v",
        "1",
        str(frame),
    )
    card = image_desc.describe_image(frame)
    assert ("INVOICE" in card) or ("no text" in card.lower())


def test_describe_on_a_sound_track_reports_the_profile(tmp_path):
    clip = talking_clip(tmp_path)
    text, _ = run(tmp_path, op="describe", path=str(clip), frames=4)
    assert "sound:" in text and "silence" in text


def test_missing_file_is_a_plain_error(tmp_path):
    text, outputs, err = V.run({"op": "describe", "path": "nope.mp4"}, str(tmp_path))
    assert err and "no such file" in text and outputs == []


def test_unknown_op_lists_the_ops(tmp_path):
    text, _, err = V.run({"op": "watch", "path": "x.mp4"}, str(tmp_path))
    assert err and "describe" in text and "transcript" in text


# ---------------------------------------------------------------- sound


def test_sound_profile_and_silence_cut(tmp_path):
    clip = talking_clip(tmp_path)
    text, _ = run(tmp_path, op="sound", path=str(clip))
    assert "sound: aac" in text and "silence:" in text
    # The clip is 2 s of silence in 6 s -> 33.3%, which sits exactly on the
    # rounding boundary: ffmpeg versions differ by a hundredth in what
    # silencedetect reports, and the code rounds to 2 dp before printing
    # (`silence_share` -> `*100:.0f`), so 33 and 34 are both correct. Assert the
    # real property - a third of this clip is silent - not one version's digit.
    pct = re.search(r"silence: (\d+)% of the clip", text)
    assert pct, text
    assert 32 <= int(pct.group(1)) <= 35, text
    text, outputs = run(tmp_path, op="sound", path=str(clip), trim=True)
    assert outputs and outputs[0].name == "talk-nosilence.mp4"
    assert "cut 1 silent span(s)" in text and "0:06 →" in text
    after = vt.probe(outputs[0])["duration"]
    assert 3.4 < after < 4.4, after  # the 2 s of silence is gone


def test_sound_trim_keeps_the_audio_format(tmp_path):
    """A tone with a gap in it: the cut must come back as the same kind of file, not a broken one."""
    keep_me = tmp_path / "gap.wav"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:a",
        "pcm_s16le",
        str(tmp_path / "t1.wav"),
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=mono:d=2",
        "-t",
        "2",
        str(tmp_path / "t2.wav"),
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:a",
        "pcm_s16le",
        str(tmp_path / "t3.wav"),
    )
    _ff(
        "-i",
        str(tmp_path / "t1.wav"),
        "-i",
        str(tmp_path / "t2.wav"),
        "-i",
        str(tmp_path / "t3.wav"),
        "-filter_complex",
        "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
        "-map",
        "[a]",
        str(keep_me),
    )
    text, outputs = run(tmp_path, op="sound", path=str(keep_me), trim=True)
    assert text.startswith("sound: pcm_s16le")
    assert (
        outputs
        and outputs[0].suffix == ".wav"
        and outputs[0].name == "gap-nosilence.wav"
    )
    assert 3.3 < vt.probe(outputs[0])["duration"] < 4.3


# ---------------------------------------------------------------- audio assets


def test_audio_info_trim_join_and_convert(tmp_path):
    a, b = tmp_path / "a.mp3", tmp_path / "b.mp3"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:a",
        "libmp3lame",
        str(a),
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=660:duration=1",
        "-c:a",
        "libmp3lame",
        str(b),
    )
    text, _ = run(tmp_path, op="audio", action="info", path=str(a))
    assert "a.mp3" in text and "0:02" in text
    _, outs = run(tmp_path, op="audio", action="trim", path=str(a), start=0, end=1)
    assert 0.7 < vt.probe(outs[0])["duration"] < 1.4
    _, outs = run(tmp_path, op="audio", action="join", paths=[str(a), str(b)])
    assert 2.7 < vt.probe(outs[0])["duration"] < 3.4
    _, outs = run(tmp_path, op="audio", action="convert", path=str(a), format="wav")
    assert outs[0].suffix == ".wav"
    _, outs = run(tmp_path, op="audio", action="denoise", path=str(a))
    assert outs[0].name == "a-denoised.mp3"


def test_audio_actions_reject_nonsense(tmp_path):
    a = tmp_path / "a.mp3"
    _ff("-f", "lavfi", "-i", "sine=duration=1", "-c:a", "libmp3lame", str(a))
    text, _, err = V.run(
        {"op": "audio", "action": "sing", "path": str(a)}, str(tmp_path)
    )
    assert err and "action must be" in text
    text, _, err = V.run(
        {"op": "audio", "action": "trim", "path": str(a)}, str(tmp_path)
    )
    assert err and "start" in text


def test_audio_cut_records_an_undo_entry(tmp_path):
    """A cut the user cannot undo is worse than no cut: the record says how to get the original back."""
    gap = _with_a_silent_gap(tmp_path)
    text, outputs = run(tmp_path, op="sound", path=str(gap), trim=True)
    journal = tmp_path / ".hexiel" / "file-undo.jsonl"
    assert journal.exists(), text
    recorded = journal.read_text()
    assert "audio-cut" in recorded and outputs[0].name in recorded
    from hexiel import files
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    assert "external" in files._files({"op": "undo_history"}, ctx).text


# ---------------------------------------------------------------- transcript


def test_transcribe_without_an_engine_names_the_install(tmp_path, monkeypatch):
    clip = talking_clip(tmp_path)
    monkeypatch.setattr(V, "whisper_cmd", lambda: None)
    text, _, err = V.run({"op": "transcript", "path": str(clip)}, str(tmp_path))
    assert err and "faster-whisper" in text


def test_transcribe_writes_an_srt_when_an_engine_exists(tmp_path, monkeypatch):
    clip = talking_clip(tmp_path)
    said = [(0.5, 1.5, "hello there"), (1.5, 2.5, "second line")]
    monkeypatch.setattr(V, "whisper_cmd", lambda: ["fake-whisper"])
    monkeypatch.setattr(V, "_whisper_cli", lambda *a, **k: (said, "en"))
    text, outputs, err = V.run({"op": "transcript", "path": str(clip)}, str(tmp_path))
    assert not err and "2 segment(s), 4 words" in text and "[0:00] hello there" in text
    srt = tmp_path / "talk.srt"
    assert srt in outputs and "00:00:00,500 --> 00:00:01,500" in srt.read_text()


def test_srt_time_and_roundtrip():
    assert V._srt_time(3661.5) == "01:01:01,500"
    body = V._segments_to_srt([(1.0, 2.0, "one"), (2.0, 3.5, "two")])
    assert V._parse_srt(body) == [(1.0, 2.0, "one"), (2.0, 3.5, "two")]


# ---------------------------------------------------------------- the tool definition


def test_tool_definition_is_wired():
    tool = V.tool_def()
    assert tool.name == "look"
    assert set(tool.parameters["properties"]["op"]["enum"]) == {
        "describe",
        "transcript",
        "sound",
        "audio",
    }
    assert tool.readonly is False  # sound trim / audio ops write files


def test_video_tool_exposes_look(tmp_path):
    assert "look" in vt.OPS
    text, outputs, err = vt.run(
        {"op": "look", "path": str(silent_clip(tmp_path))}, str(tmp_path)
    )
    assert not err and "shot(s)" in text and outputs


def test_video_look_reports_errors_as_errors(tmp_path):
    text, outputs, err = vt.run({"op": "look", "path": "nope.mp4"}, str(tmp_path))
    assert err and text.startswith("error:") and outputs == []


def test_media_group_includes_look():
    from hexiel import toolsets

    names = [t.name for t in toolsets._group_tools("media")]
    assert names == ["image", "video", "look"]
