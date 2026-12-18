"""Data tools for analysts and researchers — the model asks, Python does the work.

  data        schema cards + SQL over CSV/TSV/Excel/Parquet/JSON files (DuckDB)
  data_export save a query result as CSV / XLSX / JSON / Parquet
  db_query    read a local SQLite database (tables + SELECT), read-only
  db_execute  create tables / insert / update a local SQLite database
  sheet_read  read cells/ranges of an .xlsx workbook
  sheet_write write cells / append rows / add sheets, keeping formatting
  chart       interactive HTML chart (Vega-Lite) from a query or rows
  sql         SELECT on a Postgres/MySQL database by DSN, read-only by default, tables/schema/explain
  dataconv    JSON/YAML/TOML/XML/CSV: convert, validate, pretty-print, diff (no extra package needed)

The file tools (data, data_export, chart) and db_query/db_execute stay DuckDB and SQLite; `sql` is
the server-database tool and reaches out only when the model passes a DSN.

Token economy: the model never receives raw files. It gets a ~300-token schema
card per table (DuckDB SUMMARIZE + a few sample rows), writes SQL, and only the
aggregated result (≤ 50 rows) comes back."""

import csv
import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .tools import ToolDef, ToolResult, _resolve_path, text_result

MAX_ROWS = 50
DB_TIMEOUT = (
    10  # seconds to reach a server database before the model gets an error to act on
)
EXPLAIN_ROWS = 60  # plan lines shown for action=explain: a plan that needs more is unreadable anyway
MAX_TABLES = (
    20  # tables described by one action=schema call, so the card stays affordable
)
TABLE_EXTS = {
    ".csv": "csv",
    ".tsv": "csv",
    ".txt": "csv",
    ".parquet": "parquet",
    ".json": "json",
    ".jsonl": "json",
    ".ndjson": "json",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
}
SQLITE_EXTS = {
    ".db",
    ".sqlite",
    ".sqlite3",
}  # names db_query treats as SQLite, and `sql` reads as SQLite


def _duckdb():
    try:
        import duckdb

        return duckdb
    except ImportError as exc:
        raise RuntimeError("the data tools need duckdb: pip install duckdb") from exc


def _ident(name: str) -> str:
    name = re.sub(r"\W+", "_", name).strip("_").lower() or "t"
    return f"t_{name}" if name[0].isdigit() else name


def _xlsx_to_csvs(path: Path, ctx) -> list[tuple[str, Path]]:
    """Each worksheet → cached CSV (pure-Python openpyxl; no network-installed extensions)."""
    import openpyxl

    cache = Path(ctx.cwd) / ".hexiel" / "datacache"
    cache.mkdir(parents=True, exist_ok=True)
    stamp = f"{path.stat().st_mtime_ns}"
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        target = cache / f"{_ident(path.stem)}__{_ident(ws.title)}__{stamp}.csv"
        if not target.exists():
            with target.open("w", newline="") as fh:
                writer = csv.writer(fh)
                for row in ws.iter_rows(values_only=True):
                    if any(v is not None for v in row):
                        writer.writerow(["" if v is None else v for v in row])
        name = (
            _ident(path.stem)
            if len(wb.worksheets) == 1
            else f"{_ident(path.stem)}_{_ident(ws.title)}"
        )
        out.append((name, target))
    wb.close()
    return out


def _connect(files: list[str], ctx):
    """DuckDB connection with one view per file (or per sheet); returns (con, [view names])."""
    duckdb = _duckdb()
    con = duckdb.connect()
    names = []
    for raw in files:
        path = _resolve_path(raw, ctx)
        kind = TABLE_EXTS.get(path.suffix.lower())
        if not path.is_file():
            raise FileNotFoundError(f"{raw}: file not found")
        if kind is None:
            raise ValueError(f"{raw}: unsupported type (csv, tsv, xlsx, parquet, json)")
        sources = (
            _xlsx_to_csvs(path, ctx) if kind == "xlsx" else [(_ident(path.stem), path)]
        )
        for name, src in sources:
            reader = {
                "csv": "read_csv_auto",
                "parquet": "read_parquet",
                "json": "read_json_auto",
                "xlsx": "read_csv_auto",
            }[kind]
            con.execute(
                f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM {reader}('{src.as_posix()}')"  # nosec B608
            )
            names.append(name)
    return con, names


def _table(cols: list[str], rows: list, total: int | None = None) -> str:
    def cell(v):
        s = (
            "NULL" if v is None else str(v)
        )  # "" made a column of NULLs look like blank lines
        return (s[:60] + "…") if len(s) > 60 else s

    lines = [" | ".join(cols), " | ".join("---" for _ in cols)]
    lines += [" | ".join(cell(v) for v in r) for r in rows]
    if total is not None and total > len(rows):
        lines.append(
            f"… {total - len(rows)} more row(s) — aggregate or LIMIT to see what matters"
        )
    return "\n".join(lines)


def _schema_card(con, name: str) -> str:
    total = con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]  # nosec B608
    summary = con.execute(f"SUMMARIZE {name}").fetchall()
    cols = [d[0] for d in con.execute(f"SUMMARIZE {name}").description]
    idx = {c: i for i, c in enumerate(cols)}
    lines = [f"table {name}: {total:,} rows, {len(summary)} columns"]
    for r in summary:
        bits = [f"{r[idx['column_type']]}"]
        if r[idx["null_percentage"]] not in (None, 0, "0.0%", "0.00%"):
            bits.append(f"nulls {r[idx['null_percentage']]}")
        bits.append(f"~{r[idx['approx_unique']]} distinct")
        lo, hi = r[idx["min"]], r[idx["max"]]
        if lo is not None:
            bits.append(f"range {str(lo)[:24]} … {str(hi)[:24]}")
        lines.append(f"  - {r[idx['column_name']]}: " + ", ".join(bits))
    sample = con.execute(f"SELECT * FROM {name} LIMIT 5")  # nosec B608
    lines.append(
        "sample rows:\n" + _table([d[0] for d in sample.description], sample.fetchall())
    )
    return "\n".join(lines)


# ---------------------------------------------------------------- data / export


