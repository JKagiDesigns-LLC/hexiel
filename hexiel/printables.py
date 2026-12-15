"""Printables from a CSV: barcodes, QR codes, labels, name badges and certificates.

Everything is drawn with Pillow, so a sheet comes out of one file with no system program and no extra
dependency. Code 128 is encoded here in about forty lines (the standard is a table of widths), which is
why 1-D barcodes need nothing installed; QR codes go through segno, which is already how `image op=qr`
works - this module reuses that rather than reimplementing it.

A sheet is a page of cells laid out in a grid. Each row of the CSV is one cell, and a cell can hold a
`{{column}}` subtitle, a barcode or a QR code for a column, or all three. `printables op=sheet` prints the
cartesian geometry it used, so a page that comes out wrong can be fixed by numbers rather than guessing.
"""

import csv
import io
from pathlib import Path

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAX_CELLS = 2000
PAGE_W, PAGE_H = 2480, 3508  # A4 at 300 dpi
DPI = 300

# Code 128: the width pattern of each symbol, as six digits (bar,space,bar,space,bar,space) summing to 11.
CODE128 = [
    "212222",
    "222122",
    "222221",
    "121223",
    "121322",
    "131222",
    "122213",
    "122312",
    "132212",
    "221213",
    "221312",
    "231212",
    "112232",
    "122132",
    "122231",
    "113222",
    "123122",
    "123221",
    "223211",
    "221132",
    "221231",
    "213212",
    "223112",
    "312131",
    "311222",
    "321122",
    "321221",
    "312212",
    "322112",
    "322211",
    "212123",
    "212321",
    "232121",
    "111323",
    "131123",
    "131321",
    "112313",
    "132113",
    "132311",
    "211313",
    "231113",
    "231311",
    "112133",
    "112331",
    "132131",
    "113123",
    "113321",
    "133121",
    "313121",
    "211331",
    "231131",
    "213113",
    "213311",
    "213131",
    "311123",
    "311321",
    "331121",
    "312113",
    "312311",
    "332111",
    "314111",
    "221411",
    "431111",
    "111224",
    "111422",
    "121124",
    "121421",
    "141122",
    "141221",
    "112214",
    "112412",
    "122114",
    "122411",
    "142112",
    "142211",
    "241211",
    "221114",
    "413111",
    "241112",
    "134111",
    "111242",
    "121142",
    "121241",
    "114212",
    "124112",
    "124211",
    "411212",
    "421112",
    "421211",
    "212141",
    "214121",
    "412121",
    "111143",
    "111341",
    "131141",
    "114113",
    "114311",
    "411113",
    "411311",
    "113141",
    "114131",
    "311141",
    "411131",
    "211412",
    "211214",
    "211232",
    "2331112",
]
# Code 128 code set B covers printable ASCII 32..126 directly; the value is the character's index in it.
START_B = 104
STOP = 106


class PrintError(Exception):
    """Something the caller asked for that cannot work. Reported, never raised at the model."""


def code128_bits(value: str) -> str:
    """The bar/space widths for `value` in Code 128 set B, as a string of digits.

    Digits alternate bar, space, bar, space ... starting with a bar, so a renderer walks it and draws each
    width in turn. Raises PrintError for a character set B cannot hold (anything outside printable ASCII)."""
    text = str(value)
    if not text:
        raise PrintError("code128 needs something to encode")
    for char in text:
        if not 32 <= ord(char) <= 126:
            raise PrintError(
                f"code128 (set B) cannot encode {char!r}: only printable ASCII is allowed"
            )
    values = [START_B] + [ord(char) - 32 for char in text]
    checksum = values[0]
    for index, code in enumerate(values[1:], start=1):
        checksum += code * index
    values.append(checksum % 103)
    values.append(STOP)
    return "".join(CODE128[code] for code in values)


def _draw_barcode(
    draw, value: str, box: tuple[int, int, int, int], height: int = 90
) -> None:
    """Draw a Code 128 barcode inside `box`, centred. Each symbol is 11 modules wide."""
    bits = code128_bits(value)
    modules = sum(int(size) for size in bits)
    x0, y0, x1, _y1 = box
    available = x1 - x0
    if modules <= 0 or available <= 0:
        return
    scale = available / modules
    x = x0
    dark = True  # a Code 128 pattern starts with a bar
    for size in bits:
        width = int(size) * scale
        if dark:
            draw.rectangle([x, y0, x + width, y0 + height], fill=(0, 0, 0))
        x += width
        dark = not dark


def _qr_image(value: str, size: int):
    """A QR code as a Pillow image. segno is how the rest of hexiel makes these, so it is used here too."""
    try:
        import segno
    except ImportError as exc:
        raise PrintError("QR codes need segno: pip install segno") from exc
    buffer = io.BytesIO()
    segno.make(value, error="m").save(buffer, kind="png", scale=4, border=2)
    buffer.seek(0)
    from PIL import Image

    image = Image.open(buffer).convert("RGBA")
    return image.resize((size, size), Image.NEAREST)


