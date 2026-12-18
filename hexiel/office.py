"""Office documents and PDFs, in plain Python — the `ofdoc` tool.

Everything here works without a model, and every optional library is read and written
defensively: a machine without python-docx can still read a .docx, because OOXML is a zip
of XML we parse ourselves (read, template fill and the index). python-docx/python-pptx
write only when they happen to be installed, and LibreOffice and pandoc are used only when
they are on PATH.

Ops: read, write, template, replace, compare, table, index, media, merge.

The OOXML document writer (no python-docx needed) lives in `ofdocx`.
"""

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import zipfile
from contextlib import contextmanager
from pathlib import Path

from .tools import ToolDef, ToolResult, text_result

OPS = (
    "read",
    "index",
    "write",
    "template",
    "replace",
    "compare",
    "table",
    "merge",
    "media",
    "pandoc",
)
MAX_CHARS = 20_000  # what one read returns before it is called truncated
MAX_ROWS = 500  # rows read out of a workbook/CSV for a preview or a merge
SO_TIMEOUT = 180  # LibreOffice headless: a conversion that needs longer is stuck
BULK = 25  # rows merged or replaced per call: one call must never become a fork bomb
KEEP = 40  # index rows (headings, slides) shown in one summary
MEDIA_EXTS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".tif",
    ".tiff",
    ".bmp",
    ".svg",
}
TEXT_EXTS = {
    ".txt",
    ".rst",
    ".log",
    ".markdown",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".tex",
    ".org",
}
DOC_EXTS = {".doc", ".docx", ".odt", ".rtf", ".pptx", ".xlsx"} | TEXT_EXTS
MERGE_EXTS = {".csv", ".tsv", ".xlsx", ".xlsm", ".json"}
PANDOC_PAIRS = {
    ("md", "docx"),
    ("docx", "md"),
    ("md", "html"),
    ("html", "md"),
    ("md", "epub"),
    ("epub", "md"),
    ("md", "odt"),
    ("odt", "md"),
    ("md", "pdf"),
    ("html", "pdf"),
}
EML = "From: {from_}\nTo: {to}\nSubject: {subject}\n\n{body}\n"


class OfficeError(Exception):
    """A problem the caller can act on: a missing extra, a missing program, a bad file."""


# ---------------------------------------------------------------- small helpers


def _abs(raw, ctx) -> Path:
    """A tool path: expand ~, keep absolute paths, resolve the rest against the session's cwd."""
    text = os.path.expanduser(str(raw))
    path = Path(text)
    return path if path.is_absolute() else Path(getattr(ctx, "cwd", ".")) / path