def _data(args: dict, ctx) -> ToolResult:
    files = args.get("files") or ([args["file"]] if args.get("file") else [])
    if isinstance(files, str):
        files = [files]
    try:
        con, names = _connect(files, ctx)
        if args.get("action", "query") == "schema" or not args.get("sql"):
            if not names:
                return text_result("error: give `files` to describe", True)
            return text_result("\n\n".join(_schema_card(con, n) for n in names))
        sql = args["sql"].strip().rstrip(";")
        cur = con.execute(f"SELECT * FROM ({sql}) LIMIT {MAX_ROWS + 1}")  # nosec B608
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        total = len(rows)
        if total > MAX_ROWS:
            total = con.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0]  # nosec B608
            rows = rows[:MAX_ROWS]
        return text_result(_table(cols, rows, total) if rows else "(no rows)")
    except Exception as exc:  # noqa: BLE001 - SQL/file errors go back to the model to fix
        views = (
            f" (tables: {', '.join(names)})" if "names" in locals() and names else ""
        )
        return text_result(f"error: {exc}{views}", True)


def _data_export(args: dict, ctx) -> ToolResult:
    out = _resolve_path(args.get("out", ""), ctx)
    files = args.get("files") or []
    if isinstance(files, str):
        files = [files]
    try:
        con, _ = _connect(files, ctx)
        sql = args["sql"].strip().rstrip(";")
        out.parent.mkdir(parents=True, exist_ok=True)
        suffix = out.suffix.lower()
        if suffix in (".csv", ".parquet", ".json"):
            fmt = {
                ".csv": "(HEADER, DELIMITER ',')",
                ".parquet": "(FORMAT PARQUET)",
                ".json": "(FORMAT JSON)",
            }[suffix]
            con.execute(f"COPY ({sql}) TO '{out.as_posix()}' {fmt}")
        elif suffix == ".xlsx":
            import openpyxl

            cur = con.execute(sql)
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append([d[0] for d in cur.description])
            for row in cur.fetchall():
                ws.append(list(row))
            wb.save(out)
        else:
            return text_result(
                "error: out must end in .csv, .xlsx, .json or .parquet", True
            )
        n = con.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0]  # nosec B608
        return text_result(f"saved {n:,} row(s) to {out}")
    except Exception as exc:  # noqa: BLE001
        return text_result(f"error: {exc}", True)


# ---------------------------------------------------------------- SQLite


def _db_path(args, ctx) -> Path:
    return _resolve_path(args.get("path") or ".hexiel/data.db", ctx)


def _db_query(args: dict, ctx) -> ToolResult:
    path = _db_path(args, ctx)
    if not path.exists():
        return text_result(
            f"no database at {path} yet — create tables with db_execute", True
        )
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        sql = (args.get("sql") or "").strip()
        if not sql or args.get("action") == "tables":
            parts = []
            for name, ddl in con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ):
                n = con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]  # nosec B608
                parts.append(f"{ddl};  -- {n:,} row(s)")
            return text_result("\n".join(parts) or "(no tables yet)")
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(MAX_ROWS + 1)
        more = len(rows) > MAX_ROWS
        return text_result(
            _table(cols, rows[:MAX_ROWS], MAX_ROWS + 1 if more else None)
            if cols
            else "ok"
        )
    except sqlite3.Error as exc:
        return text_result(
            f"error: {exc} (this tool is read-only; use db_execute to change data)",
            True,
        )


