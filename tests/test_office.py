"""The `ofdoc` tool: Office documents and PDFs in Python.

Everything here is built in the test — a .docx made by the OOXML writer, a CSV, a blank PDF —
so no fixture, extra dependency or network is needed. The python-docx and LibreOffice paths
are stubbed where they matter, and the tests that need pypdf skip when it is absent."""

import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import office as O
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext


def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


def run(c, op, **kw):
    return O._ofdoc({"op": op, **kw}, c)


# ---------------------------------------------------------------- read and write


def test_write_makes_a_docx_our_own_reader_can_read(tmp_path, monkeypatch):
    monkeypatch.setitem(
        sys.modules, "docx", None
    )  # python-docx absent: the OOXML writer is used
    c = ctx(tmp_path)
    out = run(
        c,
        "write",
        path="doc.docx",
        **{
            "from": "# Report\n\nAn **important** line.\n\n- first\n- second\n\n## Details\n\nMore.\n"
        },
    )
    assert not out.is_error, out.text
    assert Path(tmp_path / "doc.docx").is_file()
    with zipfile.ZipFile(tmp_path / "doc.docx") as zf:
        assert "word/document.xml" in zf.namelist()
    text = run(c, "read", path="doc.docx").text
    assert "# Report" in text and "## Details" in text and "first" in text


def test_read_reports_headings_tables_and_comments(tmp_path):
    c = ctx(tmp_path)
    run(c, "write", path="d.docx", **{"from": "# One\n\nBody text.\n"})
    path = tmp_path / "d.docx"
    with zipfile.ZipFile(path) as zf:
        items = {i.filename: zf.read(i.filename) for i in zf.infolist()}
    items["word/comments.xml"] = (
        b'<?xml version="1.0"?><w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:comment w:id="1"><w:p><w:r><w:t>Please check this</w:t></w:r></w:p></w:comment></w:comments>'
    )
    items["word/document.xml"] = items["word/document.xml"].replace(
        b"</w:body>",
        b"<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Cell A</w:t></w:r></w:p></w:tc>"
        b"<w:tc><w:p><w:r><w:t>Cell B</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body>",
    )
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in items.items():
            zf.writestr(name, data)
    text = run(c, "read", path="d.docx").text
    assert "table 1" in text and "Cell A Cell B" in text
    assert "comment 1" in text and "Please check this" in text


def test_index_summarises_a_document(tmp_path):
    c = ctx(tmp_path)
    run(
        c,
        "write",
        path="d.docx",
        **{"from": "# Title\n\nsome words here\n\n## Part\n\nmore words\n"},
    )
    text = run(c, "index", path="d.docx").text
    assert "Word document" in text and "2 heading(s)" in text and "# Title" in text


def test_read_of_a_missing_file_is_an_error_not_a_crash(tmp_path):
    out = run(ctx(tmp_path), "read", path="nope.docx")
    assert out.is_error and "no such file" in out.text


def test_write_xlsx_from_csv_and_read_it_back(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "rows.csv").write_text("name,qty\nAda,2\nBob,5\n")
    assert not run(c, "write", path="book.xlsx", **{"from": "rows.csv"}).is_error
    text = run(c, "read", path="book.xlsx").text
    assert "Ada" in text and "Bob" in text and "2 rows" in text


def test_write_can_make_each_of_docx_xlsx_and_refuses_the_unsupported(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "rows.csv").write_text("a\n1\n")
    assert not run(c, "write", path="a.docx", **{"from": "# T\n"}).is_error
    assert not run(c, "write", path="b.xlsx", **{"from": "rows.csv"}).is_error
    bad = run(c, "write", path="c.rtf", **{"from": "# T\n"})
    assert bad.is_error and ".docx" in bad.text


# ---------------------------------------------------------------- templates


def test_template_fills_placeholders_in_a_markdown_template(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "tpl.md").write_text("Dear {{name}}, you owe {{amount}}.\n")
    out = run(
        c,
        "template",
        path="tpl.md",
        values={"name": "Ada", "amount": 12},
        out="letter.md",
    )
    assert not out.is_error, out.text
    assert (tmp_path / "letter.md").read_text() == "Dear Ada, you owe 12.\n"
    assert out.outputs == [str(tmp_path / "letter.md")]


