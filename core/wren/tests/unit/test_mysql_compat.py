"""MySQL translation of dialect-neutral SQL, no database required.

Every case goes through ``CTERewriter.rewrite``, the path ``WrenEngine.dry_plan``
takes, and asserts on the SQL it returns. Before ``mysql_compat``,
``DATE_TRUNC('hour', ts)`` came back as ``DATE(ts)``.
"""

from __future__ import annotations

import base64

import orjson
import pytest

from wren.mdl import get_session_context
from wren.mdl.cte_rewriter import CTERewriter
from wren.model.data_source import DataSource

pytestmark = pytest.mark.unit

_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "events",
            "tableReference": {"schema": "shop", "table": "events"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "ts", "type": "timestamp"},
                {
                    "name": "ts_hour",
                    "type": "timestamp",
                    "isCalculated": True,
                    "expression": "date_trunc('hour', ts)",
                },
            ],
            "primaryKey": "id",
        }
    ],
    "views": [
        {
            "name": "hourly",
            "statement": "SELECT DATE_TRUNC('hour', ts) AS h FROM events",
        }
    ],
}

_HOUR = "CAST(DATE_FORMAT({}, '%Y-%m-%d %H:00:00') AS DATETIME)"
_MINUTE = "CAST(DATE_FORMAT({}, '%Y-%m-%d %H:%i:00') AS DATETIME)"
_SECOND = "CAST(DATE_FORMAT({}, '%Y-%m-%d %H:%i:%s') AS DATETIME)"


def _rewrite(sql: str, data_source: DataSource = DataSource.mysql) -> str:
    manifest = base64.b64encode(orjson.dumps(_MANIFEST)).decode()
    ctx = get_session_context(manifest, None, None, data_source.name)
    return CTERewriter(manifest, ctx, data_source, fallback=False).rewrite(sql)


@pytest.mark.parametrize(
    ("unit", "expected"),
    [("hour", _HOUR), ("MINUTE", _MINUTE), ("second", _SECOND)],
)
def test_time_units_keep_the_time(unit, expected):
    out = _rewrite(
        f"SELECT DATE_TRUNC('{unit}', ts) AS t, COUNT(*) FROM events GROUP BY 1"
    )
    assert f"SELECT {expected.format('ts')} AS t, COUNT(*) FROM events" in out
    assert "DATE(ts)" not in out


def test_calculated_column():
    out = _rewrite("SELECT ts_hour FROM events")
    assert f"{_HOUR.format('events.ts')} AS ts_hour" in out


def test_view_statement():
    out = _rewrite("SELECT h FROM hourly")
    assert f"{_HOUR.format('ts')} AS h" in out


def test_query_without_a_model():
    assert _rewrite("SELECT DATE_TRUNC('hour', NOW())") == (
        f"SELECT {_HOUR.format('NOW()')}"
    )


def test_nested_date_trunc():
    out = _rewrite("SELECT DATE_TRUNC('hour', DATE_TRUNC('minute', ts)) FROM events")
    assert _HOUR.format(_MINUTE.format("ts")) in out


def test_day_and_larger_units_are_unchanged():
    out = _rewrite(
        "SELECT DATE_TRUNC('day', ts) AS d, DATE_TRUNC('year', ts) AS y FROM events"
    )
    assert "DATE(ts) AS d" in out
    assert "STR_TO_DATE(CONCAT(YEAR(ts), ' 1 1'), '%Y %c %e') AS y" in out
    assert "DATE_FORMAT" not in out


def test_doris_keeps_its_native_date_trunc():
    out = _rewrite("SELECT DATE_TRUNC('hour', ts) AS h FROM events", DataSource.doris)
    assert "DATE_TRUNC(ts, 'HOUR') AS h" in out