def _font(size: int, bold: bool = False):
    from PIL import ImageFont

    names = (
        [
            "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/TTF/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _fit(text: str, font, draw, max_width: int) -> str:
    """`text` shortened until it fits `max_width`, with an ellipsis. Never overflows the cell."""
    if draw.textlength(text, font=font) <= max_width:
        return text
    while text and draw.textlength(text + "...", font=font) > max_width:
        text = text[:-1]
    return text + "..."


def render_sheet(
    rows: list[dict],
    out: Path,
    *,
    columns: int = 3,
    cell_w: int = 780,
    cell_h: int = 360,
    title_field: str = "",
    subtitle: str = "",
    barcode_field: str = "",
    qr_field: str = "",
    margin: int = 60,
) -> tuple[int, int]:
    """Draw the cells and save a PNG. Returns (pages, cells).

    A cell holds the title, the subtitle with {{column}} filled in, a barcode, a QR code, in that order
    top to bottom. Whatever does not fit is shortened rather than spilling over the edge."""
    from PIL import Image, ImageDraw

    if not rows:
        raise PrintError("there are no rows to print")
    if columns < 1:
        raise PrintError("columns must be 1 or more")
    usable_w = PAGE_W - 2 * margin
    usable_h = PAGE_H - 2 * margin
    per_page = max(1, (usable_w // cell_w) * (usable_h // cell_h))
    cells = rows[:MAX_CELLS]
    pages = (len(cells) + per_page - 1) // per_page
    images = []
    for page in range(pages):
        sheet = Image.new("RGB", (PAGE_W, PAGE_H), (255, 255, 255))
        draw = ImageDraw.Draw(sheet)
        for index, row in enumerate(cells[page * per_page : (page + 1) * per_page]):
            col = index % columns
            line = index // columns
            x0 = margin + col * cell_w
            y0 = margin + line * cell_h
            _draw_cell(
                draw,
                sheet,
                row,
                (x0, y0, x0 + cell_w, y0 + cell_h),
                title_field,
                subtitle,
                barcode_field,
                qr_field,
            )
        images.append(sheet)
    if len(images) == 1:
        out.parent.mkdir(parents=True, exist_ok=True)
        images[0].save(out)
    else:
        # several pages go to one multi-page file with a numbered suffix, so nothing is silently dropped
        out.parent.mkdir(parents=True, exist_ok=True)
        for number, page in enumerate(images, start=1):
            page.save(out.with_name(f"{out.stem}-{number}{out.suffix}"))
    return pages, len(cells)


def _substitute(template: str, row: dict) -> str:
    out = template
    for key, value in row.items():
        out = out.replace("{{" + str(key).strip() + "}}", str(value))
    return out


def _draw_cell(
    draw,
    sheet,
    row: dict,
    box,
    title_field: str,
    subtitle: str,
    barcode_field: str,
    qr_field: str,
) -> None:
    x0, y0, x1, y1 = box
    pad = 14
    draw.rectangle([x0 + 2, y0 + 2, x1 - 2, y1 - 2], outline=(200, 200, 200))
    inner_w = (x1 - x0) - 2 * pad
    y = y0 + pad
    title = str(row.get(title_field, "")) if title_field else ""
    if title:
        font = _font(30, bold=True)
        draw.text(
            (x0 + pad, y),
            _fit(title, font, draw, inner_w),
            font=font,
            fill=(15, 15, 15),
        )
        y += 40
    if subtitle:
        font = _font(20)
        text = _substitute(subtitle, row)
        for part in text.split("\n")[:3]:
            draw.text(
                (x0 + pad, y),
                _fit(part, font, draw, inner_w),
                font=font,
                fill=(60, 60, 60),
            )
            y += 26
    if barcode_field and row.get(barcode_field):
        value = str(row[barcode_field])
        try:
            _draw_barcode(draw, value, (x0 + pad, y + 4, x1 - pad, y + 4))
            font = _font(16)
            label = _fit(value, font, draw, inner_w)
            draw.text(
                (x0 + (x1 - x0 - draw.textlength(label, font=font)) / 2, y + 100),
                label,
                font=font,
                fill=(40, 40, 40),
            )
        except PrintError as exc:
            draw.text((x0 + pad, y), f"[{exc}]", font=_font(14), fill=(190, 40, 40))
        y += 130
    if qr_field and row.get(qr_field):
        try:
            size = min(150, inner_w, y1 - y - pad)
            code = _qr_image(str(row[qr_field]), size)
            sheet.paste(code, (int(x0 + pad), int(y)), code)
        except PrintError as exc:
            draw.text((x0 + pad, y), f"[{exc}]", font=_font(14), fill=(190, 40, 40))


def _load_rows(args: dict, ctx: ToolContext) -> list[dict]:
    raw = str(args.get("path") or args.get("csv") or "")
    if not raw:
        raise PrintError("sheet needs `path` (a CSV of rows)")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(ctx.cwd) / path
    if not path.is_file():
        raise PrintError(f"no such file: {path}")
    if path.suffix.lower() not in (".csv", ".tsv"):
        raise PrintError("the source must be a .csv or .tsv file")
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return [dict(row) for row in csv.DictReader(handle, delimiter=delimiter)]


def _op_sheet(args: dict, ctx: ToolContext) -> ToolResult:
    rows = _load_rows(args, ctx)
    if not rows:
        return text_result("the source has no rows", is_error=True)
    out = str(args.get("out") or "").strip()
    if not out:
        return text_result(
            "sheet needs `out` (where to write the image)", is_error=True
        )
    target = Path(out).expanduser()
    if not target.is_absolute():
        target = Path(ctx.cwd) / target
    if target.suffix.lower() not in (".png", ".pdf"):
        return text_result(
            "out must end in .png (multi-page makes numbered files)", is_error=True
        )
    columns = int(args.get("columns") or 3)
    cell_w = int(args.get("cell_width") or 780)
    cell_h = int(args.get("cell_height") or 360)
    title_field = str(args.get("title") or (next(iter(rows[0]), "")))
    pages, cells = render_sheet(
        rows,
        target.with_suffix(".png"),
        columns=columns,
        cell_w=cell_w,
        cell_h=cell_h,
        title_field=title_field,
        subtitle=str(args.get("subtitle") or ""),
        barcode_field=str(args.get("barcode") or ""),
        qr_field=str(args.get("qr") or ""),
    )
    where = target.parent
    return text_result(
        f"wrote {cells} cell(s) on {pages} page(s) to {where}\n"
        f"geometry: A4 at 300dpi, {columns} per row, cell {cell_w}x{cell_h}px, "
        f"{'numbered files' if pages > 1 else 'one file'}"
    )


def _op_barcode(args: dict) -> ToolResult:
    value = str(args.get("value") or args.get("text") or "")
    bits = code128_bits(value)  # raises PrintError for anything set B cannot hold
    modules = sum(int(size) for size in bits)
    # Each symbol in Code 128 is exactly 11 modules, and the stop symbol is 13, so the total tells a reader
    # whether the encoding is internally consistent before anything is printed.
    if (modules - 13) % 11 != 0:
        return text_result(
            f"the encoding for {value!r} is not a whole number of symbols",
            is_error=True,
        )
    # The stop symbol is 13 modules wide and every other symbol is 11, so this counts start + data + check.
    symbols = (modules - 13) // 11
    return text_result(
        f"Code 128 (set B) for {value!r}: {modules} modules, {symbols} symbols "
        f"(start + {len(value)} data + checksum) and the stop pattern\n"
        f"encode it on a sheet with: op=sheet barcode=<the column holding this value>"
    )


def run(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "sheet")
    try:
        if op == "sheet":
            return _op_sheet(args, ctx)
        if op == "barcode":
            return _op_barcode(args)
    except PrintError as exc:
        return text_result(str(exc), is_error=True)
    return text_result(f"unknown op '{op}': sheet, barcode", is_error=True)


def tool_def() -> ToolDef:
    """The `printables` tool: a CSV into barcodes, QR codes, labels, badges or certificates."""
    return ToolDef(
        "printables",
        "Print things from a CSV: barcodes (Code 128, encoded in Python so nothing needs installing), QR "
        "codes (segno, as `image op=qr` uses), labels, name badges and certificates. op=sheet lays the rows "
        "out on A4 pages: `title` names the column shown large, `subtitle` is text with {{column}} filled "
        "in, `barcode`/`qr` name the columns to encode, `columns`/`cell_width`/`cell_height` set the grid. "
        "op=barcode just reports the encoding of a value.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["sheet", "barcode"]},
                "path": {
                    "type": "string",
                    "description": "the .csv or .tsv holding the rows",
                },
                "out": {
                    "type": "string",
                    "description": "the .png to write (several pages make numbered files)",
                },
                "title": {
                    "type": "string",
                    "description": "column shown large in each cell",
                },
                "subtitle": {
                    "type": "string",
                    "description": "text under the title, with {{column}} placeholders",
                },
                "barcode": {
                    "type": "string",
                    "description": "column to encode as a Code 128 barcode",
                },
                "qr": {
                    "type": "string",
                    "description": "column to encode as a QR code",
                },
                "columns": {
                    "type": "integer",
                    "description": "cells per row (default 3)",
                },
                "cell_width": {"type": "integer"},
                "cell_height": {"type": "integer"},
                "value": {
                    "type": "string",
                    "description": "op=barcode: the value to encode",
                },
            },
            "required": ["op"],
        },
        readonly=False,
        run=run,
    )
