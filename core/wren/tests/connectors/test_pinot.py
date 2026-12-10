"""Apache Pinot connector tests.

Uses ``testcontainers`` to start Pinot's empty QuickStart (controller, broker,
server and minion in one container), creates TPCH-shaped ``orders`` and
``customer`` tables through the controller API, and loads fabricated rows with
the controller's ``ingestFromFile`` endpoint (no network downloads).

The Pinot-specific tests at the bottom guard the reason Pinot has its own
dialect: SQL must be written the way Pinot spells it (``STDDEV_SAMP``,
``DISTINCTCOUNTHLL``, three-argument ``DATEDIFF``) and keep its standard
meaning (``CONCAT``, ``STRPOS``), and Pinot's broker also accepts
``INSERT INTO ... FROM FILE``, which Wren must refuse. A small ``nullable``
table, queried through the connector directly, checks NULL semantics, a GROUP BY
past numGroupsLimit must fail rather than return some of the groups, and a
``mixed`` table with camelCase columns (as Pinot schemas often have) and a
BIG_DECIMAL column is queried through a model.
"""

from __future__ import annotations

import base64
import datetime as _dt
import decimal
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import orjson
import pyarrow as pa
import pytest
from testcontainers.core.container import DockerContainer

from tests.suite.manifests import make_tpch_manifest
from tests.suite.query import WrenQueryTestSuite
from wren import WrenEngine
from wren.model.data_source import DataSource
from wren.model.error import ErrorCode, ErrorPhase, WrenError

pytestmark = pytest.mark.pinot

_IMAGE = "apachepinot/pinot:1.6.0"
_BROKER_PORT = 8000
_CONTROLLER_PORT = 9000
_ORDER_COUNT = 15000
_CUSTOMER_COUNT = 1500
_ORDER_STATUSES = ("O", "F", "P")
_BASE_DATE = _dt.datetime(1992, 1, 1, tzinfo=_dt.timezone.utc)

_ORDERS_SCHEMA = {
    "schemaName": "orders",
    "dimensionFieldSpecs": [
        {"name": "o_orderkey", "dataType": "INT"},
        {"name": "o_custkey", "dataType": "INT"},
        {"name": "o_orderstatus", "dataType": "STRING"},
    ],
    "metricFieldSpecs": [{"name": "o_totalprice", "dataType": "DOUBLE"}],
    "dateTimeFieldSpecs": [
        {
            "name": "o_orderdate",
            "dataType": "TIMESTAMP",
            "format": "1:MILLISECONDS:TIMESTAMP",
            "granularity": "1:DAYS",
        }
    ],
}
_CUSTOMER_SCHEMA = {
    "schemaName": "customer",
    "dimensionFieldSpecs": [
        {"name": "c_custkey", "dataType": "INT"},
        {"name": "c_name", "dataType": "STRING"},
    ],
}


# Records nulls in its segments, so IS NULL and COUNT(col) see them.
_NULLABLE_SCHEMA = {
    "schemaName": "nullable",
    "enableColumnBasedNullHandling": True,
    "dimensionFieldSpecs": [
        {"name": "k", "dataType": "INT"},
        {"name": "v", "dataType": "INT"},
    ],
}
_NULLABLE_ROWS = [{"k": 1, "v": 10}, {"k": 2, "v": None}, {"k": 3, "v": None}]

_MIXED_SCHEMA = {
    "schemaName": "mixed",
    "dimensionFieldSpecs": [
        {"name": "UserId", "dataType": "INT"},
        {"name": "DaysSinceEpoch", "dataType": "INT"},
        {"name": "Price", "dataType": "BIG_DECIMAL"},
    ],
}
_MIXED_CSV = (
    "UserId,DaysSinceEpoch,Price\n"
    "1,19000,1.255\n"
    "2,19001,12345678901234567890.123456789\n"
    "3,19002,3\n"
)
_MIXED_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "mixed",
            "tableReference": {"schema": "default", "table": "mixed"},
            "columns": [
                {"name": "UserId", "type": "integer"},
                {"name": "DaysSinceEpoch", "type": "integer"},
                {"name": "Price", "type": "decimal"},
            ],
            "primaryKey": "UserId",
        }
    ],
}


def _table_config(name: str) -> dict:
    return {
        "tableName": name,
        "tableType": "OFFLINE",
        "segmentsConfig": {"replication": "1"},
        "tenants": {},
        "tableIndexConfig": {"loadMode": "MMAP"},
        "metadata": {},
    }