def _out(raw, ctx, default_suffix: str = "") -> Path:
    path = _abs(raw, ctx)
    if default_suffix and not path.suffix:
        path = path.with_suffix(default_suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _run(argv: list[str], cwd: str | None = None) -> str:
    """Run an external program with a hard timeout; whatever it prints comes back for the model."""
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=SO_TIMEOUT,
            cwd=cwd,
            check=False,
        )
    except FileNotFoundError as exc:
        raise OfficeError(f"{argv[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise OfficeError(f"{argv[0]} did not finish within {SO_TIMEOUT}s") from exc
    return (done.stdout or "") + (done.stderr or "")


def _plain(xml: str) -> str:
    """Word/PPT text: `<w:t>`/`<a:t>` nodes joined, paragraph and break tags become newlines."""
    xml = re.sub(r"<(?:w|a):(?:br|cr)\b[^>]*/?>", "\n", xml)
    xml = re.sub(r"</(?:w|a):p>", "\n", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return (
        xml.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
        .replace("&amp;", "&")
    )


def _tables(xml: str) -> list[str]:
    """Every `<w:tbl>` as tab-joined rows — shared by the read and compare ops."""
    out = []
    if "<w:tbl>" not in xml:
        return out
    for i, tbl in enumerate(re.findall(r"<w:tbl>.*?</w:tbl>", xml, re.S), 1):
        rows = [
            re.sub(r"\s+", " ", _plain(row)).strip()
            for row in re.findall(r"<w:tr\b.*?</w:tr>", tbl, re.S)
        ]
        out.append(f"table {i}:\n" + "\n".join(f"  {r}" for r in rows))
    return out


def _safe(stem: str, limit: int = 40) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-")[:limit].strip("-.")
    return slug or "row"


def _sha1(path: Path) -> str:
    h = hashlib.sha1(
        usedforsecurity=False
    )  # a content id for compare; not a security boundary
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()[:12]


def _cell(value: object) -> str:
    """A row value as text for a document: lists joined, everything else str()."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(_cell(v) for v in value)
    return str(value)


def _header(rows: list[list[str]]) -> list[str]:
    return [c.strip() or f"col{i + 1}" for i, c in enumerate(rows[0])] if rows else []


def _clip(text: str, limit: int = MAX_CHARS) -> str:
    return (
        text
        if len(text) <= limit
        else text[:limit] + f"\n... [{len(text) - limit} more characters cut]"
    )


# ---------------------------------------------------------------- reading


def read_docx(path: Path) -> str:
    """Headings, paragraphs, tables, notes, comments and footers of a Word file, in document order."""
    try:
        with zipfile.ZipFile(path) as zf:
            body = zf.read("word/document.xml").decode("utf8", "replace")
            parts = {}
            for extra in (
                "word/comments.xml",
                "word/footnotes.xml",
                "word/endnotes.xml",
            ):
                if extra in zf.namelist():
                    parts[extra] = zf.read(extra).decode("utf8", "replace")
            footers = [
                zf.read(n).decode("utf8", "replace")
                for n in sorted(zf.namelist())
                if re.fullmatch(r"word/footer\d*\.xml", n)
            ]
    except (zipfile.BadZipFile, KeyError) as exc:
        raise OfficeError(
            f"{path.name} is not a Word .docx (it is not a zip of OOXML)"
        ) from exc

    lines = []
    for node in re.findall(r"<w:(p|tbl)\b.*?</w:\1>", body, re.S):
        pass  # placeholder replaced below by the ordered scan
    for match in re.finditer(r"<w:(p|tbl)\b.*?</w:\1>", body, re.S):
        chunk = match.group(0)
        if match.group(1) == "tbl":
            lines.extend(_tables(chunk))
            continue
        text = re.sub(r"\s+", " ", _plain(chunk)).strip()
        style = (re.search(r'<w:pStyle w:val="([^"]+)"', chunk) or [None, ""])[1]
        if not text:
            continue
        heading = re.match(r"Heading(\d)|Title", style)
        if heading:
            level = int(heading.group(1) or 1)
            lines.append(f"{'#' * level} {text}")
        else:
            lines.append(text)
    for label, key in (
        ("comment", "word/comments.xml"),
        ("note", "word/footnotes.xml"),
    ):
        for i, chunk in enumerate(
            re.findall(
                r"<w:(?:comment|footnote)\b.*?</w:(?:comment|footnote)>",
                parts.get(key, ""),
                re.S,
            ),
            1,
        ):
            text = re.sub(r"\s+", " ", _plain(chunk)).strip()
            if text and not text.isdigit():
                lines.append(f"[{label} {i}] {text}")
    for i, xml in enumerate(footers, 1):
        text = re.sub(r"\s+", " ", _plain(xml)).strip()
        if text and not text.isdigit():
            lines.append(f"[footer {i}] {text}")
    if not lines:
        raise OfficeError(
            f"{path.name} has no text (empty document, or text inside images)"
        )
    return "\n".join(lines)


def read_pptx(path: Path) -> str:
    """Slides in order with their notes, from the .pptx itself (no python-pptx needed)."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            slides = sorted(
                (n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda n: int(re.findall(r"\d+", n)[-1]),
            )
            if not slides:
                raise OfficeError(f"{path.name} has no slides")
            out = []
            for i, name in enumerate(slides, 1):
                body = zf.read(name).decode("utf8", "replace")
                paras = [
                    re.sub(r"\s+", " ", _plain(p)).strip()
                    for p in re.findall(r"<a:p>.*?</a:p>", body, re.S)
                ]
                bullets = [p for p in paras if p]
                notes = f"ppt/notesSlides/notesSlide{i}.xml"
                note = ""
                if notes in names:
                    note = " ".join(
                        re.sub(r"\s+", " ", _plain(p)).strip()
                        for p in re.findall(
                            r"<a:p>.*?</a:p>",
                            zf.read(notes).decode("utf8", "replace"),
                            re.S,
                        )
                    )
                out.append(f"slide {i}: " + (" | ".join(bullets) or "(no text)"))
                if note.strip() and not note.strip().isdigit():
                    out.append(f"  notes: {note.strip()}")
    except zipfile.BadZipFile as exc:
        raise OfficeError(f"{path.name} is not a PowerPoint .pptx") from exc
    return "\n".join(out)


def read_pdf(path: Path, pages: str = "") -> str:
    """A PDF's text, page by page; `pages` accepts '3', '2-5' or '1,4-6'."""
    from .docqa import pdf_reader

    reader = pdf_reader(path)
    out = []
    for number in _page_range(str(pages or ""), len(reader.pages)):
        text = reader.pages[number - 1].extract_text() or ""
        if text.strip():
            out.append(f"--- page {number} ---\n{text.strip()}")
    if not out:
        raise OfficeError(
            f"{path.name} has no text layer — it is a scan: OCR it instead of reading it"
        )
    return "\n\n".join(out)


def _page_range(spec: str, total: int) -> list[int]:
    """'3' / '2-5' / '1,4-6' -> page numbers within 1..total (empty means every page)."""
    if not spec.strip():
        return list(range(1, total + 1))
    wanted: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            low, _, high = part.partition("-")
            if not low.strip().isdigit() or not high.strip().isdigit():
                raise OfficeError(
                    f"bad page range {part!r} — use '3', '2-5' or '1,4-6'"
                )
            wanted.extend(range(int(low), int(high) + 1))
        elif part.isdigit():
            wanted.append(int(part))
        else:
            raise OfficeError(f"bad page range {part!r} — use '3', '2-5' or '1,4-6'")
    return [n for n in wanted if 1 <= n <= total]


def doc_text(path: Path, pages: str = "") -> str:
    """The text of any readable document: Word, PowerPoint, Excel, PDF, Markdown, text."""
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return read_docx(path)
    if suffix == ".pptx":
        return read_pptx(path)
    if suffix == ".pdf":
        return read_pdf(path, pages)
    if suffix in (".xlsx", ".xlsm"):
        return _xlsx_text(path)
    if suffix in TEXT_EXTS or suffix in (".md", ".csv", ".tsv"):
        return path.read_text(errors="replace")
    raise OfficeError(
        f"cannot read {suffix or 'a file with no extension'} as a document — "
        "readable: .docx, .pptx, .xlsx, .pdf, Markdown and text"
    )


def _xlsx_text(path: Path) -> str:
    book = _sheets(path)
    out = []
    for name, rows in book.items():
        out.append(
            f"sheet {name} ({max(0, len(rows) - 1)} rows × {len(rows[0]) if rows else 0} cols)"
        )
        for row in rows[:20]:
            out.append("  " + " | ".join(_cell(v) for v in row))
        if len(rows) > 20:
            out.append(f"  ... {len(rows) - 20} more rows")
    return "\n".join(out)


# ---------------------------------------------------------------- rows: CSV and Excel


def read_rows(path: Path, sheet: str = "", limit: int = MAX_ROWS) -> list[list[str]]:
    """Rows of a CSV/TSV, one worksheet of an .xlsx, or a JSON list of objects — first row is the header."""
    suffix = path.suffix.lower()
    if suffix in (".csv", ".txt", ".tsv"):
        delim = "\t" if suffix == ".tsv" else ","
        with path.open(newline="", errors="replace") as fh:
            return [
                list(row)
                for _, row in zip(range(limit), csv.reader(fh, delimiter=delim))
            ]
    if suffix in (".xlsx", ".xlsm"):
        return read_xlsx_rows(path, sheet=sheet, limit=limit)
    if suffix == ".json":
        raw = json.loads(path.read_text(errors="replace"))
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            raise OfficeError(
                "JSON rows must be a non-empty list of objects or of lists"
            )
        if isinstance(raw[0], dict):
            keys = list(raw[0])
            return [keys] + [
                [_cell(item.get(k)) for k in keys] for item in raw[: limit - 1]
            ]
        return [[_cell(v) for v in row] for row in raw[:limit]]
    raise OfficeError(
        f"{path.name}: rows come from a CSV/TSV, a workbook or a JSON list of objects"
    )


def read_xlsx_rows(
    path: Path, sheet: str = "", limit: int = MAX_ROWS
) -> list[list[str]]:
    """One worksheet as rows of text — openpyxl when installed, otherwise the raw sheet XML."""
    try:
        import openpyxl
    except ImportError:
        return _read_xlsx_raw(path, sheet=sheet, limit=limit)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet and sheet in wb.sheetnames:
            ws = wb[sheet]
        else:
            ws = wb.worksheets[0]
        return [
            ["" if v is None else str(v) for v in row]
            for _, row in zip(range(limit), ws.iter_rows(values_only=True))
        ]
    finally:
        wb.close()


def _read_xlsx_raw(
    path: Path, sheet: str = "", limit: int = MAX_ROWS
) -> list[list[str]]:
    """openpyxl gone: xlsx is a zip of XML, so the first sheet can still be read."""
    with zipfile.ZipFile(path) as zf:
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            xml = zf.read("xl/sharedStrings.xml").decode("utf8", "replace")
            shared = [_plain(si) for si in re.findall(r"<si>(.*?)</si>", xml, re.S)]
        shards = sorted(
            (
                n
                for n in zf.namelist()
                if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)
            ),
            key=lambda n: int(re.findall(r"\d+", n)[-1]),
        )
        if not shards:
            raise OfficeError(f"{path.name} has no worksheets")
        wanted = shards[0]
        if sheet and re.fullmatch(r"\d+", sheet) and int(sheet) <= len(shards):
            wanted = shards[int(sheet) - 1]
        body = zf.read(wanted).decode("utf8", "replace")
    rows = []
    for xml in re.findall(r"<row\b.*?(?:</row>|/>)", body, re.S)[:limit]:
        cells = []
        for attrs, content in re.findall(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", xml, re.S):
            kind = (re.search(r't="([^"]+)"', attrs) or [None, "n"])[1]
            value = (re.search(r"<v>(.*?)</v>", content or "", re.S) or [None, ""])[1]
            if kind == "s" and value.isdigit() and int(value) < len(shared):
                cells.append(shared[int(value)])
            else:
                cells.append(re.sub(r"\s+", " ", _plain(content or "")).strip())
        rows.append(cells)
    return rows


def write_xlsx(path: Path, rows: list[list]) -> Path:
    """A new workbook from a header + rows (openpyxl is part of the data tools)."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "data"
    for row in rows[:MAX_ROWS]:
        ws.append([_cell(v) for v in row])
    wb.save(path)
    return path


def _sheets(path: Path) -> dict[str, list[list[str]]]:
    """Every worksheet of a workbook, keyed by sheet name (used by merge's one-sheet-per-group mode)."""
    try:
        import openpyxl
    except ImportError:
        return {"Sheet1": _read_xlsx_raw(path)}
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return {
            ws.title: [
                ["" if v is None else str(v) for v in row]
                for _, row in zip(range(MAX_ROWS), ws.iter_rows(values_only=True))
            ]
            for ws in wb.worksheets
        }
    finally:
        wb.close()


# ---------------------------------------------------------------- writing documents


def write_docx(path: Path, markdown: str, title: str = "") -> Path:
    """Markdown → .docx: python-docx when installed, otherwise the OOXML writer in `ofdocx`."""
    try:
        import docx
    except ImportError:
        from . import ofdocx

        return ofdocx.write(path, markdown, title=title)
    document = docx.Document()
    if title:
        document.add_heading(title, 0)
    _docx_from_markdown(document, markdown)
    document.save(str(path))
    return path


def _docx_from_markdown(document, markdown: str) -> None:
    """Headings, bullet/numbered lists, block quotes, tables and paragraphs, in order."""
    lines = markdown.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if (
            line.strip().startswith("|")
            and i + 1 < len(lines)
            and set(lines[i + 1].strip()) <= set("|-: ")
        ):
            block = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                block.append(
                    [c.strip() for c in lines[i].strip().strip("|").split("|")]
                )
                i += 1
            body = [block[0]] + block[2:]
            table = document.add_table(rows=0, cols=max(len(r) for r in body))
            table.style = "Table Grid"
            for row in body:
                cells = table.add_row().cells
                for cell, text in zip(cells, row):
                    cell.text = text
            document.add_paragraph()
            continue
        i += 1
        stripped = line.strip()
        if not stripped:
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)", stripped)
        bullets = re.match(r"^[-*+]\s+(.*)", stripped)
        numbered = re.match(r"^\d+[.)]\s+(.*)", stripped)
        if heading:
            document.add_heading(
                _inline_md(heading.group(2)), level=min(4, len(heading.group(1)))
            )
        elif bullets:
            document.add_paragraph(_inline_md(bullets.group(1)), style="List Bullet")
        elif numbered:
            document.add_paragraph(_inline_md(numbered.group(1)), style="List Number")
        elif stripped.startswith(">"):
            document.add_paragraph(
                _inline_md(stripped.lstrip("> ").strip()), style="Intense Quote"
            )
        elif stripped in ("---", "***", "___"):
            document.add_paragraph("—")
        else:
            document.add_paragraph(_inline_md(stripped))


def _inline_md(text: str) -> str:
    return re.sub(
        r"\*\*(.+?)\*\*|__(.+?)__|`(.+?)`|\[(.+?)\]\((.+?)\)",
        lambda m: m.group(1) or m.group(2) or m.group(3) or m.group(4) or "",
        text,
    )


def fill_template(path: Path, values: dict, out: Path) -> Path:
    """{{placeholders}} in a .docx → a new file; the source and its styles are untouched."""
    if path.suffix.lower() != ".docx":
        out.write_text(substitute(path.read_text(errors="replace"), values))
        return out
    try:  # python-docx handles styles, headers and footers for us when it is installed
        from docx import Document
    except ImportError:
        return _fill_zip(path, values, out)
    document = Document(str(path))
    _fill_paragraphs(list(document.paragraphs), list(document.tables), values)
    document.save(str(out))
    return out


def _fill_paragraphs(paragraphs, tables, values: dict) -> int:
    """Replace placeholders paragraph by paragraph: the first run holds the text, the rest are emptied."""
    filled = 0
    for para in paragraphs:
        joined = "".join(run.text for run in para.runs)
        if not joined or "{{" not in joined:
            continue
        new = substitute(joined, values)
        if new == joined:
            continue
        para.runs[0].text = new
        for run in para.runs[1:]:
            run.text = ""
        filled += 1
    for table in tables:
        for row in table.rows:
            for cell in row.cells:
                filled += _fill_paragraphs(
                    list(cell.paragraphs), list(cell.tables), values
                )
    return filled


def _fill_zip(path: Path, values: dict, out: Path) -> Path:
    """No python-docx: rewrite word/document.xml, splitting the placeholder across runs first."""
    from . import ofdocx

    with (
        zipfile.ZipFile(path) as src,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst,
    ):
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "word/document.xml":
                data = ofdocx.substitute_xml(
                    data.decode("utf8", "replace"), values
                ).encode("utf8")
            dst.writestr(item, data)
    return out


_PLACEHOLDER = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


def substitute(text: str, values: dict) -> str:
    """One {{name}} at a time, so a missing key stays visible instead of breaking the file."""

    def one(match):
        key = match.group(1).strip()
        value = values.get(key)
        if value is None:  # also accept a dotted or spaced spelling
            flat = {
                k.replace(" ", "").replace(".", "").lower(): v
                for k, v in values.items()
            }
            value = flat.get(key.replace(" ", "").replace(".", "").lower())
        return "" if value is None else _cell(value)

    return _PLACEHOLDER.sub(one, text)


def missing_placeholders(path: Path, values: dict) -> list[str]:
    """Placeholders in the template that no row value fills — the model is told, never guessed at."""
    if path.suffix.lower() != ".docx":
        return sorted(set(_PLACEHOLDER.findall(path.read_text(errors="replace"))))
    try:
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf8", "replace")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise OfficeError(f"{path.name} is not a Word .docx") from exc
    flat = {k.replace(" ", "").replace(".", "").lower() for k in values}
    return sorted(
        {
            n
            for n in _PLACEHOLDER.findall(_plain_stripped(xml))
            if n.replace(" ", "").replace(".", "").lower() not in flat
        }
    )


def _plain_stripped(xml: str) -> str:
    """Placeholders split over several runs need the runs joined before they can be seen."""
    return re.sub(r"</w:t>.*?<w:t[^>]*>", "", xml, flags=re.S)


# ---------------------------------------------------------------- pptx


def pptx_from_outline(path: Path, markdown: str, title: str = "") -> Path:
    """A deck from an outline: `#` = a slide title, bullets under it, `notes:` lines = speaker notes."""
    try:
        from pptx import Presentation
        from pptx.util import Pt
    except ImportError as exc:
        raise OfficeError(
            'making a deck needs python-pptx: pip install "hexiel[office]"'
        ) from exc
    prs = Presentation()
    layout = prs.slide_layouts[1]  # title + content
    slides = parse_outline(markdown, title)
    if not slides:
        raise OfficeError(
            "the outline has no slides — write '# Slide title' lines with '-' bullets under them"
        )
    for head, bullets, notes in slides:
        slide = prs.slides.add_slide(layout)
        slide.shapes.title.text = head
        body = slide.placeholders[1].text_frame
        body.clear()
        for i, bullet in enumerate(bullets[:12]):
            para = body.paragraphs[0] if i == 0 else body.add_paragraph()
            para.text = bullet
            para.level = 0
            para.font.size = Pt(18)
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
    prs.save(str(path))
    return path


def parse_outline(markdown: str, title: str = "") -> list[tuple[str, list[str], str]]:
    """[(slide title, bullets, notes)] from an outline; a `## ` line starts a slide too."""
    slides: list[tuple[str, list[str], str]] = []
    head, bullets, notes = title, [], []
    for raw in markdown.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        heading = re.match(r"^\s{0,3}#{1,3}\s+(.*)", line)
        if heading:
            if head or bullets:
                slides.append((head or "Slide", bullets, "\n".join(notes)))
            head, bullets, notes = heading.group(1).strip(), [], []
            continue
        if re.match(r"^\s*(notes?|speaker notes?)\s*:", line, re.I):
            notes.append(
                re.sub(r"^\s*(notes?|speaker notes?)\s*:\s*", "", line, flags=re.I)
            )
            continue
        bullet = line.strip()
        if bullet[0:1] in ("-", "*", "+"):
            bullet = bullet[1:].strip()
        bullets.append(_inline_md(bullet))
    if head or bullets:
        slides.append((head or "Slide", bullets, "\n".join(notes)))
    return [s for s in slides if s[0].strip() or s[1]]


# ---------------------------------------------------------------- LibreOffice, pandoc

_LO_ARGS = [
    "--headless",
    "--norestore",
    "--invisible",
    "--nolockcheck",
    "--nodefault",
    "--nofirststartwizard",
]


def soffice() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def convert(src: Path, outdir: Path, target: str, timeout: int = SO_TIMEOUT) -> Path:
    """LibreOffice headless → one file of `target` format ('pdf', 'png'). Raises when it is absent."""
    binary = soffice()
    if not binary:  # pragma: no cover - depends on the machine
        raise OfficeError(
            "this conversion needs LibreOffice (soffice) on PATH — install libreoffice"
        )
    outdir.mkdir(parents=True, exist_ok=True)
    with _private_home() as home:
        argv = [
            binary,
            *_LO_ARGS,
            "-env:UserInstallation=file://" + home,
            "--convert-to",
            target,
            "--outdir",
            str(outdir),
            str(src),
        ]
        try:
            subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise OfficeError(
                f"LibreOffice did not finish {src.name} within {timeout}s"
            ) from exc
    made = sorted(
        outdir.glob(f"{src.stem}*"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    wanted = [p for p in made if target.split(":")[0] in p.suffix.lower().lstrip(".")]
    if not wanted:
        raise OfficeError(
            f"LibreOffice produced no {target} for {src.name} — is the file password-protected?"
        )
    return wanted[0]


@contextmanager
def _private_home():
    """A throwaway user profile: LibreOffice locks its default profile, which serialises conversions."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="hexiel-lo-") as tmp:
        yield Path(tmp).as_uri()


def pandoc_convert(src: Path, out: Path, timeout: int = SO_TIMEOUT) -> Path:
    """md ↔ docx/html/epub/odt through pandoc when it is installed."""
    binary = shutil.which("pandoc")
    if not binary:  # pragma: no cover - depends on the machine
        raise OfficeError("pandoc conversions need pandoc on PATH — install pandoc")
    out.parent.mkdir(parents=True, exist_ok=True)
    fmt = {
        ".docx": "docx",
        ".md": "markdown",
        ".html": "html",
        ".htm": "html",
        ".epub": "epub",
        ".odt": "odt",
        ".pdf": "pdf",
    }.get(out.suffix.lower())
    if not fmt:
        raise OfficeError(
            f"pandoc cannot write {out.suffix or 'that format'} here — "
            "use .docx, .md, .html, .epub, .odt or .pdf"
        )
    _run([binary, str(src), "-o", str(out), "--to", fmt])
    if not out.exists():
        raise OfficeError(f"pandoc did not write {out.name}")
    return out


# ---------------------------------------------------------------- comparing


def compare_docs(a: Path, b: Path) -> str:
    """Paragraph-level diff of two documents of the same kind, plus what changed in their tables."""
    import difflib

    left, right = _paragraphs(a), _paragraphs(b)
    diff = list(
        difflib.unified_diff(
            left, right, fromfile=a.name, tofile=b.name, lineterm="", n=1
        )
    )
    added = sum(
        1 for line in diff if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        1 for line in diff if line.startswith("-") and not line.startswith("---")
    )
    head = (
        f"{added} paragraph(s) added, {removed} removed/changed, "
        f"{len(left)} -> {len(right)} total"
    )
    tables = []
    for label, path in ((a.name, a), (b.name, b)):
        if path.suffix.lower() == ".docx":
            with zipfile.ZipFile(path) as zf:
                found = _tables(zf.read("word/document.xml").decode("utf8", "replace"))
            tables.append(
                f"{label}: {len(found)} table(s), "
                + f"{sum(len(t.splitlines()) - 1 for t in found)} rows"
            )
    return (
        head
        + "\n"
        + "\n".join(tables)
        + "\n\n"
        + ("\n".join(diff[:400]) or "(no textual difference)")
    )


def _paragraphs(path: Path) -> list[str]:
    if path.suffix.lower() == ".docx":
        with zipfile.ZipFile(path) as zf:
            body = zf.read("word/document.xml").decode("utf8", "replace")
        return [
            t
            for t in (
                re.sub(r"\s+", " ", _plain(p)).strip()
                for p in re.findall(r"<w:p\b.*?</w:p>", body, re.S)
            )
            if t
        ]
    return [line.rstrip() for line in doc_text(path).splitlines() if line.strip()]


# ---------------------------------------------------------------- the ops


def _read_doc(path: Path, args: dict) -> str:
    """The document's text. Only an empty extraction is summarised — otherwise the model gets the text."""
    text = doc_text(path, pages=str(args.get("pages") or ""))
    if not text.strip():
        return f"{path.name}: no text found (empty file, or an image-only scan)"
    return _clip(text)


def _write(path: Path, args: dict, ctx) -> ToolResult:
    """Markdown/outline/CSV → .docx, .pptx or .xlsx. `from` may be a file path or literal text."""
    source = str(args.get("from") or "").strip()
    candidate = _abs(source, ctx) if source else None
    body = (
        candidate.read_text(errors="replace")
        if candidate and candidate.is_file()
        else source
    )
    out = _out(args["out"], ctx, default_suffix=".docx") if args.get("out") else path
    suffix = out.suffix.lower()
    if suffix == ".docx":
        _need(
            body,
            "write .docx needs `from`: a Markdown file, or the Markdown text itself",
        )
        write_docx(out, body, title=str(args.get("title") or ""))
    elif suffix == ".pptx":
        pptx_from_outline(out, body, title=str(args.get("title") or ""))
    elif suffix in (".xlsx", ".xlsm"):
        _need(
            candidate is not None and candidate.is_file(),
            "write .xlsx needs `from`: a CSV/TSV file or a workbook holding the rows",
        )
        write_xlsx(out, read_rows(candidate, sheet=str(args.get("sheet") or "")))
    else:
        raise OfficeError(
            f"writing {suffix or 'that format'} is not supported — "
            "use .docx, .pptx or .xlsx (other formats go through the pandoc op)"
        )
    return _ok(f"wrote {out} ({out.stat().st_size} bytes)", [str(out)])


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise OfficeError(message)


def _ok(text: str, outputs: list[str]) -> ToolResult:
    """A result that names the files it created — the views list them under the tool line."""
    return ToolResult(text=text, outputs=outputs)


def _template(path: Path, args: dict, ctx) -> ToolResult:
    values = _values(args, ctx)
    out = _out(args.get("out") or f"{path.stem}-filled{path.suffix}", ctx)
    fill_template(path, values, out)
    if (
        path.suffix.lower() != ".docx"
    ):  # a .docx has no readable placeholder list before filling
        missing = []
    else:
        missing = missing_placeholders(out, values)
    note = f" — still empty: {', '.join(missing)}" if missing else ""
    return _ok(f"filled {len(values)} value(s) -> {out}{note}", [str(out)])


def _values(args: dict, ctx) -> dict:
    """Template values: the `values` object, plus the first data row's columns when `data_file` is given."""
    values = {str(k): _cell(v) for k, v in (args.get("values") or {}).items()}
    data = args.get("data_file")
    if data:
        rows = read_rows(_abs(data, ctx), sheet=str(args.get("sheet") or ""))
        if len(rows) >= 2:
            head, row = _header(rows), rows[1]
            values.update(
                {head[i]: _cell(row[i]) for i in range(min(len(head), len(row)))}
            )
    if not values:
        raise OfficeError(
            "give `values` (a {name: text} object) or `data_file` (a CSV/Excel with one row)"
        )
    return values


# ---------------------------------------------------------------- replace, table, index, media, merge


def _replace(path: Path, args: dict, ctx) -> ToolResult:
    pairs = [
        (str(p[0]), str(p[1]))
        for p in (args.get("pairs") or [])
        if isinstance(p, (list, tuple))
    ]
    if args.get("find"):
        pairs.append((str(args["find"]), str(args.get("replace") or "")))
    if not pairs:
        raise OfficeError(
            "replace needs `find` + `replace`, or `pairs`: [[find, replace], …]"
        )
    out = _out(args.get("out") or f"{path.stem}-edited{path.suffix}", ctx)
    if path.suffix.lower() == ".docx":
        try:
            from docx import Document
        except ImportError:
            from . import ofdocx

            ofdocx.replace_in_docx(path, out, pairs)
        else:
            document = Document(str(path))
            _replace_paragraphs(list(document.paragraphs), list(document.tables), pairs)
            document.save(str(out))
    elif path.suffix.lower() in TEXT_EXTS | {".md", ".csv", ".tsv"}:
        text = path.read_text(errors="replace")
        for find, repl in pairs:
            text = text.replace(find, repl)
        out.write_text(text)
    else:
        raise OfficeError(
            f"replace works on .docx and text files, not {path.suffix or 'that file'}"
        )
    return _ok(f"{len(pairs)} replacement(s) → {out}", [str(out)])


def _replace_paragraphs(paragraphs, tables, pairs) -> int:
    """python-docx path: join a paragraph's runs, replace, write the result back into run one."""
    changed = 0
    for para in paragraphs:
        joined = "".join(run.text for run in para.runs)
        if not joined:
            continue
        new = joined
        for find, repl in pairs:
            new = new.replace(find, repl)
        if new == joined:
            continue
        para.runs[0].text = new
        for run in para.runs[1:]:
            run.text = ""
        changed += 1
    for table in tables:
        for row in table.rows:
            for cell in row.cells:
                changed += _replace_paragraphs(
                    list(cell.paragraphs), list(cell.tables), pairs
                )
    return changed


def _table(path: Path, args: dict, ctx) -> ToolResult:
    """A document table → CSV (`index` picks which), or a CSV/Excel → a table in a document."""
    index = int(args.get("index") or 1)
    if args.get("csv"):
        rows = read_rows(_abs(args["csv"], ctx), sheet=str(args.get("sheet") or ""))
        if not rows:
            raise OfficeError("that CSV has no rows")
        out = _out(args.get("out") or f"{path.stem}-table{path.suffix}", ctx)
        suffix = path.suffix.lower()
        if suffix == ".docx":
            _append_docx_table(path, out, rows)
        elif suffix in (".md", ".markdown", ".txt"):
            out.write_text(_markdown_table(rows))
        else:
            raise OfficeError(
                f"a table goes into a .docx or a Markdown file, not {suffix or 'that file'}"
                " — to write rows as data use op=write with out=book.xlsx"
            )
    else:
        rows = _doc_table(path, index)
        out = _out(args.get("out") or f"{path.stem}-table{index}.csv", ctx)
        with out.open("w", newline="") as fh:
            csv.writer(fh).writerows(rows)
    return _ok(f"{len(rows)} row(s) → {out}", [str(out)])


def _append_docx_table(src: Path, out: Path, rows: list[list[str]]) -> None:
    """Append a table to a .docx (python-docx when installed, else the OOXML writer)."""
    try:
        from docx import Document
    except ImportError:
        from . import ofdocx

        ofdocx.append_table(src, out, rows)
        return
    document = Document(str(src))
    document.add_paragraph()
    table = document.add_table(rows=0, cols=max(len(r) for r in rows))
    table.style = "Table Grid"
    for row in rows:
        cells = table.add_row().cells
        for cell, text in zip(cells, row):
            cell.text = _cell(text)
    document.save(str(out))


def _markdown_table(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)

    def line(row: list[str]) -> str:
        padded = [str(c) for c in row] + [""] * (width - len(row))
        return "| " + " | ".join(padded) + " |"

    head = line(rows[0])
    body = "\n".join(line(r) for r in rows[1:])
    return f"{head}\n{'| ' + ' | '.join(['---'] * width) + ' |'}\n{body}\n"


def _doc_table(path: Path, index: int) -> list[list[str]]:
    """The nth table of a document as rows — from the .docx XML, or the nth Markdown table."""
    if path.suffix.lower() not in (".docx", ".md", ".markdown", ".txt"):
        raise OfficeError(
            f"tables are read out of a .docx or a Markdown file, not "
            f"{path.suffix or 'a file with no extension'} — to export rows as data use "
            "op=read and the `data` tool"
        )
    if path.suffix.lower() == ".docx":
        with zipfile.ZipFile(path) as zf:
            body = zf.read("word/document.xml").decode("utf8", "replace")
        tables = re.findall(r"<w:tbl>.*?</w:tbl>", body, re.S)
        if not 1 <= index <= len(tables):
            raise OfficeError(
                f"{path.name} has {len(tables)} table(s); index {index} is out of range"
            )
        rows = []
        for row in re.findall(r"<w:tr\b.*?</w:tr>", tables[index - 1], re.S):
            cells = [
                re.sub(r"\s+", " ", _plain(c)).strip()
                for c in re.findall(r"<w:tc>.*?</w:tc>", row, re.S)
            ]
            rows.append(cells)
        if not rows:
            raise OfficeError(f"table {index} of {path.name} is empty")
        return rows
    blocks, current = [], []
    for line in path.read_text(errors="replace").splitlines():
        if line.strip().startswith("|"):
            current.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    if not 1 <= index <= len(blocks):
        raise OfficeError(
            f"{path.name} has {len(blocks)} markdown table(s); index {index} is out of range"
        )
    block = blocks[index - 1]
    return [block[0]] + [r for r in block[1:] if set("".join(r)) - set("-: ")]


def _index(path: Path, args: dict, ctx) -> str:
    """A summary of a whole document a model can read in one go: headings, counts, page count."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from .docqa import pdf_reader

        pages = len(pdf_reader(path).pages)
        return f"{path.name}: PDF, {pages} page(s)\n\n{_clip(read_pdf(path), 4000)}"
    if suffix == ".docx":
        with zipfile.ZipFile(path) as zf:
            body = zf.read("word/document.xml").decode("utf8", "replace")
        heads = []
        for chunk in re.findall(r"<w:p\b.*?</w:p>", body, re.S):
            style = (re.search(r'w:val="(Heading\d|Title)"', chunk) or [None, ""])[1]
            text = re.sub(r"\s+", " ", _plain(chunk)).strip()
            if style and text:
                level = int(re.findall(r"\d", style)[0]) if style != "Title" else 0
                heads.append("#" * min(4, level) + " " + text)
        words = sum(len(p.split()) for p in _paragraphs(path))
        return (
            f"{path.name}: Word document, {words} words, {len(heads)} heading(s), "
            f"{len(_tables(body))} table(s)\nheadings:\n"
            + "\n".join(f"  {h}" for h in heads[:KEEP])
        )
    if suffix == ".pptx":
        text = read_pptx(path)
        slides = [line for line in text.splitlines() if line.startswith("slide ")]
        return f"{path.name}: deck, {len(slides)} slide(s)\n\n{_clip(text, 4000)}"
    if suffix in (".xlsx", ".xlsm"):
        return f"{path.name}: workbook\n{_clip(_xlsx_text(path), 4000)}"
    return f"{path.name}: {path.stat().st_size} bytes of {suffix or 'text'}\n{_clip(doc_text(path), 4000)}"


def _media(path: Path, args: dict, ctx) -> ToolResult:
    """LibreOffice: docx/pptx → PDF, pptx → one image per slide, PDF → one image per page."""
    target = str(args.get("target") or "").strip().lower()
    outdir = _abs(args.get("outdir") or "media", ctx)
    outdir.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if target in ("pdf", "") and suffix in (
        ".docx",
        ".pptx",
        ".doc",
        ".odt",
        ".rtf",
        ".xlsx",
    ):
        out = convert(path, outdir, "pdf")
        return _ok(f"{path.name} → {out}", [str(out)])
    if target in ("png", "pages") and suffix == ".pdf":
        out = convert(path, outdir, "png")
        made = sorted(outdir.glob(f"{path.stem}*"))
        return _ok(
            f"{path.name} -> {len(made)} page image(s) in {outdir} "
            f"({', '.join(p.name for p in made[:5])}...)",
            [str(p) for p in made],
        )
    if target in ("png", "slides") and suffix == ".pptx":
        out = convert(path, outdir, "png")
        made = sorted(outdir.glob(f"{path.stem}*"))
        return _ok(
            f"{path.name} -> {len(made)} slide image(s) in {outdir}",
            [str(p) for p in made],
        )
    raise OfficeError(
        f"media: cannot turn {suffix or 'that file'} into {target or 'pdf'} — "
        "docx/pptx → pdf, pptx → png slides, pdf → png pages"
    )


def _merge_one(
    template: Path, outdir: Path, values: dict, slug: str, as_pdf: bool
) -> list[Path]:
    """One row → one document; `as_pdf` also runs it through LibreOffice when that is installed."""
    if template.suffix.lower() in (".md", ".markdown", ".txt"):
        target = _out(str(outdir / f"{slug}.docx"), None)
        write_docx(target, substitute(template.read_text(errors="replace"), values))
    elif template.suffix.lower() == ".eml":
        target = outdir / f"{slug}.eml"
        target.write_text(substitute(template.read_text(errors="replace"), values))
    else:
        target = outdir / f"{slug}{template.suffix}"
        fill_template(template, values, target)
    made = [target]
    if as_pdf:
        try:
            made.append(convert(target, outdir, "pdf"))
        except OfficeError:
            pass  # without LibreOffice the documents are still written
    return made


def _merge(path: Path, args: dict, ctx) -> ToolResult:
    from .helpers import as_bool_flag

    """Template × rows → one document (or .eml draft) per row; `sheet` picks a worksheet."""
    rows_from = args.get("rows") or args.get("data_file")
    if not rows_from:
        raise OfficeError(
            "merge needs `rows`: a CSV/TSV, an Excel file or a JSON list of objects"
        )
    rows = read_rows(_abs(str(rows_from), ctx), sheet=str(args.get("sheet") or ""))
    if len(rows) < 2:
        raise OfficeError("the rows file needs a header row and at least one data row")
    head = _header(rows)
    outdir = _abs(args.get("outdir") or "merged", ctx)
    outdir.mkdir(parents=True, exist_ok=True)
    want = str(args.get("filename") or "").strip()
    made: list[Path] = []
    for i, row in enumerate(rows[1 : BULK + 1], 1):
        values = dict(zip(head, [_cell(v) for v in row]))
        slug = (
            _safe(substitute(want, values))
            if want
            else f"{i:03d}-{_safe(_cell(row[0]) or str(i))}"
        )
        made.extend(_merge_one(path, outdir, values, slug, as_bool_flag(args.get("pdf"), default=False)))
    total = len(rows) - 1
    note = (
        f" (first {BULK} of {total} rows — rows are capped per call)"
        if total > BULK
        else ""
    )
    return _ok(
        f"{len(made)} file(s) for {min(total, BULK)} row(s) in {outdir}{note}",
        [str(p) for p in made[:20]],
    )


# ---------------------------------------------------------------- the tool


def _ofdoc(args: dict, ctx) -> ToolResult:
    path = _abs(args.get("path") or "", ctx)
    op = str(args.get("op") or "read").strip().lower()
    if op not in OPS:
        return text_result(
            f"error: unknown op {op!r} - use one of: " + ", ".join(OPS), True
        )
    try:
        if op == "read":
            _need_file(path)
            return text_result(_read_doc(path, args))
        if op == "index":
            _need_file(path)
            return text_result(_index(path, args, ctx))
        if op == "write":
            return _write(path, args, ctx)
        _need_file(path)
        if op == "template":
            return _template(path, args, ctx)
        if op == "replace":
            return _replace(path, args, ctx)
        if op == "compare":
            other = args.get("with")
            if not other:
                raise OfficeError("compare needs `with`: the other document")
            return text_result(compare_docs(path, _abs(str(other), ctx)))
        if op == "table":
            return _table(path, args, ctx)
        if op == "merge":
            return _merge(path, args, ctx)
        if op == "media":
            return _media(path, args, ctx)
        if op == "pandoc":
            out = _out(args.get("out") or f"{path.stem}.md", ctx)
            return _ok(f"{path.name} → {pandoc_convert(path, out)}", [str(out)])
    except OfficeError as exc:
        return text_result(f"error: {exc}", True)
    except Exception as exc:  # noqa: BLE001 - a bad file must come back as text, not a crash
        return text_result(f"error: {type(exc).__name__}: {exc}", True)
    raise OfficeError(f"op {op!r} reached no handler")


def _need_file(path: Path) -> None:
    if not path.is_file():
        raise OfficeError(f"no such file: {path}")


def tool_def() -> ToolDef:
    """The `ofdoc` tool: one definition for Word, PowerPoint, Excel, PDF and pandoc conversions."""
    return ToolDef(
        "ofdoc",
        "Office documents and PDFs, done in Python (no model, no paid service). op=read returns the "
        "text of a .docx (headings, tables, comments, footers), a .pptx (slides + notes), an .xlsx, a "
        "PDF or Markdown; op=index summarises a whole document (headings, table count, page count). "
        "op=write makes a .docx from Markdown (`from`), a .pptx deck from an outline (a '# Title' line "
        "per slide, '-' bullets under it, 'notes:' lines), or a .xlsx from a CSV. op=template fills a "
        "{{placeholder}} document (`values`, or `data_file` for a CSV's first row); op=replace swaps "
        "text in a .docx or text file keeping the styles; op=compare diffs two documents. op=table "
        "takes a document table out to CSV, or puts a CSV in as a table (index picks which table). "
        "op=merge makes one document (or .eml draft) per row of a CSV/Excel via a template, with pdf "
        "for PDFs. op=media converts with LibreOffice: docx/pptx → PDF, pptx → slide images, PDF → "
        "page images. op=pandoc converts md ↔ docx/html/epub/odt. python-docx/python-pptx are "
        'optional extras (pip install "hexiel[office]"); reading, writing .docx and template '
        "filling work without them.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": list(OPS)},
                "path": {"type": "string", "description": "the document to act on"},
                "from": {
                    "type": "string",
                    "description": "op=write: a Markdown/CSV file, or literal text",
                },
                "out": {
                    "type": "string",
                    "description": "where to write (a new file: sources are kept)",
                },
                "outdir": {
                    "type": "string",
                    "description": "op=media/merge: the folder for the files made",
                },
                "with": {
                    "type": "string",
                    "description": "op=compare: the other document",
                },
                "values": {
                    "type": "object",
                    "description": "op=template: {placeholder: text}",
                },
                "data_file": {
                    "type": "string",
                    "description": "op=template: a CSV/Excel whose first row fills it",
                },
                "find": {
                    "type": "string",
                    "description": "op=replace: the text to find",
                },
                "replace": {
                    "type": "string",
                    "description": "op=replace: what to put there",
                },
                "pairs": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "string"}},
                    "description": "op=replace: [[find, replace], …]",
                },
                "csv": {
                    "type": "string",
                    "description": "op=table: the CSV to insert as a table",
                },
                "index": {
                    "type": "integer",
                    "description": "op=table: which table (1 = the first)",
                },
                "rows": {
                    "type": "string",
                    "description": "op=merge: the CSV/Excel/JSON rows",
                },
                "filename": {
                    "type": "string",
                    "description": "op=merge: per-row file name, {{column}} allowed",
                },
                "pdf": {
                    "type": "boolean",
                    "description": "op=merge: also make a PDF of each document",
                },
                "sheet": {
                    "type": "string",
                    "description": "the worksheet/tab to use, when the file has several",
                },
                "title": {
                    "type": "string",
                    "description": "op=write: a title for the document or deck",
                },
                "pages": {
                    "type": "string",
                    "description": "op=read: a PDF page range, e.g. '1-5'",
                },
                "target": {
                    "type": "string",
                    "description": "op=media: pdf | png | slides",
                },
            },
            "required": ["op"],
        },
        readonly=False,
        run=_ofdoc,
    )
