"""A tiny OOXML writer: a real .docx from Markdown with no python-docx installed.

python-docx is the first choice (`office.write_docx` uses it when present) because it
handles styles properly. This module is the fallback that keeps the promise "Word
documents work on a machine with nothing extra installed": it writes the handful of
parts a valid .docx needs — [Content_Types].xml, the package relationships, the document
body, its styles and the paragraph properties — plus the run splitter used by the
{{placeholder}} filler and the in-place text replacer.

Only what we can promise is emitted: headings, bullets, numbered lists, bold/italic/code
runs and paragraph breaks. Tables are not written here (python-docx handles them)."""

import re
import zipfile
from pathlib import Path

from .office import OfficeError

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""

RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""


def _styles() -> str:
    """The paragraph styles used by the writer and by the reader's heading detection."""

    def heading(level: int) -> str:
        size = 30 - 2 * level
        return (
            f'<w:style w:type="paragraph" w:styleId="Heading{level}"><w:name w:val="heading {level}"/>'
            f'<w:pPr><w:keepNext/><w:outlineLvl w:val="{level - 1}"/></w:pPr>'
            f'<w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr></w:style>'
        )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:styles xmlns:w="{W}">'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/>'
        '<w:rPr><w:b/><w:sz w:val="52"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/></w:style>'
        '<w:style w:type="character" w:styleId="CodeChar"><w:name w:val="Code Char"/>'
        '<w:rPr><w:rFonts w:ascii="Courier New" w:hAnsi="Courier New"/></w:rPr></w:style>'
        '<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/>'
        '<w:rPr><w:color w:val="1155CC"/><w:u w:val="single"/></w:rPr></w:style>'
        + "".join(heading(i) for i in range(1, 6))
        + "</w:styles>"
    )


def esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _runs(text: str) -> str:
    """Inline markdown → runs: **bold**, *italic*, `code`, [text](url)."""
    out = []
    for chunk in re.split(
        r"(\*\*.+?\*\*|__.+?__|\*[^*]+?\*|_[^_]+?_|`[^`]+?`|\[[^\]]+\]\([^)]+\))", text
    ):
        if not chunk:
            continue
        if chunk.startswith("**") and chunk.endswith("**"):
            out.append(
                f'<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{esc(chunk[2:-2])}</w:t></w:r>'
            )
        elif chunk.startswith("`") and chunk.endswith("`"):
            out.append(
                '<w:r><w:rPr><w:rStyle w:val="CodeChar"/></w:rPr>'
                f'<w:t xml:space="preserve">{esc(chunk[1:-1])}</w:t></w:r>'
            )
        elif chunk[:1] in ("*", "_"):
            body = chunk[2:-2] if chunk.startswith("__") else chunk[1:-1]
            out.append(
                f'<w:r><w:rPr><w:i/></w:rPr><w:t xml:space="preserve">{esc(body)}</w:t></w:r>'
            )
        elif chunk.startswith("[") and "](" in chunk:
            label, url = chunk[1:-1].split("](", 1)
            out.append(
                '<w:r><w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr>'
                f'<w:t xml:space="preserve">{esc(label)}</w:t></w:r>'
                f'<w:r><w:t xml:space="preserve"> ({esc(url)})</w:t></w:r>'
            )
        else:
            out.append(f'<w:r><w:t xml:space="preserve">{esc(chunk)}</w:t></w:r>')
    return "".join(out) or "<w:r><w:t/></w:r>"


def _paragraph(
    text: str, style: str = "", bullet: bool = False, numbered: bool = False
) -> str:
    props = []
    if style:
        props.append(f'<w:pStyle w:val="{style}"/>')
    if bullet or numbered:
        props.append(
            f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{1 if bullet else 2}"/></w:numPr>'
        )
        props.append('<w:pStyle w:val="ListParagraph"/>')
    return f"<w:p><w:pPr>{''.join(props)}</w:pPr>{_runs(text)}</w:p>"


