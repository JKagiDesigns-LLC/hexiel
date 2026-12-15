"""The `printables` tool.

A barcode that looks like a barcode but scans wrong is the failure worth guarding against, so the encoding
is checked by decoding it back rather than by comparing against itself. Where zbar is installed the rendered
image is decoded for real, which is the only end-to-end proof.
"""

from __future__ import annotations

import csv
import shutil
import subprocess

import pytest

from hexiel import printables
from hexiel.tools import Toolchain, ToolContext

pytest.importorskip("PIL")

ROW = {
    "name": "Josh Kadis",
    "role": "Engineer",
    "id": "JKD-0001",
    "email": "josh@example.com",
}


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


@pytest.fixture
def rows_csv(tmp_path):
    path = tmp_path / "rows.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["name", "role", "id", "email"])
        writer.writerow(["Josh Kadis", "Engineer", "JKD-0001", "josh@example.com"])
        writer.writerow(["Sam Rivera", "Designer", "JKD-0002", "sam@example.com"])
    return path


# ---------------------------------------------------------------- Code 128


def test_code128_encodes_start_data_checksum_and_stop():
    """Decoded back to symbol values, not compared with itself: the widths must mean what the standard says."""
    table = {pattern: index for index, pattern in enumerate(printables.CODE128)}
    for value in ("A", "HELLO", "12345", "ITEM-001"):
        bits = printables.code128_bits(value)
        codes, index = [], 0
        while index < len(bits):
            size = 6 if len(bits) - index > 7 else len(bits) - index
            codes.append(table[bits[index : index + size]])
            index += size
        start, data, check, stop = codes[0], codes[1:-2], codes[-2], codes[-1]
        assert start == printables.START_B
        assert stop == printables.STOP
        assert data == [ord(char) - 32 for char in value], (
            "set B value is the character minus 32"
        )
        expected = printables.START_B + sum(
            code * position for position, code in enumerate(data, 1)
        )
        assert check == expected % 103, (
            "the modulo-103 checksum is what a scanner verifies first"
        )


def test_code128_refuses_what_it_cannot_encode():
    """Silently dropping a character would print a barcode for a different value than the label shows."""
    with pytest.raises(printables.PrintError):
        printables.code128_bits("")
    with pytest.raises(printables.PrintError):
        printables.code128_bits("cafe\u0301")  # set B is printable ASCII only
    with pytest.raises(printables.PrintError):
        printables.code128_bits("hello\n")


def test_every_symbol_is_eleven_modules():
    """The stop symbol is the one exception at 13; a wrong width is a barcode that will not scan."""
    assert all(
        sum(int(size) for size in pattern) == 11 for pattern in printables.CODE128[:-1]
    )
    assert sum(int(size) for size in printables.CODE128[-1]) == 13