def _db_execute(args: dict, ctx) -> ToolResult:
    path = _db_path(args, ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        con = sqlite3.connect(path)
        rows = args.get("rows")
        if rows and args.get("sql"):  # parameterised bulk insert
            con.executemany(args["sql"], rows)
            changed = con.total_changes
        else:
            con.executescript(args.get("sql", ""))
            changed = con.total_changes
        con.commit()
        return text_result(f"ok — {changed} row(s) changed in {path}")
    except sqlite3.Error as exc:
        return text_result(f"error: {exc}", True)


# ---------------------------------------------------------------- spreadsheets


def _sheet_read(args: dict, ctx) -> ToolResult:
    import openpyxl
    from openpyxl.utils.exceptions import InvalidFileException

    path = _resolve_path(args["path"], ctx)
    try:
        wb = openpyxl.load_workbook(path, data_only=not args.get("formulas"))
    except InvalidFileException as exc:
        # A .docx/.pdf/.csv handed to a spreadsheet tool: openpyxl says which formats it does take.
        # Returned, never raised — an exception here aborted the turn (ticket 089303390aef).
        return text_result(
            f"error: {path.name} is not a spreadsheet openpyxl can open ({exc}) — for a CSV use "
            f"the data tools, and for a Word document or PDF use the docs tools",
            True,
        )
    except (OSError, ValueError, KeyError) as exc:
        return text_result(f"error: {exc}", True)
    if not args.get("sheet") and not args.get("range"):
        info = [
            f"{ws.title}: {ws.max_row} rows × {ws.max_column} cols (used range {ws.dimensions})"
            for ws in wb.worksheets
        ]
        return text_result("sheets:\n" + "\n".join(info))
    ws = wb[args["sheet"]] if args.get("sheet") else wb.active
    rng = args.get("range") or ws.dimensions
    cells = ws[rng]
    if not isinstance(cells, tuple):
        cells = ((cells,),)
    elif cells and not isinstance(cells[0], tuple):
        cells = (cells,)
    rows = [[c.value for c in row] for row in cells][:200]
    header = [f"{c.column_letter}" for c in cells[0]] if cells else []
    return text_result(f"{ws.title}!{rng}\n" + _table(header, rows))


def _sheet_write(args: dict, ctx) -> ToolResult:
    import openpyxl
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string
    from openpyxl.utils.exceptions import InvalidFileException

    path = _resolve_path(args["path"], ctx)
    try:
        wb = openpyxl.load_workbook(path) if path.exists() else openpyxl.Workbook()
        name = args.get("sheet")
        if name and name not in wb.sheetnames:
            ws = wb.create_sheet(name)
        else:
            ws = wb[name] if name else wb.active
        values = args.get("values") or []
        if args.get("action") == "append":
            for row in values:
                ws.append(row if isinstance(row, list) else [row])
            where = f"appended {len(values)} row(s)"
        else:
            col_letter, row0 = coordinate_from_string(args.get("start", "A1"))
            col0 = column_index_from_string(col_letter)
            for i, row in enumerate(values):
                for j, v in enumerate(row if isinstance(row, list) else [row]):
                    ws.cell(
                        row=row0 + i, column=col0 + j, value=v
                    )  # keeps existing formatting
            where = f"wrote {sum(len(r) if isinstance(r, list) else 1 for r in values)} cell(s) at {args.get('start', 'A1')}"
        path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(path)
        return text_result(f"{where} in {path} [{ws.title}]")
    except InvalidFileException as exc:
        return text_result(
            f"error: {path.name} is not a spreadsheet openpyxl can open ({exc}) — for a CSV use "
            f"the data tools, and for a Word document or PDF use the docs tools",
            True,
        )
    except (OSError, ValueError, KeyError) as exc:
        return text_result(f"error: {exc}", True)


# ---------------------------------------------------------------- charts


def _chart(args: dict, ctx) -> ToolResult:
    rows, cols = args.get("rows"), args.get("columns")
    if args.get("sql"):
        files = args.get("files") or []
        try:
            con, _ = _connect([files] if isinstance(files, str) else files, ctx)
            cur = con.execute(args["sql"])
            cols = [d[0] for d in cur.description]
            rows = cur.fetchmany(5000)
        except Exception as exc:  # noqa: BLE001
            return text_result(f"error: {exc}", True)
    if not rows or not cols:
        return text_result("error: give sql (+ files) or rows + columns", True)
    values = [
        {
            c: (v if isinstance(v, (int, float, str)) or v is None else str(v))
            for c, v in zip(cols, r)
        }
        for r in rows
    ]
    x, y = args.get("x") or cols[0], args.get("y") or cols[-1]
    kind = args.get("type", "bar")
    mark = {
        "bar": "bar",
        "line": "line",
        "scatter": "point",
        "area": "area",
        "pie": "arc",
    }.get(kind, "bar")

    def is_num(c):
        return all(
            isinstance(v.get(c), (int, float)) or v.get(c) is None for v in values[:200]
        )

    if mark == "arc":
        encoding = {
            "theta": {"field": y, "type": "quantitative"},
            "color": {"field": x, "type": "nominal"},
        }
    else:
        encoding = {
            "x": {
                "field": x,
                "type": "quantitative"
                if is_num(x) and mark in ("point",)
                else (
                    "temporal"
                    if re.search(r"date|time|month|year|day", x, re.I)
                    else "nominal"
                ),
                "sort": None,
            },
            "y": {"field": y, "type": "quantitative"},
        }
        if args.get("color"):
            encoding["color"] = {"field": args["color"], "type": "nominal"}
    spec = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": args.get("title", ""),
        "width": "container",
        "height": 420,
        "data": {"values": values},
        "mark": {"type": mark, "tooltip": True},
        "encoding": encoding,
    }
    out = _resolve_path(
        args.get("out") or f"charts/{_ident(args.get('title') or 'chart')}.html", ctx
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    title = (args.get("title") or "chart").replace("<", "&lt;")
    out.write_text(f"""<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<script src="https://cdn.jsdelivr.net/npm/vega@5"></script>
<script src="https://cdn.jsdelivr.net/npm/vega-lite@5"></script>
<script src="https://cdn.jsdelivr.net/npm/vega-embed@6"></script>
<style>body{{font-family:system-ui,sans-serif;margin:24px}}#c{{width:100%}}</style></head>
<body><div id="c"></div><script>vegaEmbed('#c', {json.dumps(spec)});</script></body></html>""")
    return text_result(
        f"chart saved to {out} ({len(values)} point(s)) — open it in a browser"
    )


# ---------------------------------------------------------------- registry


def _o(**props) -> dict:
    return {"type": "object", "properties": props}


S, A = {"type": "string"}, {"type": "array"}


def _dataconv_tool():
    from .dataformats import tool_def

    return tool_def()


def data_tools() -> list[ToolDef]:
    return [
        ToolDef(
            "data",
            "Analyse CSV/TSV/Excel/Parquet/JSON files with SQL (DuckDB). action=schema "
            "returns a compact schema card per file (columns, types, ranges, sample rows) — call "
            "it first instead of reading the file. action=query runs `sql`; each file is a table "
            "named after it (sales.csv → sales; workbook sheets → book_sheet). Returns ≤50 rows: "
            "aggregate in SQL rather than pulling raw rows.",
            _o(
                action={"type": "string", "enum": ["schema", "query"]},
                files={"type": "array", "items": S},
                sql=S,
            ),
            readonly=True,
            run=_data,
        ),
        ToolDef(
            "data_export",
            "Save a SQL query result over data files as .csv, .xlsx, .json or "
            ".parquet (e.g. a cleaned or summarised table for the user).",
            _o(files={"type": "array", "items": S}, sql=S, out=S),
            run=_data_export,
        ),
        ToolDef(
            "db_query",
            "Read a local SQLite database (default .hexiel/data.db): action=tables "
            "lists tables with row counts, or run a SELECT in `sql`. Read-only.",
            _o(path=S, action={"type": "string", "enum": ["tables", "query"]}, sql=S),
            readonly=True,
            run=_db_query,
        ),
        ToolDef(
            "sql",
            "SELECT on a Postgres or MySQL database through a DSN (e.g. "
            "a postgresql:// or mysql:// DSN (user and password belong in the URL itself), or a local "
            ".duckdb/.db file. action=tables lists the tables, action=schema returns a compact "
            "schema card (call it before writing SQL), action=explain shows the query plan. "
            "Read-only by default — nothing is committed; read_only=false allows writes and asks "
            "the user first. Results come back as ≤50 rows, so aggregate in SQL. The server driver "
            'is an optional extra: pip install "hexiel[postgres]" or "hexiel[mysql]".',
            _o(
                dsn=S,
                action={
                    "type": "string",
                    "enum": ["query", "tables", "schema", "explain"],
                },
                sql=S,
                tables={"type": "array", "items": S},
                read_only={
                    "type": "boolean",
                    "description": "false = allow writes (asks the user first)",
                },
            ),
            readonly=True,
            costly=_sql_asks_before_writing,
            run=_sql,
        ),
        ToolDef(
            "db_execute",
            "Change a local SQLite database (default .hexiel/data.db): CREATE "
            "TABLE, INSERT, UPDATE, DELETE. For many rows pass a parameterised `sql` "
            "(INSERT … VALUES (?, ?)) plus `rows`.",
            _o(path=S, sql=S, rows={"type": "array", "items": A}),
            run=_db_execute,
        ),
        ToolDef(
            "sheet_read",
            "Read an Excel workbook: no sheet/range lists sheets and sizes; "
            "otherwise returns the cells of `range` (e.g. A1:F20) on `sheet`.",
            _o(path=S, sheet=S, range=S, formulas={"type": "boolean"}),
            readonly=True,
            run=_sheet_read,
        ),
        ToolDef(
            "sheet_write",
            "Write to an Excel workbook, keeping existing formatting: action=write "
            "puts a 2-D `values` array at `start` (e.g. B2); action=append adds rows at the "
            "end; a new `sheet` name creates the sheet. Creates the file if missing.",
            _o(
                path=S,
                sheet=S,
                action={"type": "string", "enum": ["write", "append"]},
                start=S,
                values={"type": "array", "items": A},
            ),
            run=_sheet_write,
        ),
        ToolDef(
            "chart",
            "Make an interactive chart (HTML, opens in any browser) from a SQL query "
            "over data files, or from rows+columns. type: bar | line | scatter | area | pie.",
            _o(
                title=S,
                type=S,
                files={"type": "array", "items": S},
                sql=S,
                rows={"type": "array", "items": A},
                columns={"type": "array", "items": S},
                x=S,
                y=S,
                color=S,
                out=S,
            ),
            run=_chart,
        ),
        _dataconv_tool(),
        ToolDef(
            "notebook",
            "Work with a Jupyter .ipynb notebook. action=cells lists every cell with its index, "
            "type and first lines; replace/insert/delete edit cells by index (replace writes "
            "`source`, insert adds after `index`, -1 = at the end; new cells default to type `code`, "
            "use markdown for prose) — outputs are kept except on the replaced cell, clear them with "
            "clear_output. action=run executes the notebook (in place, or to `out`) and reports each "
            "cell's output, with papermill-style `parameters` injected into the cell tagged "
            "'parameters'; action=convert writes html/pdf/markdown/script next to it (to=). Running "
            'and converting need the notebook extra: pip install "hexiel[notebook]" — the error says so.',
            _o(
                action={
                    "type": "string",
                    "enum": [
                        "cells",
                        "replace",
                        "insert",
                        "delete",
                        "clear_output",
                        "run",
                        "convert",
                    ],
                },
                path=S,
                index={"type": "integer"},
                source=S,
                kind={"type": "string", "enum": ["code", "markdown", "raw"]},
                parameters={
                    "type": "object",
                    "description": "run: values for the tagged parameters cell",
                },
                timeout={
                    "type": "integer",
                    "description": "run: seconds per cell (default 600)",
                },
                kernel={
                    "type": "string",
                    "description": "run: the kernel name, e.g. python3",
                },
                to={
                    "type": "string",
                    "description": "convert: html | pdf | markdown | script",
                },
                out=S,
            ),
            run=_notebook,
        ),
    ]


# ---------------------------------------------------------------- notebook (.ipynb)

_NOTEBOOK_CAP = 120  # cells shown in action=cells before the list is cut


def _nb_source(cell: dict) -> str:
    src = cell.get("source", "")
    return "".join(src) if isinstance(src, list) else str(src)


def _read_notebook(path: Path) -> dict:
    try:
        nb = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"could not read {path.name}: {exc}")
    if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
        raise RuntimeError(f"{path.name} is not a Jupyter notebook (no cells)")
    return nb


