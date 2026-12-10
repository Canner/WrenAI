"""Unit tests for the Apache Pinot connector and dialect (no Pinot needed)."""

from __future__ import annotations

import datetime as dt
import decimal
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
        # Pinot's ROUND(x, n) rounds to a multiple of n; ROUND_DECIMAL is the
        # standard round.
        (
            "trino",
            "SELECT ROUND(x, 2), ROUND(x) FROM t",
            "SELECT ROUND_DECIMAL(x, 2), ROUND_DECIMAL(x) FROM t",
        ),
        # BIG_DECIMAL takes no precision or scale (documented on the dialect).
        (
            "trino",
            "SELECT CAST(x AS DECIMAL(10, 2)) FROM t",
            "SELECT CAST(x AS BIG_DECIMAL) FROM t",
        ),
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
    ["SELECT STRPOS(s, 'a', 2) FROM t", "SELECT STRPOS(s, 'a', 2) - 1 FROM t"],
)
def test_strpos_with_occurrence_is_refused(sql: str) -> None:
    # Pinot's STRPOS has no start position or occurrence. Dropping the argument
    # would return the first match instead, so generation fails.
    with pytest.raises(sqlglot.errors.UnsupportedError):
        sqlglot.transpile(sql, read="pinot", write="pinot")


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


@pytest.mark.parametrize(
    ("query_options", "expected"),
    [
        (None, pinot_connector._DEFAULT_TIMEOUT_S),
        ({"timeoutMs": "120000"}, 130.0),
        ({"TIMEOUTMS": "5000"}, 15.0),
        ({"timeoutMs": "soon"}, pinot_connector._DEFAULT_TIMEOUT_S),
        ({"timeoutMs": "0"}, pinot_connector._DEFAULT_TIMEOUT_S),
    ],
)
def test_client_timeout_follows_timeout_ms(query_options, expected) -> None:
    kwargs = pinot_connector._build_client_kwargs(_info(query_options=query_options))
    assert kwargs["timeout"] == expected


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
        _info(query_options={"timeoutMs": "5000"})
    ) == {
        "useMultistageEngine": "true",
        "enableNullHandling": "true",
        "timeoutMs": "5000",
    }


@pytest.mark.parametrize(
    "query_options",
    [
        {"useMultistageEngine": "TRUE"},
        # Option names are case-insensitive in Pinot; one entry is sent.
        {"usemultistageengine": "true"},
        # Pinot would read " true" as false; it is sent as a plain "true".
        {"useMultistageEngine": " true"},
    ],
)
def test_multistage_engine_option_is_normalized(query_options: dict) -> None:
    options = pinot_connector._query_options(_info(query_options=query_options))
    assert [
        (k, v) for k, v in options.items() if k.lower() == "usemultistageengine"
    ] == [("useMultistageEngine", "true")]


@pytest.mark.parametrize("value", ["false", "FALSE", "", "yes"])
def test_single_stage_engine_is_refused(value: str) -> None:
    # Wren's model queries use CTEs, which the single-stage engine cannot run,
    # and it cuts a result without a limit to 10 rows.
    with pytest.raises(WrenError) as exc:
        pinot_connector._query_options(
            _info(query_options={"useMultistageEngine": value})
        )
    assert exc.value.error_code == ErrorCode.INVALID_CONNECTION_INFO
    assert "multi-stage" in str(exc.value)


def test_engine_setting_is_not_a_connection_field() -> None:
    assert "use_multistage_engine" not in PinotConnectionInfo.model_fields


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
            ("bd", pa.decimal128(38, 1)),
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
        "bd": decimal.Decimal("1.5"),
        "tsa": [dt.datetime(2014, 1, 1, 12, 30, 45, 123000)],
    }
    assert table.to_pylist()[1] == dict.fromkeys(table.column_names)


