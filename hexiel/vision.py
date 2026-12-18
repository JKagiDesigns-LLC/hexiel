"""Vision for text-only models: does a model see images, and if not, replace each image in the history with
what a vision model sees in it (digest.describe), once, before the request goes out."""

from __future__ import annotations

import re

# Model families that take images. Matched against the model id, lowercased; a profile's `vision = "yes"|"no"`
# always wins over this guess.
_SEES = re.compile(
    r"claude|gpt-4o|gpt-4\.1|gpt-5|o3|o4|gemini|gemma3|gemma-3|gemma4|gemma-4|llava|bakllava|moondream|"
    r"minicpm-v|qwen.*vl|qwen3\.[5-9](?!.*coder)|qwen2\.5vl|qwen3-vl|llama3\.2-vision|llama-3\.2-.*vision|llama4|pixtral|"
    r"mistral-small3\.[12]|mistral-medium|granite3\.2-vision|kimi-k2\.5|glm-4\.5v|glm-4v|internvl|vision"
)


# Families known to be text-only: their images are described. A model in neither list keeps its images (the
# old behaviour) — set `vision = "no"` on its profile to have them described instead.
_BLIND = re.compile(
    r"qwen\d?(\.\d)?-?coder|qwen3(?!.*vl)|qwq|deepseek|gpt-oss|glm-4(?:\.\d)?(?!.*v)|kimi-k2(?!\.5)|minimax|devstral|"
    r"codestral|codellama|starcoder|phi[34]|mistral-nemo|llama3\.[0-3](?!.*vision)|llama-3\.[0-3](?!.*vision)|"
    r"granite(?!.*vision)|nemotron|command-r|olmo|smollm|tinyllama|openhermes|dolphin|o1-mini|o3-mini|gpt-3\.5"
)


def sees_images(mc) -> bool:
    said = (getattr(mc, "vision", "") or "").strip().lower()
    if said in ("yes", "true", "1", "on"):
        return True
    if said in ("no", "false", "0", "off"):
        return False
    model = (getattr(mc, "model", "") or "").lower()
    if _SEES.search(model):
        return True
    return not _BLIND.search(model)


def describe_history(session) -> int:
    """Turn every image still in the history into text when the current model can't see images.
    Returns how many were described. A failure leaves a clear placeholder instead — never a dropped image
    the model silently ignores, never a failed turn."""
    if sees_images(session.model_config):
        return 0
    from . import digest

    question = session.__dict__.get("_turn_request", "") or ""
    done = 0
    for msg in session.messages:
        images = msg.get("images")
        if not images:
            continue
        notes = []
        for n, image in enumerate(images, 1):
            label = f"image {n}" if len(images) > 1 else "image"
            if session._stop.is_set():
                notes.append(f"[{label} not described: stopped]")
                continue
            try:
                session.on_event(
                    "note",
                    f"👁 {session.model_config.name} can't see images — asking a vision model to describe the {label}",
                )
                text = digest.describe(
                    session,
                    {k: image[k] for k in ("media_type", "data") if k in image},
                    question,
                )
                notes.append(
                    f"[{label}, described by a vision model because {session.model_config.name} is text-only]\n{text}"
                )
                done += 1
            except Exception as exc:  # noqa: BLE001 - say why, carry on
                notes.append(
                    f"[{label} attached but not visible to this model: {str(exc)[:200]}]"
                )
        msg.pop("images", None)
        msg["content"] = (
            (msg.get("content") or "") + "\n\n" + "\n\n".join(notes)
        ).strip()
    if done:
        session.save()
    return done


