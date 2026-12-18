"""The `sql` tool dispatches on the DSN prefix and must keep the local (DuckDB/SQLite) behaviour byte-for-byte.

No live server: the Postgres/MySQL drivers are replaced by fakes that record what the dispatcher called
them with, so the tests can prove which backend a DSN picks, that nothing is committed, and that a
missing driver comes back as an error naming the optional extra. No driver is ever really imported."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hexiel import datatools as D
from hexiel.tooling import Toolchain
from hexiel.tools import ToolContext

PG_DSN = "postgresql://user:secret@db.example:5432/shop"  # pragma: allowlist secret - a made-up DSN for a test
MY_DSN = "mysql://user:secret@db.example:3306/shop"  # pragma: allowlist secret - a made-up DSN for a test


def ctx(tmp_path):
    return ToolContext(cwd=str(tmp_path), chain=Toolchain())


# ---------------------------------------------------------------- fake drivers


class FakeDriver(SimpleNamespace):
    """Stands in for psycopg/psycopg2/pymysql: records connect() and hands back a recording connection."""

    def __init__(self, columns=("n",), rows=((1,),)):
        super().__init__()
        self.calls: list[dict] = []  # connect() kwargs (pymysql takes the DSN's parts)
        self.args: list = []  # connect() positional args (postgres takes the URL)
        self.sql: list[str] = []
        self.rows = rows
        self.columns = columns
        self.conn = None

    def connect(self, *args, **kwargs):
        self.args += list(args)
        self.calls.append(kwargs)
        self.conn = FakeConnection(self)
        return self.conn


class FakeConnection:
    def __init__(self, driver):
        self.driver = driver
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self.driver)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class FakeCursor:
    """Answers the statements the sql tool writes, in each dialect's own column shape."""

    # Postgres/MySQL EXPLAIN's (id, parent, detail) shape
    PLAN3 = ("plan",)
    # what a driver that agrees with SQLite's EXPLAIN QUERY PLAN looks like: (id, parent, notused, detail)
    PLAN4 = ("id", "parent", "notused", "detail")
    SUMMARIZE = (
        "column_name",
        "column_type",
        "min",
        "max",
        "null_percentage",
        "approx_unique",
        "avg",
        "std",
        "q25",
        "q50",
        "q75",
        "count",
        "null_count",
        "count_star",
    )

    def __init__(self, driver):
        self.driver = driver
        self.description: list = []
        self._rows: list = []
        self._plan: list | None = (
            None  # EXPLAIN is asked for twice per call: answer both
        )

    def execute(self, sql, params=None):
        self.driver.sql.append(sql)
        text = sql.strip().upper()
        if text.startswith("EXPLAIN"):
            self._rows = self._explain(
                text
            )  # the tool asks for the plan twice: the rows are memoised
        elif text.startswith("SELECT TABLE_NAME") and "INFORMATION_SCHEMA" in text:
            self.description = [("table_name",)]
            self._rows = [("contacts",), ("invoices",)]
        elif text.startswith("SUMMARIZE"):
            self.description = [(c,) for c in self.SUMMARIZE]
            self._rows = [
                (
                    "name",
                    "VARCHAR",
                    "Ann",
                    "Bo",
                    0.0,
                    2,
                    None,
                    None,
                    None,
                    None,
                    None,
                    2,
                    0,
                    2,
                )
            ]
        elif "COUNT(*)" in text:
            self.description = [("count",)]
            self._rows = [(2,)]
        else:
            self.description = [(c,) for c in self.driver.columns]
            self._rows = list(self.driver.rows)
        return self

    def _explain(self, text):
        if self.driver.columns == self.PLAN4:  # a driver that reports SQLite's shape
            self.description = [(c,) for c in self.PLAN4]
            return [(2, 0, 0, "SCAN contacts")]
        self.description = [(c,) for c in self.driver.columns]
        if self.driver.columns == self.PLAN3:
            return [(1, 0, "Seq Scan on contacts")]  # (id, parent, detail)
        return [
            (1, "SIMPLE", "contacts", "ALL", None, None, None, None, 3, "Using where")
        ]

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        rows = self.fetchall()
        return rows[0] if rows else None

    def fetchmany(self, n):
        batch, self._rows = (
            self._rows[:n],
            self._rows[n:],
        )  # rows are consumed, as a DB-API cursor's are
        return batch

    def close(self):
        pass


@pytest.fixture
def drivers(monkeypatch):
    """A fake psycopg/psycopg2/pymysql in sys.modules; PyMySQL's absence is what the extras test relies on."""
    fake = {
        "psycopg": FakeDriver(columns=("plan",)),
        "psycopg2": FakeDriver(columns=("plan",)),
        "pymysql": FakeDriver(),
    }
    for name, module in fake.items():
        monkeypatch.setitem(sys.modules, name, module)
    return fake


