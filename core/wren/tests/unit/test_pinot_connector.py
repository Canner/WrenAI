"""Unit tests for the Apache Pinot connector and dialect (no Pinot needed)."""

from __future__ import annotations

import datetime as dt
import json

import httpx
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


@pytest.mark.parametrize(
    "sql,expected",
    [
        # User SQL is read with standard meanings; only the output is Pinot's.
        ("SELECT CONCAT(a, b, c) FROM t", "SELECT CONCAT(CONCAT(a, b), c) FROM t"),
        ("SELECT STRPOS(s, 'x') FROM t", "SELECT STRPOS(s, 'x') + 1 FROM t"),
        ("SELECT SUBSTR(s, 2, 3) FROM t", "SELECT SUBSTRING(s, 2, 3) FROM t"),
        # The translated STRPOS keeps its value inside other operators.
        ("SELECT 2 * STRPOS(s, 'b') FROM t", "SELECT 2 * (STRPOS(s, 'b') + 1) FROM t"),
        ("SELECT -STRPOS(s, 'b') FROM t", "SELECT -(STRPOS(s, 'b') + 1) FROM t"),
        ("SELECT STRPOS(s, 'b') - 1 FROM t", "SELECT STRPOS(s, 'b') FROM t"),
        ("SELECT STRPOS(s, 'b') - 2 FROM t", "SELECT (STRPOS(s, 'b') + 1) - 2 FROM t"),
    ],
)
def test_parser_reads_standard_semantics(sql: str, expected: str) -> None:
    assert sqlglot.transpile(sql, read="pinot", write="pinot")[0] == expected


@pytest.mark.parametrize(
    "sql",
    [
        # Pinot's broker accepts ingestion and SET statements.
        "INSERT INTO t FROM FILE 's3://bucket/path'",
        "SET useMultistageEngine = true",
        "SET timeoutMs = 1; SELECT a FROM t",
        # Statements the dialect does not parse become Commands and are refused.
        "SHOW TABLES",
        "EXPLAIN PLAN FOR SELECT a FROM t",
        "REFRESH t",
        "FOOBAR something",
        "DESCRIBE t",
        "DELETE FROM t",
        "DROP TABLE t",
    ],
)
def test_read_only_policy_refuses_non_queries(sql: str) -> None:
    with pytest.raises(NotReadOnlyError):
        check_read_only_query(sql, "pinot")


def test_read_only_policy_refuses_pinot_option_clause() -> None:
    # The single-stage engine's OPTION(...) clause does not parse at all.
    with pytest.raises(sqlglot.errors.ParseError):
        check_read_only_query("SELECT a FROM t OPTION(timeoutMs=1)", "pinot")


# --- client settings ---------------------------------------------------------


def test_client_kwargs() -> None:
    kwargs = pinot_connector._build_client_kwargs(
        _info(
            port="8000",
            user="admin",
            password=SecretStr("secret"),
            secure=True,
            database="analytics",
        )
    )
    assert kwargs == {
        "base_url": "https://broker:8000",
        "timeout": pinot_connector._DEFAULT_TIMEOUT_S,
        "headers": {"Content-Type": "application/json", "database": "analytics"},
        "auth": ("admin", "secret"),
    }


def test_default_database_sends_no_header() -> None:
    kwargs = pinot_connector._build_client_kwargs(_info(database="default"))
    assert "database" not in kwargs["headers"]
    assert "auth" not in kwargs


def test_query_options_enable_null_handling() -> None:
    assert pinot_connector._query_options(_info()) == {
        "useMultistageEngine": "true",
        "enableNullHandling": "true",
    }
    assert pinot_connector._query_options(
        _info(use_multistage_engine=False, query_options={"timeoutMs": "5000"})
    ) == {
        "useMultistageEngine": "false",
        "enableNullHandling": "true",
        "timeoutMs": "5000",
    }


@pytest.mark.parametrize(
    "info,multistage",
    [
        ({}, True),
        ({"use_multistage_engine": False}, False),
        # An override in query_options decides the engine, and so the limit path.
        ({"query_options": {"useMultistageEngine": "false"}}, False),
        (
            {
                "use_multistage_engine": False,
                "query_options": {"useMultistageEngine": "TRUE"},
            },
            True,
        ),
        # Option names are case-insensitive in Pinot; one entry is sent.
        ({"query_options": {"usemultistageengine": "false"}}, False),
        # Whitespace is normalized before sending; Pinot would read " true" as false.
        (
            {
                "use_multistage_engine": False,
                "query_options": {"useMultistageEngine": " true"},
            },
            True,
        ),
    ],
)
def test_engine_follows_effective_query_options(info: dict, multistage: bool) -> None:
    options = pinot_connector._query_options(_info(**info))
    assert pinot_connector._uses_multistage_engine(options) is multistage
    # The broker receives the same decision, once, as a plain true/false.
    assert options["useMultistageEngine"] == str(multistage).lower()
    assert [k for k in options if k.lower() == "usemultistageengine"] == [
        "useMultistageEngine"
    ]


# --- result conversion -------------------------------------------------------


def _result(names, types, rows) -> dict:
    return {
        "resultTable": {
            "dataSchema": {"columnNames": names, "columnDataTypes": types},
            "rows": rows,
        },
        "exceptions": [],
    }


