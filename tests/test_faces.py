"""Counting people in a picture: the pure parts always, the detector itself only when its weights are here.

No network and no fixture photos: the real-detection cases are skipped unless the detector is already downloaded
on this machine (like test_looker.py does for the vision model), and everything else is driven with a fake
detector so the counting, placing and card behaviour is checked without one.
"""

import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import faces, vision

REAL = (
    faces.model_path()
)  # resolved at import: the conftest points HEXIEL_DATA at a temp dir afterwards
HAVE_REAL = not faces.runtime_missing() and faces.installed()


def _drawn_portrait(size=512):
    """A shaded, cartoon face drawn with PIL only — no fixture photo in the repo. Deliberately the kind of
    picture the detector must NOT fire on (see the test that uses it)."""
    from PIL import Image, ImageDraw, ImageFilter

    img = Image.new("RGB", (size, size), "#cfd6dd")
    d = ImageDraw.Draw(img)
    d.ellipse((size * 0.30, size * 0.20, size * 0.70, size * 0.82), fill="#e9c3a4")
    d.ellipse(
        (size * 0.36, size * 0.36, size * 0.48, size * 0.42), fill="#2e2a28"
    )  # eyes
    d.ellipse((size * 0.52, size * 0.36, size * 0.64, size * 0.42), fill="#2e2a28")
    d.ellipse(
        (size * 0.44, size * 0.52, size * 0.56, size * 0.62), fill="#c99a7d"
    )  # nose
    d.arc(
        (size * 0.42, size * 0.62, size * 0.58, size * 0.74),
        20,
        160,
        fill="#8c4a44",
        width=4,
    )  # mouth
    d.ellipse(
        (size * 0.26, size * 0.30, size * 0.36, size * 0.66), fill="#3b2b22"
    )  # hair
    d.ellipse((size * 0.64, size * 0.30, size * 0.74, size * 0.66), fill="#3b2b22")
    d.ellipse((size * 0.28, size * 0.16, size * 0.72, size * 0.60), fill="#3b2b22")
    return img.filter(ImageFilter.GaussianBlur(1.2))


def png(size=(60, 60), colour="white") -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, "PNG")
    return buf.getvalue()


def test_a_face_box_is_a_whole_image_fraction():
    assert faces._fraction(50, 25, 100, 200, 200, 500) == (0.25, 0.05, 0.5, 0.4)


def test_the_place_in_the_frame_uses_the_card_grid():
    assert faces.where((0.0, 0.0, 0.2, 0.2)) == "top-left"
    assert faces.where((0.4, 0.4, 0.2, 0.2)) == "middle-centre"
    assert faces.where((0.8, 0.8, 0.2, 0.2)) == "bottom-right"
    assert faces.where((0.0, 0.8, 0.2, 0.2)) == "bottom-left"


def test_one_face_reads_as_one_person(monkeypatch):
    monkeypatch.setattr(
        faces, "detect", lambda img, auto_download=False: [(0.4, 0.4, 0.2, 0.2)]
    )
    assert faces.describe(object()) == "people: 1 face (middle-centre)"


def test_several_faces_are_counted_and_placed(monkeypatch):
    monkeypatch.setattr(
        faces,
        "detect",
        lambda img, auto_download=False: [
            (0.1, 0.1, 0.1, 0.1),
            (0.7, 0.7, 0.1, 0.1),
            (0.4, 0.5, 0.1, 0.1),
        ],
    )
    assert (
        faces.describe(object())
        == "people: 3 faces (top-left, bottom-right, middle-centre)"
    )


def test_a_crowd_is_listed_but_not_printed_forever(monkeypatch):
    many = [(0.1 + 0.02 * i, 0.1, 0.05, 0.05) for i in range(12)]
    monkeypatch.setattr(faces, "detect", lambda img, auto_download=False: many)
    said = faces.describe(object())
    assert said.startswith("people: 12 faces (") and said.endswith("...)")