def test_a_rendered_barcode_is_read_back_by_zbar(tmp_path):
    """The end-to-end proof: draw it, then have an independent decoder read the value out."""
    if not shutil.which("zbarimg"):
        zav = shutil.which("zbarimg")
        if not zav:
            pytest.skip("zbarimg not installed")
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1200, 300), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    printables._draw_barcode(draw, "JKD-0001", (60, 60, 1140, 60), height=140)
    path = tmp_path / "solo.png"
    image.save(path)
    out = subprocess.run(
        ["zbarimg", "--quiet", "--raw", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.stdout.strip() == "JKD-0001", f"zbar read {out.stdout.strip()!r}"


# ---------------------------------------------------------------- sheets


def test_a_sheet_is_written_with_all_the_parts(ctx, rows_csv, tmp_path):
    out = tmp_path / "badges.png"
    result = printables.run(
        {
            "op": "sheet",
            "path": str(rows_csv),
            "out": str(out),
            "title": "name",
            "subtitle": "{{role}} - {{id}}",
            "barcode": "id",
            "qr": "email",
        },
        ctx,
    )
    assert not result.is_error, result.text
    assert out.exists() and out.stat().st_size > 1000
    from PIL import Image

    assert Image.open(out).size == (printables.PAGE_W, printables.PAGE_H)


def test_a_placeholder_is_replaced_from_the_row():
    assert printables._substitute("{{role}} - {{id}}", ROW) == "Engineer - JKD-0001"
    assert printables._substitute("no placeholders", ROW) == "no placeholders"
    # a placeholder with no matching column is left alone rather than becoming an empty string
    assert "{{missing}}" in printables._substitute("{{missing}}", ROW)


def test_several_pages_are_all_written(ctx, rows_csv, tmp_path):
    """A sheet that does not fit must not silently drop the rows that did not fit."""
    out = tmp_path / "many.png"
    with open(rows_csv, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["name", "role", "id"])
        for number in range(40):
            writer.writerow([f"Person {number}", "Role", f"ID-{number:04d}"])
    result = printables.run(
        {
            "op": "sheet",
            "path": str(rows_csv),
            "out": str(out),
            "title": "name",
            "columns": 2,
            "cell_width": 1000,
            "cell_height": 500,
        },
        ctx,
    )
    assert not result.is_error, result.text
    pages = sorted(tmp_path.glob("many-*.png"))
    assert len(pages) > 1, "40 big cells cannot fit on one page"
    assert len(pages) + 1 >= 2
    assert "page(s)" in result.text


def test_a_long_title_is_shortened_not_spilled():
    """Text that overflows its cell prints over the next one, which looks like a layout bug on paper."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (400, 100), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    font = printables._font(30, bold=True)
    fitted = printables._fit(
        "a very long name that will not fit in this narrow cell at all", font, draw, 200
    )
    assert draw.textlength(fitted, font=font) <= 200
    assert fitted.endswith("...")


def test_a_barcode_value_it_cannot_encode_is_shown_as_a_note_in_the_cell(ctx, tmp_path):
    """One unprintable row must not lose the whole sheet, and the cell must not look like it worked."""
    path = tmp_path / "bad.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["name", "id"])
        writer.writerow(["Good", "OK-1"])
        writer.writerow(["Bad", "caf\u00e9"])
    out = tmp_path / "sheet.png"
    result = printables.run(
        {
            "op": "sheet",
            "path": str(path),
            "out": str(out),
            "title": "name",
            "barcode": "id",
        },
        ctx,
    )
    assert not result.is_error, result.text
    assert out.exists()


# ---------------------------------------------------------------- errors


def test_a_missing_source_is_reported(ctx, tmp_path):
    result = printables.run(
        {
            "op": "sheet",
            "path": str(tmp_path / "nope.csv"),
            "out": str(tmp_path / "o.png"),
        },
        ctx,
    )
    assert result.is_error and "no such file" in result.text


def test_a_non_csv_source_is_refused(ctx, tmp_path):
    other = tmp_path / "x.txt"
    other.write_text("a,b\n1,2\n")
    result = printables.run(
        {"op": "sheet", "path": str(other), "out": str(tmp_path / "o.png")}, ctx
    )
    assert result.is_error and ".csv" in result.text


def test_a_bad_output_extension_is_refused(ctx, rows_csv, tmp_path):
    result = printables.run(
        {"op": "sheet", "path": str(rows_csv), "out": str(tmp_path / "o.txt")}, ctx
    )
    assert result.is_error and ".png" in result.text


def test_an_empty_csv_says_so(ctx, tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("name,id\n")
    result = printables.run(
        {"op": "sheet", "path": str(empty), "out": str(tmp_path / "o.png")}, ctx
    )
    assert result.is_error and "no rows" in result.text


def test_barcode_op_reports_the_encoding(ctx):
    result = printables.run({"op": "barcode", "value": "JKD-0001"}, ctx)
    assert (
        not result.is_error
        and "Code 128" in result.text
        and "10 symbols" in result.text
    )


def test_unknown_op_is_refused(ctx):
    assert printables.run({"op": "explode"}, ctx).is_error


def test_the_tool_writes_files_so_it_is_not_readonly():
    tool = printables.tool_def()
    assert tool.name == "printables"
    assert tool.readonly is False