def body_from_markdown(markdown: str, title: str = "") -> str:
    """Markdown → the `<w:body>` XML: headings, bullets, numbers, quotes, paragraphs, page break."""
    parts = []
    if title:
        parts.append(_paragraph(title, style="Title"))
    for line in markdown.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)", stripped)
        if heading:
            parts.append(
                _paragraph(
                    heading.group(2), style=f"Heading{min(5, len(heading.group(1)))}"
                )
            )
            continue
        if stripped in ("---", "***", "___"):
            parts.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
            continue
        bullet = re.match(r"^[-*+]\s+(.*)", stripped)
        if bullet:
            parts.append(_paragraph(bullet.group(1), bullet=True))
            continue
        numbered = re.match(r"^\d+[.)]\s+(.*)", stripped)
        if numbered:
            parts.append(_paragraph(numbered.group(1), numbered=True))
            continue
        if stripped.startswith(">"):
            parts.append(_paragraph(stripped.lstrip("> ").strip()))
            continue
        parts.append(_paragraph(re.sub(r"\s+", " ", stripped)))
    parts.append(
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/></w:sectPr>'
    )
    return "".join(parts)


def _numbering() -> str:
    """Just enough list definitions that the bullet and number styles render as lists."""

    def level(fmt: str, text: str) -> str:
        return (
            f'<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>'
            f'<w:lvlText w:val="{text}"/><w:lvlJc w:val="left"/></w:lvl>'
        )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:numbering xmlns:w="{W}">'
        '<w:abstractNum w:abstractNumId="0">'
        + level("bullet", "\u2022")
        + "</w:abstractNum>"
        '<w:abstractNum w:abstractNumId="1">'
        + level("decimal", "%1.")
        + "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
        "</w:numbering>"
    )


def document_xml(markdown: str, title: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:document xmlns:w="{W}"><w:body>{body_from_markdown(markdown, title)}</w:body></w:document>'
    )


def write(path: Path, markdown: str, title: str = "") -> Path:
    """A minimal but valid .docx (python-docx absent) — Word, LibreOffice and our own reader open it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES)
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("word/_rels/document.xml.rels", DOC_RELS)
        zf.writestr("word/document.xml", document_xml(markdown, title))
        zf.writestr("word/styles.xml", _styles())
        zf.writestr("word/numbering.xml", _numbering())
    return path


# ---------------------------------------------------------------- placeholder filling

_PLACEHOLDER = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


def _text_of(run: str) -> str:
    """The visible text of one <w:r>, entities decoded."""
    raw = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", run, flags=re.DOTALL))
    return (
        raw.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&amp;", "&")
    )


def _with_text(run: str, text: str) -> str:
    """The same run and its formatting (<w:rPr>), carrying new text."""
    props = (re.search(r"<w:rPr>.*?</w:rPr>", run, flags=re.DOTALL) or [""])[0]
    return f'<w:r>{props}<w:t xml:space="preserve">{esc(text)}</w:t></w:r>'


def _substitute(text: str, values: dict) -> str:
    """{{name}} → its value; a name with no value becomes empty text rather than breaking the file."""
    flat = {k.replace(" ", "").replace(".", "").lower(): v for k, v in values.items()}

    def one(match):
        key = match.group(1).strip()
        if key in values:
            return str(values[key])
        found = flat.get(key.replace(" ", "").replace(".", "").lower())
        return "" if found is None else str(found)

    return _PLACEHOLDER.sub(one, text)


def _rewrite_paragraph(para: str, values: dict, only: list[str] | None = None) -> str:
    """Substitute across a paragraph's runs: text laid out over several runs is joined first, then
    written back into the first run (its formatting wins), the rest emptied. This is what makes a
    phrase Word split as `{{na` + `me}}` work."""
    runs = re.findall(r"<w:r(?:\s[^>]*)?>.*?</w:r>", para, flags=re.DOTALL)
    if not runs:
        return para
    joined = "".join(_text_of(run) for run in runs)
    if not joined.strip():
        return para
    if only is not None:
        changed = joined
        for find, repl in only:
            changed = changed.replace(find, repl)
    else:
        changed = _PLACEHOLDER.sub(_value_of(values), joined)
    if changed == joined:
        return para
    para = para.replace(runs[0], _with_text(runs[0], changed), 1)
    for run in runs[1:]:
        para = para.replace(run, _with_text(run, ""), 1)
    return para


def _value_of(values: dict):
    flat = {k.replace(" ", "").replace(".", "").lower(): v for k, v in values.items()}

    def one(match):
        key = match.group(1).strip()
        if key in values:
            return str(values[key])
        found = flat.get(key.replace(" ", "").replace(".", "").lower())
        return "" if found is None else str(found)

    return one


def substitute_xml(xml: str, values: dict) -> str:
    """Fill {{placeholders}} in one OOXML part (word/document.xml)."""
    return re.sub(
        r"<w:p\b.*?</w:p>",
        lambda m: _rewrite_paragraph(m.group(0), values),
        xml,
        flags=re.DOTALL,
    )


def replace_in_docx(path: Path, out: Path, pairs: list[tuple[str, str]]) -> int:
    """Plain-text find/replace in a .docx, keeping every run's style; returns parts changed."""
    if not path.is_file():
        raise OfficeError(f"no such file: {path}")
    replacements = [(find, repl) for find, repl in pairs if find]
    if not replacements:
        raise OfficeError("replace needs at least one find/replace pair")
    changed = 0
    with zipfile.ZipFile(path) as src:
        if "word/document.xml" not in src.namelist():
            raise OfficeError(f"{path.name} is not a Word .docx")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                if re.fullmatch(
                    r"word/(document|header\d*|footer\d*)\.xml", item.filename
                ):
                    text = data.decode("utf8", "replace")
                    filled = re.sub(
                        r"<w:p\b.*?</w:p>",
                        lambda m: _rewrite_paragraph(m.group(0), {}, only=replacements),
                        text,
                        flags=re.DOTALL,
                    )
                    if filled != text:
                        changed += 1
                    data = filled.encode("utf8")
                dst.writestr(item, data)
    return changed


