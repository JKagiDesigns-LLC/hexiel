"""Describe an image with Python alone: no vision model, no cloud, no network.

The model-answered description lives in `digest.describe` (and needs a vision model); the no-model card lives in
`vision.image_card` (and is printed as a card). This module is the third path: one plain-text description,
deterministic, built only from measurements taken here — so a text-only model can be told what a picture is even
on a machine with nothing installed and nothing downloaded.

Everything is optional: PIL gives the colours; without it the dimensions still come from the file header, and the
text comes from tesseract when it exists. A missing tool shortens the description, it never raises."""

from __future__ import annotations

import os
import struct
from pathlib import Path

MAX_PIXELS = 4_000_000  # a downsampled copy is measured, never the full image: a 23-megapixel page must not
THUMB = (
    160  # cost a second here. 160 square keeps k-means at four colours under ~40 ms.
)
K = 4  # how many dominant colours are named
FULL_SHARE = (
    0.85  # one colour over this share of the canvas: the picture is mostly that colour
)
PALE_LUM = 0.92  # near-white is named white whatever its hue
DARK_LUM = 0.28  # near-black likewise
TEXT_VALUES = {
    0x00,
    0x01,
    0x03,
    0x04,
    0x05,
    0x06,
    0x07,
    0x0D,
    0x0E,
    0x0F,
}  # APPn/COM/SOF.../DHT/DQT
# every SOFn marker that carries the frame size (C4, C8 and CC are DHT/JPG/DAC, not frames)
_SOF_MARKERS = {
    0xC0,
    0xC1,
    0xC2,
    0xC3,
    0xC5,
    0xC6,
    0xC7,
    0xC9,
    0xCA,
    0xCB,
    0xCD,
    0xCE,
    0xCF,
}

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff")


# ---------------------------------------------------------------- dimensions, without Pillow


def _size_png(data: bytes) -> tuple[int, int] | None:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR" or len(data) < 24:
        return None
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _size_gif(data: bytes) -> tuple[int, int] | None:
    if data[:6] not in (b"GIF87a", b"GIF89a") or len(data) < 10:
        return None
    width, height = struct.unpack("<HH", data[6:10])
    return int(width), int(height)


def _size_bmp(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"BM" or len(data) < 26:
        return None
    width, height = struct.unpack("<ii", data[18:26])
    # a negative height means a top-down bitmap; the size is the absolute value either way
    return abs(int(width)), abs(int(height))


def _jpeg_scan(data: bytes) -> dict:
    """Walk the JPEG marker segments once and return the sizes and markers found.
    Returns {} for anything that is not a JPEG. Stops at the compressed data (SOS) — the size is behind it."""
    if data[:2] != b"\xff\xd8":
        return {}
    found: dict = {
        "size": None,
        "exif": False,
        "xmp": False,
        "icc": False,
        "comment": False,
        "app": set(),
    }
    pos, end = 2, len(data)
    while pos + 4 <= end:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if (
            marker in (0xFF, 0x01) or 0xD0 <= marker <= 0xD9
        ):  # padding / restart / EOI: no length field
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if length < 2 or pos + 2 + length > end:
            break
        payload = data[pos + 4 : pos + 2 + length]
        if marker in TEXT_VALUES or 0xE0 <= marker <= 0xEF:
            found["app"].add(marker)
        if marker == 0xE1:
            found["exif"] = found["exif"] or payload.startswith(b"Exif\x00\x00")
            found["xmp"] = found["xmp"] or b"ns.adobe.com/xap" in payload[:64]
        elif marker == 0xE2:
            found["icc"] = found["icc"] or payload.startswith(b"ICC_PROFILE")
        elif marker == 0xFE:
            found["comment"] = True
        elif marker in _SOF_MARKERS and len(payload) >= 5:
            height, width = struct.unpack(">HH", payload[1:5])
            found["size"] = (int(width), int(height))
        if marker == 0xDA:  # start of scan
            break
        pos += 2 + length
    return found


def header_size(data: bytes) -> tuple[int, int] | None:
    """An image's (width, height) from its first bytes: png, gif, jpeg or bmp; None when none of them parse."""
    for parse in (_size_png, _size_gif, _size_bmp):
        got = parse(data)
        if got:
            return got
    jpeg = _jpeg_scan(data)
    return jpeg.get("size") if jpeg else None


# ---------------------------------------------------------------- colour


def _hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*(max(0, min(255, int(c))) for c in rgb))


