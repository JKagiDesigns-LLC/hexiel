"""`dataconv`: JSON, YAML, TOML, XML and CSV — read, convert, validate, pretty-print and diff.

Everything here runs on the standard library or on what hexiel already ships, so no new package is
required: `tomllib` reads TOML (Python 3.11+), `json` reads JSON, `xml.etree` XML and `csv` CSV.
YAML is the one format with no stdlib reader — PyYAML is used when it is installed and a small
subset reader (mappings, lists, scalars, comments) covers the rest, so a config file still opens on a
machine with nothing extra. `validate` checks JSON against a JSON-Schema when `jsonschema` is
installed and otherwise checks the parts that matter without it: required keys, types, enums, bounds.

  op=convert   data to another format (json, yaml, toml, xml, csv), from a file or inline `text`
  op=read      a file parsed and shown as a compact outline (keys, types, sizes), or pretty-printed
  op=format    pretty-print / normalise to `out` (or the same file with apply=true)
  op=validate  schema check: jsonschema when installed, the built-in checks otherwise
  op=diff      two files compared by their parsed data: added/removed/changed paths
"""

from __future__ import annotations

import csv
import io
import json
import re
import tomllib
from pathlib import Path
from xml.etree import ElementTree

from .tools import ToolDef, ToolResult, _resolve_path, text_result

FORMATS = ("json", "yaml", "toml", "xml", "csv")
EXT_FORMAT = {
    ".json": "json",
    ".jsonl": "json",
    ".ndjson": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".xml": "xml",
    ".csv": "csv",
    ".tsv": "csv",
}
MAX_BYTES = 8 * 1024 * 1024  # a data file bigger than this is a database, not a config
MAX_DIFF = 60  # changed paths one diff reports
OUTLINE_LIMIT = 60  # lines the shape card may take


class DataFormatError(ValueError):
    """A problem the caller can act on: said as one line, never a traceback."""


# ---------------------------------------------------------------- reading