# ---------------------------------------------------------------- tables

TABLE_STYLES = (
    """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="%s">
<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/>
<w:tblPr><w:tblBorders>
<w:top w:val="single" w:sz="4"/><w:left w:val="single" w:sz="4"/><w:bottom w:val="single" w:sz="4"/>
<w:right w:val="single" w:sz="4"/><w:insideH w:val="single" w:sz="4"/><w:insideV w:val="single" w:sz="4"/>
</w:tblBorders></w:tblPr></w:style></w:styles>"""
    % W
)


def table_xml(rows: list[list[str]]) -> str:
    """A <w:tbl> from header + rows: the first row is bold, every cell is a paragraph."""
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    out = ['<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/></w:tblPr>']
    for i, row in enumerate(rows):
        cells = list(row) + [""] * (width - len(row))
        out.append("<w:tr>")
        for cell in cells:
            para = _paragraph(str(cell))
            if i == 0:  # a header row in bold, without touching the text
                para = para.replace("<w:r>", "<w:r><w:rPr><w:b/></w:rPr>", 1)
            out.append(
                f'<w:tc><w:tcPr><w:tcW w:w="4000" w:type="dxa"/></w:tcPr>{para}</w:tc>'
            )
        out.append("</w:tr>")
    out.append("</w:tbl>")
    return "".join(out)


def append_table(src: Path, out: Path, rows: list[list[str]]) -> Path:
    """Append a table to an existing .docx and write a new file (used when python-docx is absent)."""
    if not rows:
        raise OfficeError("no rows to write as a table")
    with zipfile.ZipFile(src) as zf:
        if "word/document.xml" not in zf.namelist():
            raise OfficeError(f"{src.name} is not a Word .docx")
        items = {item.filename: zf.read(item.filename) for item in zf.infolist()}
    document = items["word/document.xml"].decode("utf8", "replace")
    table = table_xml(rows)
    document = (
        document.replace("</w:body>", table + "</w:body>")
        if "</w:body>" in document
        else document.replace("</w:document>", table + "</w:document>")
    )
    items["word/document.xml"] = document.encode("utf8")
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, data in items.items():
            dst.writestr(name, data)
    return out