def _notebook(args, ctx) -> ToolResult:
    action = args.get("action", "cells")
    if action in ("run", "convert"):
        try:
            return (
                _notebook_run(args, ctx)
                if action == "run"
                else _notebook_convert(args, ctx)
            )
        except (
            RuntimeError
        ) as exc:  # a missing optional package, or an unreadable notebook
            return text_result(f"error: {exc}", True)
    path = _resolve_path(str(args.get("path", "")), ctx)
    index = int(args.get("index", 0) or 0)
    if action == "cells":
        try:
            nb = _read_notebook(path)
        except RuntimeError as exc:
            return text_result(f"error: {exc}", True)
        ctx.note_file(str(path))  # read-before-edit tracking, as for the file tools
        rows = []
        for i, cell in enumerate(nb["cells"]):
            first = _nb_source(cell).strip().splitlines()
            head = first[0][:90] if first else "(empty)"
            suffix = " · output" if cell.get("outputs") else ""
            rows.append(f"[{i}] {cell.get('cell_type', '?')}{suffix}: {head}")
            if i >= _NOTEBOOK_CAP:
                rows.append(f"…[{len(nb['cells']) - _NOTEBOOK_CAP - 1} more cells]")
                break
        return text_result(f"{path.name}: {len(nb['cells'])} cells\n" + "\n".join(rows))
    # everything below rewrites the file: stale-guard + read-before-write as for the file tools
    stale = ctx.stale_refusal(str(path))
    if stale:
        return stale
    try:
        nb = _read_notebook(path)
    except RuntimeError as exc:
        return text_result(f"error: {exc}", True)
    cells = nb["cells"]
    if action in ("replace", "delete", "clear_output") and not 0 <= index < len(cells):
        return text_result(
            f"error: cell index {index} is out of range (0…{len(cells) - 1})", True
        )
    source = args.get("source")
    if action in ("replace", "insert") and (
        not isinstance(source, str) or not source.strip()
    ):
        return text_result(
            "error: source (the cell's text) is required for replace/insert", True
        )
    if action == "replace":
        cells[index] = {
            **cells[index],
            "cell_type": args.get("kind", cells[index]["cell_type"]),
            "source": source.splitlines(keepends=True),
            "outputs": [],
            "execution_count": None,
        }
        msg = f"replaced cell [{index}] ({cells[index]['cell_type']}); prior outputs cleared"
    elif action == "insert":
        kind = args.get("kind", "code")
        after = index if index >= 0 else len(cells) - 1
        new_cell = {
            "cell_type": kind,
            "metadata": {},
            "source": source.splitlines(keepends=True),
        }
        if kind == "code":
            new_cell.update(outputs=[], execution_count=None)
        cells.insert(after + 1, new_cell)
        msg = f"inserted {kind} cell [{after + 1}]"
    elif action == "delete":
        gone = cells.pop(index)
        msg = f"deleted cell [{index}] ({gone.get('cell_type', '?')})"
    elif action == "clear_output":
        cells[index].setdefault("outputs", [])
        del cells[index]["outputs"][:]
        cells[index]["execution_count"] = None
        msg = f"cleared outputs of cell [{index}]"
    else:
        return text_result("error: unknown action", True)
    err = _write_notebook(path, nb)
    if not err:
        ctx.note_file(str(path))  # the write is now what we last saw
    return err or text_result(msg)