def test_template_fills_a_docx_placeholder_split_across_runs(tmp_path):
    """Word breaks {{name}} over several runs; the filler must join them before replacing."""
    c = ctx(tmp_path)
    run(c, "write", path="tpl.docx", **{"from": "# Hi\n\nHello {{name}}.\n"})
    path = tmp_path / "tpl.docx"
    with zipfile.ZipFile(path) as zf:
        items = {i.filename: zf.read(i.filename) for i in zf.infolist()}
    split = (
        items["word/document.xml"]
        .decode()
        .replace("{{name}}", "{{na</w:t></w:r><w:r><w:t>me}}")
    )
    items["word/document.xml"] = split.encode()
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in items.items():
            zf.writestr(name, data)
    out = run(c, "template", path="tpl.docx", values={"name": "Ada"}, out="filled.docx")
    assert not out.is_error, out.text
    assert "Ada" in run(c, "read", path="filled.docx").text
    assert run(c, "read", path="filled.docx").text.count("{{") == 0


def test_missing_placeholders_are_reported_and_never_invented(tmp_path):
    c = ctx(tmp_path)
    run(c, "write", path="tpl.docx", **{"from": "# Hi\n\n{{name}} owes {{amount}}.\n"})
    assert O.missing_placeholders(tmp_path / "tpl.docx", {"name": "Ada"}) == ["amount"]
    assert O.substitute("a {{nope}} b", {"x": 1}) == "a  b"


def test_template_values_come_from_a_data_file(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "tpl.md").write_text("{{name}}: {{qty}}\n")
    (tmp_path / "row.csv").write_text("name,qty\nAda,7\n")
    out = run(c, "template", path="tpl.md", data_file="row.csv", out="filled.md")
    assert not out.is_error, out.text
    assert (tmp_path / "filled.md").read_text() == "Ada: 7\n"


# ---------------------------------------------------------------- replace, compare, table


def test_replace_changes_text_and_keeps_the_document_readable(tmp_path):
    c = ctx(tmp_path)
    run(c, "write", path="a.docx", **{"from": "# One\n\nHello world.\n"})
    out = run(
        c,
        "replace",
        path="a.docx",
        find="Hello world.",
        replace="Goodbye world.",
        out="b.docx",
    )
    assert not out.is_error, out.text
    assert "Goodbye world." in run(c, "read", path="b.docx").text
    assert (
        "Hello world." in run(c, "read", path="a.docx").text
    )  # the source is untouched


def test_replace_without_a_pair_is_an_error(tmp_path):
    c = ctx(tmp_path)
    run(c, "write", path="a.docx", **{"from": "# One\n"})
    out = run(c, "replace", path="a.docx")
    assert out.is_error and "find" in out.text


def test_compare_reports_what_changed(tmp_path):
    c = ctx(tmp_path)
    run(c, "write", path="a.docx", **{"from": "# One\n\nHello world.\n"})
    run(c, "write", path="b.docx", **{"from": "# One\n\nGoodbye world.\n"})
    text = run(c, "compare", path="a.docx", **{"with": "b.docx"}).text
    assert (
        "1 paragraph(s) added" in text
        and "-Hello world." in text
        and "+Goodbye world." in text
    )


def test_table_op_writes_a_markdown_table_and_reads_one_back(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "t.md").write_text("intro\n")
    (tmp_path / "rows.csv").write_text("a,b\n1,2\n3,4\n")
    out = run(c, "table", path="t.md", csv="rows.csv", out="with-table.md")
    assert not out.is_error, out.text
    body = (tmp_path / "with-table.md").read_text()
    assert "| a | b |" in body and "| 1 | 2 |" in body
    back = run(c, "table", path="with-table.md", index=1, out="back.csv")
    assert not back.is_error, back.text
    assert (tmp_path / "back.csv").read_text().splitlines()[0].startswith("a,b")


def test_table_from_a_workbook_is_refused_with_a_way_forward(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "rows.csv").write_text("a\n1\n")
    run(c, "write", path="book.xlsx", **{"from": "rows.csv"})
    out = run(c, "table", path="book.xlsx", index=1)
    assert out.is_error  # a workbook is not a table source…
    assert (
        ".docx" in out.text and "data" in out.text
    )  # …and the error says what to use instead


def test_table_insert_into_a_docx_writes_a_real_table(tmp_path):
    c = ctx(tmp_path)
    run(c, "write", path="doc.docx", **{"from": "# Doc\n\nText.\n"})
    (tmp_path / "rows.csv").write_text("a,b\n1,2\n")
    out = run(c, "table", path="doc.docx", csv="rows.csv", out="with-table.docx")
    assert not out.is_error, out.text
    assert "table 1" in run(c, "read", path="with-table.docx").text
    assert "table 1" not in run(c, "read", path="doc.docx").text


# ---------------------------------------------------------------- merge


