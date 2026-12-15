"""The `receipts` tool.

OCR is wrong sometimes, so most of these tests are about what happens when it is: the tool must leave a
field blank rather than report a wrong amount as certain. The money parser gets the most attention because
1,234.56 and 1.234,56 mean the same number and reading either one wrongly is a silent, expensive error.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from hexiel import receipts
from hexiel.tools import Toolchain, ToolContext

US = """BLUE BOTTLE COFFEE
123 Main St
Date: 2026-03-04
Invoice #: A88231
Latte            4.50
Croissant        3.25
Subtotal         7.75
Tax              0.62
Total          $8.37"""


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


# ---------------------------------------------------------------- money


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$1,234.56", 1234.56),
        ("1,234.56", 1234.56),
        ("1.234,56", 1234.56),  # European order: comma is the decimal point
        ("$0.99", 0.99),
        ("42", 42.0),  # whole units with no separator is legitimate
        (
            "1,234",
            1234.0,
        ),  # three digits after a comma is a thousands separator, not decimals
        ("€42", 42.0),
    ],
)
def test_money_reads_both_decimal_conventions(raw, expected):
    assert receipts._money_to_float(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    "raw", ["", "abc", "$1.2.3", "$1,234.5", "1.2.3,4", "12.5", "1,2"]
)
def test_ambiguous_money_is_refused_rather_than_guessed(raw):
    """A wrong amount reported as certain is worse than a blank cell - which is the whole reason this
    returns None instead of a best guess."""
    assert receipts._money_to_float(raw) is None


# ---------------------------------------------------------------- fields


def test_a_us_receipt_reads_the_fields_off_its_lines():
    got = receipts.extract_text(US)
    assert got["vendor"] == "BLUE BOTTLE COFFEE"
    assert got["fields"]["subtotal"] == pytest.approx(7.75)
    assert got["fields"]["tax"] == pytest.approx(0.62)
    assert got["fields"]["total"] == pytest.approx(8.37)
    assert got["fields"]["date"] == "2026-03-04"


def test_the_total_is_not_the_subtotal():
    """'subtotal' contains 'total'. A pattern that misses that reports the subtotal as the amount due on
    the most ordinary receipt there is - the single worst outcome for this tool."""
    got = receipts.extract_text("Subtotal 7.75\nTotal 8.37")
    assert got["fields"]["total"] == pytest.approx(8.37)
    assert got["fields"]["subtotal"] == pytest.approx(7.75)


@pytest.mark.parametrize(
    ("text", "total"),
    [
        ("Zwischensumme 6,00\nMwSt 1,14\nGesamt 7,14", 7.14),  # German
        ("Sous-total 10,00\nTVA 2,00\nMontant 12,00", 12.0),  # French
    ],
)
def test_labels_in_other_languages_are_read(text, total):
    """A receipt in German is not an empty receipt, and 'sous-total' contains 'total' just as 'subtotal' does."""
    assert receipts.extract_text(text)["fields"]["total"] == pytest.approx(total)


def test_a_total_below_the_subtotal_is_discarded_not_reported():
    """Arithmetic that cannot be right means the label was misread. Reporting it looks like a reading and is
    actually a guess."""
    got = receipts.extract_text("Subtotal 10.00\nTotal 5.00")
    assert "total" not in got["fields"], "a total under the subtotal must not survive"
    assert "total" in got["missing"]
    assert "discarded" in got["source"]["total"]


def test_a_value_on_the_next_line_is_read():
    """Two-column receipts put the label and the amount on separate lines."""
    got = receipts.extract_text(
        "ACME SUPPLY INC\nSubtotal\n   1,200.00\nTax\n      96.00\nTotal\n   1,296.00"
    )
    assert got["fields"]["total"] == pytest.approx(1296.0)
    assert got["fields"]["subtotal"] == pytest.approx(1200.0)


def test_nothing_found_is_reported_as_missing_not_invented():
    got = receipts.extract_text("CORNER SHOP\nThanks for visiting")
    assert got["fields"] == {}
    assert set(got["missing"]) >= {"total", "subtotal", "tax"}
    assert got["vendor"] == "CORNER SHOP"


def test_the_line_a_value_came_from_is_kept():
    """'where did 8.37 come from?' must be answerable, or a surprising number cannot be checked."""
    got = receipts.extract_text(US)
    assert "Total" in got["source"]["total"] and "8.37" in got["source"]["total"]


# ---------------------------------------------------------------- images and sheets


def _receipt_image(path: Path, lines: list[str]) -> Path:
    PIL = pytest.importorskip("PIL")
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (560, 340), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSansMono.ttf", 16)
    except OSError:
        font = PIL.ImageFont.load_default()
    for index, line in enumerate(lines):
        draw.text((20, 18 + index * 26), line, font=font, fill=(20, 20, 20))
    image.save(path)
    return path


def test_a_folder_of_receipts_becomes_a_spreadsheet(ctx, tmp_path):
    _receipt_image(tmp_path / "a.png", US.splitlines())
    _receipt_image(tmp_path / "b.png", ["ACME SUPPLY INC", "Total", "   1,296.00"])
    out = tmp_path / "receipts.csv"
    result = receipts.run({"op": "sheet", "path": str(tmp_path), "out": str(out)}, ctx)
    if "no text found" in result.text or "0 row" in result.text:
        pytest.skip("no OCR engine installed")
    assert out.exists()
    rows = list(csv.DictReader(out.open()))
    assert len(rows) == 2
    assert set(rows[0]) == set(receipts.COLUMNS)
    assert any(row["total"] for row in rows), "at least one total should have been read"


def test_xlsx_output_is_written(ctx, tmp_path):
    pytest.importorskip("openpyxl")
    _receipt_image(tmp_path / "a.png", US.splitlines())
    out = tmp_path / "receipts.xlsx"
    result = receipts.run({"op": "sheet", "path": str(tmp_path), "out": str(out)}, ctx)
    if "no text found" in result.text:
        pytest.skip("no OCR engine installed")
    import openpyxl

    book = openpyxl.load_workbook(out)
    sheet = book.active
    assert [cell.value for cell in sheet[1]] == receipts.COLUMNS


def test_sheet_needs_an_output_path(ctx, tmp_path):
    _receipt_image(tmp_path / "a.png", ["x"])
    assert receipts.run({"op": "sheet", "path": str(tmp_path)}, ctx).is_error


def test_sheet_refuses_an_unknown_extension(ctx, tmp_path):
    _receipt_image(tmp_path / "a.png", ["x"])
    result = receipts.run(
        {"op": "sheet", "path": str(tmp_path), "out": str(tmp_path / "out.pdf")}, ctx
    )
    assert result.is_error and ".csv or .xlsx" in result.text


def test_a_missing_folder_is_reported_not_raised(ctx, tmp_path):
    result = receipts.run({"op": "extract", "path": str(tmp_path / "nope")}, ctx)
    assert result.is_error and "no such file" in result.text


def test_an_empty_folder_says_so(ctx, tmp_path):
    result = receipts.run({"op": "extract", "path": str(tmp_path)}, ctx)
    assert result.is_error and "no images" in result.text


def test_an_image_with_no_text_is_reported_as_such(ctx, tmp_path):
    """A blank scan must not look like a receipt with no fields - it is a different failure."""
    PIL = pytest.importorskip("PIL", reason="PIL")

    PIL.Image.new("RGB", (400, 200), (255, 255, 255)).save(tmp_path / "blank.png")
    if not _has_ocr():
        pytest.skip("no OCR engine installed")
    result = receipts.run({"op": "extract", "path": str(tmp_path)}, ctx)
    assert "no text found" in result.text or "not read" in result.text


def _has_ocr() -> bool:
    import shutil

    if shutil.which("tesseract"):
        return True
    try:
        import rapidocr_onnxruntime  # noqa: F401

        return True
    except ImportError:
        return False


def test_unknown_op_is_refused(ctx, tmp_path):
    assert receipts.run({"op": "explode", "path": str(tmp_path)}, ctx).is_error


def test_the_tool_writes_files_so_it_is_not_readonly():
    tool = receipts.tool_def()
    assert tool.name == "receipts"
    assert tool.readonly is False, "op=sheet writes a file, so it goes through the gate"
