"""Counting people in a picture, with no vision model: a face detector run on the CPU.

The local captioning model (hexiel[see], `looker.py`) describes what is in a picture but does not count faces —
its object pass reports things ("person", "square"), not faces. This module is that missing piece, and it is the
one the ticket asked for: "how many people are in this photo?" answered in Python.

Nothing leaves the machine. The detector weights (about 230 KB) are downloaded once to the hexiel data directory
the first time they are needed; the runtime is the `hexiel[faces]` extra (opencv-python-headless + numpy).
Everything is optional: without it `detect` returns [] and the image card simply says so.
"""

from __future__ import annotations

import threading
from pathlib import Path

# YuNet: a small, fast, CPU-only face detector (the one OpenCV ships examples for). The ONNX file is the whole
# model — no config file, no framework.
REPO = "opencv/face_detection_yunet"
BASE_URL = f"https://huggingface.co/{REPO}/resolve/main/"
FILE = "face_detection_yunet_2023mar.onnx"
SCORE_THRESHOLD = (
    0.7  # YuNet's own default; below this it reports shadows and patterns as faces
)
NMS_THRESHOLD = 0.3
TOP_K = 50
MAX_FACES = (
    40  # a crowd photo is not counted past this; the card says how many at least
)
_lock = threading.Lock()
_detector = None


class FacesUnavailable(RuntimeError):
    """The extra or the weights are missing: `runtime_missing()` or `installed()` says which."""


def model_dir() -> Path:
    from .config import home_data_dir

    return Path(home_data_dir()) / "models" / "yunet"


def model_path() -> Path:
    return model_dir() / FILE


def installed() -> bool:
    return model_path().is_file()


def runtime_missing() -> str:
    """'' when cv2 and numpy import, else what to install."""
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401

        return ""
    except ImportError as exc:
        return f"{exc.name} is not installed - pip install 'hexiel[faces]'"


def download(progress=None) -> Path:
    """Fetch the weights once. `progress(done, total)` is called as bytes arrive."""
    import httpx

    target = model_path()
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(target.suffix + ".part")
    with httpx.stream("GET", BASE_URL + FILE, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        total, done = int(r.headers.get("content-length", 0)), 0
        with open(part, "wb") as fh:
            for chunk in r.iter_bytes(1 << 16):
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    part.replace(target)
    return target


def get(auto_download: bool = False):
    """The detector, built once and reused. With `auto_download` False a missing model raises instead of fetching
    it — an image card must never start a download by itself."""
    global _detector
    with _lock:
        if _detector is not None:
            return _detector
        missing = runtime_missing()
        if missing:
            raise FacesUnavailable(missing)
        if not installed():
            if not auto_download:
                raise FacesUnavailable(
                    "the face detector is not downloaded - hexiel --get-faces"
                )
            download()
        import cv2

        _detector = cv2.FaceDetectorYN_create(
            str(model_path()), "", (320, 320), SCORE_THRESHOLD, NMS_THRESHOLD, TOP_K
        )
        return _detector


def _area(box: tuple[float, float, float, float]) -> float:
    return box[2] * box[3]


def _fraction(
    x: float, y: float, w: float, h: float, iw: int, ih: int
) -> tuple[float, float, float, float]:
    """A face box in whole-image fractions (0..1), rounded to 3 places: exact pixels of a face are not useful to
    a model, but where it sits in the frame is."""
    return (round(x / iw, 3), round(y / ih, 3), round(w / iw, 3), round(h / ih, 3))


def detect(
    image, auto_download: bool = False
) -> list[tuple[float, float, float, float]]:
    """Every face in a PIL image as (x, y, w, h) whole-image fractions, largest first. [] when nothing is
    installed — a caller that needs the difference should check `available()` first."""
    try:
        eyes = get(auto_download=auto_download)
    except FacesUnavailable:
        return []
    import numpy as np

    rgb = image.convert("RGB")
    iw, ih = rgb.size
    if iw < 8 or ih < 8:
        return []
    # PIL RGB -> OpenCV BGR (the detector expects BGR; the copy keeps the view writable for OpenCV)
    frame = np.asarray(rgb, dtype=np.uint8)[:, :, ::-1].copy()
    eyes.setInputSize((iw, ih))
    _retval, raw = eyes.detect(frame)
    if raw is None:
        return []
    boxes = [
        _fraction(float(f[0]), float(f[1]), float(f[2]), float(f[3]), iw, ih)
        for f in raw[:MAX_FACES]
    ]
    boxes.sort(key=_area, reverse=True)
    return boxes


def available() -> bool:
    """True when a count can be produced right now: the runtime is importable and the weights are on disk."""
    return not runtime_missing() and installed()


def where(box: tuple[float, float, float, float]) -> str:
    """A face's place in the frame in words: 'top-left', 'middle-centre', ... (the same grid the image card
    already uses for its content regions)."""
    x, y, w, h = box
    cx, cy = x + w / 2, y + h / 2
    row = "top" if cy < 1 / 3 else "bottom" if cy > 2 / 3 else "middle"
    col = "left" if cx < 1 / 3 else "right" if cx > 2 / 3 else "centre"
    return f"{row}-{col}"


def describe(image, auto_download: bool = False) -> str:
    """One line for the image card: how many faces, where they are. '' when it cannot be said."""
    boxes = detect(image, auto_download=auto_download)
    if not boxes:
        return ""
    places = [where(b) for b in boxes]
    if len(boxes) == 1:
        return f"people: 1 face ({places[0]})"
    shown = ", ".join(places[:6]) + (" ..." if len(places) > 6 else "")
    return f"people: {len(boxes)} faces ({shown})"


def count_file(path: str, auto_download: bool = False) -> int:
    """How many faces are in an image file. 0 when the extra is missing (ask `available()` to tell them apart)."""
    from PIL import Image

    with Image.open(path) as img:
        return len(detect(img.convert("RGB"), auto_download=auto_download))