def test_merge_makes_one_document_per_row(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "tpl.md").write_text("Dear {{name}}, you owe {{amount}}.\n")
    (tmp_path / "rows.csv").write_text("name,amount\nAda,12\nBob,7\n")
    out = run(
        c,
        "merge",
        path="tpl.md",
        rows="rows.csv",
        outdir="letters",
        filename="{{name}}-letter",
    )
    assert not out.is_error, out.text
    made = sorted(p.name for p in (tmp_path / "letters").iterdir())
    assert made == ["Ada-letter.docx", "Bob-letter.docx"]
    assert "Ada" in O.read_docx(tmp_path / "letters" / "Ada-letter.docx")


def test_merge_without_rows_is_an_error(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "tpl.md").write_text("hi {{name}}\n")
    out = run(c, "merge", path="tpl.md")
    assert out.is_error and "rows" in out.text


def test_merge_writes_eml_drafts_from_an_email_template(tmp_path):
    c = ctx(tmp_path)
    (tmp_path / "mail.eml").write_text(
        "From: me@example.com\nTo: {{email}}\nSubject: Invoice {{name}}\n\nDear {{name}},\n"
    )
    (tmp_path / "rows.csv").write_text("name,email\nAda,ada@example.com\n")
    out = run(
        c,
        "merge",
        path="mail.eml",
        rows="rows.csv",
        outdir="drafts",
        filename="{{name}}",
    )
    assert not out.is_error, out.text
    draft = (tmp_path / "drafts" / "Ada.eml").read_text()
    assert "To: ada@example.com" in draft and "Subject: Invoice Ada" in draft


# ---------------------------------------------------------------- extras that are optional


def test_pptx_without_python_pptx_names_the_extra(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pptx", None)
    out = run(
        ctx(tmp_path), "write", path="deck.pptx", **{"from": "# Slide\n- point\n"}
    )
    assert out.is_error and "hexiel[office]" in out.text


def test_media_without_libreoffice_says_so(tmp_path, monkeypatch):
    c = ctx(tmp_path)
    run(c, "write", path="doc.docx", **{"from": "# T\n"})
    monkeypatch.setattr(O, "soffice", lambda: None)
    out = run(c, "media", path="doc.docx", target="pdf")
    assert out.is_error and "LibreOffice" in out.text


def test_pandoc_without_pandoc_says_so(tmp_path, monkeypatch):
    c = ctx(tmp_path)
    (tmp_path / "a.md").write_text("# T\n")
    monkeypatch.setattr(O.shutil, "which", lambda name: None)
    out = run(c, "pandoc", path="a.md", out="a.docx")
    assert out.is_error and "pandoc" in out.text


def test_media_uses_libreoffice_when_it_is_there(tmp_path, monkeypatch):
    """The LibreOffice path is exercised with a fake binary: no install needed to test the wiring."""
    c = ctx(tmp_path)
    run(c, "write", path="doc.docx", **{"from": "# T\n"})
    seen = {}

    def fake_convert(src, outdir, target, timeout=O.SO_TIMEOUT):
        seen["src"], seen["target"] = Path(src).name, target
        made = Path(outdir) / f"{Path(src).stem}.pdf"
        made.write_bytes(b"%PDF-1.4\n")
        return made

    monkeypatch.setattr(O, "convert", fake_convert)
    out = run(c, "media", path="doc.docx", target="pdf", outdir="media")
    assert not out.is_error, out.text
    assert seen == {"src": "doc.docx", "target": "pdf"} and out.outputs


# ---------------------------------------------------------------- outline and PDF


def test_parse_outline_reads_slides_bullets_and_notes():
    slides = O.parse_outline("# One\n- a\n- b\nnotes: say hello\n\n# Two\n- c\n")
    assert slides == [("One", ["a", "b"], "say hello"), ("Two", ["c"], "")]


@pytest.mark.skipif(
    not __import__("importlib").util.find_spec("pypdf"), reason="pypdf not installed"
)
def test_read_pdf_pages_and_ranges(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    writer.write(str(tmp_path / "p.pdf"))
    assert O._page_range("1,3-4", 5) == [1, 3, 4]
    assert O._page_range("", 2) == [1, 2]
    out = run(ctx(tmp_path), "read", path="p.pdf")
    assert (
        out.is_error and "no text layer" in out.text
    )  # a blank page is honestly reported


def test_unknown_op_lists_the_ops(tmp_path):
    out = run(ctx(tmp_path), "frobnicate")
    assert out.is_error and "read" in out.text


# ---------------------------------------------------------------- the tool definition


def test_tool_def_exposes_every_op():
    tool = O.tool_def()
    assert tool.name == "ofdoc" and tool.parameters["required"] == ["op"]
    ops = tool.parameters["properties"]["op"]["enum"]
    assert set(ops) == {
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
    }


def test_tool_group_loads_the_office_tool():
    from hexiel import toolsets

    assert "office" in toolsets.GROUPS
    assert [t.name for t in toolsets._group_tools("office")] == ["ofdoc"]