# ---------------------------------------------------------------- dispatch


def test_the_dialect_comes_from_the_dsn_prefix():
    for dsn, want in (
        (PG_DSN, "postgres"),
        ("postgres://u@h/db", "postgres"),
        ("postgresql+psycopg://u@h/db", "postgres"),
        ("postgresql+psycopg2://u@h/db", "postgres"),
        (MY_DSN, "mysql"),
        ("mariadb://u@h/db", "mysql"),
        ("mysql+pymysql://u@h/db", "mysql"),
    ):
        assert D._dialect(dsn) == want, dsn
    for dsn in (
        "",
        "sqlite:///x.db",
        "duckdb:///x.duckdb",
        "sqlserver://u@h/db",
        "oracle://u@h/db",
        "x.db",
    ):
        assert D._dialect(dsn) == "", (
            dsn
        )  # server dialects we do not carry, and local files


def test_postgres_dsn_goes_to_psycopg_with_the_url(drivers, monkeypatch):
    monkeypatch.delitem(sys.modules, "psycopg2")  # only psycopg installed
    con = D.connect(PG_DSN)
    assert con.dialect == "postgres"
    assert drivers["psycopg"].args == [PG_DSN]  # libpq takes the whole URL
    assert not drivers["psycopg2"].calls


def test_postgres_dsn_falls_back_to_psycopg2(tmp_path, drivers, monkeypatch):
    monkeypatch.delitem(
        sys.modules, "psycopg"
    )  # only psycopg2 installed (Debian's python3-psycopg2)
    con = D.connect(PG_DSN)
    assert con.dialect == "postgres"
    assert drivers["psycopg2"].args == [PG_DSN]


def test_mysql_dsn_goes_to_pymysql_with_the_parts(drivers):
    con = D.connect("mysql://ann:p%40ss@db.example:3307/shop?charset=utf8mb4")
    assert con.dialect == "mysql"
    call = drivers["pymysql"].calls[-1]  # pymysql cannot read a URL
    assert (
        call["host"] == "db.example"
        and call["port"] == 3307
        and call["database"] == "shop"
    )
    assert (
        call["user"] == "ann" and call["password"] == "p@ss"  # pragma: allowlist secret
    )  # percent-escapes decoded
    assert call["connect_timeout"] == D.DB_TIMEOUT