def _write_notebook(path: Path, nb: dict) -> ToolResult | None:
    """Persist a mutation; an error tool-result (rare, e.g. disk full) is returned instead of the ok text."""
    try:
        path.write_text(json.dumps(nb, indent=1, ensure_ascii=False) + "\n")
    except (OSError, TypeError) as exc:
        return text_result(f"error: could not save {path.name}: {exc}", True)
    return None


# ---------------------------------------------------------------- server SQL: Postgres / MySQL
# `sql` reaches a server database through a DSN, which is also the switch that picks the adapter:
# postgresql:// → psycopg (or psycopg2), mysql:// → pymysql, SQLite → sqlite3, a file/duckdb: → DuckDB.
# Every driver is imported lazily, so Postgres/MySQL stay optional extras (`pip install 'hexiel[postgres]'`)
# and a machine without them still gets the whole data group.

# DSN scheme (lower-cased, after '+' folded to '-') → dialect. `+driver` suffixes (SQLAlchemy style) are
# accepted so a DSN copied from an app's settings works; the first driver we can import is used.
DBAPI_ROWS = 5_000  # rows a server cursor may hold: the cache keeps this much, the tool shows ≤ 50
DIALECT_SCHEMES = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
}
READ_ONLY_HEADS = (
    "select",
    "with",
    "show",
    "explain",
    "describe",
    "desc",
    "values",
    "table",
)
SQL_ACTIONS = ("query", "tables", "schema", "explain")
PLAN_HEADS = ("EXPLAIN", "EXPLAIN ANALYZE")
DSN_EXAMPLE = "postgresql://user:pass@host:5432/db"  # pragma: allowlist secret - a made-up example, not a credential


def _scheme(dsn: str) -> str:
    """The scheme a DSN asks for, before any driver: 'postgresql+psycopg://…' → 'postgresql'.
    Only a real scheme counts: ':memory:', a bare path and 'C:/x.db' are not one (unless prefixed
    with `duckdb:`, which names that engine explicitly)."""
    text = (dsn or "").strip()
    if text.lower().startswith("duckdb:"):
        return "duckdb"
    if "://" not in text:
        return ""
    return text.split("://", 1)[0].strip().lower().split("+", 1)[0]


def _dialect(dsn: str) -> str:
    """The dialect a DSN asks for, importing nothing — also the access check's cheap path."""
    return DIALECT_SCHEMES.get(_scheme(dsn), "")


def _driver_names(dialect: str) -> tuple:
    if dialect == "postgres":
        return ("psycopg", "psycopg2")
    return ("pymysql",) if dialect == "mysql" else ()


def _import_driver(dialect: str):
    """The installed DB-API driver for a dialect, or a RuntimeError naming the extra to install."""
    for name in _driver_names(dialect):
        try:
            return __import__(name)
        except ImportError:
            continue
    extra = {"postgres": "postgres", "mysql": "mysql"}.get(dialect)
    if extra is None:
        raise _unsupported(dialect)
    raise RuntimeError(
        f'the {dialect} driver is not installed — pip install "hexiel[{extra}]"'
    )


def _unsupported(scheme: str) -> RuntimeError:
    return RuntimeError(
        f"unsupported database DSN: {scheme or '(empty)'} — use {DSN_EXAMPLE} or "
        "mysql://HOST/db; for a file or SQLite use the data / db_query tools"
    )


def _dbapi_connection(dsn: str):
    """A DB-API connection: psycopg/psycopg2 for Postgres, PyMySQL (from the DSN's parts) for MySQL."""
    dialect = _dialect(dsn)
    driver = _import_driver(dialect)
    if dialect == "postgres":
        return driver.connect(dsn)
    url = urlsplit(dsn)  # pymysql takes the pieces, not the URL
    return driver.connect(
        host=url.hostname or "localhost",
        port=url.port or 3306,
        user=unquote(url.username or ""),
        password=unquote(url.password or ""),
        database=(url.path or "").lstrip("/"),
        connect_timeout=DB_TIMEOUT,
    )


class _DbapiCursor:
    """Base for the server cursors: a DB-API cursor behind DuckDB's shape, with a hard row cap.
    `_rows` memoises what the server sent, so calling fetchall() twice (the card reads the columns,
    then the rows) does not consume the cursor twice."""

    def __init__(self, cur, rev=False):
        self._cur = cur
        self._rev = rev  # EXPLAIN's detail column comes first for a sub-SELECT
        self._rows = None
        self.description = [(d[0],) for d in (cur.description or [])]

    def _drain(self, n):
        if self._rows is None:
            self._rows = []
            more = self._cur.fetchmany(DBAPI_ROWS)
            while more:
                self._rows += more
                more = (
                    self._cur.fetchmany(DBAPI_ROWS)
                    if len(self._rows) < DBAPI_ROWS
                    else []
                )
        rows = [tuple(r) for r in self._rows[:n]]
        return [tuple(reversed(r)) if self._rev else r for r in rows]

    def fetchone(self):
        rows = self.fetchall()
        return rows[0] if rows else None

    def fetchall(self):
        return self._drain(DBAPI_ROWS)

    def fetchmany(self, n):
        return self._drain(min(n, DBAPI_ROWS))

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _Cursor(_DbapiCursor):
    """A query cursor: every row the server sent, capped."""

    def fetchall(self):
        return self._drain(DBAPI_ROWS)


class _PlanCursor(_DbapiCursor):
    """Postgres/MySQL EXPLAIN returns (id, parent, detail) rows, not plan lines: one line each.
    The plan runs through fetchone() in _table(), so both readers go through _lines()."""

    def _lines(self):
        rows = self._drain(EXPLAIN_ROWS)
        if rows and len(rows[0]) == 3 and isinstance(rows[0][2], str):
            rows = [
                (r[2],) for r in rows if len(r) == 3
            ]  # (id, parent, detail) → detail
        return [(r[0] if len(r) == 1 else " | ".join(str(c) for c in r),) for r in rows]

    def fetchall(self):
        rows = self._lines()
        self.description = [("plan",)]
        return rows

    def fetchone(self):
        rows = self._lines()
        self.description = [("plan",)]
        return rows[0] if rows else None


