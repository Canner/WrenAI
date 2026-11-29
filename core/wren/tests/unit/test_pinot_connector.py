"""Unit tests for the Apache Pinot connector and dialect (no Pinot needed)."""

from __future__ import annotations

import datetime as dt

import pyarrow as pa
import pytest
import sqlglot
from pydantic import SecretStr

from wren.connector import factory
from wren.connector import pinot as pinot_connector
from wren.mdl.cte_rewriter import get_sqlglot_dialect
from wren.model import PinotConnectionInfo
from wren.model.data_source import DataSource
from wren.model.error import ErrorCode, ErrorPhase, WrenError
from wren.read_only import NotReadOnlyError, check_read_only_query

pytestmark = pytest.mark.unit


def _info(**overrides) -> PinotConnectionInfo:
    return PinotConnectionInfo.model_validate({"host": "broker", **overrides})


# --- registration -----------------------------------------------------------


def test_pinot_is_registered() -> None:
    assert factory._REGISTRY[DataSource.pinot] == "wren.connector.pinot"
    assert get_sqlglot_dialect(DataSource.pinot) == "pinot"
    info = DataSource.pinot.get_connection_info({"host": "broker", "port": "8099"})
    assert isinstance(info, PinotConnectionInfo)


def test_connection_info_defaults() -> None:
    info = _info()
    assert info.port == "8099"
    assert info.use_multistage_engine is True
    assert info.secure is False


# --- dialect ----------------------------------------------------------------


@pytest.mark.parametrize(
    "read,sql,expected",
    [
        (
            "trino",
            "SELECT STDDEV(x), APPROX_DISTINCT(y) FROM t",
            "SELECT STDDEV_SAMP(x), DISTINCTCOUNTHLL(y) FROM t",
        ),
        (
            "trino",
            "SELECT APPROX_PERCENTILE(x, 0.9) FROM t",
            "SELECT PERCENTILETDIGEST(x, 90) FROM t",
        ),
        ("postgres", "SELECT CURRENT_TIMESTAMP", "SELECT NOW()"),
        ("trino", "SELECT DATE_DIFF('day', a, b)", "SELECT DATEDIFF('DAY', a, b)"),
        (
            "postgres",
            "SELECT CAST(x AS VARCHAR(10)), CAST(y AS BIGINT)",
            "SELECT CAST(x AS STRING), CAST(y AS LONG)",
        ),
        ("mysql", "SELECT `a b` FROM t", 'SELECT "a b" FROM t'),
    ],
)
def test_dialect_writes_pinot_sql(read: str, sql: str, expected: str) -> None:
    assert sqlglot.transpile(sql, read=read, write="pinot")[0] == expected


def test_dialect_round_trips_pinot_datediff() -> None:
    sql = "SELECT DATEDIFF('DAY', a, b) FROM t"
    assert sqlglot.transpile(sql, read="pinot", write="pinot")[0] == sql


def test_read_only_policy_refuses_pinot_ingestion() -> None:
    """Pinot's broker accepts INSERT INTO ... FROM FILE; Wren must refuse it."""
    with pytest.raises(NotReadOnlyError):
        check_read_only_query("INSERT INTO t FROM FILE 's3://bucket/path'", "pinot")


# --- connection kwargs -------------------------------------------------------


def test_connect_kwargs() -> None:
    kwargs = pinot_connector._build_connect_kwargs(
        _info(
            port="8000",
            user="admin",
            password=SecretStr("secret"),
            secure=True,
            database="analytics",
        )
    )
    assert kwargs == {
        "host": "broker",
        "port": 8000,
        "path": "/query/sql",
        "scheme": "https",
        "use_multistage_engine": True,
        "timeout": pinot_connector._DEFAULT_TIMEOUT_S,
        "username": "admin",
        "password": "secret",
        "extra_request_headers": "database=analytics",
    }


def test_default_database_sends_no_header() -> None:
    kwargs = pinot_connector._build_connect_kwargs(_info(database="default"))
    assert "extra_request_headers" not in kwargs


def test_kwargs_override_defaults() -> None:
    kwargs = pinot_connector._build_connect_kwargs(_info(kwargs={"timeout": "5"}))
    assert kwargs["timeout"] == "5"


# --- result conversion -------------------------------------------------------


class _FakeCursor:
    def __init__(self, description, schema, rows, error: Exception | None = None):
        self.description = description
        self.schema = schema
        self._rows = rows
        self._error = error
        self.executed: list[str] = []

    def execute(self, sql):
        self.executed.append(sql)
        if self._error:
            raise self._error

    def fetchall(self):
        return self._rows

    def close(self):
        pass


