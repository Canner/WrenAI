"""Apache Pinot connector tests.

Uses ``testcontainers`` to start Pinot's empty QuickStart (controller, broker,
server and minion in one container), creates TPCH-shaped ``orders`` and
``customer`` tables through the controller API, and loads fabricated rows with
the controller's ``ingestFromFile`` endpoint (no network downloads).

The Pinot-specific tests at the bottom guard the reason Pinot has its own
dialect: SQL must be written the way Pinot spells it (``STDDEV_SAMP``,
``DISTINCTCOUNTHLL``, three-argument ``DATEDIFF``), and Pinot's broker also
accepts ``INSERT INTO ... FROM FILE``, which Wren must refuse.
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
import time
import urllib.parse
import urllib.request

import orjson
import pytest
from testcontainers.core.container import DockerContainer

from tests.suite.manifests import make_tpch_manifest
from tests.suite.query import WrenQueryTestSuite
from wren import WrenEngine
from wren.model.data_source import DataSource
from wren.model.error import WrenError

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


def _ingest_csv(controller: str, table: str, csv_text: str) -> None:
    boundary = "wren-pinot-test"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{table}.csv"\r\n'
        "Content-Type: text/csv\r\n\r\n"
        f"{csv_text}\r\n--{boundary}--\r\n"
    ).encode()
    query = urllib.parse.urlencode(
        {
            "tableNameWithType": f"{table}_OFFLINE",
            "batchConfigMapStr": json.dumps({"inputFormat": "csv"}),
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
    while time.time() < deadline:
        try:
            if predicate():
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    raise RuntimeError(f"Pinot did not become ready: {what}")


def _health(url: str) -> bool:
    with urllib.request.urlopen(f"{url}/health", timeout=5) as response:
        return response.status == 200


def _load_tpch(controller: str, broker: str) -> None:
    orders_csv, customer_csv = _make_fixture_csv()
    for schema, rows, count in (
        (_ORDERS_SCHEMA, orders_csv, _ORDER_COUNT),
        (_CUSTOMER_SCHEMA, customer_csv, _CUSTOMER_COUNT),
    ):
        name = schema["schemaName"]
        _post_json(f"{controller}/schemas", schema)
        _post_json(f"{controller}/tables", _table_config(name))
        _ingest_csv(controller, name, rows)
        _wait_for(
            lambda name=name, count=count: _broker_count(broker, name) == count, name
        )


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

    def test_pinot_concat_separator_survives_the_rewrite(
        self, engine: WrenEngine
    ) -> None:
        # Queries are written in the data source's dialect, and Pinot's CONCAT
        # takes a separator as its third argument. The MDL calculated field
        # (test_calculated_field) covers the standard CONCAT from Wren's dialect.
        sql = (
            "SELECT concat(cast(o_orderkey as varchar), cast(o_custkey as varchar), '_')"
            ' AS k FROM "orders" WHERE o_orderkey = 2'
        )
        assert engine.query(sql)["k"][0].as_py() == "2_2"

    def test_ingestion_statement_is_refused(self, engine: WrenEngine) -> None:
        with pytest.raises(WrenError):
            engine.query("INSERT INTO \"orders\" FROM FILE 'file:///tmp/nothing'")