def ocr(data: bytes, timeout: float = 30.0) -> str:
    """The no-model path: the text in an image via the tesseract CLI, or "" when tesseract is missing or
    finds nothing. Image bytes go in on stdin, text comes out on stdout — no temp files."""
    import shutil
    import subprocess  # nosec B404 - a fixed argv, no shell

    exe = shutil.which("tesseract")
    if not exe:
        return ""
    try:
        out = subprocess.run(
            [exe, "stdin", "stdout"],
            input=data,
            capture_output=True,  # nosec B603
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = out.stdout.decode("utf-8", "replace")
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(
        ln for i, ln in enumerate(lines) if ln or (i and lines[i - 1])
    ).strip()


# ---------------------------------------------------------------- no-model image card


def _barcodes(data: bytes) -> list[str]:
    """QR codes and barcodes: pyzbar when importable, else the zbarimg CLI, else none."""
    try:
        import io
        from PIL import Image
        from pyzbar.pyzbar import decode

        return [
            f"{c.type}: {c.data.decode('utf-8', 'replace')}"
            for c in decode(Image.open(io.BytesIO(data)))
        ]
    except Exception:  # noqa: BLE001 - not installed / unreadable: try the CLI
        pass
    import shutil
    import subprocess  # nosec B404
    import tempfile

    exe = shutil.which("zbarimg")
    if not exe:
        return []
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as fh:
        fh.write(data)
        tmp = fh.name
    try:
        out = subprocess.run(
            [exe, "--quiet", tmp],  # nosec B603
            capture_output=True,
            timeout=20,
            check=False,
        )
        lines = [
            ln
            for ln in out.stdout.decode("utf-8", "replace").splitlines()
            if ln.strip()
        ]
        return [ln if ":" in ln.split(" ")[0] else f"code: {ln}" for ln in lines]
    except (OSError, subprocess.SubprocessError):
        return []
    finally:
        try:
            import os

            os.unlink(tmp)
        except OSError:
            pass


def _ocr_score(rows: list) -> float:
    """How much of the spacing survived, as a ratio: spaces per character across every row.

    The failure to avoid is words run together ("Onbranchmain", "social31%"), and those lose their spaces while
    keeping their characters - so the ratio between the two is what separates a good reading from a bad one.
    Measured on the benchmark set, the scale that recovers "On branch main" and "social 31%" scores 0.11-0.13
    while the scale that merges them scores 0.07-0.11. A tie keeps the first (unscaled) reading."""
    chars = sum(len(str(text)) for _box, text, _conf in rows)
    if not chars:
        return 0.0
    return sum(str(text).count(" ") for _box, text, _conf in rows) / chars


def _rapid_layout(data: bytes) -> list[str]:
    """Text lines with position from rapidocr (pip-only, works on every OS); [] when it is not installed.

    Read at two scales and keep the better one. The detector merges words when they are only a few pixels tall, and
    which scale avoids that depends on the picture and no single one is right: on a terminal screenshot 1x reads
    "On branch main" and 2x merges it to "Onbranchmain", while 3x reads it correctly AND recovers
    "social 31%" on a chart. So 1x, 2x and 3x are all tried and scored, and the most readable wins - see _ocr_score."""
    try:
        import io

        import numpy as np
        from PIL import Image
        from rapidocr_onnxruntime import RapidOCR

        img = Image.open(io.BytesIO(data)).convert("RGB")
        engine = RapidOCR()
        scales = [1] if max(img.size) >= 1600 else [1, 2, 3]
        best: tuple[int, list] = (-1, [])
        for scale in scales:
            shot = (
                img
                if scale == 1
                else img.resize((img.width * scale, img.height * scale), Image.LANCZOS)
            )
            found, _ = engine(np.asarray(shot))
            rows = [
                (box, str(text), float(conf))
                for box, text, conf in (found or [])
                if float(conf) >= 0.5
            ]
            score = _ocr_score(rows)
            if score > best[0]:
                best = (score, rows)
        found = best[1]
    except Exception:  # noqa: BLE001 - not installed or it could not read this image
        return []
    width, height = img.size
    lines = []
    for box, text, conf in sorted(found or [], key=lambda r: (r[0][0][1], r[0][0][0])):
        if float(conf) < 0.5 or not str(text).strip():
            continue
        x, y = box[0]
        v = "top" if y < height / 3 else "middle" if y < 2 * height / 3 else "bottom"
        h = "left" if x < width / 3 else "centre" if x < 2 * width / 3 else "right"
        lines.append(f"{v}-{h}: {text}")
    return lines


def local_description(data: bytes) -> list[str]:
    """What the picture shows, in words, from the local model (hexiel[see]) — only when its weights are already
    downloaded: an image card never starts a 265 MB download by itself. [] otherwise."""
    try:
        import io

        from PIL import Image

        from . import looker

        if looker.runtime_missing() or not looker.installed():
            return []
        eyes = looker.get(auto_download=False)
        img = Image.open(io.BytesIO(data)).convert("RGB")
        out = ["it shows (local vision model): " + eyes.see(img, "detailed")]
        objects = eyes.objects(img)
        w, h = img.size
        seen = []
        if objects:
            for label, (x0, y0, x1, y1) in objects[:14]:
                if (x1 - x0) >= 0.95 * w and (y1 - y0) >= 0.95 * h:
                    continue  # 'the whole picture' is not an object
                cx, cy = (x0 + x1) / 2 / w, (y0 + y1) / 2 / h
                where = (
                    ("top" if cy < 1 / 3 else "bottom" if cy > 2 / 3 else "middle")
                    + "-"
                    + ("left" if cx < 1 / 3 else "right" if cx > 2 / 3 else "centre")
                )
                seen.append(f"{label} ({where}, {100 * (x1 - x0) // w}% wide)")
            if seen:
                out.append("objects: " + "; ".join(seen))
        return out
    except Exception:  # noqa: BLE001 - the card must never fail because the optional model did
        return []


def _faces_ready() -> bool:
    """Whether a face count could have been produced at all (the extra and the weights are both here)."""
    try:
        from . import faces

        return faces.available()
    except Exception:  # noqa: BLE001 - a broken optional dependency is simply "not ready"
        return False


def _faces_line(data: bytes) -> str:
    """How many people are in the picture, when the face detector is installed and downloaded (hexiel[faces]).

    The local captioning model cannot answer this — its object pass reports things, not faces — so this is the one
    part of "what is in this image?" that needed its own detector. '' when it is not available."""
    try:
        import io

        from PIL import Image

        from . import faces

        if not faces.available():
            return ""
        return faces.describe(Image.open(io.BytesIO(data)).convert("RGB"), auto_download=False)
    except Exception:  # noqa: BLE001 - the card must never fail because the optional detector did
        return ""


def _ocr_layout(data: bytes, timeout: float = 30.0) -> list[str]:
    """Text lines with their position (tesseract TSV): 'top-left: Save changes'. Falls back to rapidocr, then []."""
    import shutil
    import subprocess  # nosec B404

    exe = shutil.which("tesseract")
    if not exe:
        return _rapid_layout(data)
    try:
        out = subprocess.run(
            [exe, "stdin", "stdout", "tsv"],
            input=data,
            capture_output=True,  # nosec B603
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows = [
        r.split("\t") for r in out.stdout.decode("utf-8", "replace").splitlines()[1:]
    ]
    lines: dict = {}
    width = height = 1
    for r in rows:
        if len(r) < 12:
            continue
        try:  # tesseract TSV is external output: a non-numeric or empty column must skip the row, not raise
            left, top, w, h, conf = (
                int(r[6]), int(r[7]), int(r[8]), int(r[9]), float(r[10]),
            )
        except (ValueError, TypeError):
            continue
        level, block, par, line, text = r[0], r[2], r[3], r[4], r[11]
        if level == "1":
            width, height = max(w, 1), max(h, 1)
        if level != "5" or not text.strip() or conf < 40:
            continue
        key = (block, par, line)
        entry = lines.setdefault(key, {"x": left, "y": top, "words": []})
        entry["words"].append(text)
    out_lines = []
    for e in sorted(lines.values(), key=lambda e: (e["y"], e["x"])):
        v = (
            "top"
            if e["y"] < height / 3
            else "middle"
            if e["y"] < 2 * height / 3
            else "bottom"
        )
        h = (
            "left"
            if e["x"] < width / 3
            else "centre"
            if e["x"] < 2 * width / 3
            else "right"
        )
        out_lines.append(f"{v}-{h}: {' '.join(e['words'])}")
    return out_lines


def _has(module: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(module) is not None


def _plain(ocr_line: str) -> str:
    """The words from an OCR line, without its `top-left:` position prefix."""
    return ocr_line.split(": ", 1)[1].strip() if ": " in ocr_line else ocr_line.strip()


def _scene_stats(data: bytes) -> dict:
    """Cheap measurements that separate a screen from a page from a photograph. {} when Pillow is absent.

    Text-heavy and flat-coloured is a terminal or editor; text on a light page with few colours is a document;
    many distinct colours with soft edges and little text is a photograph; almost no variation is flat artwork."""
    try:
        import io

        from PIL import Image, ImageFilter, ImageStat

        img = Image.open(io.BytesIO(data)).convert("RGB")
        small = img.copy()
        small.thumbnail((400, 400))
        w, h = small.size
        grey = small.convert("L")
        edges = ImageStat.Stat(grey.filter(ImageFilter.FIND_EDGES)).mean[0]
        colours = small.quantize(colors=32).convert("RGB").getcolors(400 * 400) or []
        distinct = len(colours)
        top = max((c for c, _ in colours), default=0) / float(w * h or 1)
        sat = ImageStat.Stat(small.convert("HSV")).mean[1]
        light = ImageStat.Stat(grey).mean[0]
        # a hard monochrome grid: screenshots are near-grey, photographs are not
        grey_area = 0
        for count, (r, g, b) in colours:
            if max(r, g, b) - min(r, g, b) < 12:
                grey_area += count
        greyish = grey_area / float(w * h or 1)
        return {
            "edges": edges,
            "distinct": distinct,
            "top_share": top,
            "sat": sat,
            "light": light,
            "greyish": greyish,
            "w": img.size[0],
            "h": img.size[1],
        }
    except Exception:  # noqa: BLE001 - a card must never fail because of a measurement
        return {}


def _classify(stats: dict, text_lines: list[str], codes: list[str]) -> str:
    """The kind of picture this is: terminal, chart, document, photo, solid or simple.

    Ordered by what is most certain. The measurements are deliberately first (a flat image is flat whatever the
    OCR says) and the text is used only to split cases the pixels cannot: a chart and a document are both light
    and readable, and only the saturation tells them apart."""
    if not stats:
        return ""
    text = "\n".join(text_lines).lower()
    has_text = len(text_lines) >= 1
    words = [w for w in text.replace(":", " ").split() if w.isalpha()]

    # 1. nothing there at all
    if stats["distinct"] <= 2:
        return "blank" if stats["light"] > 200 else "solid"
    # 2. one colour filling almost everything (a solid, or a flat gradient). A page with a chart line on it is
    # nearly all background too, so text and edges save it from being called flat.
    if stats["distinct"] <= 4:
        return "solid"
    if stats["top_share"] > 0.97 and not (has_text and stats["edges"] > 6):
        return "solid"
    # 3. nothing readable, and not flat: a rendered scene. Photographs are the only kind with no grey cast.
    if not has_text:
        if stats["greyish"] < 0.5:
            return "photo"
        return "simple"
    # 4. readable text. A screen is greyish and dark/mid; paper is very light and colourless; a chart sits between
    grey, light, sat = stats["greyish"], stats["light"], stats["sat"]
    if grey < 0.75:
        return "photo"
    if light > 200 and sat < 15:
        return "document"
    if grey > 0.8 and light < 120:
        return "terminal"
    # charts and documents overlap; a chart has saturated pixels (coloured bars/slices) and few words
    if sat > 25 and len(words) < 25 and stats["edges"] > 5:
        return "chart"
    if light > 170:
        return "document"
    return "terminal"


def image_card(data: bytes) -> str:
    """What can be known about an image without any model: size, light/dark, dominant colours and which parts
    of the image hold content (Pillow), text with positions (tesseract), QR/barcodes (zbar). Each part is
    included only when its tool is installed; the card says what was missing."""
    from .tools import parse_image_size

    lines = []
    size = parse_image_size(data)
    if size:
        lines.append(f"{size[0]}×{size[1]} {size[2]}")
    missing = []
    try:
        import io
        from PIL import Image, ImageStat

        img = Image.open(io.BytesIO(data))
        img = (img.convert("RGBA") if img.mode in ("P", "LA") else img).convert("RGB")
        small = img.copy()
        small.thumbnail((600, 600))
        lum = ImageStat.Stat(small.convert("L")).mean[0]
        lines.append(
            f"overall {'dark' if lum < 90 else 'light' if lum > 170 else 'mid-tone'} (brightness {lum:.0f}/255)"
        )
        pal = small.quantize(colors=6).convert("RGB")
        counts = sorted(pal.getcolors(600 * 600) or [], reverse=True)[:5]
        total = sum(c for c, _ in counts) or 1
        lines.append(
            "dominant colours: "
            + ", ".join(
                f"#{r:02x}{g:02x}{b:02x} {100 * c // total}%" for c, (r, g, b) in counts
            )
        )
        grey = small.convert("L")
        gw, gh = grey.size
        busy = []
        for row, vname in enumerate(("top", "middle", "bottom")):
            for col, hname in enumerate(("left", "centre", "right")):
                box = grey.crop(
                    (
                        col * gw // 3,
                        row * gh // 3,
                        (col + 1) * gw // 3,
                        (row + 1) * gh // 3,
                    )
                )
                if ImageStat.Stat(box).stddev[0] > 9:
                    busy.append(f"{vname}-{hname}")
        lines.append(
            "content in: "
            + (", ".join(busy) if busy else "nowhere distinct (a flat image)")
        )
    except ImportError:
        missing.append("Pillow (colours/layout)")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"(could not decode the image: {exc})")
    seen = local_description(data)
    if seen:
        lines = seen + lines
    text = _ocr_layout(data)
    if text:
        lines.append("text (OCR, with position):")
        lines.extend("  " + t for t in text[:80])
    elif not __import__("shutil").which("tesseract") and not _has(
        "rapidocr_onnxruntime"
    ):
        missing.append("an OCR engine (pip install 'hexiel[see]')")
    if not seen:
        missing.append(
            "the local vision model (pip install 'hexiel[see]' then hexiel --get-vision)"
        )
    codes = _barcodes(data)
    if codes:
        lines.append("codes: " + "; ".join(codes))
    people = _faces_line(data)
    if people:
        lines.append(people)
    elif not _faces_ready():
        # only when a count was actually impossible: a picture nobody is in adds no line and needs no warning
        missing.append("the face detector (hexiel --get-faces, for people/face counts)")
    # Say what kind of picture this is BEFORE the measurements: "what is in this image?" is answered by the
    # scene, and the numbers below are evidence for it rather than a substitute.
    scene = _classify(_scene_stats(data), text, codes)
    kinds = {
        "terminal": "a screenshot of a terminal or editor window",
        "chart": "a chart or graph",
        "document": "a page of text, a document or a form",
        "photo": "a photograph or a rendered scene",
        "solid": "flat artwork: one colour or a plain gradient, no content",
        "blank": "a blank image: nothing but one flat colour",
        "simple": "a simple graphic: a few flat shapes or a symbol",
    }
    if scene in kinds:
        kind = kinds[scene]
        said = [_plain(t) for t in text[:4]]
        lines.insert(
            0,
            f"scene: {scene} — {kind}"
            + (f". it says: {'; '.join(s for s in said if s)}" if said else ""),
        )
    head = "[image card — no vision model was used"
    if missing:
        head += "; not installed: " + ", ".join(missing)
    return head + "]\n" + "\n".join(lines)


# ---------------------------------------------------------------- PDFs whose pages are pictures


def pdf_text(
    path, session=None, max_render: int = 8, min_chars: int = 25
) -> list[tuple[int, str, str]]:
    """[(page number, how, text)] — the text layer where there is one; a page without one (a scan, a photo) is
    rendered with pdftoppm and read by a vision model (when a session is bound), else tesseract, else an image
    card. At most `max_render` pages are rendered per call (the rest say so)."""
    import shutil
    import subprocess  # nosec B404
    import tempfile
    from pathlib import Path
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    out, rendered = [], 0
    exe = shutil.which("pdftoppm")
    for n, page in enumerate(reader.pages, 1):
        try:
            text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - a broken page: treat as an image
            text = ""
        if len(text.strip()) >= min_chars:
            out.append((n, "text", text))
            continue
        if not exe:
            out.append(
                (
                    n,
                    "empty",
                    "[no text layer on this page; install poppler (pdftoppm) to have it read as an image]",
                )
            )
            continue
        if rendered >= max_render:
            out.append(
                (
                    n,
                    "empty",
                    f"[no text layer; not rendered — over {max_render} rendered pages this call]",
                )
            )
            continue
        rendered += 1
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "p"
            try:
                subprocess.run(
                    [
                        exe,
                        "-png",
                        "-r",
                        "110",
                        "-f",
                        str(n),
                        "-l",
                        str(n),
                        "-singlefile",
                        str(path),
                        str(base),
                    ],  # nosec B603
                    capture_output=True,
                    timeout=60,
                    check=True,
                )
                data = base.with_suffix(".png").read_bytes()
            except (OSError, subprocess.SubprocessError):
                out.append((n, "empty", "[no text layer; rendering the page failed]"))
                continue
        out.append(
            (
                n,
                *read_picture(
                    data,
                    session,
                    "Transcribe all text on this document page, in reading order; "
                    "describe figures and tables briefly.",
                ),
            )
        )
    return out


def read_picture(data: bytes, session=None, question: str = "") -> tuple[str, str]:
    """(how, text) for an image: a vision model when a session can reach one, else OCR, else the image card."""
    import base64

    if session is not None:
        try:
            from . import digest
            from .tools import image_payload

            payload = image_payload(data)
            if payload:
                text = digest.describe(session, payload[0], question)
                if text and not text.startswith("[no vision model was usable"):
                    return "vision", text
        except Exception:  # noqa: BLE001 - next way
            pass
    text = ocr(data)
    if text:
        return "ocr", text
    return "card", image_card(data)


# ---------------------------------------------------------------- render-and-look

BROWSERS = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
    "microsoft-edge",
    "msedge",
    "brave-browser",
    "firefox",
)


def find_browser() -> str | None:
    import shutil

    for name in BROWSERS:
        exe = shutil.which(name)
        if exe:
            return exe
    if __import__("sys").platform == "darwin":
        from pathlib import Path

        for app in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ):
            if Path(app).exists():
                return app
    return None