def test_no_faces_is_an_empty_line_not_a_zero(monkeypatch):
    monkeypatch.setattr(faces, "detect", lambda img, auto_download=False: [])
    assert (
        faces.describe(object()) == ""
    )  # a photo with nobody in it adds no line to the card


def test_without_the_runtime_detect_is_empty_not_an_exception(monkeypatch):
    monkeypatch.setattr(
        faces,
        "runtime_missing",
        lambda: "cv2 is not installed - pip install 'hexiel[faces]'",
    )
    monkeypatch.setattr(faces, "installed", lambda: False)
    monkeypatch.setattr(faces, "_detector", None)
    from PIL import Image

    assert faces.detect(Image.new("RGB", (50, 50))) == []
    assert faces.available() is False


def test_an_image_card_never_starts_a_download(monkeypatch):
    monkeypatch.setattr(faces, "installed", lambda: False)
    monkeypatch.setattr(faces, "_detector", None)
    called = []
    monkeypatch.setattr(faces, "download", lambda *a, **k: called.append(1))
    assert vision._faces_line(png()) == "" and not called


def test_the_card_says_how_to_get_the_detector(monkeypatch):
    monkeypatch.setattr(faces, "installed", lambda: False)
    monkeypatch.setattr(faces, "runtime_missing", lambda: "")
    monkeypatch.setattr(faces, "_detector", None)
    assert "hexiel --get-faces" in vision.image_card(png())


def test_a_picture_with_nobody_in_it_does_not_warn_about_the_detector(monkeypatch):
    """The bug this guards: the card said "not installed" whenever cv2 imported, even with the detector ready and
    nobody in the picture. A ready detector that finds no faces is a fact, not a missing tool."""
    monkeypatch.setattr(faces, "available", lambda: True)
    monkeypatch.setattr(faces, "detect", lambda img, auto_download=False: [])
    card = vision.image_card(png())
    assert "people:" not in card and "hexiel --get-faces" not in card


def test_the_card_carries_the_people_line_and_keeps_the_place_fraction(monkeypatch):
    monkeypatch.setattr(
        faces, "detect", lambda img, auto_download=False: [(0.4, 0.4, 0.2, 0.2)]
    )
    monkeypatch.setattr(faces, "available", lambda: True)
    card = vision.image_card(png(size=(80, 80), colour="#334455"))
    assert "people: 1 face (middle-centre)" in card


def test_the_card_still_works_when_the_detector_blows_up(monkeypatch):
    def boom(img, auto_download=False):
        raise RuntimeError("the model file is corrupt")

    monkeypatch.setattr(faces, "available", lambda: True)
    monkeypatch.setattr(faces, "detect", boom)
    assert "people:" not in vision._faces_line(png())
    assert "scene:" in vision.image_card(png())


@pytest.mark.skipif(
    not HAVE_REAL,
    reason="face detector not downloaded on this machine (hexiel --get-faces)",
)
def test_the_real_detector_runs_on_an_image_with_no_faces():
    """The end-to-end wiring (PIL -> numpy -> YuNet -> fractions) with a picture nobody is in: no exception, and
    anything it does report is a real box inside the frame."""
    from PIL import Image

    boxes = faces.detect(Image.new("RGB", (320, 240), "white"))
    assert isinstance(boxes, list)
    for x, y, w, h in boxes:
        assert 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0
        assert x + w <= 1.001 and y + h <= 1.001


@pytest.mark.skipif(
    not HAVE_REAL,
    reason="face detector not downloaded on this machine (hexiel --get-faces)",
)
def test_a_drawing_is_not_reported_as_a_face():
    """The detector is trained on photographs, and this pins that down honestly: a hand-drawn cartoon face — the
    exact picture a naive test would assert on — is *not* reported, so a false positive here is a real bug.

    Verified by hand against photographs (a portrait reads "people: 1 face (middle-centre)"; two pasted portraits
    "people: 2 faces (middle-right, middle-left)"). No photo is committed to the repo, so that half is not
    automated; the counting and placing above are covered with a fake detector."""
    assert faces.detect(_drawn_portrait()) == []
    assert faces.describe(_drawn_portrait()) == ""