def test_decimal_scale_is_the_largest_among_the_values() -> None:
    # A cast literal comes back with hundreds of trailing zeros; they are
    # dropped before the scale is chosen.
    data = _result(
        ["bd"],
        ["BIG_DECIMAL"],
        [["1.255"], ["12345678901234567890.123456789"], ["100"], ["1." + "0" * 400]],
    )
    column = pinot_connector._build_arrow_table(data["resultTable"]).column("bd")
    assert column.type == pa.decimal128(38, 9)
    assert column.to_pylist() == [
        decimal.Decimal("1.255"),
        decimal.Decimal("12345678901234567890.123456789"),
        decimal.Decimal("100"),
        decimal.Decimal("1"),
    ]


@pytest.mark.parametrize(
    "value",
    [
        # 39 digits do not fit decimal128.
        "1" * 30 + "." + "1" * 9,
        "NaN",
    ],
)
def test_decimal_that_does_not_fit_falls_back_to_string(value: str) -> None:
    data = _result(["bd"], ["BIG_DECIMAL"], [["1.5"], [value]])
    column = pinot_connector._build_arrow_table(data["resultTable"]).column("bd")
    assert column.type == pa.string()
    assert column.to_pylist() == ["1.5", value]


def test_all_null_decimal_column() -> None:
    data = _result(["bd"], ["BIG_DECIMAL"], [[None]])
    column = pinot_connector._build_arrow_table(data["resultTable"]).column("bd")
    assert column.type == pa.decimal128(38, 0)
    assert column.to_pylist() == [None]


def test_unknown_type_falls_back_to_string() -> None:
    data = _result(["x"], ["SOMETHING_NEW"], [[42]])
    table = pinot_connector._build_arrow_table(data["resultTable"])
    assert table.schema.field("x").type == pa.string()
    assert table.column("x").to_pylist() == ["42"]


# --- query / dry run / errors ------------------------------------------------


def _connector(handler) -> tuple[pinot_connector.PinotConnector, list[dict]]:
    """A connector whose broker is ``handler``; returns it and the posted bodies."""
    sent: list[dict] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return handler(request)

    options = pinot_connector._query_options(_info())
    connector = object.__new__(pinot_connector.PinotConnector)
    connector._httpx = httpx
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


@pytest.mark.parametrize(
    "sql,expected",
    [
        # No limit of its own: the limit is appended, not wrapped, because
        # Pinot drops an ORDER BY inside a subquery without a LIMIT.
        ("SELECT n FROM t;", "SELECT n FROM t\nLIMIT 5"),
        (
            "SELECT n FROM t ORDER BY n DESC",
            "SELECT n FROM t ORDER BY n DESC\nLIMIT 5",
        ),
        (
            "WITH m AS (SELECT n FROM t) SELECT n FROM m ORDER BY n -- top",
            "WITH m AS (SELECT n FROM t) SELECT n FROM m ORDER BY n -- top\nLIMIT 5",
        ),
        # Its own LIMIT or OFFSET: wrapped, and the inner LIMIT keeps the order.
        (
            "SELECT n FROM t ORDER BY n LIMIT 100",
            "SELECT * FROM (\nSELECT n FROM t ORDER BY n LIMIT 100\n) AS _sub LIMIT 5",
        ),
        (
            "SELECT n FROM t ORDER BY n LIMIT 10 OFFSET 2",
            "SELECT * FROM (\nSELECT n FROM t ORDER BY n LIMIT 10 OFFSET 2\n) AS _sub LIMIT 5",
        ),
    ],
)
def test_limit_placement(sql: str, expected: str) -> None:
    connector, sent = _connector(_ok)
    connector.query(sql, limit=5)
    assert sent[0]["sql"] == expected


def test_limit_edits_sql_as_text() -> None:
    # Already-generated Pinot SQL must not be parsed and regenerated: that
    # would translate STRPOS a second time (STRPOS(...) + 1 + 1).
    connector, sent = _connector(_ok)
    connector.query("SELECT STRPOS(s, 'b') + 1 AS p FROM t", limit=5)
    assert sent[0]["sql"] == "SELECT STRPOS(s, 'b') + 1 AS p FROM t\nLIMIT 5"


