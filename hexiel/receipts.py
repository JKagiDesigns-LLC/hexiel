"""Receipts and invoices: read the text off a picture, pull out the fields, write a table.

The hard part is not the OCR, it is that OCR is wrong and a wrong amount is worse than no amount. So every
field carries where it came from and whether it was certain: a total is only reported as certain when a
line says so ("Total", "Amount due") AND the number on it parses as money. Everything else is reported as
missing rather than guessed, and the row says which fields were read and which were not.

`op=extract` reads one or more images, `op=sheet` writes the rows to CSV or XLSX for a folder of them.
Nothing here leaves the machine, and no model is involved: OCR plus regular expressions.
"""

import csv
import re
from pathlib import Path

from .tools import ToolContext, ToolDef, ToolResult, text_result

MAX_IMAGES = 200
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}
# Money: a currency symbol or code next to a number, allowing 1,234.56 and 1.234,56 and trailing/leading sign.
MONEY = r"(?P<amt>[-+]?\s?(?:[$€£¥]|USD|EUR|GBP|CAD|AUD)?\s?\d{1,3}(?:[,\s]\d{3})*(?:[.,]\d{2})?\s?(?:[$€£¥]|USD|EUR|GBP|CAD|AUD)?)"
CURRENCY = r"[$€£¥]|USD|EUR|GBP|CAD|AUD"

# Each field: the words that introduce it, in the order worth trying. "total" is last among totals because
# "subtotal" contains it and a subtotal is not the amount due.
FIELD_WORDS = {
    # "total" must NOT match "subtotal": iteration is line by line, so a loose pattern reports the subtotal
    # as the amount due on the most common receipt there is. (?<!sub) is what keeps them apart.
    # Every subtotal word in the languages a receipt might be in, because "total" is a SUBSTRING of most of
    # them (subtotal, sous-total, subtotale): a loose pattern reports the subtotal as the amount due, which is
    # a wrong number presented as certain - the one outcome worth the most effort to avoid.
    "total": r"(?<!sub)(?<!sous-)(?<!sub-)(?:grand\s+)?total|amount\s+due|balance\s+due|total\s+due"
    r"|amount\s+paid|gesamtbetrag|gesamt|montant|importe|total\s+a\s+payer",
    "subtotal": r"sub\s*-?\s*total|sous\s*-?\s*total|net\s+total|zwischensumme|subtotaal|subtotale|nettosumme",
    "tax": r"(?:sales\s+)?tax|vat|gst|hst|mwst|tva|iva",
    "tip": r"tip|gratuity",
    "date": r"date|issued|invoice\s+date",
    "invoice_no": r"invoice\s*(?:no|number|#)|receipt\s*(?:no|number|#)|order\s*(?:no|number|#)|ref(?:erence)?",
}
DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})\b")
# A line that is only a number is a continuation of the label above it in the two-column layouts receipts use.
NUMBER_ONLY = re.compile(
    r"^\s*[-+]?\s?(?:[$€£¥]|USD|EUR|GBP|CAD|AUD)?\s?\d{1,3}(?:[,\s]\d{3})*(?:[.,]\d{2})\s*$"
)
VENDOR_HINT = re.compile(
    r"\b(?:store|shop|market|restaurant|cafe|coffee|hotel|inc|ltd|llc|gmbh|plaza|grocery)\b",
    re.IGNORECASE,
)


def _money_to_float(raw: str) -> float | None:
    """A money string to a float, or None when it is not money.

    Receipts use both 1,234.56 and 1.234,56. The decimal separator is the LAST . or , that has exactly two
    digits after it; the other character is a thousands separator. Getting this wrong turns 1,234 into
    1.234, which is a wrong amount reported as certain - so anything ambiguous returns None."""
    if raw is None:
        return None
    text = re.sub(r"[$€£¥]|USD|EUR|GBP|CAD|AUD|\s", "", str(raw), flags=re.IGNORECASE)
    text = text.lstrip("+-")
    if not text or not re.fullmatch(r"[\d.,]+", text):
        return None
    last_dot, last_comma = text.rfind("."), text.rfind(",")
    cut = max(last_dot, last_comma)
    if cut == -1:
        # no separator at all: whole units ("Total 42") is legitimate; a bare "42.5" is not money
        return float(text) if text.isdigit() else None
    decimals = len(text) - cut - 1
    if decimals == 2:
        whole = re.sub(r"[.,]", "", text[:cut])
        return float(f"{whole}.{text[cut + 1 :]}") if whole.isdigit() else None
    if decimals == 3 and text[cut] in ",":
        # "1,234" is a thousands separator, not three decimal places
        whole = re.sub(r"[.,]", "", text)
        return float(whole) if whole.isdigit() else None
    return None  # anything else is ambiguous, and guessing here is how a table gets a wrong amount