def test_arrow_types_follow_pinot_schema() -> None:
    cursor = _FakeCursor(
        description=[
            (name, None) for name in ("i", "l", "d", "b", "ts", "s", "mv", "bd")
        ],
        schema=[
            {"name": "i", "type": "INT"},
            {"name": "l", "type": "LONG"},
            {"name": "d", "type": "DOUBLE"},
            {"name": "b", "type": "BOOLEAN"},
            {"name": "ts", "type": "TIMESTAMP"},
            {"name": "s", "type": "STRING"},
            {"name": "mv", "type": "STRING_ARRAY"},
            {"name": "bd", "type": "BIG_DECIMAL"},
        ],
        rows=[
            [
                1,
                9007199254740993,
                1.5,
                True,
                dt.datetime(2014, 1, 1),
                "a",
                ["x", "y"],
                '"1.50"',
            ],
            [None, None, None, None, None, None, None, None],
        ],
    )
    table = pinot_connector._build_arrow_table(cursor)
    assert table.schema == pa.schema(
        [
            ("i", pa.int32()),
            ("l", pa.int64()),
            ("d", pa.float64()),
            ("b", pa.bool_()),
            ("ts", pa.timestamp("ms")),
            ("s", pa.string()),
            ("mv", pa.list_(pa.string())),
            ("bd", pa.string()),
        ]
    )
    assert table.to_pylist()[0] == {
        "i": 1,
        "l": 9007199254740993,
        "d": 1.5,
        "b": True,
        "ts": dt.datetime(2014, 1, 1),
        "s": "a",
        "mv": ["x", "y"],
        "bd": "1.50",
    }


def test_unknown_type_falls_back_to_string() -> None:
    cursor = _FakeCursor(
        [("x", None)], [{"name": "x", "type": "SOMETHING_NEW"}], [[42]]
    )
    table = pinot_connector._build_arrow_table(cursor)
    assert table.schema.field("x").type == pa.string()
    assert table.column("x").to_pylist() == ["42"]


# --- query / dry run / errors ------------------------------------------------


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def close(self):
        pass


def _connector(cursor, multistage: bool = True) -> pinot_connector.PinotConnector:
    connector = object.__new__(pinot_connector.PinotConnector)
    pinotdb = pytest.importorskip("pinotdb")
    connector._errors = (pinotdb.exceptions.Error,)
    connector._multistage = multistage
    connector.connection = _FakeConnection(cursor)
    connector._closed = False
    connector.dialect = "pinot"
    return connector


def _empty_cursor(error: Exception | None = None) -> _FakeCursor:
    return _FakeCursor([("n", None)], [{"name": "n", "type": "LONG"}], [[1]], error)


def test_limit_wraps_on_multistage_engine() -> None:
    cursor = _empty_cursor()
    _connector(cursor).query("SELECT n FROM t;", limit=5)
    assert cursor.executed == ["SELECT * FROM (\nSELECT n FROM t\n) AS _sub LIMIT 5"]


def test_limit_is_appended_on_single_stage_engine() -> None:
    cursor = _empty_cursor()
    _connector(cursor, multistage=False).query("SELECT n FROM t LIMIT 100", limit=5)
    assert cursor.executed == ["SELECT n FROM t LIMIT 5"]

    cursor = _empty_cursor()
    _connector(cursor, multistage=False).query("SELECT n FROM t LIMIT 2", limit=5)
    assert cursor.executed == ["SELECT n FROM t LIMIT 2"]


def test_dry_run_uses_explain() -> None:
    cursor = _empty_cursor()
    _connector(cursor).dry_run("SELECT n FROM t;")
    assert cursor.executed == ["EXPLAIN PLAN FOR SELECT n FROM t"]


def _pinot_error(code: int):
    pinotdb = pytest.importorskip("pinotdb")
    return pinotdb.exceptions.DatabaseError(
        f"{{'errorCode': {code}, 'message': 'boom'}}"
    )


def test_sql_errors_are_invalid_sql() -> None:
    with pytest.raises(WrenError) as exc:
        _connector(_empty_cursor(_pinot_error(710))).query("SELECT nope FROM t")
    assert exc.value.error_code == ErrorCode.INVALID_SQL
    assert exc.value.phase == ErrorPhase.SQL_EXECUTION


def test_unavailable_cluster_is_a_connection_error() -> None:
    with pytest.raises(WrenError) as exc:
        _connector(_empty_cursor(_pinot_error(425))).dry_run("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GET_CONNECTION_ERROR
    assert exc.value.phase == ErrorPhase.SQL_DRY_RUN


def test_pinot_timeout_raises_timeout_error() -> None:
    with pytest.raises(TimeoutError):
        _connector(_empty_cursor(_pinot_error(250))).query("SELECT n FROM t")
