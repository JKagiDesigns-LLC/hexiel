"""`image_desc` — the image description that needs no vision model: PIL, header parsing, k-means colours, EXIF
and optional OCR. Every image here is built in the test, so no fixture or network is needed."""

import builtins
import struct
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import image_desc as idesc


def make(tmp_path, name="a.png", size=(200, 120), color="white", fmt=None):
    img = Image.new("RGB", size, color)
    path = tmp_path / name
    img.save(path, format=fmt)
    return path


@pytest.fixture
def no_pil(monkeypatch):
    """Pillow gone: this is the CI/venv-without-extras path, where only the file header can be read."""
    real = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("PIL not installed")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)


def _stub_tesseract(monkeypatch, text="On branch main\nnothing to commit"):
    """A fake tesseract on PATH: the OCR path is exercised without the real binary being installed."""
    import shutil
    import subprocess

    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/bin/tesseract" if name == "tesseract" else None,
    )

    class Done:
        stdout = text.encode()

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done())
    return text


# ---------------------------------------------------------------- size and format


def test_describes_a_real_png_with_size_colours_and_a_conclusion(tmp_path):
    text = idesc.describe_image(
        str(make(tmp_path, size=(400, 300), color=(200, 20, 20)))
    )
    assert "400x300 px png" in text
    assert "#c81414" in text  # the exact colour, so the model can trust it
    assert "100%" in text
    assert (
        "almost entirely light red" in text
    )  # says what the picture IS, not just its numbers
    assert text.endswith(
        "(described by hexiel itself, with Python only — no vision model was asked)"
    )
    assert "manifest" not in text.lower()


def test_a_colourful_image_is_called_a_photo_and_a_flat_one_is_not(tmp_path):
    img = Image.new("RGB", (240, 160))
    draw = ImageDraw.Draw(img)
    for y in range(160):
        draw.line((0, y, 240, y), fill=(30 + y, 200 - y, 90 + (y * 3) % 160))
    path = tmp_path / "gradient.png"
    img.save(path)
    text = idesc.describe_image(str(path))
    assert "colourful" in text and "colours: " in text

    flat = idesc.describe_image(str(make(tmp_path, name="flat.png", color="white")))
    assert "plain image, almost entirely white" in flat


def test_reports_that_a_picture_is_very_tall(tmp_path):
    text = idesc.describe_image(str(make(tmp_path, name="page.png", size=(200, 900))))
    assert "very wide or very tall" in text


def test_text_is_quoted_when_ocr_is_available(tmp_path, monkeypatch):
    _stub_tesseract(monkeypatch)
    text = idesc.describe_image(str(make(tmp_path, size=(300, 100))))
    assert "text in it: On branch main / nothing to commit" in text


def test_no_ocr_says_so_instead_of_inventing_text(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    text = idesc.describe_image(str(make(tmp_path)))
    assert "no text read" in text and "text in it" not in text


# ---------------------------------------------------------------- header-only fallback


def test_size_comes_from_the_header_without_pillow(tmp_path, no_pil):
    for name, size in (
        ("a.png", (320, 200)),
        ("b.gif", (64, 48)),
        ("c.jpg", (300, 220)),
        ("d.bmp", (32, 24)),
    ):
        path = make(tmp_path, name=name, size=size)
        assert f"{size[0]}x{size[1]} px" in idesc.describe_image(str(path))


def test_a_png_header_the_old_way(tmp_path, no_pil):
    path = tmp_path / "raw.png"
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", 7, 9)
        + b"\x08\x02\x00\x00\x00"
    )
    assert "7x9 px png" in idesc.describe_image(str(path))


def test_bad_input_is_an_error_and_the_tool_reports_it(tmp_path):
    with pytest.raises(FileNotFoundError):
        idesc.describe_image(str(tmp_path / "missing.png"))
    assert idesc.describe_file(str(tmp_path / "missing.png")).startswith("error: ")
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert idesc.describe_file(str(empty)).startswith("error: ")


def test_an_unknown_format_still_describes_what_it_can(tmp_path):
    path = tmp_path / "note.txt"
    path.write_text("this is not an image at all")
    text = idesc.describe_image(str(path))
    assert "could not read its size" in text and text.strip()


# ---------------------------------------------------------------- metadata


def test_exif_and_gps_are_named(tmp_path):
    img = Image.new("RGB", (80, 60), "white")
    exif = img.getexif()
    exif[0x010F] = "PhoneCo"  # Make
    exif[0x0110] = "PhoneCo 9"  # Model
    gps = exif.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (51.5074, 0.0, 0.0)  # a GPSCoordinate as Pillow writes it back
    gps[3] = "W"
    gps[4] = (0.1278, 0.0, 0.0)
    path = tmp_path / "photo.jpg"
    img.save(path, exif=exif)
    text = idesc.describe_image(str(path))
    assert "camera: Make PhoneCo" in text and "has EXIF metadata" in text
    assert "gps: 51.50740, -0.12780" in text


