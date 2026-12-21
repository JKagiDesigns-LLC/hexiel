"""dataconv: JSON/YAML/TOML/XML/CSV read, convert, validate, format and diff — no extra packages."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import dataformats as D

SAMPLE = {
    "name": "hexiel",
    "version": "1.9.11",
    "tags": ["agent", "cli"],
    "server": {"port": 8080},
}


def run(ctx, **args):
    return D.converter(args, ctx)


# ---------------------------------------------------------------- parse / dump


def test_json_roundtrip_and_json_lines():
    assert D.parse(json.dumps(SAMPLE), "json") == SAMPLE
    lines = '{"a": 1}\n{"a": 2}\n'
    assert D.parse(lines, "json") == [{"a": 1}, {"a": 2}]


def test_yaml_reads_numbers_lists_and_bools(tmp_path):
    text = "name: hexiel\nports:\n  - 80\n  - 443\nnested:\n  enabled: true\n  debug: false\n"
    assert D.parse(text, "yaml") == {
        "name": "hexiel",
        "ports": [80, 443],
        "nested": {"enabled": True, "debug": False},
    }


def test_yaml_subset_reader_works_without_pyyaml(monkeypatch):
    """The built-in reader is the answer on a machine with nothing installed: same shapes, same truth."""
    import builtins

    real_import = builtins.__import__

    def no_yaml(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("blocked for the test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_yaml)
    text = "name: hexiel\nports:\n  - 80\n  - 443\nnested:\n  enabled: true\n  debug: false\n"
    assert D._yaml_load(text) == {
        "name": "hexiel",
        "ports": [80, 443],
        "nested": {"enabled": True, "debug": False},
    }


def test_yaml_comments_and_quotes_survive():
    text = "# a comment\nkey: 'quoted # not a comment'  # trailing\nempty:\n"
    assert D.parse(text, "yaml") == {"key": "quoted # not a comment", "empty": None}


def test_toml_reads_with_tomllib():
    data = D.parse('[server]\nport = 8080\nname = "x"\n', "toml")
    assert data == {"server": {"port": 8080, "name": "x"}}


def test_xml_roundtrip():
    xml = "<config><name>hexiel</name><server><port>8080</port></server></config>"
    parsed = D.parse(xml, "xml")
    assert parsed == {"config": {"name": "hexiel", "server": {"port": "8080"}}}


def test_a_document_that_declares_a_dtd_is_refused():
    """An XML document from elsewhere can read files or exhaust memory through entities; a config or a data file
    needs neither a DOCTYPE nor an ENTITY, so both are refused before ElementTree ever sees them."""
    billion_laughs = (
        '<?xml version="1.0"?>\n<!DOCTYPE lolz [\n <!ENTITY lol "lol">\n'
        ' <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]><lolz>&lol2;</lolz>'
    )
    with pytest.raises(D.DataFormatError, match="DTD"):
        D.parse(billion_laughs, "xml")
    external = '<!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>'
    with pytest.raises(D.DataFormatError, match="DTD"):
        D.parse(external, "xml")


def test_xml_with_a_plain_doctype_free_body_still_parses():
    assert D.parse("<a><b>1</b></a>", "xml") == {"a": {"b": "1"}}


def test_csv_rows_with_a_header():
    text = "a,b\n1,2\n3,4\n"
    assert D.parse(text, "csv") == [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]


def test_broken_input_says_what_is_wrong():
    with pytest.raises(D.DataFormatError, match="invalid JSON"):
        D.parse("{not json}", "json")
    with pytest.raises(D.DataFormatError, match="invalid TOML"):
        D.parse("a = = 1", "toml")
    with pytest.raises(D.DataFormatError, match="invalid XML"):
        D.parse("<a>", "xml")
    with pytest.raises(D.DataFormatError, match="unknown format"):
        D.parse("x", "ini")


def test_writing_yaml_without_pyyaml_says_the_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)
    try:
        import yaml  # noqa: F401

        pytest.skip("PyYAML is installed here")
    except ImportError:
        pass
    with pytest.raises(D.DataFormatError, match="PyYAML"):
        D.dump(SAMPLE, "yaml")


def test_dump_to_every_format():
    assert json.loads(D.dump(SAMPLE, "json")) == SAMPLE
    toml_text = D.dump(SAMPLE, "toml")
    assert D.parse(toml_text, "toml")["server"]["port"] == 8080
    xml_text = D.dump(SAMPLE, "xml")
    assert "<name>hexiel</name>" in xml_text
    csv_text = D.dump([{"a": 1, "b": "x"}], "csv")
    assert csv_text.splitlines()[0] == "a,b"


def test_toml_keeps_nested_tables_and_arrays_of_tables():
    data = {
        "project": {"name": "x", "deps": ["a", "b"]},
        "scripts": [{"name": "s1"}, {"name": "s2"}],
    }
    text = D.dump(data, "toml")
    back = D.parse(text, "toml")
    assert back["project"]["deps"] == ["a", "b"] and len(back["scripts"]) == 2


# ---------------------------------------------------------------- outline / diff


def test_outline_shows_keys_types_and_counts():
    text = D.outline(SAMPLE)
    assert "name: text" in text and "tags: list" in text and "[2 item(s)]" in text


def test_outline_is_bounded():
    data = {f"k{i}": i for i in range(500)}
    assert len(D.outline(data).splitlines()) <= D.OUTLINE_LIMIT + 2


def test_diff_reports_added_removed_and_changed():
    text = D.diff_data({"a": 1, "b": 2}, {"a": 9, "c": 3})
    assert "~ a" in text and "- b" in text and "+ c" in text


def test_diff_same_data_is_silent():
    assert "no differences" in D.diff_data({"a": [1, {"b": 2}]}, {"a": [1, {"b": 2}]})


# ---------------------------------------------------------------- validate


def test_validate_required_and_types(capsys):
    schema = {
        "type": "object",
        "required": ["name"],
        "properties": {"name": {"type": "string"}, "port": {"type": "integer"}},
    }
    assert D.validate({"name": "x"}, schema) == []
    errors = D.validate({"port": "8080"}, schema)
    # Both branches report the missing key and wrong type, just with different wording
    assert any("name" in e and ("required" in e or "missing" in e) for e in errors)
    assert any("port" in e and ("integer" in e or "text" in e) for e in errors)


def test_validate_bounds_and_enum():
    schema = {
        "type": "object",
        "properties": {
            "level": {"type": "string", "enum": ["low", "high"]},
            "n": {"type": "integer", "minimum": 1, "maximum": 5},
        },
    }
    assert any("not one of" in e for e in D.validate({"level": "mid"}, schema))
    assert any("minimum" in e for e in D.validate({"n": 0}, schema))


def test_validate_array_items():
    schema = {"type": "array", "items": {"type": "object", "required": ["id"]}}
    errors = D.validate([{"id": 1}, {}], schema)
    # Both branches report the missing key, just with different wording
    assert (
        len(errors) == 1
        and "id" in errors[0]
        and ("required" in errors[0] or "missing" in errors[0])
    )


# ---------------------------------------------------------------- the tool surface


def test_read_op_shows_a_shape_card(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    (tmp_path / "c.json").write_text(json.dumps(SAMPLE))
    out = run(ctx, op="read", path="c.json")
    assert "c.json (json)" in out.text and "server:" in out.text and not out.is_error


def test_convert_writes_a_file(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    (tmp_path / "c.json").write_text(json.dumps(SAMPLE))
    out = run(ctx, op="convert", path="c.json", to="toml", out="c.toml")
    assert "json to toml" in out.text
    assert "[server]" in (tmp_path / "c.toml").read_text()


def test_convert_from_inline_text(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    out = run(ctx, op="convert", text="a: 1\nb: 2\n", format="yaml", to="json")
    assert json.loads(out.text) == {"a": 1, "b": 2}


def test_validate_op_reads_a_schema_file(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    (tmp_path / "data.json").write_text('{"port": "nope"}')
    (tmp_path / "schema.json").write_text(
        json.dumps({"type": "object", "properties": {"port": {"type": "integer"}}})
    )
    good = run(ctx, op="validate", path="data.json", schema="schema.json")
    # Both branches report the wrong type, just with different wording
    assert (
        good.is_error
        and "port" in good.text
        and ("integer" in good.text or "text" in good.text)
    )


def test_format_op_previews_then_writes(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    ugly = tmp_path / "ugly.json"
    ugly.write_text('{"b":1,   "a":2}')
    preview = run(ctx, op="format", path="ugly.json")
    assert "preview" in preview.text and ugly.read_text() == '{"b":1,   "a":2}'
    done = run(ctx, op="format", path="ugly.json", apply=True)
    assert "formatted" in done.text and ugly.read_text().startswith('{\n  "b"')


def test_diff_op_on_two_files(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    (tmp_path / "old.yaml").write_text("a: 1\nb: 2\n")
    (tmp_path / "new.yaml").write_text("a: 1\nb: 3\nc: 4\n")
    out = run(ctx, op="diff", path="old.yaml", other="new.yaml")
    assert "~ b" in out.text and "+ c" in out.text


def test_errors_are_plain_lines(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    assert run(ctx, op="read").is_error
    assert run(ctx, op="watch").is_error
    assert run(ctx, op="convert", text="{}", format="json").is_error


def test_missing_file_is_named(tmp_path):
    from hexiel.tooling import Toolchain
    from hexiel.tools import ToolContext

    ctx = ToolContext(cwd=str(tmp_path), chain=Toolchain())
    out = run(ctx, op="read", path="nope.json")
    assert out.is_error and "no such file" in out.text


def test_tool_definition_is_wired():
    tool = D.tool_def()
    assert tool.name == "dataconv"
    assert set(tool.parameters["properties"]["op"]["enum"]) == {
        "convert",
        "read",
        "format",
        "validate",
        "diff",
    }


def test_data_group_includes_dataconv():
    from hexiel import toolsets

    assert "dataconv" in [t.name for t in toolsets._group_tools("data")]