def test_unparseable_sql_is_wrapped() -> None:
    connector, sent = _connector(_ok)
    connector.query("SELECT n FROM t WHERE (", limit=5)
    assert (
        sent[0]["sql"] == "SELECT * FROM (\nSELECT n FROM t WHERE (\n) AS _sub LIMIT 5"
    )


def test_dry_run_uses_explain() -> None:
    connector, sent = _connector(_ok)
    connector.dry_run("SELECT n FROM t;")
    assert sent[0]["sql"] == "EXPLAIN PLAN FOR SELECT n FROM t"


@pytest.mark.parametrize("code", [150, 190, 191, 700, 710, 720])
def test_sql_errors_are_invalid_sql(code: int) -> None:
    connector, _ = _connector(_pinot_error(code))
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


@pytest.mark.parametrize("code", [180, 429])
def test_refused_query_is_not_invalid_sql(code: int) -> None:
    # 180 access denied, 429 too many requests: the SQL may be fine.
    connector, _ = _connector(_pinot_error(code))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GET_CONNECTION_ERROR
    assert "boom" in str(exc.value)


@pytest.mark.parametrize("code", [160, 200, 245, 450, 503, 1000])
def test_execution_errors_are_not_invalid_sql(code: int) -> None:
    # 245 resource limit, 450 internal, 503 cancelled: rewriting the SQL
    # would not help.
    connector, _ = _connector(_pinot_error(code))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GENERIC_EXTERNAL_ERROR
    assert "boom" in str(exc.value)


def _flagged(**flags):
    def handler(request: httpx.Request) -> httpx.Response:
        body = _result(["n"], ["LONG"], [[1]])
        body.update(exceptions=[], **flags)
        return httpx.Response(200, json=body)

    return handler


@pytest.mark.parametrize(
    "flags",
    [
        {"partialResult": True, "numGroupsLimitReached": True},
        {"partialResult": True},
        {"numGroupsLimitReached": True},
        {"partialResult": True, "maxRowsInJoinReached": True},
        {"maxRowsInWindowReached": True},
    ],
)
def test_partial_result_is_an_error(flags: dict) -> None:
    # Pinot answers HTTP 200 with no exception when it cuts a result short.
    connector, _ = _connector(_flagged(**flags))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n, count(*) FROM t GROUP BY n")
    assert exc.value.error_code == ErrorCode.GENERIC_EXTERNAL_ERROR
    assert exc.value.phase == ErrorPhase.SQL_EXECUTION
    for flag in flags:
        assert flag in str(exc.value)


def test_complete_result_with_flags_false() -> None:
    connector, _ = _connector(
        _flagged(
            partialResult=False,
            numGroupsLimitReached=False,
            # Only a warning: the result is still complete.
            numGroupsWarningLimitReached=True,
        )
    )
    assert connector.query("SELECT n FROM t").column("n").to_pylist() == [1]


def test_pinot_timeout_raises_timeout_error() -> None:
    connector, _ = _connector(_pinot_error(250))
    with pytest.raises(TimeoutError):
        connector.query("SELECT n FROM t")


def test_http_error_is_a_connection_error() -> None:
    connector, _ = _connector(
        lambda request: httpx.Response(401, text="Invalid credentials")
    )
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.error_code == ErrorCode.GET_CONNECTION_ERROR
    assert (
        exc.value.message == "The Pinot broker returned HTTP 401: Invalid credentials"
    )


def test_http_error_body_is_truncated() -> None:
    connector, _ = _connector(lambda request: httpx.Response(500, text="x" * 2000))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.message == (
        "The Pinot broker returned HTTP 500: "
        + "x" * pinot_connector._MAX_ERROR_BODY
        + "..."
    )


def test_http_error_without_body() -> None:
    connector, _ = _connector(lambda request: httpx.Response(503))
    with pytest.raises(WrenError) as exc:
        connector.query("SELECT n FROM t")
    assert exc.value.message == "The Pinot broker returned HTTP 503"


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