class _Conn:
    """A DB-API connection with what the data tools use. Nothing is ever committed: every statement
    runs in a transaction that `close()` rolls back, so a read-only session cannot change data."""

    def __init__(self, raw, dialect):
        self._raw = raw
        self.dialect = dialect

    def execute(self, sql: str):
        text = sql.strip()
        plan = text.upper().startswith(PLAN_HEADS)
        cur = self._raw.cursor()
        if self.dialect == "mysql":
            try:  # a server without that syntax still gets the rollback cage
                cur.execute("SET SESSION TRANSACTION READ ONLY")
            except Exception:  # noqa: BLE001,S110 - MariaDB/older MySQL: the read-only check still guards
                pass
        cur.execute(text)
        return _PlanCursor(cur) if plan else _Cursor(cur)

    def close(self):
        try:
            self._raw.rollback()  # nothing is ever committed here
        finally:
            self._raw.close()


def connect(dsn: str, ctx=None):
    """The connection a DSN asks for: postgres/mysql → the DB-API driver, sqlite:// → sqlite3 (read-only),
    sqlite3://, duckdb: and :memory: → DuckDB, and a bare .duckdb path → that DuckDB file read-only.
    The local forms write only where db_query already does — a missing .db file in the project — so
    `sql` is never the tool that changes a project's database."""
    text = (dsn or "").strip()
    dialect = _dialect(text)
    if dialect in ("postgres", "mysql"):
        return _Conn(_dbapi_connection(text), dialect)
    scheme = _scheme(text)
    if scheme == "sqlite":
        return _sqlite_connect(_sqlite_path(text, ctx))
    if scheme not in ("", "duckdb", "sqlite3"):
        raise _unsupported(scheme)
    target = _duckdb_file(_duckdb_target(text, ctx), ctx)
    read_only = target not in (":memory:", "") and Path(target).exists()
    duckdb = _duckdb()  # the friendly "pip install duckdb" error when it is missing
    return duckdb.connect(database=target, read_only=read_only)