def markdown_to_html(text: str) -> str:
    """Markdown → HTML for rendering: python-markdown or pandoc when present, else a small built-in converter
    (headings, lists, code blocks, emphasis, links, tables as preformatted)."""
    try:
        import markdown

        return markdown.markdown(text, extensions=["tables", "fenced_code"])
    except ImportError:
        pass
    import html
    import re

    out, in_code, in_list = [], False, False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            out.append("</pre>" if in_code else "<pre>")
            in_code = not in_code
            continue
        if in_code:
            out.append(html.escape(line))
            continue
        esc = html.escape(line)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
        esc = re.sub(r"`([^`]+)`", r"<code>\1</code>", esc)
        esc = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', esc)
        m = re.match(r"^(#{1,6})\s+(.*)", esc)
        bullet = re.match(r"^\s*[-*]\s+(.*)", esc)
        if bullet and not in_list:
            out.append("<ul>")
            in_list = True
        if not bullet and in_list:
            out.append("</ul>")
            in_list = False
        if m:
            out.append(f"<h{len(m.group(1))}>{m.group(2)}</h{len(m.group(1))}>")
        elif bullet:
            out.append(f"<li>{bullet.group(1)}</li>")
        elif esc.strip():
            out.append(f"<p>{esc}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def render(
    target: str, cwd: str, width: int = 1280, height: int = 900, wait_ms: int = 3000
) -> bytes:
    """A PNG of a page as a browser draws it: a local .html/.htm/.md/.svg file or an http(s) URL (headless
    Chromium-family browser, or Firefox). Raises RuntimeError with the reason."""
    import os
    import subprocess  # nosec B404
    import tempfile
    from pathlib import Path

    exe = find_browser()
    if not exe:
        raise RuntimeError(
            "no browser found to render with — install Chromium, Chrome, Edge or Firefox"
        )
    width, height = max(320, min(int(width), 3840)), max(240, min(int(height), 4000))
    with tempfile.TemporaryDirectory() as tmp:
        if re.match(r"^https?://", target):
            url = target
        else:
            p = Path(target) if Path(target).is_absolute() else Path(cwd) / target
            if not p.is_file():
                raise RuntimeError(f"no such file: {target}")
            if p.suffix.lower() in (".md", ".markdown"):
                page = Path(tmp) / "page.html"
                page.write_text(
                    "<!doctype html><meta charset=utf-8><style>body{font:15px/1.5 system-ui,sans-serif;"
                    "max-width:860px;margin:32px auto;padding:0 16px}pre{background:#f4f4f4;padding:8px;"
                    "overflow:auto}</style>"
                    + markdown_to_html(p.read_text(errors="replace"))
                )
                url = page.as_uri()
            else:
                url = p.resolve().as_uri()
        png = Path(tmp) / "shot.png"
        if "firefox" in os.path.basename(exe):
            argv = [
                exe,
                "--headless",
                "--window-size",
                f"{width},{height}",
                "--screenshot",
                str(png),
                url,
            ]
        else:
            argv = [
                exe,
                "--headless=new",
                "--hide-scrollbars",
                "--disable-gpu",
                f"--window-size={width},{height}",
                f"--screenshot={png}",
                f"--virtual-time-budget={int(wait_ms)}",
                url,
            ]
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                argv.insert(1, "--no-sandbox")
        try:
            subprocess.run(argv, capture_output=True, timeout=90, check=False, cwd=tmp)  # nosec B603
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"the browser failed: {exc}") from None
        if not png.exists():
            raise RuntimeError("the browser produced no screenshot")
        return png.read_bytes()