def test_arrow_types_follow_pinot_schema() -> None:
    # Values as the broker writes them in its JSON response.
    data = _result(
        ["i", "l", "d", "b", "ts", "s", "mv", "bd", "tsa"],
        [
            "INT",
            "LONG",
            "DOUBLE",
            "BOOLEAN",
            "TIMESTAMP",
            "STRING",
            "STRING_ARRAY",
            "BIG_DECIMAL",
            "TIMESTAMP_ARRAY",
        ],
        [
            [
                1,
                9007199254740993,
                1.5,
                True,
                "2014-01-01 00:00:00.0",
                "a",
                ["x", "y"],
                "1.50",
                ["2014-01-01 12:30:45.123"],
            ],
            [None] * 9,
        ],
    )
    table = pinot_connector._build_arrow_table(data["resultTable"])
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
            ("tsa", pa.list_(pa.timestamp("ms"))),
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
        "tsa": [dt.datetime(2014, 1, 1, 12, 30, 45, 123000)],
    }
    assert table.to_pylist()[1] == dict.fromkeys(table.column_names)


def test_unknown_type_falls_back_to_string() -> None:
    data = _result(["x"], ["SOMETHING_NEW"], [[42]])
    table = pinot_connector._build_arrow_table(data["resultTable"])
    assert table.schema.field("x").type == pa.string()
    assert table.column("x").to_pylist() == ["42"]


# --- query / dry run / errors ------------------------------------------------


def _connector(
    handler, multistage: bool = True
) -> tuple[pinot_connector.PinotConnector, list[dict]]:
    """A connector whose broker is ``handler``; returns it and the posted bodies."""
    sent: list[dict] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return handler(request)

    options = pinot_connector._query_options(_info(use_multistage_engine=multistage))
    connector = object.__new__(pinot_connector.PinotConnector)
    connector._httpx = httpx
    connector._multistage = pinot_connector._uses_multistage_engine(options)
    connector._options = ";".join(f"{k}={v}" for k, v in options.items())
    connector.connection = httpx.Client(
        base_url="http://broker:8099", transport=httpx.MockTransport(record)
    )
    connector._closed = False
    connector.dialect = "pinot"
    return connector, sent


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=_result(["n"], ["LONG"], [[1]]))


def _pinot_error(code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"exceptions": [{"errorCode": code, "message": "boom"}]}
        )

    return handler


def test_query_posts_sql_with_options() -> None:
    connector, sent = _connector(_ok)
    table = connector.query("SELECT n FROM t;")
    assert table.column("n").to_pylist() == [1]
    assert sent == [
        {
            "sql": "SELECT n FROM t",
            "queryOptions": "useMultistageEngine=true;enableNullHandling=true",
        }
    ]


def test_limit_wraps_on_multistage_engine() -> None:
    connector, sent = _connector(_ok)
    connector.query("SELECT n FROM t;", limit=5)
    assert sent[0]["sql"] == "SELECT * FROM (\nSELECT n FROM t\n) AS _sub LIMIT 5"


def _rows(count: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_result(["n"], ["LONG"], [[i] for i in range(count)])
        )

    return handler


def test_limit_on_single_stage_engine_edits_sql_as_text() -> None:
    # Already-generated Pinot SQL must not be parsed and regenerated: that
    # would translate STRPOS a second time (STRPOS(...) + 1 + 1).
    connector, sent = _connector(_rows(3), multistage=False)
    table = connector.query("SELECT STRPOS(s, 'b') + 1 AS p FROM t", limit=5)
    assert sent[0]["sql"] == "SELECT STRPOS(s, 'b') + 1 AS p FROM t\nLIMIT 5"
    assert table.num_rows == 3


def test_single_stage_engine_keeps_the_query_limit_and_cuts_the_result() -> None:
    connector, sent = _connector(_rows(100), multistage=False)
    table = connector.query("SELECT n FROM t LIMIT 100", limit=5)
    assert sent[0]["sql"] == "SELECT n FROM t LIMIT 100"
    assert table.column("n").to_pylist() == [0, 1, 2, 3, 4]


def test_dry_run_uses_explain() -> None:
    connector, sent = _connector(_ok)
    connector.dry_run("SELECT n FROM t;")
    assert sent[0]["sql"] == "EXPLAIN PLAN FOR SELECT n FROM t"


def test_sql_errors_are_invalid_sql() -> None:
    connector, _ = _connector(_pinot_error(710))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT nope FROM t")
    assert exc.value.error_code == ErrorCode.INVALID_SQL
    assert exc.value.phase == ErrorPhase.SQL_EXECUTION
    assert "boom" in str(exc.value)


@pytest.mark.parametrize("code", [230, 235, 410, 425])
def test_unavailable_cluster_is_a_connection_error(code: int) -> None:
    # 230 ServerTableMissing, 235 ServerSegmentMissing,
    # 410 BrokerResourceMissing, 425 BrokerRequestSend
    connector, _ = _connector(_pinot_error(code))
    with pytest.raises(WrenError) as exc:
        connector.dry_run("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GET_CONNECTION_ERROR
    assert exc.value.phase == ErrorPhase.SQL_DRY_RUN


def test_pinot_timeout_raises_timeout_error() -> None:
    connector, _ = _connector(_pinot_error(250))
    with pytest.raises(TimeoutError):
        connector.query("SELECT n FROM t")


def test_http_error_is_a_connection_error() -> None:
    connector, _ = _connector(lambda request: httpx.Response(401, text="no"))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GET_CONNECTION_ERROR
    assert "401" in str(exc.value)


def test_unreachable_broker_is_a_connection_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    connector, _ = _connector(refuse)
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GET_CONNECTION_ERROR


def test_client_timeout_raises_timeout_error() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    connector, _ = _connector(slow)
    with pytest.raises(TimeoutError):
        connector.query("SELECT n FROM t")


def test_close_is_idempotent() -> None:
    connector, _ = _connector(_ok)
    connector.close()
    connector.close()
    assert connector.connection is None