def test_a_missing_driver_names_the_extra(monkeypatch):
    for name in ("psycopg", "psycopg2", "pymysql"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    for dsn, extra in ((PG_DSN, "postgres"), (MY_DSN, "mysql")):
        with pytest.raises(RuntimeError) as err:
            D.connect(dsn)
        assert f'pip install "hexiel[{extra}]"' in str(err.value)
    out = D._sql(
        {"dsn": PG_DSN, "sql": "SELECT 1"}, None
    )  # the tool reports it, never raises
    assert out.is_error and "hexiel[postgres]" in out.text


def test_no_driver_is_imported_for_local_dsns(drivers, monkeypatch):
    monkeypatch.delitem(sys.modules, "psycopg", raising=False)
    monkeypatch.delitem(sys.modules, "psycopg2", raising=False)
    monkeypatch.delitem(sys.modules, "pymysql", raising=False)
    assert D.connect(":memory:").execute("SELECT 1 AS one").fetchone() == (1,)
    assert D._dialect("sqlite:///x.db") == "" and D._dialect("x.duckdb") == ""


# ---------------------------------------------------------------- local dialects unchanged


def test_duckdb_file_dsn_reads_a_duckdb_file(tmp_path):
    import duckdb

    p = tmp_path / "sales.duckdb"
    con = duckdb.connect(str(p))
    con.execute("CREATE TABLE t AS SELECT 41 AS n")
    con.close()
    rows = D._sql(
        {"dsn": "sales.duckdb", "sql": "SELECT n + 1 AS answer FROM t"}, ctx(tmp_path)
    )
    assert not rows.is_error, rows.text
    assert "answer" in rows.text and "42" in rows.text


def test_sqlite_dsn_reads_the_default_local_database(tmp_path):
    c = ctx(tmp_path)
    assert not D._db_execute({"sql": "CREATE TABLE contacts (name TEXT);"}, c).is_error
    D._db_execute({"sql": "INSERT INTO contacts VALUES ('Ann')"}, c)
    out = D._sql({"dsn": "sqlite:///.hexiel/data.db", "action": "tables"}, c)
    assert not out.is_error and "contacts" in out.text
    q = D._sql(
        {"dsn": "sqlite:///.hexiel/data.db", "sql": "SELECT name FROM contacts"}, c
    )
    assert "Ann" in q.text and q.text.splitlines()[0] == "name"


def test_an_unknown_scheme_is_an_error_not_a_crash():
    out = D._sql({"dsn": "sqlserver://u@h/db", "sql": "SELECT 1"}, None)
    assert (
        out.is_error
        and "unsupported database DSN" in out.text
        and "mysql://" in out.text
    )


def test_a_dialect_we_do_not_carry_names_the_ones_we_do(tmp_path):
    out = D._sql({"dsn": "sqlserver://u@h/db", "sql": "SELECT 1"}, ctx(tmp_path))
    assert (
        out.is_error
        and "use postgresql://" in out.text
        and "db_query tools" in out.text
    )
    assert D._sql({"dsn": "oracle://u@h/db", "sql": "SELECT 1"}, ctx(tmp_path)).is_error


# ---------------------------------------------------------------- read-only by default


def _fake_sql(dsn, sql, action="query", read_only=None, ctxc=None):
    """D._sql on a DSN whose driver is a fake — the arguments stay exactly what a model would send."""
    args = {"dsn": dsn, "sql": sql, "action": action}
    if read_only is not None:
        args["read_only"] = read_only
    return D._sql(args, ctxc)


def test_a_write_is_refused_and_never_reaches_the_server(drivers):
    out = _fake_sql(PG_DSN, "DELETE FROM contacts")
    assert (
        out.is_error
        and "looks like a write" in out.text
        and "read_only=false" in out.text
    )
    assert drivers["psycopg"].sql == []  # nothing was sent


def test_a_select_wraps_at_max_rows_and_limits_the_result(tmp_path, drivers):
    fake = drivers["psycopg"]
    fake.columns = ("n",)
    fake.rows = [
        (i,) for i in range(D.MAX_ROWS + 5)
    ]  # 55 rows: one more than the card shows
    out = _fake_sql(PG_DSN, "SELECT n FROM t")
    assert not out.is_error, out.text
    lines = out.text.splitlines()
    assert (
        lines[:2] == ["n", "---"] and len(lines) == 3 + D.MAX_ROWS
    )  # + the "5 more" footer
    assert lines[-1].startswith("… 5 more row(s)")
    assert (
        fake.conn.rollbacks == 1 and fake.conn.commits == 0
    )  # the session is rolled back, never committed
    assert fake.sql[-1].endswith(f"LIMIT {D.MAX_ROWS + 1}")


def test_read_only_false_runs_a_write_but_asks_first(tmp_path, drivers):
    ask = D._sql_asks_before_writing(
        {"dsn": PG_DSN, "action": "query", "sql": "DELETE FROM t", "read_only": False},
        None,
    )
    assert "read-write" in ask and "postgres" in ask
    assert (
        D._sql_asks_before_writing(
            {"dsn": PG_DSN, "action": "query", "sql": "SELECT 1"}, None
        )
        == ""
    )
    assert D._sql_asks_before_writing({"dsn": PG_DSN, "action": "tables"}, None) == ""
    out = _fake_sql(PG_DSN, "DELETE FROM contacts", read_only=False)
    assert not out.is_error, out.text
    assert drivers["psycopg"].conn.commits == 0  # approved, still never committed


def test_the_write_gate_and_the_approval_agree_for_any_read_only_spelling(drivers):
    """bool(0) is False, so read_only=0 allowed a write while the approval hook (which checked
    `is not False`) asked nothing — an unapproved write. Every spelling must agree, and an
    unreadable flag must stay read-only."""
    write = {"dsn": PG_DSN, "action": "query", "sql": "DELETE FROM contacts"}
    for value, allowed in [
        (False, True), ("false", True), (0, True), ("0", True), ("no", True),
        (True, False), ("true", False), (1, False), (None, False), ("maybe", False),
    ]:
        args = {**write, "read_only": value}
        asks = bool(D._sql_asks_before_writing(args, None))
        assert D._sql_read_only(args) is not allowed, (value, D._sql_read_only(args))
        assert asks is allowed, f"read_only={value!r}: approval {asks} must match allowed {allowed}"

    # and a write with the unreadable/absent flag never reaches the server
    for value in (None, "maybe"):
        D._sql({**write, "read_only": value}, None)
    assert drivers["psycopg"].sql == []


def test_a_mysql_session_asks_the_server_for_read_only(drivers):
    _fake_sql(MY_DSN, "SELECT 1")
    assert drivers["pymysql"].sql[0] == "SET SESSION TRANSACTION READ ONLY"


def test_a_missing_parameter_is_an_error(ctx_tmp=None):
    out = D._sql({"dsn": "", "sql": "SELECT 1"}, None)
    assert out.is_error and "dsn" in out.text and "postgresql://" in out.text
    assert D._sql({"dsn": PG_DSN, "sql": ""}, None).is_error
    assert (
        "unknown action"
        in D._sql({"dsn": PG_DSN, "action": "drop", "sql": "x"}, None).text
    )


# ---------------------------------------------------------------- tables / schema / explain


def test_tables_uses_information_schema_per_dialect(drivers):
    for dsn, want in (
        (PG_DSN, ["current_schema()", "BASE TABLE"]),
        (MY_DSN, ["database()", "BASE TABLE"]),
    ):
        fake = drivers["psycopg" if dsn == PG_DSN else "pymysql"]
        fake.columns = ("table_name",)
        out = D._sql({"dsn": dsn, "action": "tables"}, None)
        assert not out.is_error, out.text
        assert '"contacts"' in out.text and '"invoices"' in out.text
        query = [s for s in fake.sql if "information_schema" in s][-1]
        assert all(w in query for w in want)


def test_schema_returns_the_compact_card_for_a_table(drivers):
    fake = drivers["psycopg"]
    fake.columns = FakeCursor.SUMMARIZE
    out = D._sql({"dsn": PG_DSN, "action": "schema", "tables": ["contacts"]}, None)
    assert not out.is_error, out.text
    assert (
        'table "contacts"' in out.text
        and "columns" in out.text
        and "sample rows" in out.text
    )
    assert 'SUMMARIZE "contacts"' in fake.sql


def test_explain_joins_postgres_plan_rows_into_lines(drivers):
    fake = drivers["psycopg"]
    fake.columns = FakeCursor.PLAN3  # Postgres' (id, parent, detail) rows
    out = D._sql(
        {"dsn": PG_DSN, "action": "explain", "sql": "SELECT * FROM contacts"}, None
    )
    assert not out.is_error, out.text
    # the plan's own rows are flattened to one line each, under a single "plan" column
    assert out.text == "explain [postgres]\nplan\n---\nSeq Scan on contacts"
    assert "| 1" not in out.text


def test_explain_uses_the_dialect_prefix(drivers):
    my = drivers["pymysql"]
    my.columns = (
        "id",
        "select_type",
        "table",
        "type",
        "possible_keys",
        "key",
        "key_len",
        "ref",
        "rows",
        "Extra",
    )
    out = D._sql(
        {"dsn": MY_DSN, "action": "explain", "sql": "SELECT * FROM contacts"}, None
    )
    assert not out.is_error, out.text
    assert out.text.startswith("explain [mysql]\n")  # MySQL's columns stay their own
    assert "SIMPLE | contacts | ALL" in out.text and "SCAN" not in out.text


def test_sqlite_explain_shows_the_detail_column(tmp_path):
    c = ctx(tmp_path)
    D._db_execute({"sql": "CREATE TABLE contacts (name TEXT);"}, c)
    out = D._sql(
        {
            "dsn": "sqlite:///.hexiel/data.db",
            "action": "explain",
            "sql": "SELECT * FROM contacts",
        },
        c,
    )
    assert not out.is_error, out.text
    # SQLite's title is EXPLAIN QUERY PLAN, and its detail column is what the plan says
    assert out.text == "explain [sqlite]\nplan\n---\nSCAN contacts"


# ---------------------------------------------------------------- the tool itself


def test_the_sql_tool_is_readonly_and_asks_before_writing():
    tool = next(t for t in D.data_tools() if t.name == "sql")
    assert tool.readonly and callable(tool.costly)
    assert tool.parameters["properties"]["dsn"]["type"] == "string"
    assert set(tool.parameters["properties"]["action"]["enum"]) == set(D.SQL_ACTIONS)
    assert (
        "hexiel[postgres]" in tool.description
        and "read-only" in tool.description.lower()
    )


def test_the_data_group_offers_sql_and_still_loads_without_any_driver(
    tmp_path, monkeypatch
):
    from hexiel import toolsets
    from hexiel.config import ModelConfig, Settings
    from hexiel.session import Session

    monkeypatch.delitem(sys.modules, "psycopg", raising=False)
    monkeypatch.delitem(sys.modules, "psycopg2", raising=False)
    monkeypatch.delitem(sys.modules, "pymysql", raising=False)
    s = Session(
        ModelConfig(name="t", provider="openai", model="m", base_url="http://x"),
        Settings(),
        str(tmp_path),
        [],
        "sys",
    )
    toolsets.install(s, Settings(toolsets=["data"]))
    assert "sql" in {
        t.name for t in s.tools
    }  # the group does not need a server driver to load
    assert "Postgres/MySQL by DSN" in toolsets.GROUPS["data"]


def test_an_empty_dsn_pair_still_reads_and_writes_the_same_database(tmp_path):
    c = ctx(tmp_path)
    assert not D._db_execute({"sql": "CREATE TABLE t (n INTEGER);"}, c).is_error
    con = D.connect("sqlite:///", c)  # the default local database, as db_query uses it
    try:
        assert [
            r[0] for r in con.execute("SELECT name FROM sqlite_master").fetchall()
        ] == ["t"]
    finally:
        con.close()
