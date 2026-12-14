#!/usr/bin/env python3
"""Score hexiel's no-model image card against a fixed 20-image set with known ground truth.

The acceptance criterion for the image card (tickets b531ece24d7e / c259c37acb2d) is that a TEXT-ONLY model can
answer "what is in this image?" from the card alone. That is measurable: every image has a known scene
(terminal / chart / document / photo / solid / blank) and a few things the picture plainly says. The benchmark
builds or reuses the image set, runs vision.image_card() on each, and reports scene accuracy and word recall.

    .venv/bin/python scripts/bench_image_card.py                 # build the set if missing, then score
    .venv/bin/python scripts/bench_image_card.py --json out.json # also write the per-image detail
    .venv/bin/python scripts/bench_image_card.py --set DIR       # score an existing set

Offline and deterministic: the images are drawn with Pillow, so no network and no model weights are needed. The
card is allowed to use whatever local tools are installed (Pillow, tesseract/rapidocr, zbar); the script reports
which were present so a low score can be told apart from a missing dependency."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from hexiel import vision

DEFAULT_SET = Path(__file__).resolve().parent / "image_bench_set"
MONO = "/usr/share/fonts/TTF/DejaVuSansMono.ttf"
SANS = "/usr/share/fonts/TTF/DejaVuSans.ttf"

SCENES = ("terminal", "chart", "document", "photo", "simple", "solid", "blank")


def _font(path: str, size: int):
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def _terminal(lines, w=900, h=460):
    img = Image.new("RGB", (w, h), (18, 20, 26))
    d = ImageDraw.Draw(img)
    f = _font(MONO, 15)
    d.rectangle([0, 0, w, 30], fill=(40, 44, 52))
    for i, ln in enumerate(lines[:24]):
        d.text((14, 42 + i * 20), ln, font=f, fill=(200, 210, 220))
    return img


def _chart(kind: str, w=760, h=460):
    import math

    img = Image.new("RGB", (w, h), (255, 255, 255))
    d = ImageDraw.Draw(img)
    f, fs = _font(SANS, 20), _font(SANS, 15)
    title = {
        "bar": "Monthly sales",
        "line": "Requests per day",
        "pie": "Traffic by source",
    }[kind]
    d.text((30, 18), title, font=f, fill=(20, 20, 20))
    if kind == "bar":
        for i, v in enumerate([3, 7, 5, 9, 4, 8]):
            x = 60 + i * 100
            d.rectangle([x, 400 - v * 32, x + 60, 400], fill=(70, 130, 200))
            d.text(
                (x + 10, 405),
                ["Jan", "Feb", "Mar", "Apr", "May", "Jun"][i],
                font=fs,
                fill=(60, 60, 60),
            )
        d.line([50, 400, 720, 400], fill=(0, 0, 0), width=2)
        d.line([50, 60, 50, 400], fill=(0, 0, 0), width=2)
    elif kind == "line":
        pts = [(60 + i * 100, 380 - int(120 * math.sin(i / 2) + 120)) for i in range(7)]
        d.line(pts, fill=(200, 60, 60), width=4)
        for p in pts:
            d.ellipse([p[0] - 6, p[1] - 6, p[0] + 6, p[1] + 6], fill=(200, 60, 60))
        d.line([50, 400, 720, 400], fill=(0, 0, 0), width=2)
        d.line([50, 60, 50, 400], fill=(0, 0, 0), width=2)
    else:
        box = [260, 110, 560, 410]
        d.pieslice(box, 0, 130, fill=(70, 130, 200))
        d.pieslice(box, 130, 250, fill=(230, 170, 60))
        d.pieslice(box, 250, 360, fill=(90, 190, 120))
        for t, p in [
            ("search 36%", (600, 160)),
            ("direct 33%", (600, 210)),
            ("social 31%", (600, 260)),
        ]:
            d.text(p, t, font=fs, fill=(40, 40, 40))
    return img


def _page(lines, w=880, h=560):
    img = Image.new("RGB", (w, h), (250, 250, 248))
    d = ImageDraw.Draw(img)
    f, fb = _font(SANS, 17), _font(SANS, 30)
    d.text((60, 40), lines[0], font=fb, fill=(15, 15, 15))
    y = 95
    for ln in lines[1:]:
        d.multiline_text((60, y), ln, font=f, fill=(45, 45, 45))
        y += 26 * (ln.count("\n") + 1) + 6
    return img


def build_set(target: Path) -> dict:
    """Draw the 20 images and write truth.json. Deterministic, so a rebuild reproduces the same set."""
    target.mkdir(parents=True, exist_ok=True)
    made: dict[str, Image.Image] = {}
    made["01_terminal_clean.png"] = _terminal(
        [
            "$ git status",
            "On branch main",
            "nothing to commit, working tree clean",
            "",
            "$ pytest -q",
            "1564 passed, 3 skipped in 219.02s",
        ]
    )
    made["02_terminal_version.png"] = _terminal(
        [
            "$ hexiel --version",
            "hexiel 1.9.9",
            "",
            "$ cat pyproject.toml",
            "[tool.ruff]",
            "line-length = 100",
        ]
    )
    made["03_terminal_traceback.png"] = _terminal(
        [
            "Traceback (most recent call last):",
            '  File "app.py", line 12, in <module>',
            "    main()",
            "ValueError: bad input",
        ]
    )
    made["04_terminal_docker.png"] = _terminal(
        [
            "$ docker ps",
            "CONTAINER ID   IMAGE    STATUS",
            "a1b2c3d4e5f6   nginx    Up 3 hours",
            "f6e5d4c3b2a1   redis    Up 3 hours",
        ]
    )
    made["05_terminal_ls.png"] = _terminal(
        [
            "$ ls -la",
            "drwxr-xr-x  files",
            "-rw-r--r--  README.md",
            "-rw-r--r--  setup.py",
        ]
    )
    made["06_terminal_log.png"] = _terminal(
        [
            "$ tail -f app.log",
            "2026-12-14 10:00:01 INFO starting",
            "2026-12-14 10:00:02 WARN slow query",
            "2026-12-14 10:00:03 ERROR timeout",
        ]
    )
    made["07_chart_bar.png"] = _chart("bar")
    made["08_chart_line.png"] = _chart("line")
    made["09_chart_pie.png"] = _chart("pie")
    made["10_document_report.png"] = _page(
        [
            "Quarterly Report",
            "Revenue in Q4 was 4.2 million, up 18 percent\non the same quarter last year.",
            "Costs rose 6 percent. The team grew from 12\nto 15 people.",
        ]
    )
    made["11_document_invoice.png"] = _page(
        [
            "Invoice 10432",
            "Billed to: Acme Ltd\nDate: 14 December 2026",
            "Total due: $1,240.00\nPayment terms: 30 days",
        ]
    )
    made["12_document_meeting.png"] = _page(
        [
            "Meeting notes",
            "Attendees: Josh, Sam, Priya\nDecision: ship the parser fix on Friday",
            "Action: Josh to write the regression test",
        ]
    )
    made["13_solid_blue.png"] = Image.new("RGB", (500, 400), (40, 90, 160))
    circle = Image.new("RGB", (500, 400), (250, 250, 250))
    ImageDraw.Draw(circle).ellipse([150, 100, 350, 300], fill=(200, 50, 50))
    made["14_shape_red_circle.png"] = circle
    box = Image.new("RGB", (500, 400), (30, 30, 30))
    ImageDraw.Draw(box).rectangle([80, 80, 420, 320], outline=(90, 200, 120), width=6)
    made["15_dark_green_box.png"] = box
    sky = Image.new("RGB", (640, 420))
    px = sky.load()
    for y in range(420):
        for x in range(640):
            px[x, y] = (int(120 + 100 * y / 420), int(160 + 60 * (1 - y / 420)), 220)
    made["16_photo_sky_gradient.png"] = sky.filter(ImageFilter.GaussianBlur(2))
    beach = Image.new("RGB", (640, 420), (245, 235, 215))
    bd = ImageDraw.Draw(beach)
    bd.ellipse([200, 120, 440, 360], fill=(190, 150, 90))
    bd.rectangle([0, 340, 640, 420], fill=(90, 140, 70))
    made["17_photo_beach_scene.png"] = beach
    objs = Image.new("RGB", (640, 420), (240, 240, 235))
    od = ImageDraw.Draw(objs)
    for i in range(9):
        od.ellipse(
            [40 + i * 65, 150 + (i % 3) * 60, 90 + i * 65, 200 + (i % 3) * 60],
            fill=(60 + i * 15, 90, 160),
        )
    made["18_flat_shapes.png"] = objs
    made["19_blank_white.png"] = Image.new("RGB", (600, 200), (255, 255, 255))
    hello = Image.new("RGB", (600, 200), (0, 0, 0))
    ImageDraw.Draw(hello).text(
        (20, 80), "HELLO", fill=(255, 255, 255), font=_font(SANS, 28)
    )
    made["20_black_hello.png"] = hello
    for name, img in made.items():
        img.save(target / name)
    truth = {
        "01_terminal_clean.png": {
            "scene": "terminal",
            "says": ["git status", "clean", "passed"],
        },
        "02_terminal_version.png": {
            "scene": "terminal",
            "says": ["hexiel", "1.9.9", "ruff"],
        },
        "03_terminal_traceback.png": {
            "scene": "terminal",
            "says": ["traceback", "valueerror"],
        },
        "04_terminal_docker.png": {
            "scene": "terminal",
            "says": ["docker", "nginx", "redis"],
        },
        "05_terminal_ls.png": {"scene": "terminal", "says": ["ls", "readme"]},
        "06_terminal_log.png": {
            "scene": "terminal",
            "says": ["log", "error", "timeout"],
        },
        "07_chart_bar.png": {"scene": "chart", "chart_kind": "bar", "says": ["sales"]},
        "08_chart_line.png": {
            "scene": "chart",
            "chart_kind": "line",
            "says": ["requests"],
        },
        "09_chart_pie.png": {
            "scene": "chart",
            "chart_kind": "pie",
            "says": ["traffic"],
        },
        "10_document_report.png": {"scene": "document", "says": ["report", "revenue"]},
        "11_document_invoice.png": {"scene": "document", "says": ["invoice", "1,240"]},
        "12_document_meeting.png": {
            "scene": "document",
            "says": ["meeting", "decision"],
        },
        "13_solid_blue.png": {"scene": "solid", "says": []},
        "14_shape_red_circle.png": {"scene": "simple", "says": []},
        "15_dark_green_box.png": {"scene": "simple", "says": []},
        "16_photo_sky_gradient.png": {"scene": "photo", "says": []},
        "17_photo_beach_scene.png": {"scene": "photo", "says": []},
        "18_flat_shapes.png": {"scene": "simple", "says": []},
        "19_blank_white.png": {"scene": "blank", "says": []},
        "20_black_hello.png": {"scene": "simple", "says": ["hello"]},
    }
    (target / "truth.json").write_text(json.dumps(truth, indent=1))
    return truth


def detect_scene(card: str) -> str:
    """What the card says the picture is, read back the way a model would: look for the stated kind."""
    m = re.search(r"^scene: (\w+)", card, re.MULTILINE)
    if m:
        return m.group(1)
    low = card.lower()
    if "no text and no detail" in low or "blank" in low:
        return "blank"
    if "terminal" in low or "command line" in low:
        return "terminal"
    if "chart" in low or "graph" in low or "plot" in low:
        return "chart"
    if (
        "document" in low
        or "page of text" in low
        or "invoice" in low
        or "report" in low
    ):
        return "document"
    if "photograph" in low or "photo" in low:
        return "photo"
    if "flat" in low or "solid" in low:
        return "solid"
    return "unknown"


def score(card: str, want: dict) -> dict:
    low = card.lower()
    got_scene = detect_scene(card)
    words = [w for w in want.get("says", [])]
    hit = [w for w in words if w.lower() in low]
    kind_ok = True
    if want.get("chart_kind"):
        kind_ok = want["chart_kind"] in low
    return {
        "scene": got_scene,
        "scene_ok": got_scene == want["scene"],
        "chart_kind_ok": kind_ok,
        "words_hit": hit,
        "words_total": len(words),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--set",
        type=Path,
        default=DEFAULT_SET,
        help="directory holding the set and truth.json",
    )
    ap.add_argument("--json", type=Path, help="write the per-image detail here")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not (args.set / "truth.json").exists():
        print(f"building the image set in {args.set}")
        truth = build_set(args.set)
    else:
        truth = json.loads((args.set / "truth.json").read_text())

    import importlib.util

    have = {
        "Pillow": importlib.util.find_spec("PIL") is not None,
        "tesseract": __import__("shutil").which("tesseract") is not None,
        "rapidocr": importlib.util.find_spec("rapidocr_onnxruntime") is not None,
        "zbar": __import__("shutil").which("zbarimg") is not None,
    }
    print(
        "local tools: "
        + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in have.items())
    )

    rows, right, total_words, hit_words, kind_right, kind_total = [], 0, 0, 0, 0, 0
    for name in sorted(truth):
        path = args.set / name
        if not path.exists():
            print(f"  MISSING {name}")
            continue
        card = vision.image_card(path.read_bytes())
        got = score(card, truth[name])
        rows.append({"image": name, "want": truth[name], "card": card, **got})
        right += got["scene_ok"]
        total_words += got["words_total"]
        hit_words += len(got["words_hit"])
        if truth[name].get("chart_kind"):
            kind_total += 1
            kind_right += got["chart_kind_ok"]
        if not args.quiet:
            mark = "ok " if got["scene_ok"] else "MISS"
            print(
                f"  {mark} {name:28} want={truth[name]['scene']:9} got={got['scene']:9} "
                f"words {len(got['words_hit'])}/{got['words_total']}"
            )

    n = len(rows)
    scene_pct = 100 * right / n if n else 0
    word_pct = 100 * hit_words / total_words if total_words else 0
    print(f"\n  scene accuracy : {right}/{n}  ({scene_pct:.0f}%)")
    print(f"  word recall    : {hit_words}/{total_words}  ({word_pct:.0f}%)")
    if kind_total:
        print(f"  chart kind     : {kind_right}/{kind_total}")
    print("\n  threshold for the tickets: scene >= 90% and word recall >= 80%")
    if args.json:
        args.json.write_text(
            json.dumps(
                {"rows": rows, "scene_pct": scene_pct, "word_pct": word_pct}, indent=1
            )
        )
        print(f"  wrote {args.json}")
    return 0 if (scene_pct >= 90 and word_pct >= 80) else 1


if __name__ == "__main__":
    raise SystemExit(main())