def _hsv(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    """(hue in degrees, saturation, value) all 0..1 except the hue."""
    r, g, b = (c / 255 for c in rgb)
    high, low = max(r, g, b), min(r, g, b)
    span = high - low
    if not span:
        return 0.0, 0.0, high
    if high == r:
        hue = (60 * ((g - b) / span)) % 360
    elif high == g:
        hue = 60 * ((b - r) / span) + 120
    else:
        hue = 60 * ((r - g) / span) + 240
    return hue, (span / high if high else 0.0), high


_BANDS = (
    (15, "red"),
    (45, "orange"),
    (70, "yellow"),
    (170, "green"),
    (200, "cyan"),
    (255, "blue"),
    (290, "purple"),
    (345, "pink"),
    (361, "red"),
)


def _colour_name(rgb: tuple[int, int, int]) -> str:
    """A word anyone can picture: 'dark grey', 'light blue', 'orange' — never a hex string alone."""
    _hue, sat, val = _hsv(rgb)
    if sat < 0.10:
        if val > PALE_LUM:
            return "white"
        if val < DARK_LUM:
            return "black"
        return "dark grey" if val < 0.5 else "light grey" if val > 0.75 else "grey"
    hue = _hsv(rgb)[0]
    base = next(name for limit, name in _BANDS if hue < limit)
    dark, light = val < 0.45, val > 0.75
    if sat < 0.25:
        base = (
            "greyish " + base
        )  # "grey-yellow" reads as a grey that happens to be yellow
    return ("dark " if dark else "light " if light else "") + base


def _kmeans(samples: list, k: int, rounds: int = 8) -> list:
    """[(colour, share)] over the samples, darkest-to-lightest. Deterministic: the seeds are quantised
    sample values spread over the brightness range, not random, so the same image always gives the same answer."""
    if not samples:
        return []

    def quant(pixel):
        return tuple(c // 32 * 32 for c in pixel)

    groups_by_quant = {}
    for pixel in samples:
        groups_by_quant.setdefault(quant(pixel), []).append(pixel)
    quants = sorted(groups_by_quant)
    if len(quants) <= k:
        return _shares([(q, groups_by_quant[q]) for q in quants], len(samples))
    step = max(1, len(quants) // (k + 1))
    seeds = [quants[min(len(quants) - 1, i * step)] for i in range(k)]
    groups = [[] for _ in seeds]
    for _ in range(rounds):
        groups = [[] for _ in seeds]
        for pixel in samples:
            best = min(range(len(seeds)), key=lambda i: _dist(pixel, seeds[i]))
            groups[best].append(pixel)
        moved = [_mean(g) if g else seeds[i] for i, g in enumerate(groups)]
        if moved == seeds:
            break
        seeds = moved
    pairs = [(seeds[i], len(g)) for i, g in enumerate(groups) if g]
    pairs.sort(key=lambda p: sum(p[0]) / 3)
    return [(rgb, count / len(samples)) for rgb, count in pairs]


def _shares(groups: list, total: int) -> list:
    pairs = [(_mean(pixels), len(pixels)) for _quant, pixels in groups if pixels]
    pairs.sort(key=lambda p: sum(p[0]) / 3)
    return [(rgb, count / total) for rgb, count in pairs]


def _mean(pixels: list) -> tuple[int, int, int]:
    n = len(pixels)
    return (
        round(sum(p[0] for p in pixels) / n),
        round(sum(p[1] for p in pixels) / n),
        round(sum(p[2] for p in pixels) / n),
    )


def _dist(a, b) -> int:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def _luminance(rgb: tuple[int, int, int]) -> float:
    return (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255


# ---------------------------------------------------------------- the optional pieces


def _pil():
    """Pillow's Image module, or None when it is not installed — this module works without it."""
    try:
        from PIL import Image

        return Image
    except Exception:  # noqa: BLE001 - not installed: the header path is the answer
        return None


def _pixels(img) -> list:
    """Every pixel as a tuple. Pillow 13 renamed the accessor and warns on the old name, so use whichever this
    Pillow has — both return the same list."""
    get = getattr(img, "get_flattened_data", None) or img.getdata
    return list(get())


def _thumbnail(img, box: int):
    """A small RGB copy, whatever the image's mode was."""
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    small = img.copy()
    small.thumbnail((box, box))
    return small


def _colour_report(img) -> dict:
    """Colours, brightness, colourfulness and where the content sits, measured on a 160px copy."""
    small = _thumbnail(img, THUMB)
    pixels = _pixels(small.convert("RGB"))
    if not pixels:
        return {}
    clusters = _kmeans(pixels, K)
    colours = [rgb for rgb, _share in clusters]
    lum = sum(_luminance(rgb) * share for rgb, share in clusters)
    sat = sum(_hsv(rgb)[1] * share for rgb, share in clusters)
    grey = small.convert("L")
    width, height = grey.size
    busy = []
    step_x, step_y = max(1, width // 3), max(1, height // 3)
    for row, vname in enumerate(("top", "middle", "bottom")):
        for col, hname in enumerate(("left", "centre", "right")):
            box = (
                col * step_x,
                row * step_y,
                min(width, (col + 1) * step_x),
                min(height, (row + 1) * step_y),
            )
            if box[2] > box[0] and box[3] > box[1]:
                crop = _pixels(grey.crop(box))
                mean = sum(crop) / len(crop)
                spread = (sum((c - mean) ** 2 for c in crop) / len(crop)) ** 0.5
                if spread > 12:
                    busy.append(f"{vname}-{hname}")
    return {
        "clusters": clusters,
        "colours": colours,
        "lum": lum,
        "sat": sat,
        "busy": busy,
        "pixels": len(pixels),
    }


def _exif_report(img) -> list[str]:
    """EXIF/GPS/ICC/XMP as short words. [] when there is none or Pillow is missing."""
    out = []
    try:
        exif = img.getexif()
    except Exception:  # noqa: BLE001
        return out
    if exif:
        got = {
            "Make": exif.get(271),
            "Model": exif.get(272),
            "DateTime": exif.get(306),
            "Orientation": exif.get(274),
            "Software": exif.get(305),
        }
        pairs = [f"{k} {str(v).strip()}" for k, v in got.items() if v]
        if pairs:
            out.append("camera: " + ", ".join(pairs))
        gps = None
        try:
            gps = exif.get_ifd(34853)
        except Exception:  # noqa: BLE001 - no GPS IFD
            gps = None
        if gps:
            lat, lon = (
                _gps_degrees(gps.get(2), gps.get(1)),
                _gps_degrees(gps.get(4), gps.get(3)),
            )
            if lat is not None and lon is not None:
                out.append(f"gps: {lat:.5f}, {lon:.5f}")
            elif lat is not None or lon is not None:
                out.append("gps: present")
    try:
        info = img.info or {}
        if info.get("icc_profile"):
            out.append("icc colour profile")
        if str(info.get("Photoshop") or "").strip() or info.get("xmp"):
            out.append("xmp metadata")
    except Exception:  # noqa: BLE001 - an unreadable info mapping just means no metadata line
        return out
    return out


def _gps_degrees(value, ref) -> float | None:
    """A GPSCoordinate (or a plain pair of numbers) plus its N/S/E/W reference, as signed degrees."""
    if not value:
        return None
    try:
        if isinstance(value, (int, float)):
            degrees = float(value)
        else:
            parts = list(value)
            degrees = float(parts[0])
            if len(parts) > 1:
                degrees += float(parts[1]) / 60
            if len(parts) > 2:
                degrees += float(parts[2]) / 3600
        if str(ref or "").upper() in ("S", "W"):
            degrees = -degrees
        return degrees
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _text_of(path: str) -> str:
    """The text in the image, through tesseract when the CLI is installed; '' when it is not or reads nothing.
    No OCR is implemented here on purpose: a wrong reading is worse than no reading."""
    import shutil
    import subprocess  # nosec B404 - a fixed argv, no shell

    exe = shutil.which("tesseract")
    if not exe:
        return ""
    try:
        out = subprocess.run(
            [exe, path, "stdout"], capture_output=True, timeout=60, check=False
        )  # nosec B603
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [ln.strip() for ln in out.stdout.decode("utf-8", "replace").splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


# ---------------------------------------------------------------- the description


def describe_image(path: str) -> str:
    """What an image is, in words, from Python alone — size, colours and metadata, with any text tesseract can
    read. Deterministic (the same file always gives the same text), offline, and never raises for a readable
    file: a missing Pillow or tesseract only makes the description shorter. Raises FileNotFoundError for a path
    that is not a readable file."""
    target = Path(os.path.expanduser(str(path)))
    data = target.read_bytes()
    if not data:
        raise ValueError(f"{target} is empty")

    Image = _pil()
    img = None
    if Image is not None:
        import io

        try:
            img = Image.open(io.BytesIO(data))
            img.load()
        except Exception:  # noqa: BLE001 - a file Pillow cannot decode still gets what the header says
            img = None

    size = tuple(img.size) if img is not None else header_size(data)
    fmt = (
        img.format.lower()
        if img is not None and img.format
        else Path(target).suffix.lstrip(".").lower() or "unknown"
    )
    if fmt == "jpg":
        fmt = "jpeg"  # the header path reads the extension; everywhere else it is jpeg
    lines: list[str] = []
    facts: list[str] = []

    if size:
        lines.append(f"{size[0]}x{size[1]} px {fmt}")
        if size[0] * size[1] > MAX_PIXELS:
            facts.append("large picture (over 4 megapixels)")
    else:
        lines.append(f"{fmt} image (could not read its size)")

    kind = ""
    if img is not None:
        report = _colour_report(img)
        if report:
            shares = report["clusters"]
            top = shares[-1]
            names = ", ".join(
                f"{_colour_name(rgb)} {_hex(rgb)} {round(100 * share)}%"
                for rgb, share in sorted(shares, key=lambda p: -p[1])[:3]
            )
            lines.append(f"colours: {names}")
            if top[1] >= FULL_SHARE:
                kind = f"a plain image, almost entirely {_colour_name(top[0])}"
            elif report["sat"] > 0.35 and report["lum"] > 0.4:
                kind = "a colourful image (likely a photo, screenshot or graphic)"
            elif report["lum"] < 0.35:
                kind = "a dark image (likely a screenshot of a dark-themed app or a night photo)"
            else:
                kind = "a light image with a few colours (likely a document, diagram or UI)"
            if report["busy"]:
                facts.append("content in: " + ", ".join(report["busy"][:5]))
        if size and min(size) and min(size[0] / size[1], size[1] / size[0]) < 0.35:
            facts.append("very wide or very tall (a full-page capture or a banner)")

        if fmt == "jpeg":
            jpeg = _jpeg_scan(data)
            if jpeg.get("exif"):
                facts.append("has EXIF metadata")
            if jpeg.get("xmp"):
                facts.append("has XMP metadata")
            if jpeg.get("comment"):
                facts.append("has a JPEG comment")
            if jpeg.get("icc"):
                facts.append("has an ICC profile")
        facts.extend(_exif_report(img))

    text = _text_of(str(target))
    if text:
        first = text.splitlines()[:6]
        lines.append(
            "text in it: "
            + " / ".join(first)
            + (
                f" … ({len(text.splitlines())} lines)"
                if len(text.splitlines()) > 6
                else ""
            )
        )
    else:
        facts.append("no text read (no OCR available, or none in the picture)")

    people = _people_line(data)
    if people:
        lines.append(people)
    if facts:
        lines.append("noted: " + "; ".join(facts))
    if kind:
        lines.append(f"this looks like {kind}.")
    lines.append(
        "(described by hexiel itself, with Python only — no vision model was asked)"
    )
    return "\n".join(lines)


def _people_line(data: bytes) -> str:
    """How many people are in the picture, when the face detector is installed and downloaded
    (hexiel[faces], weights from `hexiel --get-faces`). '' when it is not — the description simply says less."""
    try:
        import io

        from PIL import Image

        from . import faces

        if not faces.available():
            return ""
        return faces.describe(Image.open(io.BytesIO(data)).convert("RGB"), auto_download=False)
    except Exception:  # noqa: BLE001 - a missing or broken detector only shortens the description
        return ""


def describe_file(path: str) -> str:
    """describe_image for a path that may be wrong: the message instead of the exception (tools use this)."""
    try:
        return describe_image(path)
    except (OSError, ValueError) as exc:
        return f"error: {exc}"


# ---------------------------------------------------------------- the tool


def tool_def():
    """The `image_desc` tool: the same description, offered to the model without a registry change elsewhere."""
    from .tools import ToolDef, text_result

    def run(args, ctx):
        raw = str(args.get("path") or "").strip()
        if not raw:
            return text_result("error: image_desc needs a path", True)
        from .tools import _resolve_path

        target = _resolve_path(raw, ctx)
        try:
            return text_result(describe_image(str(target)))
        except (OSError, ValueError) as exc:
            return text_result(f"error: {exc}", True)

    return ToolDef(
        "image_desc",
        "Describe an image (png/jpeg/gif/webp/bmp/tiff) in words with no vision model at all: its size, its "
        "dominant colours as hex and as words, whether it looks like a photo/document/screenshot/plain colour, "
        "EXIF/GPS/ICC metadata, and any text in it. Offline, deterministic and free — use it when no vision "
        "model is configured, or to check one without spending tokens.",
        {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "the image file"}},
            "required": ["path"],
        },
        readonly=True,
        run=run,
    )