def _pick(pattern: str, lines: list[str]) -> tuple[float | None, str]:
    """The first money value on a line matching `pattern`, with that line. (None, "") when there is none."""
    rx = re.compile(pattern, re.IGNORECASE)
    for line in lines:
        if rx.search(line):
            found = re.search(MONEY, line)
            if found:
                value = _money_to_float(found.group("amt"))
                if value is not None:
                    return value, line.strip()
    return None, ""


def _pick_after_label(pattern: str, lines: list[str]) -> tuple[float | None, str]:
    """A value on the NEXT line, for the two-column receipts where the label and amount are on separate lines."""
    rx = re.compile(pattern, re.IGNORECASE)
    for index, line in enumerate(lines[:-1]):
        if rx.search(line) and NUMBER_ONLY.match(lines[index + 1]):
            value = _money_to_float(lines[index + 1])
            if value is not None:
                return value, f"{line.strip()} {lines[index + 1].strip()}"
    return None, ""


def _vendor(lines: list[str]) -> str:
    """The name at the top. Receipts put it first, in the largest type; OCR keeps the order."""
    for line in lines[:6]:
        text = line.strip()
        looks_like_a_name = (
            2 < len(text) < 60
            and not NUMBER_ONLY.match(text)
            and not DATE_RE.search(text)
        )
        is_a_heading = re.search(
            r"\b(?:receipt|invoice|tax|thank)\b", text, re.IGNORECASE
        )
        if looks_like_a_name and (not is_a_heading or VENDOR_HINT.search(text)):
            return text
    return ""


def _field(lines: list[str], name: str) -> tuple[float | None, str]:
    value, source = _pick(FIELD_WORDS[name], lines)
    if value is None:
        value, source = _pick_after_label(FIELD_WORDS[name], lines)
    return value, source


def extract_text(text: str) -> dict:
    """The fields in already-OCR'd text. Pure, so it can be tested without an image."""
    lines = [line for line in text.splitlines() if line.strip()]
    out: dict = {
        "vendor": _vendor(lines),
        "fields": {},
        "read": [],
        "missing": [],
        "source": {},
    }
    for name in ("total", "subtotal", "tax", "tip"):
        value, source = _field(lines, name)
        if value is None:
            out["missing"].append(name)
        else:
            out["fields"][name] = value
            out["read"].append(name)
            out["source"][name] = source
    dates = DATE_RE.findall(text)
    if dates:
        out["fields"]["date"] = dates[0]
        out["read"].append("date")
        out["source"]["date"] = out["source"].get("date", "")
    else:
        out["missing"].append("date")
    for label in ("invoice_no", "record_no"):
        match = re.search(
            FIELD_WORDS["invoice_no"] + r"\s*:?\s*([A-Za-z0-9][A-Za-z0-9\-/]{2,})",
            text,
            re.IGNORECASE,
        )
        if match:
            out["fields"]["invoice_no"] = match.group(1)
            out["read"].append("invoice_no")
            break
    else:
        out["missing"].append("invoice_no")
    # A total below the subtotal is arithmetic nonsense and means the label was misread.
    if (
        out["fields"].get("total") is not None
        and out["fields"].get("subtotal") is not None
        and out["fields"]["total"] + 1e-9 < out["fields"]["subtotal"]
    ):
        out["fields"].pop("total")
        out["read"].remove("total")
        if "total" not in out["missing"]:
            out["missing"].append("total")
        out["source"]["total"] = "discarded: below the subtotal, so it was misread"
    return out


def _ocr_image(path: Path) -> str:
    """The text on one image. Empty when there is no OCR engine, which is reported rather than ignored."""
    from . import vision

    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ReceiptError(f"cannot read {path}: {exc}") from exc
    text = vision.ocr(data)
    if not text.strip():
        lines = vision._ocr_layout(data)  # the pip-only engine
        text = "\n".join(
            line.split(": ", 1)[1] if ": " in line else line for line in lines
        )
    return text


class ReceiptError(Exception):
    """Reported to the caller, never raised at the model."""


def _images(args: dict, ctx: ToolContext) -> list[Path]:
    raw = str(args.get("path") or ctx.cwd)
    root = Path(raw).expanduser()
    if not root.is_absolute():
        root = Path(ctx.cwd) / root
    if not root.exists():
        raise ReceiptError(f"no such file or folder: {root}")
    if root.is_file():
        return [root]
    found = sorted(p for p in root.iterdir() if p.suffix.lower() in IMAGE_EXTS)
    if not found:
        raise ReceiptError(
            f"no images in {root} (looking for {', '.join(sorted(IMAGE_EXTS))})"
        )
    return found[:MAX_IMAGES]


