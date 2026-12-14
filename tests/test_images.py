"""Images typed in a user message attach directly (no view_image round-trip),
reach both provider formats, and are elided from stale history."""

import base64
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel.llm import AnthropicProvider, OpenAICompatProvider
from hexiel.tools import (
    MAX_VISION_SIDE,
    attach_images,
    image_payload,
    parse_image_size,
)
from tests.test_core import make_ctx, tool_by_name

# 1x1 transparent PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def test_attach_finds_relative_at_and_quoted_paths(tmp_path):
    (tmp_path / "shot.png").write_bytes(PNG)
    (tmp_path / "my pics").mkdir()
    (tmp_path / "my pics" / "b.png").write_bytes(PNG)
    text = 'what is in @shot.png, and "my pics/b.png"? also shot.png again, ignore missing.jpg'
    images, notes = attach_images(text, str(tmp_path))
    assert len(images) == 2  # deduped; missing file skipped
    assert images[0]["media_type"] == "image/png"
    assert "1x1 png" in notes[0]


def test_attach_ignores_non_images_and_plain_text(tmp_path):
    (tmp_path / "notes.txt").write_text("hi")
    (tmp_path / "fake.png").write_text("not really a png")
    images, notes = attach_images("read notes.txt and fake.png", str(tmp_path))
    assert images == [] and notes == []


def test_user_images_convert_for_both_providers():
    img = {"media_type": "image/png", "data": "AAAA", "approx_tokens": 100}
    msgs = [{"role": "user", "content": "describe", "images": [img]}]
    oa = OpenAICompatProvider._convert_messages(msgs)[0]["content"]
    assert oa[0] == {"type": "text", "text": "describe"}
    assert oa[1]["image_url"]["url"] == "data:image/png;base64,AAAA"
    an = AnthropicProvider._convert_messages(msgs)[0]["content"]
    assert an[0]["type"] == "image" and an[0]["source"]["data"] == "AAAA"
    assert an[-1] == {"type": "text", "text": "describe"}


def test_stale_images_are_elided(tmp_path):
    from hexiel.config import ModelConfig, Settings
    from hexiel.session import Session

    s = Session(
        ModelConfig(name="t", provider="openai", model="m", base_url="http://x"),
        Settings(),
        str(tmp_path),
        [],
        "sys",
    )
    img = {"media_type": "image/png", "data": "AAAA", "approx_tokens": 100}
    s.messages = [
        {"role": "user", "content": "old", "images": [img]},
        {"role": "assistant", "content": "seen it"},
        {"role": "user", "content": "mid"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "new", "images": [img]},
        {"role": "assistant", "content": "ok"},
    ]
    assert s._elide_stale_tools() >= 1
    assert "images" not in s.messages[0] and "image elided" in s.messages[0]["content"]
    assert s.messages[4].get("images")  # current turn keeps its image


def test_resume_latest_is_per_project(tmp_path):
    from hexiel.config import ModelConfig, Settings
    from hexiel.session import Session

    mc = ModelConfig(name="t", provider="openai", model="m", base_url="http://x")
    a, b = tmp_path / "proj-a", tmp_path / "proj-b"
    for cwd, text in ((a, "in A"), (b, "in B")):
        s = Session(mc, Settings(), str(cwd), [], "sys")
        s.messages = [{"role": "user", "content": text}]
        s.save()
    assert Session.resume_latest(str(a))["messages"][0]["content"] == "in A"
    assert Session.resume_latest(str(b))["messages"][0]["content"] == "in B"
    assert Session.resume_latest(str(tmp_path / "elsewhere")) is None


# ---------------------------------------------------------------- vision size cap


def _png(width: int, height: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, "PNG")
    return buf.getvalue()


def test_tall_screenshot_is_downscaled_for_vision():
    """A full-page screenshot (1691x13580) used to reach the vision model unshrunk; it never finished inside the
    describe_image budget, so every call fell back to OCR. It is now capped to the long side before it is sent."""
    payload, note = image_payload(_png(1691, 13580))
    width, height, _fmt = parse_image_size(base64.b64decode(payload["data"]))
    assert max(width, height) <= MAX_VISION_SIDE
    assert "downscaled" in note


def test_wide_screenshot_keeps_a_readable_long_side():
    """A 1080p screenshot must stay wide enough to read its UI text: the cap is on the long side, not the area."""
    payload, _note = image_payload(_png(1920, 1080))
    width, height, _fmt = parse_image_size(base64.b64decode(payload["data"]))
    assert max(width, height) == MAX_VISION_SIDE
    assert height < width  # aspect ratio preserved


def test_small_image_is_untouched():
    data = _png(300, 80)
    payload, note = image_payload(data)
    assert (
        base64.b64decode(payload["data"]) == data
    )  # byte-identical: no needless re-encode
    assert "downscaled" not in note
    assert "300x80" in note


def test_image_payload_rejects_non_images():
    assert image_payload(b"not an image at all") is None