def _make_fixture_csv() -> tuple[str, str]:
    """Fabricate TPCH-shaped orders + customer rows without network access.

    Row counts match TPCH sf=0.01 so the shared ``WrenQueryTestSuite``
    assertions (15000 orders, 1500 customers, first orderkey == 1) hold.
    """
    customers = ["c_custkey,c_name"] + [
        f"{i},Customer#{i:09d}" for i in range(1, _CUSTOMER_COUNT + 1)
    ]
    orders = ["o_orderkey,o_custkey,o_orderstatus,o_totalprice,o_orderdate"]
    for i in range(1, _ORDER_COUNT + 1):
        day = _BASE_DATE + _dt.timedelta(days=i % 3650)
        orders.append(
            f"{i},{((i - 1) % _CUSTOMER_COUNT) + 1},"
            f"{_ORDER_STATUSES[i % len(_ORDER_STATUSES)]},{float(100 + i)},"
            f"{int(day.timestamp() * 1000)}"
        )
    return "\n".join(orders) + "\n", "\n".join(customers) + "\n"


class _PinotContainer(DockerContainer):
    """Pinot's empty QuickStart: every component in one container."""

    def __init__(self, image: str = _IMAGE):
        super().__init__(image)
        self.with_command("QuickStart -type EMPTY")
        self.with_env("JAVA_OPTS", "-Xms1G -Xmx2G")
        self.with_exposed_ports(_BROKER_PORT, _CONTROLLER_PORT)

    def url(self, port: int) -> str:
        return f"http://{self.get_container_host_ip()}:{self.get_exposed_port(port)}"


