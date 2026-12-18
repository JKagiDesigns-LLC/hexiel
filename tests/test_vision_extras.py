"""No-model image card, PDFs without a text layer, and render-and-look."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import vision
from hexiel.config import ModelConfig
from tests.test_symbols import session_in

def _hello_pdf(text: str = "Quarterly invoice total 1234 USD") -> bytes:
    """A one-page PDF with a real text layer and a correct xref table."""
    stream = f"BT /F1 18 Tf 20 80 Td ({text}) Tj ET".encode()
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 144]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


HELLO_PDF = _hello_pdf()


def png(tmp_path, colour="red", size="200x120"):
    out = tmp_path / f"{colour}.png"
    subprocess.run(["magick", "-size", size, f"xc:{colour}", str(out)], check=True)
    return out


needs_magick = pytest.mark.skipif(not shutil.which("magick"), reason="ImageMagick not installed")


@needs_magick
def test_image_card_without_any_model(tmp_path):
    pytest.importorskip("PIL")
    card = vision.image_card(png(tmp_path, "white").read_bytes())
    assert card.startswith("[image card — no vision model was used")
    assert "200×120 png" in card and "overall light" in card and "#ffffff" in card
    assert "nowhere distinct" in card


@pytest.mark.skipif(not (shutil.which("qrencode") and shutil.which("zbarimg")), reason="qrencode/zbar not installed")
def test_image_card_reads_qr_codes(tmp_path):
    qr = tmp_path / "qr.png"
    subprocess.run(["qrencode", "-s", "6", "-o", str(qr), "https://hexiel.tech"], check=True)
    assert "QR-Code:https://hexiel.tech" in vision.image_card(qr.read_bytes())


def test_pdf_with_a_text_layer_is_read_as_text(tmp_path):
    f = tmp_path / "invoice.pdf"
    f.write_bytes(HELLO_PDF)
    pages = vision.pdf_text(f)
    assert pages[0][1] == "text" and "Quarterly invoice total 1234" in pages[0][2]


@needs_magick
@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="poppler not installed")
def test_scanned_pdf_pages_are_rendered_and_read(tmp_path, monkeypatch):
    scan = tmp_path / "scan.pdf"
    subprocess.run(["magick", str(png(tmp_path, "navy")), str(scan)], check=True)
    seen = []
    monkeypatch.setattr(vision, "read_picture", lambda data, session=None, q="": seen.append(data[:8]) or ("vision", "a navy page"))
    pages = vision.pdf_text(scan)
    assert pages == [(1, "vision", "a navy page")] and seen[0] == b"\x89PNG\r\n\x1a\n"
    # and through the read tool
    s = session_in(tmp_path)
    out = next(t for t in s.tools if t.name == "read").run({"path": "scan.pdf"}, s.tool_ctx).text
    assert "page 1 (no text layer — read by a vision model)" in out and "a navy page" in out


def test_read_picture_falls_back_to_ocr_then_card(monkeypatch):
    monkeypatch.setattr(vision, "ocr", lambda data, timeout=30.0: "TOTAL 42")
    assert vision.read_picture(b"x") == ("ocr", "TOTAL 42")
    monkeypatch.setattr(vision, "ocr", lambda data, timeout=30.0: "")
    monkeypatch.setattr(vision, "image_card", lambda data: "[image card]")
    assert vision.read_picture(b"x") == ("card", "[image card]")


def test_markdown_fallback_converter(monkeypatch):
    monkeypatch.setitem(sys.modules, "markdown", None)          # python-markdown is a dependency now: force the fallback
    html = vision.markdown_to_html("# Title\n\n- **one**\n- `two`\n\n```\ncode <x>\n```\n")
    assert "<h1>Title</h1>" in html and "<li><b>one</b></li>" in html and "&lt;x&gt;" in html


@pytest.mark.skipif(not vision.find_browser(), reason="no browser")
def test_render_shows_the_page_or_describes_it(tmp_path, monkeypatch):
    (tmp_path / "page.html").write_text("<body style='background:#c00'><h1>Hello</h1></body>")
    s = session_in(tmp_path)
    render = next(t for t in s.tools if t.name == "render")
    s.model_config = ModelConfig(name="v", provider="anthropic", model="claude-sonnet-5-5")
    out = render.run({"target": "page.html", "width": 400, "height": 300}, s.tool_ctx)
    assert not out.is_error and out.images and "400x300" in out.text.replace("×", "x")
    s.model_config = ModelConfig(name="t", provider="openai", model="qwen3-coder:30b")
    monkeypatch.setattr(vision, "read_picture", lambda data, session=None, q="": ("card", "a red page"))
    out = render.run({"target": "page.html", "width": 400, "height": 300}, s.tool_ctx)
    assert not out.images and "a red page" in out.text and "can't see images" in out.text
    assert render.run({"target": "missing.html"}, s.tool_ctx).is_error


# ---------------------------------------------------------------- the scene line

def _scene(tmp_path, colour, size="300x200"):
    """A flat image of one colour, and the scene the card gives it."""
    pytest.importorskip("PIL")
    card = vision.image_card(png(tmp_path, colour, size).read_bytes())
    for line in card.splitlines():
        if line.startswith("scene: "):
            return line.split(" — ")[0].removeprefix("scene: ")
    return ""


@needs_magick
def test_flat_images_are_named_as_flat_not_described_as_a_screen(tmp_path):
    """'what is in this image?' must not be answered with a scene the picture does not contain."""
    assert _scene(tmp_path, "white") == "blank"      # nothing but one colour
    assert _scene(tmp_path, "blue") == "solid"       # flat, and not white
    assert _scene(tmp_path, "#12141a") == "solid"


@needs_magick
def test_a_flat_image_says_so_rather_than_naming_a_scene(tmp_path):
    pytest.importorskip("PIL")
    card = vision.image_card(png(tmp_path, "white").read_bytes())
    assert "scene: blank" in card and "nothing but one flat colour" in card


def test_classify_reads_the_measurements_it_is_given():
    """The classifier is pure: these are the shapes the measurements actually take, including the hard ones."""
    term = {"edges": 3.0, "distinct": 32, "top_share": 0.9, "sat": 76.0, "light": 23, "greyish": 0.93,
            "w": 900, "h": 460}
    doc = {"edges": 7.2, "distinct": 32, "top_share": 0.97, "sat": 2.0, "light": 248, "greyish": 1.0,
           "w": 880, "h": 560}
    chart = {"edges": 11.9, "distinct": 31, "top_share": 0.77, "sat": 33.4, "light": 226, "greyish": 0.79,
             "w": 760, "h": 460}
    photo = {"edges": 3.0, "distinct": 32, "top_share": 0.05, "sat": 71.1, "light": 187, "greyish": 0.0,
             "w": 640, "h": 420}
    blank = {"edges": 5.1, "distinct": 1, "top_share": 1.0, "sat": 0.0, "light": 255, "greyish": 1.0,
             "w": 600, "h": 200}
    assert vision._classify(term, ["top-left: $ pytest -q", "middle-left: 1564 passed"], []) == "terminal"
    assert vision._classify(doc, ["top-left: Quarterly Report", "middle-left: Revenue was 4.2m"], []) == "document"
    assert vision._classify(chart, ["top-left: Monthly sales"], []) == "chart"
    assert vision._classify(photo, [], []) == "photo"
    assert vision._classify(blank, [], []) == "blank"
    assert vision._classify({}, [], []) == ""        # no measurements: say nothing rather than guess


def test_a_white_page_with_a_single_line_is_still_not_called_flat():
    """A line chart is 97% background; text and edges on the page must save it from 'solid'."""
    graph = {"edges": 9.4, "distinct": 31, "top_share": 0.97, "sat": 1.4, "light": 252, "greyish": 0.99,
             "w": 760, "h": 460}
    assert vision._classify(graph, ["top-left: Requests per day"], []) == "document"
    # the same page with nothing on it IS flat
    assert vision._classify({**graph, "top_share": 0.99}, [], []) == "solid"


def test_the_scene_line_comes_first_and_quotes_the_text():
    """The model reads the card top-down, so the answer to 'what is this?' must be the first line."""
    import io
    pytest.importorskip("PIL")
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (400, 160), (18, 20, 26))
    ImageDraw.Draw(img).text((12, 60), "hello world", fill=(230, 230, 230))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    card = vision.image_card(buf.getvalue())
    body = card.split("]\n", 1)[1].splitlines()
    assert body[0].startswith("scene: "), body[:2]


# ---------------------------------------------------------------- OCR scale

def _ocr_text(png_bytes):
    return " | ".join(vision._ocr_layout(png_bytes))


def test_ocr_score_prefers_the_reading_that_kept_its_spaces():
    """Words run together keep their characters, so spaces-per-character is what separates good from bad."""
    good = [(None, "On branch main", 0.9), (None, "nothing to commit", 0.9)]
    bad = [(None, "Onbranchmain", 0.9), (None, "nothingtocommit", 0.9)]
    assert vision._ocr_score(good) > vision._ocr_score(bad)
    assert vision._ocr_score([]) == 0.0
    assert vision._ocr_score([(None, "nospacesatall", 0.9)]) == 0.0


def test_a_malformed_tesseract_row_is_skipped_not_raised(monkeypatch):
    """tesseract TSV is external output: a row with an empty or non-numeric column used to raise
    ValueError and lose the whole image card. It must skip that row and keep the rest."""
    import types

    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "1\t1\t0\t0\t0\t0\t100\t50\t100\t50\t\t\n"            # empty conf: skip
        "5\t1\t1\t1\t1\t1\t10\t20\t30\t12\t96\tSave\n"        # good: keep
        "5\t1\t1\t1\t1\t2\tbad\t20\t30\t12\t96\tchanges\n"    # non-numeric left: skip
    ).encode()
    monkeypatch.setattr(vision, "_rapid_layout", lambda data: [])
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tesseract" if name == "tesseract" else None)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: types.SimpleNamespace(stdout=tsv, returncode=0, stderr=b""),
    )
    assert vision._ocr_layout(b"image") == ["bottom-right: Save"]


@needs_magick
@pytest.mark.skipif(not pytest.importorskip("PIL", reason="PIL"), reason="PIL")
def test_ocr_keeps_the_spaces_in_a_terminal_screenshot(tmp_path):
    """A merged 'Onbranchmain' is the bug this scale search exists to avoid, and it only shows up on
    small monospace text - the same text at 2x merges where 1x and 3x do not."""
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSansMono.ttf", 15)
    except OSError:
        pytest.skip("DejaVu Sans Mono not installed")
    img = Image.new("RGB", (900, 460), (18, 20, 26))
    d = ImageDraw.Draw(img)
    for i, ln in enumerate(["$ git status", "On branch main", "nothing to commit, working tree clean"]):
        d.text((14, 42 + i * 20), ln, font=font, fill=(200, 210, 220))
    out = tmp_path / "term.png"
    img.save(out)
    got = _ocr_text(out.read_bytes())
    if not got.strip():
        pytest.skip("no OCR engine installed")
    # Assert the reading itself, not the absence of one particular wrong string: the 2x-only version produced
    # "Onbranch main", and an earlier version of this test passed on it because it only looked for "Onbranchmain".
    assert "On branch main" in got, got