def test_oversized_image_that_cannot_be_decoded_is_refused():
    """The original bug shipped huge images at full cost. An oversized image Pillow cannot decode must be refused
    (None), never passed through: its header alone would still claim the full token count."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4000, 4000), "white").save(buf, "PNG")
    truncated = buf.getvalue()[:1200]  # header reads 4000x4000, the body is cut off
    assert parse_image_size(truncated)[:2] == (4000, 4000)
    assert image_payload(truncated) is None


def test_view_image_says_too_large_not_unsupported(tmp_path):
    """A real PNG that is too big to shrink gets an accurate message, not 'unsupported format'."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4000, 4000), "white").save(buf, "PNG")
    (tmp_path / "big.png").write_bytes(buf.getvalue()[:1200])
    result = tool_by_name("view_image").run({"path": "big.png"}, make_ctx(tmp_path))
    assert result.is_error
    assert "too large" in result.text
    assert "unsupported format" not in result.text


def test_tall_capture_warns_that_the_text_may_be_illegible():
    """A very tall capture squashes to an unreadable width, and the model then guesses the app name with full
    confidence (measured: 127px wide read 'Figma' for a Visual Studio Code page). The note must say so, so a bad
    read never looks like a good one."""
    _payload, note = image_payload(_png(1691, 13580))
    assert "WARNING" in note
    assert "short side" in note


def test_normal_screenshot_gets_no_such_warning():
    """The cap is fine for ordinary aspect ratios: no warning when the short side stays legible."""
    _payload, note = image_payload(_png(1920, 1080))
    assert "downscaled" in note
    assert "WARNING" not in note


def test_untouched_small_image_never_warns():
    """A small image was not downscaled, so a narrow short side is its own business, not a warning about our cap."""
    _payload, note = image_payload(_png(300, 80))
    assert "downscaled" not in note
    assert "WARNING" not in note


# ---------------------------------------------------------------- the vision path end to end


def _vision_session(
    tmp_path, monkeypatch, reply="a login form with a red 'password expired' banner"
):
    """A session whose one vision profile is reachable, with the provider stubbed: nothing leaves the machine.
    Returns (session, seen), where seen holds one (model, system, user, max_tokens, budget, images) per call."""
    from hexiel import planner
    from hexiel.config import Settings
    from tests.test_tool_models import SMALL, make_session

    s = make_session(tmp_path)
    s.settings = Settings(tool_models={"describe_image": {"models": ["small"]}})
    s.on_event = lambda *a, **k: None
    seen = []

    def fake_complete(
        session, mc, system, user, max_tokens=0, budget=None, images=None
    ):
        seen.append((mc, system, user, max_tokens, budget, images))
        return reply, {}

    monkeypatch.setattr(
        planner,
        "_config_profile",
        lambda session, name: SMALL if name == "small" else None,
    )
    monkeypatch.setattr(planner, "complete", fake_complete)
    return s, seen


def test_describe_image_reaches_the_vision_model_with_the_shrunk_image(
    tmp_path, monkeypatch
):
    """The whole path the user hits — describe_image on a real full-page screenshot — with only the provider
    stubbed. This is the regression the timeout fix has to keep: the oversized PNG must arrive at the vision
    model downscaled, and the tool must return the model's words, not an error."""
    s, seen = _vision_session(tmp_path, monkeypatch)
    (tmp_path / "page.png").write_bytes(
        _png(1691, 13580)
    )  # the capture that used to time out
    result = tool_by_name("describe_image").run({"path": "page.png"}, s.tool_ctx)
    assert not result.is_error
    assert (
        "password expired" in result.text
    )  # the vision model's answer, not OCR or a card
    assert "no vision model was usable" not in result.text
    assert len(seen) == 1
    mc, _system, _user, _max_tokens, _budget, images = seen[0]
    assert mc.name == "small"  # the [tool_models] roster, not an arbitrary model
    assert len(images) == 1 and images[0]["media_type"] == "image/png"
    width, height, _fmt = parse_image_size(base64.b64decode(images[0]["data"]))
    assert (
        max(width, height) <= MAX_VISION_SIDE
    )  # shrunk before it is sent: the fix itself
    assert width * height < 1691 * 13580


def test_view_image_attaches_the_downscaled_image(tmp_path, monkeypatch):
    """view_image is the other half of the same path: the image a seeing model gets back must be the small one."""
    s, seen = _vision_session(tmp_path, monkeypatch)
    (tmp_path / "page.png").write_bytes(_png(1691, 13580))
    result = tool_by_name("view_image").run({"path": "page.png"}, s.tool_ctx)
    assert not result.is_error and result.images and "downscaled" in result.text
    width, height, _fmt = parse_image_size(base64.b64decode(result.images[0]["data"]))
    assert max(width, height) <= MAX_VISION_SIDE
    assert seen == []  # a model that sees images needs no description


def test_a_tall_page_is_described_and_the_call_stays_bounded(tmp_path, monkeypatch):
    """The failure mode this replaces: the image went out at full size, the call timed out and the answer
    silently became an OCR fallback. Any of those must fail this test."""
    s, seen = _vision_session(
        tmp_path, monkeypatch, reply="a Visual Studio Code window editing tools.py"
    )
    (tmp_path / "page.png").write_bytes(_png(1691, 13580))
    text = tool_by_name("describe_image").run({"path": "page.png"}, s.tool_ctx).text
    assert "Visual Studio Code" in text
    assert "tesseract" not in text and "image card" not in text
    _mc, _system, _user, max_tokens, budget, images = seen[0]
    assert budget and budget > 0  # still bounded: it can never run forever
    assert max_tokens > 400  # room for a thinking vision model to reason first
    assert images