# ---------------------------------------------------------------- colours and helpers


def test_colour_names_are_words_a_reader_can_picture():
    assert idesc._colour_name((255, 255, 255)) == "white"
    assert idesc._colour_name((0, 0, 0)) == "black"
    assert idesc._colour_name((128, 128, 128)) == "grey"
    assert idesc._colour_name((200, 30, 30)) == "light red"
    assert idesc._colour_name((20, 40, 120)) == "blue"
    assert (
        idesc._colour_name((250, 250, 200)) == "light greyish yellow"
    )  # saturation 0.20: mostly white
    assert idesc._colour_name((250, 230, 40)) == "light yellow"


def test_kmeans_finds_the_two_colours_and_their_shares():
    samples = [(255, 0, 0)] * 300 + [(0, 0, 255)] * 100
    clusters = idesc._kmeans(samples, 4)
    assert len(clusters) == 2
    (first, first_share), (second, second_share) = clusters
    assert first == (0, 0, 255) and first_share == pytest.approx(
        0.25, abs=0.01
    )  # darkest first
    assert second == (255, 0, 0) and second_share == pytest.approx(0.75, abs=0.01)


def test_kmeans_is_deterministic():
    samples = [(x % 256, (x * 7) % 256, (x * 13) % 256) for x in range(500)]
    assert idesc._kmeans(list(samples), 4) == idesc._kmeans(list(samples), 4)


def test_header_size_of_each_format(tmp_path):
    for name, size in (
        ("a.png", (11, 13)),
        ("b.gif", (5, 7)),
        ("c.jpg", (400, 300)),
        ("d.bmp", (9, 9)),
    ):
        data = make(tmp_path, name=name, size=size).read_bytes()
        assert idesc.header_size(data) == size
    assert idesc.header_size(b"not an image") is None


# ---------------------------------------------------------------- the tool


class _Ctx:
    def __init__(self, cwd):
        self.cwd = str(cwd)


def test_the_description_counts_people_when_the_detector_is_installed(
    tmp_path, monkeypatch
):
    """The ticket's own wording: "how many people are in this photo?". The face detector answers it, and its
    absence only makes the description shorter — never an error."""
    from hexiel import faces

    monkeypatch.setattr(faces, "available", lambda: True)
    monkeypatch.setattr(
        faces, "detect", lambda img, auto_download=False: [(0.4, 0.4, 0.2, 0.2)]
    )
    img = tmp_path / "two.png"
    Image.new("RGB", (40, 40), "#336699").save(img, "PNG")
    assert "people: 1 face (middle-centre)" in idesc.describe_file(str(img))


def test_the_description_has_no_people_line_without_the_detector(tmp_path, monkeypatch):
    from hexiel import faces

    monkeypatch.setattr(faces, "available", lambda: False)
    img = tmp_path / "one.png"
    Image.new("RGB", (40, 40), "#336699").save(img, "PNG")
    text = idesc.describe_file(str(img))
    assert "people:" not in text and "this looks like" in text


def test_a_broken_detector_does_not_break_the_description(tmp_path, monkeypatch):
    from hexiel import faces

    monkeypatch.setattr(faces, "available", lambda: True)

    def boom(img, auto_download=False):
        raise RuntimeError("corrupt model")

    monkeypatch.setattr(faces, "detect", boom)
    img = tmp_path / "three.png"
    Image.new("RGB", (40, 40), "#336699").save(img, "PNG")
    assert "Python only" in idesc.describe_file(str(img))


def test_the_tool_is_registered_and_reads_an_image(tmp_path):
    import hexiel.tools as tools_mod

    tool = next(t for t in tools_mod.build_tools(None) if t.name == "image_desc")
    assert tool.readonly is True
    path = make(tmp_path)
    result = tool.run({"path": str(path)}, _Ctx(tmp_path))
    assert not result.is_error and "200x120 px png" in result.text


def test_the_tool_errors_clearly_on_a_missing_file(tmp_path):
    import hexiel.tools as tools_mod

    tool = next(t for t in tools_mod.build_tools(None) if t.name == "image_desc")
    result = tool.run({"path": "nope.png"}, _Ctx(tmp_path))
    assert result.is_error and result.text.startswith("error: ")
    assert tool.run({}, _Ctx(tmp_path)).is_error


def test_digest_falls_back_to_this_description_when_no_vision_model_answers(
    tmp_path, monkeypatch
):
    """The text-only path end to end: no model roster that works, no tesseract — the model still gets told what
    the picture is, from this module, with the older card kept below it as the raw evidence."""
    import base64

    from hexiel import digest

    _stub_tesseract(monkeypatch, "")
    path = make(tmp_path, size=(400, 300), color=(200, 20, 20))
    payload = {
        "media_type": "image/png",
        "data": base64.b64encode(path.read_bytes()).decode(),
    }
    text = digest._ocr_or_raise(payload, "no usable vision model")
    assert "almost entirely light red" in text
    assert "400x300" in text
    assert "no vision model was usable" in text