def _rows(paths: list[Path]) -> tuple[list[dict], list[str]]:
    rows, unreadable = [], []
    for path in paths:
        text = _ocr_image(path)
        if not text.strip():
            unreadable.append(path.name)
            rows.append(
                {
                    "file": path.name,
                    "vendor": "",
                    "date": "",
                    "invoice_no": "",
                    "subtotal": "",
                    "tax": "",
                    "tip": "",
                    "total": "",
                    "confidence": "no text found",
                }
            )
            continue
        got = extract_text(text)
        fields = got["fields"]
        rows.append(
            {
                "file": path.name,
                "vendor": got["vendor"],
                "date": fields.get("date", ""),
                "invoice_no": fields.get("invoice_no", ""),
                "subtotal": fields.get("subtotal", ""),
                "tax": fields.get("tax", ""),
                "tip": fields.get("tip", ""),
                "total": fields.get("total", ""),
                "confidence": f"read: {', '.join(got['read']) or 'nothing'}; missing: {', '.join(got['missing'])}",
            }
        )
    return rows, unreadable


COLUMNS = [
    "file",
    "vendor",
    "date",
    "invoice_no",
    "subtotal",
    "tax",
    "tip",
    "total",
    "confidence",
]


def _op_extract(args: dict, ctx: ToolContext) -> ToolResult:
    paths = _images(args, ctx)
    rows, unreadable = _rows(paths)
    lines = [f"{len(rows)} image(s):"]
    for row in rows:
        total = row["total"]
        shown = f"{total:.2f}" if isinstance(total, float) else "not read"
        lines.append(
            f"  {row['file']}: {row['vendor'] or '?'} | total {shown} | {row['confidence']}"
        )
    if unreadable:
        lines.append(
            f"no text found in: {', '.join(unreadable)} (is an OCR engine installed?)"
        )
    # The totals, when there are any: that is usually the question being asked.
    totals = [row["total"] for row in rows if isinstance(row["total"], float)]
    if totals:
        lines.append(f"sum of the {len(totals)} totals read: {sum(totals):.2f}")
    return text_result("\n".join(lines))


def _write(rows: list[dict], out: Path) -> None:
    if out.suffix.lower() == ".xlsx":
        import openpyxl

        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(COLUMNS)
        for row in rows:
            sheet.append([row[column] for column in COLUMNS])
        for column, width in zip(
            "ABCDEFGHI", (24, 28, 12, 16, 12, 10, 10, 12, 46), strict=False
        ):
            sheet.column_dimensions[column].width = width
        out.parent.mkdir(parents=True, exist_ok=True)
        book.save(out)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def _op_sheet(args: dict, ctx: ToolContext) -> ToolResult:
    paths = _images(args, ctx)
    dest = str(args.get("out") or "").strip()
    if not dest:
        return text_result("sheet needs `out` (a .csv or .xlsx path)", is_error=True)
    out = Path(dest).expanduser()
    if not out.is_absolute():
        out = Path(ctx.cwd) / out
    if out.suffix.lower() not in (".csv", ".xlsx"):
        return text_result("out must end in .csv or .xlsx", is_error=True)
    rows, unreadable = _rows(paths)
    _write(rows, out)
    known = sum(1 for row in rows if isinstance(row["total"], float))
    note = f"; {len(unreadable)} image(s) had no text" if unreadable else ""
    return text_result(
        f"wrote {len(rows)} row(s) to {out} (a total was read from {known}){note}"
    )


def run(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "extract")
    try:
        if op == "extract":
            return _op_extract(args, ctx)
        if op == "sheet":
            return _op_sheet(args, ctx)
    except ReceiptError as exc:
        return text_result(str(exc), is_error=True)
    return text_result(f"unknown op '{op}': extract, sheet", is_error=True)


def tool_def() -> ToolDef:
    """The `receipts` tool: an image of a receipt or invoice into fields and a table."""
    return ToolDef(
        "receipts",
        "Read receipts and invoices from pictures or PDFs-as-images: OCR the text, then pull out vendor, "
        "date, invoice number, subtotal, tax, tip and total. op=extract prints one line per image and the "
        "sum of the totals; op=sheet writes every row to a .csv or .xlsx (`out`). A field is reported only "
        "when the text actually supports it - a missing total is left blank rather than guessed, since a "
        "wrong amount in a table is worse than an empty cell.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["extract", "sheet"]},
                "path": {
                    "type": "string",
                    "description": "an image, or a folder of them",
                },
                "out": {
                    "type": "string",
                    "description": "sheet only: the .csv or .xlsx to write",
                },
            },
            "required": ["op", "path"],
        },
        readonly=False,
        run=run,
    )