def _read(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_BYTES:
            raise DataFormatError(
                f"{path.name} is over {MAX_BYTES // 1024 // 1024} MB — use the data tool (SQL) for files this size"
            )
        return path.read_text(errors="replace")
    except OSError as exc:
        raise DataFormatError(f"could not read {path.name}: {exc}") from None


def _yaml_scalar(raw: str):
    raw = raw.strip()
    if raw in ("", "~", "null", "Null", "NULL"):
        return None
    if raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d*\.\d+(?:[eE][-+]?\d+)?", raw):
        return float(raw)
    if raw[:1] in ("'", '"') and raw[-1:] == raw[:1]:
        return raw[1:-1]
    if raw.startswith(("[", "{")):
        try:
            return json.loads(raw.replace("'", '"'))
        except ValueError:
            return raw
    if _looks_like_key(raw):  # an inline mapping on the line
        key, _, value = raw.partition(":")
        return {
            key.strip().strip("\"'"): _yaml_scalar(value) if value.strip() else None
        }
    return raw


def _looks_like_key(raw: str) -> bool:
    """`a: 1` opens a mapping; `hexiel`, `http://x` or a sentence with a colon does not."""
    if ":" not in raw or "://" in raw:
        return False
    key = raw.split(":", 1)[0]
    return bool(key.strip()) and " " not in key.strip()


def _yaml_strip_comment(line: str) -> str:
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _yaml_block(rows: list[tuple[int, str]], indent: int):
    """Mappings, lists, scalars and one level of nesting — the shape of real config files."""
    if rows and rows[0][1].startswith("- "):
        out: list = []
        while rows and rows[0][0] == indent and rows[0][1].startswith("- "):
            rest = rows[0][1][2:].strip()
            rows.pop(0)
            if not rest:
                out.append(_yaml_block(rows, rows[0][0]) if rows else None)
            elif ": " in rest or rest.endswith(":"):
                key, _, value = rest.partition(":")
                item = {key.strip().strip("\"'"): _yaml_scalar(value)}
                out.append(item)
            else:
                out.append(_yaml_scalar(rest))
        return out
    out_map: dict = {}
    while rows and rows[0][0] == indent:
        line = rows[0][1]
        if ": " in line or line.endswith(":"):
            key, _, value = line.partition(":")
            key = key.strip().strip("\"'")
            rows.pop(0)
            if value.strip():
                out_map[key] = _yaml_scalar(value)
            elif rows and rows[0][0] > indent:
                out_map[key] = _yaml_block(rows, rows[0][0])
            else:
                out_map[key] = None
        else:
            rows.pop(0)
    return out_map


def _yaml_load(text: str):
    """PyYAML when present; otherwise a small subset reader (mappings, lists, scalars, comments)."""
    try:
        import yaml

        return yaml.safe_load(text)
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001 - a YAML error is the user's to fix
        raise DataFormatError(f"invalid YAML: {exc}") from None

    rows: list[tuple[int, str]] = []
    for raw in text.splitlines():
        line = _yaml_strip_comment(raw).rstrip()
        if not line.strip() or line.strip() in ("---", "..."):
            continue
        rows.append((len(line) - len(line.lstrip()), line.strip()))
    if not rows:
        return None
    return _yaml_block(rows, rows[0][0])


_XML_DECL = re.compile(r"<\s*!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def safe_xml_root(text: str):
    """Parse XML that came from somewhere we do not control, refusing the constructs that make parsing dangerous.

    ElementTree expands internal entities and will happily follow an external one, so a document can read files or
    blow up memory ("billion laughs"); defusedxml exists for this but is a dependency we do not have. A feed or a
    config file needs neither DOCTYPE nor ENTITY, so both are refused outright and the caller gets a clear error.
    Returns the root element, or raises ElementTree.ParseError exactly as ElementTree.fromstring would.
    """
    if _XML_DECL.search(text):
        raise ElementTree.ParseError(
            "this XML declares a DTD or an entity, which is not accepted (it can read files or exhaust memory)"
        )
    return ElementTree.fromstring(text)  # nosec B314 - the DTD/entity check above is the mitigation


def _xml_text(node) -> str:
    return " ".join((node.text or "").split())


def _xml_element(node) -> dict:
    """One level of XML: a child with no children is its own text; repeats become a list."""
    out: dict = {}
    for kid in list(node):
        value = _xml_text(kid) if not list(kid) else _xml_element(kid)
        if kid.tag in out:
            out[kid.tag] = (
                out[kid.tag] + [value]
                if isinstance(out[kid.tag], list)
                else [out[kid.tag], value]
            )
        else:
            out[kid.tag] = value
    return out


def _xml_load(text: str):
    try:
        root = safe_xml_root(text)
    except ElementTree.ParseError as exc:
        raise DataFormatError(f"invalid XML: {exc}") from None
    return {root.tag: _xml_element(root) if list(root) else _xml_text(root)}


def _csv_load(text: str, delimiter: str | None = None):
    if delimiter is None:
        head = text.splitlines()[0] if text.splitlines() else ""
        delimiter = "\t" if head.count("\t") > head.count(",") else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    if not rows:
        return []
    fields = rows[0]
    return [
        {k: v for k, v in zip(fields, row) if k}
        for row in rows[1:]
        if any(cell.strip() for cell in row)
    ]


def parse(text: str, fmt: str):
    """Text of `fmt` to Python data. Raises DataFormatError with the parser's own complaint."""
    try:
        if fmt == "json":
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                lines = [line for line in text.splitlines() if line.strip()]
                if len(lines) < 2:
                    raise
                return [json.loads(line) for line in lines]  # JSON Lines / NDJSON
        if fmt == "yaml":
            return _yaml_load(text)
        if fmt == "toml":
            return tomllib.loads(text)
        if fmt == "xml":
            return _xml_load(text)
        if fmt == "csv":
            return _csv_load(text)
    except json.JSONDecodeError as exc:
        raise DataFormatError(f"invalid JSON: {exc}") from None
    except tomllib.TOMLDecodeError as exc:
        raise DataFormatError(f"invalid TOML: {exc}") from None
    raise DataFormatError(f"unknown format {fmt!r} — one of: {', '.join(FORMATS)}")


# ---------------------------------------------------------------- writing


def _tkey(key) -> str:
    text = str(key)
    return text if re.fullmatch(r"[A-Za-z0-9_-]+", text) else json.dumps(text)


def _tvalue(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_tvalue(v) for v in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_tkey(k)} = {_tvalue(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    return json.dumps(str(value), ensure_ascii=False)


def _toml_dump(data, prefix: str = "") -> str:
    """A TOML writer for the shapes TOML can hold: scalars, arrays, tables and arrays of tables."""
    simple, tables = {}, {}
    for key, value in (data or {}).items():
        kind = _kind(value)
        if kind == "table" or (
            kind == "list" and value and all(isinstance(v, dict) for v in value)
        ):
            tables[key] = value
        else:
            simple[key] = value
    lines = [f"{_tkey(k)} = {_tvalue(v)}" for k, v in simple.items()]
    for key, value in tables.items():
        if isinstance(value, list):
            for item in value:
                lines.append(f"\n[[{prefix}{_tkey(key)}]]")
                lines.append(_toml_dump(item, f"{prefix}{_tkey(key)}.").rstrip("\n"))
        else:
            lines.append(f"\n[{prefix}{_tkey(key)}]")
            lines.append(_toml_dump(value, f"{prefix}{_tkey(key)}.").rstrip("\n"))
    return "\n".join(part for part in lines if part != "") + "\n"


def _xname(key) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", str(key))
    return text if re.match(r"[A-Za-z_]", text) else f"_{text}"


def _xml_dump(data, tag: str = "root") -> str:
    root = ElementTree.Element(tag)

    def fill(node, value) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if str(key).startswith("#"):
                    continue
                sub = ElementTree.SubElement(node, _xname(key))
                fill(sub, child)
        elif isinstance(value, list):
            for item in value:
                sub = ElementTree.SubElement(node, "item")
                fill(sub, item)
        else:
            node.text = "" if value is None else str(value)

    if isinstance(data, dict) and len(data) == 1:
        key, value = next(iter(data.items()))
        root.tag = _xname(key)
        fill(root, value)
    else:
        fill(root, data)
    ElementTree.indent(root, space="  ")
    body = ElementTree.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + body + "\n"


def _flat(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


def _csv_dump(data) -> str:
    rows = data if isinstance(data, list) else [data]
    if not rows:
        return ""
    if all(isinstance(r, dict) for r in rows):
        fields: list[str] = []
        for row in rows:
            for key in row:
                if key not in fields:
                    fields.append(str(key))
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _flat(v) for k, v in row.items()})
        return buf.getvalue()
    if all(isinstance(r, (list, tuple)) for r in rows):
        buf = io.StringIO()
        csv.writer(buf).writerows(rows)
        return buf.getvalue()
    raise DataFormatError(
        "CSV needs a list of objects (or of rows) — this data is a single value"
    )


def dump(data, fmt: str) -> str:
    """Python data to text of `fmt`. JSON/CSV/XML are always available; writing YAML needs PyYAML."""
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
    if fmt == "yaml":
        try:
            import yaml

            return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        except ImportError:
            raise DataFormatError(
                "writing YAML needs PyYAML: pip install pyyaml (reading YAML works without it)"
            ) from None
    if fmt == "toml":
        return _toml_dump(data)
    if fmt == "xml":
        return _xml_dump(data)
    if fmt == "csv":
        return _csv_dump(data)
    raise DataFormatError(f"unknown format {fmt!r} — one of: {', '.join(FORMATS)}")


def _kind(value) -> str:
    if isinstance(value, dict):
        return "table"
    if isinstance(value, list):
        return "list"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if value is None:
        return "null"
    return "text"


def _short(value, width: int = 48) -> str:
    text = " ".join(str("" if value is None else value).split())
    return f'"{text[:width]}"' if len(text) <= width else f'"{text[:width]}…"'


def outline(data, limit: int = OUTLINE_LIMIT) -> str:
    """A compact shape card: keys, types and child counts — enough to write against without the file."""
    lines: list[str] = []

    def walk(node, path: str, depth: int) -> None:
        if len(lines) >= limit:
            return
        if isinstance(node, dict):
            for key, value in list(node.items())[:40]:
                here = f"{path}.{key}" if path else str(key)
                kind = _kind(value)
                extra = ""
                if kind == "table":
                    extra = f" ({len(value)} key(s))"
                elif kind == "list":
                    extra = f" [{len(value)} item(s)]"
                elif kind in ("text", "int", "float", "bool"):
                    extra = f" = {_short(value)}"
                lines.append(f"  {'  ' * depth}{here}: {kind}{extra}")
                if kind in ("table", "list") and depth < 3:
                    walk(
                        value[0] if isinstance(value, list) and value else value,
                        here,
                        depth + 1,
                    )
        elif isinstance(node, list):
            for i, item in enumerate(node[:5]):
                if isinstance(item, (dict, list)):
                    walk(item, f"{path}[{i}]", depth)

    lines.append(_kind(data))
    walk(data, "", 0)
    if len(lines) >= limit:
        lines.append(f"  … cut at {limit} lines")
    return "\n".join(lines)


def _flat_pairs(data, prefix: str = "") -> dict:
    """{dotted path: value} — how a diff stays readable for nested data."""
    out: dict = {}
    if isinstance(data, dict):
        for key, value in data.items():
            out |= _flat_pairs(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(data, list):
        for i, value in enumerate(data):
            out |= _flat_pairs(value, f"{prefix}[{i}]")
    else:
        out[prefix or "(root)"] = data
    return out


def diff_data(left, right) -> str:
    a, b = _flat_pairs(left), _flat_pairs(right)
    lines = []
    for key in a:
        if key not in b:
            lines.append(f"- {key}: removed ({_short(a[key])})")
        elif a[key] != b[key]:
            lines.append(f"~ {key}: {_short(a[key])} -> {_short(b[key])}")
    for key in b:
        if key not in a:
            lines.append(f"+ {key}: added ({_short(b[key])})")
    if not lines:
        return "no differences: the two files hold the same data"
    text = "\n".join(lines[:MAX_DIFF])
    return text + (
        f"\n… {len(lines) - MAX_DIFF} more change(s)" if len(lines) > MAX_DIFF else ""
    )


def _type_ok(node, want: str) -> bool:
    actual = _kind(node)
    if want == "object":
        return actual == "table"
    if want == "array":
        return actual == "list"
    if want == "string":
        return actual == "text"
    if want == "integer":
        return actual == "int"
    if want == "number":
        return actual in ("int", "float")
    if want == "boolean":
        return actual == "bool"
    if want == "null":
        return actual == "null"
    return True


def error_order(err) -> list:
    """A jsonschema error's path, as strings, so the report reads in the order of the file."""
    return [str(part) for part in err.path]


def validate(data, schema: dict) -> list[str]:
    """Schema checks: jsonschema when installed, otherwise required keys, types, enums and bounds."""
    try:
        import jsonschema

        validator = jsonschema.Draft202012Validator(schema)
        errors = sorted(validator.iter_errors(data), key=error_order)
        return [
            f"{'/'.join(str(p) for p in e.path) or '(root)'}: {e.message}"
            for e in errors[:20]
        ]
    except ImportError:
        pass

    def walk(node, rules: dict, path: str) -> list[str]:
        found: list[str] = []
        want = rules.get("type")
        if want and not _type_ok(node, want):
            return [f"{path or '(root)'}: expected {want}, found {_kind(node)}"]
        if "enum" in rules and node not in rules["enum"]:
            found.append(f"{path}: {_short(node)} is not one of {rules['enum']}")
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            if "minimum" in rules and node < rules["minimum"]:
                found.append(f"{path}: {node} is below the minimum {rules['minimum']}")
            if "maximum" in rules and node > rules["maximum"]:
                found.append(f"{path}: {node} is above the maximum {rules['maximum']}")
        if isinstance(node, str):
            if "minLength" in rules and len(node) < rules["minLength"]:
                found.append(f"{path}: shorter than {rules['minLength']} characters")
            if "maxLength" in rules and len(node) > rules["maxLength"]:
                found.append(f"{path}: longer than {rules['maxLength']} characters")
        if isinstance(node, dict):
            for key in rules.get("required", []):
                if key not in node:
                    found.append(f"{path or '(root)'}: required key '{key}' is missing")
            for key, sub in (rules.get("properties") or {}).items():
                if key in node:
                    found += walk(node[key], sub, f"{path}.{key}" if path else key)
        if isinstance(node, list) and isinstance(rules.get("items"), dict):
            for i, item in enumerate(node):
                found += walk(item, rules["items"], f"{path}[{i}]")
        return found

    return walk(data, schema, "")[:20]


# ---------------------------------------------------------------- the tool


def _fmt_of(path: Path, asked: str | None) -> str:
    if asked:
        fmt = str(asked).lower().lstrip(".")
        if fmt not in FORMATS:
            raise DataFormatError(f"format must be one of: {', '.join(FORMATS)}")
        return fmt
    fmt = EXT_FORMAT.get(path.suffix.lower())
    if fmt is None:
        raise DataFormatError(
            f"cannot tell the format of {path.name} — pass format= ({', '.join(FORMATS)})"
        )
    return fmt


def _load(args: dict, ctx) -> tuple[object, str, Path | None]:
    """(data, format, path) from `path` (a file) or from inline `text` plus `format`."""
    if args.get("text") and not args.get("path"):
        fmt = _fmt_of(
            Path(f"inline.{args.get('format') or 'json'}"), args.get("format")
        )
        return parse(str(args["text"]), fmt), fmt, None
    if not args.get("path"):
        raise DataFormatError(
            "give path= (a file) or text= (the data inline) with format="
        )
    path = _resolve_path(str(args["path"]), ctx)
    if not path.is_file():
        raise DataFormatError(f"no such file: {path}")
    fmt = _fmt_of(path, args.get("format"))
    return parse(_read(path), fmt), fmt, path


def _convert(args: dict, ctx) -> ToolResult:
    data, src_fmt, _path = _load(args, ctx)
    to = str(args.get("to") or "").lower().lstrip(".")
    if not to:
        raise DataFormatError(f"give to= ({', '.join(FORMATS)})")
    text = dump(data, to)
    rows = len(data) if isinstance(data, list) else 1
    if args.get("out"):
        out = _resolve_path(str(args["out"]), ctx)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf8")
        return text_result(f"{src_fmt} to {to}: {rows} top-level item(s) -> {out}")
    return text_result(
        text[:20_000] + ("\n… (truncated)" if len(text) > 20_000 else "")
    )


def _read_op(args: dict, ctx) -> ToolResult:
    data, fmt, path = _load(args, ctx)
    name = path.name if path else f"inline {fmt}"
    if args.get("pretty"):
        text = dump(data, fmt)
        return text_result(
            text[:20_000] + ("\n… (truncated)" if len(text) > 20_000 else "")
        )
    return text_result(f"{name} ({fmt})\n{outline(data)}")


def _format(args: dict, ctx) -> ToolResult:
    if not args.get("path"):
        raise DataFormatError(
            "format= needs a file path (use convert to change the format)"
        )
    path = _resolve_path(str(args["path"]), ctx)
    if not path.is_file():
        raise DataFormatError(f"no such file: {path}")
    fmt = _fmt_of(path, args.get("format"))
    text = dump(parse(_read(path), fmt), fmt)
    out = _resolve_path(str(args["out"]), ctx) if args.get("out") else path
    if out == path and not args.get("apply"):
        head = text.splitlines()[:6]
        return text_result(
            "preview (apply=true writes it):\n"
            + "\n".join(head)
            + f"\n… {max(0, len(text.splitlines()) - 6)} more line(s)"
        )
    out.write_text(text, encoding="utf8")
    return text_result(f"formatted {out} as {fmt} ({len(text.splitlines())} line(s))")


def _validate(args: dict, ctx) -> ToolResult:
    schema = args.get("schema")
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except json.JSONDecodeError:
            candidate = _resolve_path(schema, ctx)
            if not candidate.is_file():
                return text_result(
                    "error: schema must be JSON text or a path to a .json file", True
                )
            try:
                schema = json.loads(_read(candidate))
            except json.JSONDecodeError as exc:
                return text_result(f"error: {candidate.name} is not JSON: {exc}", True)
    if not isinstance(schema, dict):
        return text_result(
            "error: give schema= (a JSON Schema, as JSON text or a file)", True
        )
    data, _fmt, _path = _load(args, ctx)
    errors = validate(data, schema)
    if not errors:
        return text_result("valid: the data satisfies the schema")
    return text_result("invalid:\n" + "\n".join(f"  - {e}" for e in errors), True)


def _diff(args: dict, ctx) -> ToolResult:
    if not args.get("path") or not args.get("other"):
        return text_result("error: diff needs path= and other= (two data files)", True)
    left_path = _resolve_path(str(args["path"]), ctx)
    right_path = _resolve_path(str(args["other"]), ctx)
    for p in (left_path, right_path):
        if not p.is_file():
            return text_result(f"error: no such file: {p}", True)
    left = parse(_read(left_path), _fmt_of(left_path, args.get("format")))
    right = parse(_read(right_path), _fmt_of(right_path, args.get("format")))
    return text_result(
        f"diff {left_path.name} -> {right_path.name}\n" + diff_data(left, right)
    )


OPS = {
    "convert": _convert,
    "read": _read_op,
    "format": _format,
    "validate": _validate,
    "diff": _diff,
}


def converter(args: dict, ctx) -> ToolResult:
    op = str(args.get("op") or "read").lower()
    fn = OPS.get(op)
    if fn is None:
        return text_result(f"error: op must be one of {', '.join(OPS)}", True)
    try:
        return fn(args, ctx)
    except DataFormatError as exc:
        return text_result(f"error: {exc}", True)
    except (OSError, ValueError, TypeError) as exc:
        return text_result(f"error: {type(exc).__name__}: {exc}", True)


DESCRIPTION = (
    "Convert, read, validate, pretty-print and diff structured data — JSON (and JSON Lines), YAML, "
    "TOML, XML and CSV — with no extra package needed. op=read shows a compact shape card (keys, "
    "types, child counts) or pretty=true for the parsed text; op=convert needs to= (json|yaml|toml|"
    "xml|csv) and writes `out` (or answers inline); op=format normalises a file in place (preview "
    "first, apply=true writes); op=validate checks the data against a JSON Schema (jsonschema when "
    "installed, built-in checks otherwise) given as schema= JSON text or a file; op=diff compares two "
    "files by their parsed data and lists the added, removed and changed paths. Reading YAML works "
    "with a built-in subset reader; writing YAML needs PyYAML — the error says so."
)


def tool_def() -> ToolDef:
    def o(**props) -> dict:
        return {"type": "object", "properties": props}

    return ToolDef(
        "dataconv",
        DESCRIPTION,
        o(
            op={"type": "string", "enum": list(OPS)},
            path={"type": "string", "description": "the data file"},
            other={"type": "string", "description": "diff: the second file"},
            text={
                "type": "string",
                "description": "the data inline instead of a file (with format=)",
            },
            format={
                "type": "string",
                "enum": list(FORMATS),
                "description": "the input's format",
            },
            to={
                "type": "string",
                "enum": list(FORMATS),
                "description": "convert: the output format",
            },
            out={
                "type": "string",
                "description": "where to write it (default: the answer)",
            },
            schema={
                "type": "string",
                "description": "validate: a JSON Schema, as text or a file path",
            },
            pretty={
                "type": "boolean",
                "description": "read: the whole parsed data, not the shape card",
            },
            apply={"type": "boolean", "description": "format: true writes the file"},
        ),
        run=converter,
    )
