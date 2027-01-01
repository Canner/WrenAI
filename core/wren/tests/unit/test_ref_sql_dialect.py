"""A model's ``ref_sql`` keeps the meaning it has in the model's own dialect."""

from __future__ import annotations

import base64

import duckdb
import orjson
import pytest

from wren.engine import WrenEngine
from wren.model.error import ErrorCode, WrenError

pytestmark = pytest.mark.unit


def _plan(ref_sql: str, data_source: str, sql: str = "SELECT v FROM t", **model) -> str:
    manifest = {
        "catalog": "wren",
        "schema": "public",
        "models": [
            {
                "name": "t",
                "refSql": ref_sql,
                "columns": [
                    {"name": "v", "type": "varchar"},
                    {
                        "name": "twice",
                        "type": "varchar",
                        "isCalculated": True,
                        "expression": "concat(v, v)",
                    },
                ],
                **model,
            }
        ],
    }
    manifest_str = base64.b64encode(orjson.dumps(manifest)).decode()
    with WrenEngine(manifest_str, data_source, {}) as engine:
        return engine.dry_plan(sql)


@pytest.mark.parametrize(
    "ref_sql",
    [
        "SELECT dayofweek(DATE '2024-01-31') AS v",
        "SELECT 2 ^ 3 AS v",
        "SELECT concat('a', NULL, 'b') AS v",
        "SELECT regexp_replace('aaa', 'a', 'b') AS v",
        "SELECT [10, 20, 30][1] AS v",
        "SELECT date_diff('day', DATE '2024-01-31', DATE '2024-03-01') AS v",
        "SELECT 20240131 // 10000 AS v",
        "WITH a AS (SELECT 2 ^ 3 AS v) SELECT v FROM a; -- the end",
        "SELECT 1 ^ 2 AS v UNION ALL SELECT 2 ^ 3",
        "SELECT v FROM (VALUES (2 ^ 3)) AS x(v)",
    ],
)
def test_duckdb_ref_sql_returns_what_duckdb_returns(ref_sql: str) -> None:
    planned = _plan(ref_sql, "duckdb")
    assert duckdb.sql(planned).fetchall() == duckdb.sql(ref_sql).fetchall()


def test_calculated_column_reads_the_native_ref_sql() -> None:
    planned = _plan("SELECT [10, 20][1] AS v", "duckdb", "SELECT twice FROM t")
    assert duckdb.sql(planned).fetchall() == [("1010",)]


def test_star_and_count_over_ref_sql() -> None:
    ref_sql = "SELECT 7 // 2 AS v"
    star = duckdb.sql(_plan(ref_sql, "duckdb", "SELECT * FROM t"))
    assert star.fetchall() == [(3, "33")]
    count = duckdb.sql(_plan(ref_sql, "duckdb", "SELECT count(*) FROM t"))
    assert count.fetchall() == [(1,)]


def test_bigquery_ref_sql_accepts_backticks() -> None:
    planned = _plan("SELECT `v` FROM `project.dataset.events`", "bigquery")
    assert "SELECT `v` FROM `project.dataset.events`" in planned


def test_model_dialect_overrides_the_data_source() -> None:
    planned = _plan("SELECT `v` FROM `raw`", "duckdb", dialect="mysql")
    assert 'SELECT "v" FROM "raw"' in planned


@pytest.mark.parametrize("ref_sql", ["SELECT 1 AS v; SELECT 2 AS v", "DROP TABLE x"])
def test_ref_sql_must_be_one_query(ref_sql: str) -> None:
    with pytest.raises(WrenError, match="ref_sql for model 't' must be") as error:
        _plan(ref_sql, "duckdb")
    assert error.value.error_code == ErrorCode.INVALID_SQL