def _duckdb_file(target: str, ctx) -> str:
    """The absolute path DuckDB is opened with: relative to the project (as every other tool's paths
    are), :memory: untouched, parent directory created when the file does not exist yet."""
    if not target or target == ":memory:" or Path(target).is_absolute():
        return target
    path = _resolve_path(target, ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def _duckdb_target(dsn: str, ctx) -> str:
    """A DuckDB `database=` argument: :memory:, a .duckdb/.db path (optionally `duckdb:` prefixed).
    A .db/.sqlite file is handed to SQLite instead — that is what db_query is for."""
    text = dsn.split(":", 1)[1] if dsn.lower().startswith("duckdb:") else dsn
    if _is_sqlite(text):
        raise RuntimeError(
            f"{text} is a SQLite database — use sqlite:///{text} or the db_query tool "
            "(DuckDB reads SQLite through its sqlite extension, not as a database file)"
        )
    return text or ":memory:"


def _is_sqlite(text: str) -> bool:
    return Path(text.split("?", 1)[0]).suffix.lower() in SQLITE_EXTS


def _sqlite_path(dsn: str, ctx) -> Path:
    """The file behind sqlite:///path, sqlite:path or a bare path; :memory: and an empty path mean the
    default local database, exactly as db_query does."""
    text = dsn
    if "://" in text:
        # The RFC form: after 'sqlite:' the extension slashes are separators, so the path is /abs/x.db
        # or ./x.db. Parse it as a relative URL. sqlite:// with nothing after it stays the default
        # database, matching db_query, rather than sqlite's own in-memory meaning.
        text = unquote(urlsplit(text).path).lstrip("/") or ":memory:"
    elif text.lower().startswith("sqlite:"):
        text = text.split(":", 1)[1]
    elif text and not _is_sqlite(text):
        text = ""  # a bare name that is not a database file (e.g. "examples.db.bak")
    if not text or text == ":memory:":
        return _resolve_path(".hexiel/data.db", ctx) if ctx else Path(".hexiel/data.db")
    return Path(text) if Path(text).is_absolute() else _resolve_path(text, ctx)


def _sqlite_connect(path: Path):
    """SQLite, read-only when the file exists (db_query's rule), behind the DuckDB cursor shape."""
    if path.exists():
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
    return _SqliteConn(con)


class _SqliteConn:
    """sqlite3 behind the shape connect() promises; dialect 'sqlite' keeps _db_tables to information_schema."""

    dialect = "sqlite"

    def __init__(self, con):
        self._raw = con

    def execute(self, sql: str):
        return _SqliteCursor(
            self._raw, sql.strip(), sql.strip().upper().startswith(PLAN_HEADS)
        )

    def close(self):
        self._raw.close()


class _SqliteCursor(_DbapiCursor):
    """A sqlite3 cursor. The statement runs in execute(), so description and rows are both ready;
    a statement SQLite rejects (the read-only hint Postgres/MySQL get) is an empty result, not an error."""

    def __init__(self, con, sql, plan):
        cur = con.cursor()
        super().__init__(cur)
        self._plan = plan
        try:
            cur.execute(sql)
        except (
            sqlite3.OperationalError
        ):  # a statement SQLite rejects: an empty result, not an error
            self.description, self._failed = [], True
        else:
            self._failed = False
            self.description = [(d[0],) for d in (cur.description or [])]
            if plan:  # EXPLAIN QUERY PLAN's detail is the plan line
                self.description = [("plan",)]

    def fetchall(self):
        rows = [] if self._failed else super().fetchall()
        if (
            self._plan
        ):  # EXPLAIN QUERY PLAN: (id, parent, notused, detail) → the detail alone
            rows = [(r[-1],) for r in rows[:EXPLAIN_ROWS]]
            self.description = [("plan",)]
        return rows


def _sql_read_only(args: dict) -> bool:
    """True (read-only, the safe default) unless the caller clearly asked for writes.

    read_only is a boolean the model may send as "false"/0/"no"; reading it with bool() made
    bool("false") True (a write request silently downgraded) and bool(0) False (writes allowed), and
    the approval hook disagreed. Both now go through the same strict reader; anything unrecognised
    stays read-only."""
    from .helpers import HelperError, as_bool

    try:
        return as_bool(args.get("read_only"), default=True)
    except HelperError:
        return True


def _sql_asks_before_writing(args: dict, ctx) -> str:
    """Costly hook: leaving the read-only cage is what gets asked about, on exactly the condition the
    tool acts on (see _sql_read_only), so the ask and the action can never disagree."""
    if args.get("action", "query") != "query" or _sql_read_only(args):
        return ""
    if _is_read_statement(str(args.get("sql") or "")):
        return ""  # read_only=false on a SELECT costs nothing: not worth an approval
    return (
        f"run a read-write statement on {_dialect(str(args.get('dsn'))) or 'a database'} "
        "(read_only=false)"
    )


def _sql(args: dict, ctx) -> ToolResult:
    """One call on a database: the DSN picks the backend, the action picks what to show.
    Read-only unless the caller passes read_only=false, which the costly hook has already put in
    front of the user."""
    dsn = str(args.get("dsn") or "").strip()
    action = args.get("action", "query")
    sql = str(args.get("sql") or "").strip().rstrip(";")
    if not dsn:
        return text_result(
            f"error: give `dsn` (e.g. {DSN_EXAMPLE}) — for files, a local .duckdb or .db, "
            "use the data / db_query tools",
            True,
        )
    if action not in SQL_ACTIONS:
        return text_result(
            f"error: unknown action '{action}' ({', '.join(SQL_ACTIONS)})", True
        )
    if action in ("query", "explain") and not sql:
        return text_result(f"error: give `sql` for action={action}", True)
    reads = _is_read_statement(sql)
    writes = action == "query" and not _sql_read_only(args) and not reads
    if action == "query" and not reads and not writes:
        head = sql.split()[0] if sql.split() else sql
        return text_result(
            f"error: this looks like a write ({head} …). Connections are read-only unless "
            "you pass read_only=false, which asks the user first",
            True,
        )
    try:
        con = connect(dsn, ctx)
    except Exception as exc:  # noqa: BLE001 - a bad DSN or a missing driver comes back for the model to fix
        return text_result(f"error: {exc}", True)
    try:
        if action == "tables":
            names = [_quote(n) for n in _db_tables(con)]
            return text_result("\n".join(names) or "(no tables)")
        if action == "schema":
            targets = [_quote(str(t)) for t in (args.get("tables") or [])] or [
                _quote(n) for n in _db_tables(con)
            ]
            if not targets:
                return text_result("(no tables to describe)", True)
            return text_result(
                "\n\n".join(_schema_card(con, t) for t in targets[:MAX_TABLES])
            )
        if action == "explain":
            cur = con.execute(
                ("EXPLAIN QUERY PLAN " if con.dialect == "sqlite" else "EXPLAIN ") + sql
            )
            return text_result(
                f"explain [{con.dialect}]\n"
                + _table([d[0] for d in cur.description or []], cur.fetchall())
            )
        if (
            not writes
        ):  # the cage: a write gets past this line only via the approval gate
            cur = con.execute(f"SELECT * FROM ({sql}) LIMIT {MAX_ROWS + 1}")  # nosec B608
        else:
            cur = con.execute(sql)  # nosec B608 - read_only=false, approved
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchall()
        return text_result(_table(cols, rows[:MAX_ROWS], len(rows)) if cols else "ok")
    except Exception as exc:  # noqa: BLE001 - SQL errors go back to the model to fix
        return text_result(
            f"error: {exc}" + ("" if writes else " (read-only: nothing was changed)"),
            True,
        )
    finally:
        _close_quietly(con)


def _close_quietly(con) -> None:
    try:
        con.close()  # rolls back before closing: nothing this tool ran persists
    except Exception:  # noqa: BLE001,S110 - a failed close must not mask the query's own error
        pass


def _is_read_statement(sql: str) -> bool:
    """True for a statement that cannot change data. `EXPLAIN ANALYZE` is left out: on Postgres it runs
    the statement, so it needs the approval path even though it starts with EXPLAIN."""
    text = sql.lower().lstrip("(")
    if text.startswith("explain") and not text.startswith("explain analyze"):
        return True
    return text.startswith(READ_ONLY_HEADS)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _db_tables(con) -> list[str]:
    """Table names for action=tables: information_schema for Postgres/MySQL (DuckDB keeps the same
    catalog), sqlite_master for SQLite, which has no information_schema."""
    if con.dialect == "sqlite":
        return [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
    schema = {"postgres": "current_schema()", "mysql": "database()"}.get(con.dialect)
    if schema is None:
        return [
            r[0]
            for r in con.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        ]
    cur = con.execute(
        "SELECT table_name FROM information_schema.tables "
        f"WHERE table_schema = {schema} AND table_type = 'BASE TABLE' ORDER BY table_name"  # nosec B608
    )
    return [r[0] for r in cur.fetchall()]


# ---------------------------------------------------------------- running a notebook (L308)
# Executing a notebook needs nbclient (which pulls in nbformat/jupyter_client/ipykernel), and
# converting one needs nbconvert. Both are optional extras; the code tool's notebook editing above
# needs nothing at all. The error the model gets names the exact install line.

NB_EXTRAS = 'pip install "hexiel[notebook]"'
NB_TIMEOUT = 600  # seconds one notebook may run before the cell is stopped
NB_OUTPUT_CHARS = 400  # how much of one cell's output is shown


def _pip_name(module: str) -> str:
    return "nbclient" if module == "nbclient" else module


def _need(module: str):
    """Import an optional notebook package, or raise the message that says how to get it."""
    import importlib

    try:
        return importlib.import_module(module)
    except ImportError:
        raise RuntimeError(
            f"running notebooks needs {_pip_name(module)}: {NB_EXTRAS}"
        ) from None


def _nb_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{path.name} is not valid JSON: {exc}") from None


def _nb_output(cell: dict) -> str:
    """What one executed cell produced, as text a model can read."""
    bits: list[str] = []
    for out in cell.get("outputs", []):
        kind = out.get("output_type")
        if kind == "stream":
            bits.append("".join(out.get("text", "")))
        elif kind in ("execute_result", "display_data"):
            data = out.get("data", {})
            if "text/plain" in data:
                bits.append("".join(data["text/plain"]))
            elif data:
                bits.append("(" + ", ".join(sorted(data)) + ")")
        elif kind == "error":
            bits.append(f"{out.get('ename', 'error')}: {out.get('evalue', '')}")
    text = "\n".join(b.strip() for b in bits if b.strip())
    return text[:NB_OUTPUT_CHARS] + ("…" if len(text) > NB_OUTPUT_CHARS else "")


def _nb_summary(nb, title: str) -> str:
    cells = _nb_cells(nb)
    code = [c for c in cells if c.get("cell_type") == "code"]
    errored = [
        i
        for i, c in enumerate(cells)
        if any(o.get("output_type") == "error" for o in c.get("outputs", []))
    ]
    lines = [
        f"{title}: {len(cells)} cell(s), {len(code)} code"
        + (f", {len(errored)} with errors: {errored[:6]}" if errored else ", no errors")
    ]
    for i, cell in enumerate(cells):
        if cell.get("cell_type") != "code":
            continue
        made = _nb_output(cell)
        head = _nb_source(cell).strip().splitlines()
        first = head[0][:70] if head else "(empty)"
        lines.append(f"  [{i}] {first}" + (f"\n      -> {made}" if made else ""))
        if len(lines) > 60:
            lines.append(f"  … {len(code)} code cell(s) in all")
            break
    return "\n".join(lines)


def _notebook_run(args: dict, ctx) -> ToolResult:
    """Execute the notebook, in place or to `out`, with papermill-style `parameters` overrides."""
    nbformat = _need("nbformat")
    nbclient = _need("nbclient")
    path = _resolve_path(args["path"], ctx)
    if not path.is_file():
        return text_result(f"error: no such file: {path}", True)
    stale = ctx.stale_refusal(str(path))
    if stale:
        return stale
    try:
        nb = nbformat.read(str(path), as_version=4)
    except Exception as exc:  # noqa: BLE001 - a broken notebook is the user's to fix
        return text_result(f"error: could not read {path.name}: {exc}", True)
    params = args.get("parameters")
    if params:
        inserted = _inject_parameters(
            nb, params if isinstance(params, dict) else _kv_pairs(params)
        )
        if inserted == 0:
            return text_result(
                "error: no cell carries the `parameters` tag — tag the cell whose variables the "
                "parameters should replace (papermill's own convention)",
                True,
            )
    timeout = int(args.get("timeout") or NB_TIMEOUT)
    try:
        client = nbclient.NotebookClient(
            nb,
            timeout=timeout,
            kernel_name=args.get("kernel") or "",
            allow_errors=True,
            resources={"metadata": {"path": str(path.parent)}},
        )
        client.execute()
    except Exception as exc:  # noqa: BLE001 - a kernel that will not start is a plain error
        return text_result(f"error: could not run {path.name}: {exc}", True)
    out = _resolve_path(args["out"], ctx) if args.get("out") else path
    try:
        nbformat.write(nb, str(out))
    except Exception as exc:  # noqa: BLE001 - a disk or format problem is the user's to see
        return text_result(f"error: could not save the notebook: {exc}", True)
    ctx.note_file(str(out))
    errors = [
        c
        for c in nb.cells
        if any(o.get("output_type") == "error" for o in c.get("outputs", []))
    ]
    return text_result(
        ("ran " if not errors else "ran (with errors) ") + _nb_summary(nb, out.name),
        bool(errors),
    )


def _nb_cells(nb) -> list:
    """The cells of a notebook object — nbformat's NotebookNode exposes them as an attribute."""
    cells = getattr(nb, "cells", None)
    if cells is None and isinstance(nb, dict):
        cells = nb.get("cells", [])
    return cells or []


def _kv_pairs(items) -> dict:
    out: dict = {}
    for item in items or []:
        if isinstance(item, dict):
            out.update({str(k): v for k, v in item.items()})
    return out


def _inject_parameters(nb, params: dict) -> int:
    """Rewrite the cell tagged `parameters` with the given values, papermill's own convention.

    A key already assigned in that cell keeps its line and gets the new value; a new key gets a line
    at the top. Returns how many cells were found, so a notebook without one can be refused."""
    import re as _re

    def literal(value) -> str:
        if isinstance(value, str):
            return json.dumps(value)
        if value is None or isinstance(value, (int, float, bool)):
            return repr(value)
        return json.dumps(value)

    found = 0
    for cell in _nb_cells(nb):
        if cell.get("cell_type") != "code":
            continue
        tags = (cell.get("metadata") or {}).get("tags") or []
        if "parameters" not in tags:
            continue
        found += 1
        lines = _nb_source(cell).splitlines()
        for key, value in params.items():
            pattern = _re.compile(rf"^(\s*){_re.escape(str(key))}\s*=")
            for i, line in enumerate(lines):
                match = pattern.match(line)
                if match:
                    lines[i] = f"{match.group(1)}{key} = {literal(value)}"
                    break
            else:
                lines.insert(0, f"{key} = {literal(value)}")
        cell["source"] = "\n".join(lines) + "\n"
        cell["outputs"] = []
        cell["execution_count"] = None
    return found


def _notebook_convert(args: dict, ctx) -> ToolResult:
    """nbconvert to html / pdf / markdown / script, with a text summary when asked for one."""
    nbconvert = _need("nbconvert")
    path = _resolve_path(args["path"], ctx)
    if not path.is_file():
        return text_result(f"error: no such file: {path}", True)
    to = str(args.get("to") or "html").lower()
    if to not in (
        "html",
        "pdf",
        "markdown",
        "md",
        "script",
        "python",
        "rst",
        "latex",
        "asciidoc",
    ):
        return text_result(
            "error: to= must be html, pdf, markdown, script (or rst/latex)", True
        )
    out = _resolve_path(args["out"], ctx) if args.get("out") else path.with_suffix("")
    target = Path(str(out) + "." + {"md": "markdown", "python": "py"}.get(to, to))
    try:
        exporter = nbconvert.get_exporter(
            {"script": "script", "python": "script"}.get(to, to)
        )
        body, _resources = nbconvert.export(exporter, str(path))
    except Exception as exc:  # noqa: BLE001 - a missing LaTeX engine lands here too
        hint = " (PDF needs a LaTeX engine — `pandoc`/`xelatex`)" if to == "pdf" else ""
        return text_result(f"error: could not convert {path.name}{hint}: {exc}", True)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf8")
    return text_result(f"converted {path.name} to {to} -> {target}")