def _post_json(url: str, body: dict) -> dict:
    request = urllib.request.Request(
        url, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def _ingest(controller: str, table: str, text: str, input_format: str = "csv") -> None:
    boundary = "wren-pinot-test"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{table}.{input_format}"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        f"{text}\r\n--{boundary}--\r\n"
    ).encode()
    query = urllib.parse.urlencode(
        {
            "tableNameWithType": f"{table}_OFFLINE",
            "batchConfigMapStr": json.dumps({"inputFormat": input_format}),
        }
    )
    request = urllib.request.Request(
        f"{controller}/ingestFromFile?{query}",
        body,
        {"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        response.read()


def _broker_count(broker: str, table: str) -> int | None:
    try:
        data = _post_json(
            f"{broker}/query/sql", {"sql": f"SELECT COUNT(*) FROM {table}"}
        )
    except Exception:  # noqa: BLE001
        return None
    rows = (data.get("resultTable") or {}).get("rows") or []
    return rows[0][0] if rows else None


def _wait_for(predicate, what: str, timeout: float = 300.0) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            if predicate():
                return
        except Exception as e:  # noqa: BLE001
            last_error = e
        time.sleep(2)
    raise RuntimeError(f"Pinot did not become ready: {what}") from last_error


def _health(url: str) -> bool:
    with urllib.request.urlopen(f"{url}/health", timeout=5) as response:
        return response.status == 200


def _create_table(controller: str, name: str, timeout: float = 300.0) -> None:
    # The controller and broker report healthy before the server has
    # registered, and until it has, creating a table fails with HTTP 400
    # ("No instance found with tag: DefaultTenant_OFFLINE"). Retry only that
    # error; any other is raised with the controller's message.
    deadline = time.time() + timeout
    while True:
        try:
            _post_json(f"{controller}/tables", _table_config(name))
            return
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            waiting = e.code == 400 and "No instance found" in detail
            if not waiting or time.time() >= deadline:
                raise RuntimeError(
                    f"Could not create Pinot table {name}: HTTP {e.code} {detail}"
                ) from e
        time.sleep(2)


def _load_tpch(controller: str, broker: str) -> None:
    orders_csv, customer_csv = _make_fixture_csv()
    for schema, rows, count in (
        (_ORDERS_SCHEMA, orders_csv, _ORDER_COUNT),
        (_CUSTOMER_SCHEMA, customer_csv, _CUSTOMER_COUNT),
    ):
        name = schema["schemaName"]
        _post_json(f"{controller}/schemas", schema)
        _create_table(controller, name)
        _ingest(controller, name, rows)
        _wait_for(
            lambda name=name, count=count: _broker_count(broker, name) == count, name
        )
    _post_json(f"{controller}/schemas", _NULLABLE_SCHEMA)
    _create_table(controller, "nullable")
    rows = "\n".join(json.dumps(row) for row in _NULLABLE_ROWS)
    _ingest(controller, "nullable", rows, input_format="json")
    _wait_for(lambda: _broker_count(broker, "nullable") == 3, "nullable")
    _post_json(f"{controller}/schemas", _MIXED_SCHEMA)
    _create_table(controller, "mixed")
    _ingest(controller, "mixed", _MIXED_CSV)
    _wait_for(lambda: _broker_count(broker, "mixed") == 3, "mixed")


@pytest.fixture(scope="module")
def _pinot_endpoint():
    """Start Pinot once per module and load the fixture data."""
    with _PinotContainer() as pinot:
        controller = pinot.url(_CONTROLLER_PORT)
        broker = pinot.url(_BROKER_PORT)
        _wait_for(
            lambda: _health(controller) and _health(broker), "controller and broker"
        )
        _load_tpch(controller, broker)
        yield pinot.get_container_host_ip(), int(pinot.get_exposed_port(_BROKER_PORT))


class TestPinot(WrenQueryTestSuite):
    # Pinot's default logical database is named "default".
    manifest = make_tpch_manifest(table_catalog=None, table_schema="default")

    @pytest.fixture(scope="class")
    def engine(self, _pinot_endpoint) -> WrenEngine:  # type: ignore[override]
        host, port = _pinot_endpoint
        conn_info = {"host": host, "port": str(port)}
        manifest_str = base64.b64encode(orjson.dumps(self.manifest)).decode()
        with WrenEngine(manifest_str, DataSource.pinot, conn_info, fallback=False) as e:
            yield e

    # ------------------------------------------------------------------
    # Pinot-specific dialect tests
    # ------------------------------------------------------------------

    def test_stddev_is_written_as_stddev_samp(self, engine: WrenEngine) -> None:
        sql = 'SELECT stddev(o_totalprice) AS s FROM "orders"'
        assert "STDDEV_SAMP" in engine.dry_plan(sql).upper()
        result = engine.query(sql)
        assert result["s"][0].as_py() > 0

    def test_approx_distinct_is_written_as_distinctcounthll(
        self, engine: WrenEngine
    ) -> None:
        sql = 'SELECT approx_distinct(o_custkey) AS n FROM "orders"'
        assert "DISTINCTCOUNTHLL" in engine.dry_plan(sql).upper()
        # HyperLogLog is approximate, and Pinot's default precision (log2m=8)
        # has a standard error of about 6.5%; allow three times that.
        n = engine.query(sql)["n"][0].as_py()
        assert abs(n - _CUSTOMER_COUNT) < 0.2 * _CUSTOMER_COUNT

    def test_concat_and_strpos_keep_their_standard_meaning(
        self, engine: WrenEngine
    ) -> None:
        # User SQL is parsed with standard meanings: three-argument CONCAT
        # joins three strings (Pinot's own CONCAT would read the third as a
        # separator), and STRPOS is 1-based with 0 for absent (Pinot's is
        # 0-based with -1).
        sql = (
            "SELECT concat(cast(o_orderkey as varchar), '-', cast(o_custkey as varchar))"
            " AS k, strpos(o_orderstatus, 'O') AS p, strpos(o_orderstatus, 'Z') AS z"
            ' FROM "orders" WHERE o_orderkey = 3'
        )
        row = engine.query(sql).to_pylist()[0]
        assert row == {"k": "3-3", "p": 1, "z": 0}

    def test_round_keeps_its_standard_meaning(self, engine: WrenEngine) -> None:
        # Pinot's own ROUND(x, 2) rounds to a multiple of 2 (14.71 -> 14).
        sql = (
            'SELECT round(o_totalprice / 7, 2) AS r FROM "orders" WHERE o_orderkey = 3'
        )
        assert engine.query(sql)["r"][0].as_py() == pytest.approx(14.71)

    def test_strpos_with_occurrence_is_refused(self, engine: WrenEngine) -> None:
        with pytest.raises(WrenError) as exc:
            engine.query("SELECT strpos(o_orderstatus, 'O', 2) AS p FROM \"orders\"")
        assert "STRPOS" in str(exc.value)

    def test_limit_keeps_order_by(self, engine: WrenEngine) -> None:
        sql = 'SELECT o_orderkey FROM "orders" ORDER BY o_orderkey DESC'
        keys = engine.query(sql, limit=5)["o_orderkey"].to_pylist()
        assert keys == list(range(_ORDER_COUNT, _ORDER_COUNT - 5, -1))

    def test_limit_on_query_with_its_own_limit(self, engine: WrenEngine) -> None:
        sql = 'SELECT o_orderkey FROM "orders" ORDER BY o_orderkey DESC LIMIT 100'
        keys = engine.query(sql, limit=5)["o_orderkey"].to_pylist()
        assert keys == list(range(_ORDER_COUNT, _ORDER_COUNT - 5, -1))

    def test_query_without_limit_returns_every_row(self, engine: WrenEngine) -> None:
        # The single-stage engine would add LIMIT 10; the multi-stage one,
        # used by default, must not.
        result = engine.query('SELECT o_orderkey FROM "orders"', limit=None)
        assert result.num_rows == _ORDER_COUNT

    def test_ingestion_statement_is_refused(self, engine: WrenEngine) -> None:
        with pytest.raises(WrenError) as exc:
            engine.query("INSERT INTO \"orders\" FROM FILE 'file:///tmp/nothing'")
        assert exc.value.error_code == ErrorCode.BLOCKED_STATEMENT
        assert exc.value.phase == ErrorPhase.SQL_POLICY_CHECK


def test_mixed_case_columns_and_decimals_through_a_model(_pinot_endpoint) -> None:
    host, port = _pinot_endpoint
    conn_info = {"host": host, "port": str(port)}
    manifest_str = base64.b64encode(orjson.dumps(_MIXED_MANIFEST)).decode()
    with WrenEngine(manifest_str, DataSource.pinot, conn_info, fallback=False) as e:
        table = e.query(
            'SELECT "UserId", "DaysSinceEpoch", "Price" FROM "mixed"'
            ' WHERE "DaysSinceEpoch" > 19000 ORDER BY "UserId"'
        )
    assert table.column_names == ["UserId", "DaysSinceEpoch", "Price"]
    assert table.schema.field("Price").type == pa.decimal128(38, 9)
    assert table.to_pylist() == [
        {
            "UserId": 2,
            "DaysSinceEpoch": 19001,
            "Price": decimal.Decimal("12345678901234567890.123456789"),
        },
        {"UserId": 3, "DaysSinceEpoch": 19002, "Price": decimal.Decimal("3")},
    ]


def test_null_handling(_pinot_endpoint) -> None:
    from wren.connector.pinot import PinotConnector  # noqa: PLC0415
    from wren.model import PinotConnectionInfo  # noqa: PLC0415

    host, port = _pinot_endpoint
    connector = PinotConnector(
        PinotConnectionInfo.model_validate({"host": host, "port": str(port)})
    )
    try:
        table = connector.query(
            "SELECT COUNT(*) AS n, COUNT(v) AS nv,"
            " SUM(CASE WHEN v IS NULL THEN 1 ELSE 0 END) AS nulls FROM nullable"
        )
        assert table.to_pylist() == [{"n": 3, "nv": 1, "nulls": 2}]
        values = connector.query("SELECT k, v FROM nullable ORDER BY k")
        assert values.column("v").to_pylist() == [10, None, None]
    finally:
        connector.close()


def test_group_by_past_num_groups_limit_is_an_error(_pinot_endpoint) -> None:
    # Pinot answers HTTP 200 with no exception when a GROUP BY hits
    # numGroupsLimit, and only flags the result as partial.
    from wren.connector.pinot import PinotConnector  # noqa: PLC0415
    from wren.model import PinotConnectionInfo  # noqa: PLC0415

    host, port = _pinot_endpoint
    sql = "SELECT o_orderkey, COUNT(*) AS n FROM orders GROUP BY o_orderkey"
    limited = PinotConnector(
        PinotConnectionInfo.model_validate(
            {"host": host, "port": str(port), "query_options": {"numGroupsLimit": "2"}}
        )
    )
    try:
        with pytest.raises(WrenError) as exc:
            limited.query(sql)
        assert exc.value.error_code == ErrorCode.GENERIC_EXTERNAL_ERROR
        assert "numGroupsLimitReached" in str(exc.value)
    finally:
        limited.close()
    connector = PinotConnector(
        PinotConnectionInfo.model_validate({"host": host, "port": str(port)})
    )
    try:
        assert connector.query(sql).num_rows > 2
    finally:
        connector.close()
