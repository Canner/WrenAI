"""Unit tests for wren.policy — SQL policy validation.

These tests use sqlglot parsing only and do not require a database or wren-core.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from sqlglot import exp, parse_one

from wren.config import WrenConfig
from wren.model.error import ErrorCode, WrenError
from wren.policy import resolve_model_name, validate_planned_sql, validate_sql_policy

pytestmark = pytest.mark.unit

_MODELS = {"orders", "customers"}


# ── Table validation ──────────────────────────────────────────────────────


def test_valid_query_all_tables_in_mdl():
    ast = parse_one('SELECT * FROM "orders"', dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


def test_table_not_in_mdl_raises():
    ast = parse_one("SELECT * FROM pg_shadow", dialect="postgres")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND
    assert "pg_shadow" in str(exc_info.value)


def test_user_cte_not_flagged():
    sql = "WITH foo AS (SELECT 1 AS x) SELECT * FROM foo"
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


def test_mixed_mdl_and_non_mdl_table_raises():
    sql = 'SELECT * FROM "orders" JOIN secret_table ON 1=1'
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND
    assert "secret_table" in str(exc_info.value)


def test_strict_mode_off_allows_unknown_table():
    ast = parse_one("SELECT * FROM unknown_table", dialect="duckdb")
    config = WrenConfig(strict_mode=False)
    validate_sql_policy(ast, _MODELS, config)


def test_subquery_alias_not_flagged():
    sql = "SELECT * FROM (SELECT 1 AS x) AS t"
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    # 't' is a subquery alias, not a real table — but sqlglot doesn't emit
    # an exp.Table for it, so this should pass without error.
    # The only table nodes come from real FROM references.
    validate_sql_policy(ast, _MODELS, config)


def test_multiple_valid_tables():
    sql = 'SELECT * FROM "orders" o JOIN "customers" c ON o.id = c.id'
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


# ── Denied functions ──────────────────────────────────────────────────────


def test_denied_function_raises():
    ast = parse_one("SELECT pg_read_file('/etc/passwd')", dialect="postgres")
    config = WrenConfig(denied_functions=frozenset(["pg_read_file"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.BLOCKED_FUNCTION
    assert "pg_read_file" in str(exc_info.value)


def test_denied_function_case_insensitive():
    ast = parse_one("SELECT PG_READ_FILE('/etc/passwd')", dialect="postgres")
    config = WrenConfig(denied_functions=frozenset(["pg_read_file"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.BLOCKED_FUNCTION


def test_allowed_function_passes():
    ast = parse_one('SELECT COUNT(*) FROM "orders"', dialect="duckdb")
    config = WrenConfig(denied_functions=frozenset(["pg_read_file"]))
    validate_sql_policy(ast, _MODELS, config)


def test_builtin_function_on_denied_list():
    ast = parse_one('SELECT COUNT(*) FROM "orders"', dialect="duckdb")
    config = WrenConfig(denied_functions=frozenset(["count"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.BLOCKED_FUNCTION


def test_denied_function_reclassified_by_sqlglot():
    """A denied name still matches when sqlglot maps it to a concrete subclass.

    sqlglot >=29 parses ``version()`` on postgres into ``exp.CurrentVersion``
    (``type(node).key == "currentversion"``), not ``exp.Anonymous``. Denying
    ``"version"`` must still block it via the canonical-key expansion.
    """
    ast = parse_one("SELECT version()", dialect="postgres")
    # Guard the premise: the test only exercises the canonical-key expansion if
    # sqlglot actually reclassified version() off exp.Anonymous.
    func = next(ast.find_all(exp.Func))
    assert not isinstance(func, exp.Anonymous), (
        "version() should be reclassified to a concrete subclass in this "
        "sqlglot version"
    )
    config = WrenConfig(denied_functions=frozenset(["version"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.BLOCKED_FUNCTION


def test_nested_denied_function():
    sql = "SELECT * FROM (SELECT dblink('host=evil', 'SELECT 1') AS x) AS t"
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(denied_functions=frozenset(["dblink"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.BLOCKED_FUNCTION


def test_no_denied_list_allows_everything():
    ast = parse_one("SELECT pg_read_file('/etc/passwd')", dialect="postgres")
    config = WrenConfig(denied_functions=frozenset())
    validate_sql_policy(ast, _MODELS, config)


def test_empty_denied_list_allows_everything():
    ast = parse_one("SELECT dblink('host=evil', 'SELECT 1')", dialect="postgres")
    config = WrenConfig()
    validate_sql_policy(ast, _MODELS, config)


# ── Combined strict_mode + denied_functions ───────────────────────────────


def test_strict_mode_and_denied_functions_together():
    # ``pg_read_file`` is BOTH a known data reader (always blocked in strict
    # mode, in all positions — issue #2409) and on the user denylist. The
    # strict-mode reader guard runs first, so MODEL_NOT_FOUND fires; either
    # security control rejecting the query is the correct, fail-closed result.
    sql = 'SELECT pg_read_file(o_orderkey) FROM "orders"'
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(strict_mode=True, denied_functions=frozenset(["pg_read_file"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_denied_reader_function_without_strict_mode_uses_denylist():
    # Without strict mode the data-reader guard does not run, so a reader is
    # only rejected via the explicit denylist (BLOCKED_FUNCTION).
    sql = "SELECT pg_read_file('/etc/passwd')"
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(strict_mode=False, denied_functions=frozenset(["pg_read_file"]))
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.BLOCKED_FUNCTION


# ── CTE scope shadowing ──────────────────────────────────────────────────


def test_nested_cte_does_not_shadow_outer_table():
    """A CTE defined inside a subquery must not hide an outer FROM reference."""
    sql = """
    SELECT *
    FROM secret_table
    WHERE EXISTS (
      WITH secret_table AS (SELECT 1)
      SELECT 1 FROM secret_table
    )
    """
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND
    assert "secret_table" in str(exc_info.value)


def test_outer_cte_visible_in_body():
    """A CTE defined at the top level should be visible in the main SELECT."""
    sql = 'WITH tmp AS (SELECT 1 AS x FROM "orders") SELECT * FROM tmp'
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


# ── Table-valued functions ────────────────────────────────────────────────


def test_tvf_read_csv_blocked():
    ast = parse_one("SELECT * FROM read_csv('s3://bucket/file.csv')", dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_tvf_generate_series_blocked():
    sql = "SELECT * FROM generate_series(1, 10) AS t(x)"
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_unnest_row_expansion_allowed():
    # UNNEST is a row-expansion operator, not a data source: it restructures an
    # array/struct already in query scope, so it reads nothing outside the
    # manifest and must not be blocked in strict mode.
    sql = "SELECT * FROM unnest(ARRAY[1,2,3]) AS t(x)"
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


def test_tvf_allowed_when_not_strict():
    ast = parse_one("SELECT * FROM read_csv('file.csv')", dialect="duckdb")
    config = WrenConfig(strict_mode=False)
    validate_sql_policy(ast, _MODELS, config)


def test_unnest_model_column_allowed():
    # UNNEST over a governed model column reached via JOIN is row-expansion of
    # an in-scope column (RLAC/CLAC already apply to ``orders.items``); it must
    # NOT be false-blocked as a non-model source. UNNEST parses to exp.Unnest
    # (an exp.Func subclass) with no exp.Table node, so the FROM/JOIN func scan
    # sees it — the row-expansion allow-list lets it through.
    sql = "SELECT * FROM orders CROSS JOIN UNNEST(orders.items) AS t(item)"
    ast = parse_one(sql, dialect="trino")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


def test_unnest_over_reader_tvf_now_blocked():
    # Closes the gap previously pinned as "known" (issue #2409 section C).
    #
    # ``UNNEST(read_csv(...))`` USED to be allowed because the data-source guard
    # only governed the top-level FROM/JOIN slot and the inner reader
    # contributed no exp.Table node. As of the all-positions data-reader scan,
    # the nested ``read_csv`` is seen and blocked regardless of the UNNEST
    # wrapper — closing the path-traversal / SSRF / exfiltration hole.
    sql = "SELECT * FROM orders CROSS JOIN UNNEST(read_csv('s3://b/f.csv')) AS t(c)"
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_tvf_generate_series_in_join_blocked():
    sql = "SELECT * FROM orders JOIN generate_series(1, 10) AS g(x) ON true"
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_lateral_flatten_model_column_allowed():
    # Snowflake FLATTEN over a governed model column, reached via a LATERAL
    # comma-join, parses to exp.Lateral wrapping exp.Explode. After unwrapping
    # the LATERAL, it is a row-expansion operator over an in-scope column — it
    # restructures ``orders.items`` rather than reading a new source, so it
    # must be allowed rather than false-blocked.
    sql = "SELECT * FROM orders, LATERAL FLATTEN(input => orders.items) f"
    ast = parse_one(sql, dialect="snowflake")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


def test_tvf_lateral_generate_series_in_join_blocked():
    # generate_series IS a data-generating source (not row-expansion of an
    # in-scope column), so a LATERAL-wrapped generate_series reached via JOIN
    # must still be blocked.
    sql = "SELECT * FROM orders CROSS JOIN LATERAL generate_series(1, 3) g"
    ast = parse_one(sql, dialect="snowflake")
    config = WrenConfig(strict_mode=True)
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_join_between_two_mdl_models_allowed():
    # Guard against over-blocking: a plain JOIN between two manifest models
    # must still pass.
    sql = "SELECT * FROM orders o JOIN customers c ON o.customer_id = c.id"
    ast = parse_one(sql, dialect="trino")
    config = WrenConfig(strict_mode=True)
    validate_sql_policy(ast, _MODELS, config)


# ── Data-reading TVFs governed in ALL positions (issue #2409, section C) ───
#
# Strict mode previously blocked data-reading table-valued functions (read_csv,
# read_parquet, dblink, postgres_scan, ...) ONLY in the top-level FROM/JOIN
# source slot. A reader smuggled into a projection, a WHERE/IN subquery, or a
# nested function argument bypassed MDL governance entirely — a real
# path-traversal / SSRF / exfiltration hole. These tests assert the reader is
# now fail-closed in every AST position, while legitimate queries still pass.


def test_reader_in_source_position_blocked():
    ast = parse_one("SELECT * FROM read_csv('/etc/passwd')", dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_reader_in_projection_blocked():
    # BYPASS before fix: a reader in the SELECT list is not a FROM/JOIN source,
    # so the source-only scan never saw it.
    ast = parse_one("SELECT read_csv('/etc/passwd')", dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_reader_in_where_subquery_blocked():
    # BYPASS before fix: reader hidden in a WHERE ... IN (subquery).
    sql = "SELECT * FROM orders WHERE id IN (SELECT read_csv('/etc/passwd'))"
    ast = parse_one(sql, dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_reader_nested_in_unnest_arg_blocked():
    # BYPASS before fix: reader as a nested arg of a row-expansion op.
    sql = "SELECT * FROM orders CROSS JOIN UNNEST(read_csv('s3://b/f.csv')) AS t(c)"
    ast = parse_one(sql, dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_reader_nested_in_function_arg_blocked():
    # BYPASS before fix: reader buried inside another scalar function call.
    sql = "SELECT length(read_text('/etc/passwd')) FROM orders"
    ast = parse_one(sql, dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_anonymous_reader_glob_in_projection_blocked():
    # ``glob`` parses to exp.Anonymous on every dialect — matched by raw name.
    ast = parse_one("SELECT glob('/etc/*') FROM orders", dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_dblink_remote_reader_blocked():
    # External-database reader (lateral movement / SSRF) in source position.
    sql = "SELECT * FROM dblink('host=evil', 'SELECT 1') AS t(x int)"
    ast = parse_one(sql, dialect="postgres")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_postgres_scan_external_db_blocked():
    sql = "SELECT * FROM postgres_scan('host=evil', 'public', 'secrets')"
    ast = parse_one(sql, dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_reader_case_insensitive_blocked():
    ast = parse_one("SELECT READ_CSV('/etc/passwd')", dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_mysql_load_file_reader_in_projection_blocked():
    # ``load_file`` is the same arbitrary-file-read primitive as read_csv, via
    # a first-class connector (MySQL). It must be blocked in a projection just
    # like the duckdb reader family (goldmedal review on PR #2419).
    ast = parse_one("SELECT load_file('/etc/passwd')", dialect="mysql")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_postgres_filesystem_enumeration_readers_blocked():
    # Postgres filesystem enumeration / stat readers in a projection.
    for sql in (
        "SELECT pg_stat_file('/etc/passwd')",
        "SELECT pg_ls_waldir()",
        "SELECT pg_ls_logdir()",
        "SELECT pg_ls_tmpdir()",
    ):
        ast = parse_one(sql, dialect="postgres")
        with pytest.raises(WrenError) as exc_info:
            validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
        assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND, sql


def test_duckdb_spatial_and_sniff_readers_blocked():
    # duckdb sniff / spatial readers over arbitrary paths, in a projection.
    for sql in (
        "SELECT sniff_csv('/etc/passwd') FROM orders",
        "SELECT st_read('/x.shp') FROM orders",
    ):
        ast = parse_one(sql, dialect="duckdb")
        with pytest.raises(WrenError) as exc_info:
            validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
        assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND, sql


def test_reader_error_message_does_not_leak_argument():
    # The error must report only the function name, never the full expression
    # (which would echo the path / URL / DSN back into messages and logs).
    ast = parse_one("SELECT read_csv('/etc/passwd')", dialect="duckdb")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert "/etc/passwd" not in str(exc_info.value)


def test_reader_not_blocked_when_strict_off():
    # The reader guard is a strict-mode control; without strict mode (and no
    # denylist) the query is allowed, preserving non-governed behaviour.
    ast = parse_one("SELECT read_csv('/etc/passwd')", dialect="duckdb")
    validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=False))


_READER_GUARD = WrenConfig(deny_data_readers=True)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o.o_orderkey, s.* FROM orders o, read_csv('/etc/passwd') s",
        "SELECT o_orderkey, (SELECT content FROM read_text('/etc/passwd')) FROM orders",
        "SELECT * FROM orders o, read_csv_auto('/etc/passwd') s",
        "SELECT * FROM orders o, query('SELECT * FROM read_csv(''/etc/passwd'')') s",
        "SELECT * FROM orders o, query_table('/etc/data.csv') s",
        "SELECT * FROM orders o, '/etc/data.csv' s",
        'SELECT * FROM orders o, "data.csv" s',
        "SELECT * FROM orders o, 's3://bucket/data.parquet' s",
    ],
)
def test_reader_guard_blocks_file_reads_without_strict_mode(sql):
    ast = parse_one(sql, dialect="duckdb")
    # Control: the same query is accepted when the guard is off.
    validate_sql_policy(ast, _MODELS, WrenConfig())
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, _READER_GUARD)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND
    assert "/etc" not in str(exc_info.value)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders",
        "SELECT o.o_orderkey, r.x FROM orders o, raw_events r",
        "SELECT * FROM orders o, main.raw_events r",
        "WITH c AS (SELECT o_orderkey FROM orders) SELECT * FROM c",
        "SELECT * FROM orders o, generate_series(1, 3) g",
    ],
)
def test_reader_guard_keeps_non_mdl_tables_and_generators(sql):
    # Naming a table outside the MDL stays a strict-mode decision.
    validate_sql_policy(parse_one(sql, dialect="duckdb"), _MODELS, _READER_GUARD)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o_orderkey, pg_read_file('/etc/passwd') FROM orders",
        "SELECT o_orderkey, pg_catalog.pg_read_file('/etc/passwd') FROM orders",
        "SELECT o_orderkey, \"pg_read_file\"('/etc/passwd') FROM orders",
        "SELECT o_orderkey, query_to_xml('SELECT pg_read_file(''/etc/passwd'')', true, false, '') FROM orders",
        "SELECT o_orderkey, table_to_xml('/etc/secrets', true, false, '') FROM orders",
    ],
)
@pytest.mark.parametrize("config", [_READER_GUARD, WrenConfig(strict_mode=True)])
def test_postgres_readers_blocked_in_scalar_position(sql, config):
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(parse_one(sql, dialect="postgres"), _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND
    assert "/etc" not in str(exc_info.value)


@pytest.mark.parametrize("column", ["query", "url", "dblink", "load_file"])
@pytest.mark.parametrize("config", [_READER_GUARD, WrenConfig(strict_mode=True)])
def test_column_named_like_a_reader_is_not_a_reader_call(column, config):
    sql = f"SELECT {column}, CAST({column} AS text), lower({column}) FROM orders"
    validate_sql_policy(parse_one(sql, dialect="postgres"), _MODELS, config)


@pytest.mark.parametrize(
    ("sql", "config"),
    [
        (
            'WITH "/etc/data.csv" AS (SELECT o.o_orderkey FROM orders o, '
            "'/etc/data.csv' r) SELECT * FROM \"/etc/data.csv\"",
            _READER_GUARD,
        ),
        (
            "WITH raw_events AS (SELECT * FROM raw_events) SELECT * FROM raw_events",
            WrenConfig(strict_mode=True),
        ),
        (
            "WITH a AS (SELECT * FROM raw_events), raw_events AS (SELECT 1 AS x) "
            "SELECT * FROM a",
            WrenConfig(strict_mode=True),
        ),
    ],
)
def test_cte_name_does_not_cover_a_reference_inside_its_own_definition(sql, config):
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(parse_one(sql, dialect="duckdb"), _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


@pytest.mark.parametrize(
    "sql",
    [
        "WITH a AS (SELECT * FROM orders), b AS (SELECT * FROM a) SELECT * FROM b",
        "WITH a AS (SELECT * FROM orders) "
        "SELECT * FROM (WITH b AS (SELECT * FROM a) SELECT * FROM b) t",
        "WITH a AS (SELECT * FROM orders), "
        "b AS (SELECT * FROM (SELECT * FROM a) s) SELECT * FROM b",
        "WITH RECURSIVE r AS (SELECT o_orderkey FROM orders UNION ALL "
        "SELECT o_orderkey FROM r) SELECT * FROM r",
    ],
)
def test_cte_references_in_scope_still_pass_strict_mode(sql):
    validate_sql_policy(
        parse_one(sql, dialect="duckdb"), _MODELS, WrenConfig(strict_mode=True)
    )


_SELF_NAMING_CTE = (
    "WITH r AS (SELECT o_orderkey FROM orders UNION ALL "
    "SELECT o_orderkey FROM r) SELECT * FROM r"
)


@pytest.mark.parametrize("dialect", ["tsql", "oracle", "snowflake"])
def test_cte_naming_itself_is_recursive_without_the_keyword(dialect):
    validate_sql_policy(
        parse_one(_SELF_NAMING_CTE, dialect=dialect),
        _MODELS,
        WrenConfig(strict_mode=True),
        dialect,
    )


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "mysql", "bigquery", None])
def test_cte_naming_itself_reads_a_table_where_recursion_needs_the_keyword(dialect):
    with pytest.raises(WrenError, match="'r' is not defined"):
        validate_sql_policy(
            parse_one(_SELF_NAMING_CTE, dialect=dialect),
            _MODELS,
            WrenConfig(strict_mode=True),
            dialect,
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM other.orders",
        "SELECT * FROM db.other.orders",
        "SELECT o.o_orderkey FROM orders o JOIN other.customers c ON true",
        "WITH c AS (SELECT * FROM other.orders) SELECT * FROM c",
    ],
)
def test_strict_mode_rejects_a_qualified_name_that_ends_in_a_model_name(sql):
    with pytest.raises(WrenError, match="Qualified table name"):
        validate_sql_policy(
            parse_one(sql, dialect="duckdb"), _MODELS, WrenConfig(strict_mode=True)
        )


_CTE_OF_ANOTHER_CASE = (
    'WITH "Raw_Events" AS (SELECT 1 AS x) '
    "SELECT o.o_orderkey, r.note FROM orders o, raw_events r"
)


@pytest.mark.parametrize("dialect", ["postgres", "oracle", "snowflake"])
def test_quoted_cte_does_not_cover_a_name_of_another_case(dialect):
    with pytest.raises(WrenError, match="not defined in the MDL manifest"):
        validate_sql_policy(
            parse_one(_CTE_OF_ANOTHER_CASE, dialect=dialect),
            _MODELS,
            WrenConfig(strict_mode=True),
            dialect,
        )


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ('WITH "Recent" AS (SELECT * FROM orders) SELECT * FROM "Recent"', "postgres"),
        ("WITH recent AS (SELECT * FROM orders) SELECT * FROM Recent", "postgres"),
        ("WITH Recent AS (SELECT * FROM orders) SELECT * FROM RECENT", "snowflake"),
        ('WITH "Recent" AS (SELECT * FROM orders) SELECT * FROM recent', "duckdb"),
        ("WITH Recent AS (SELECT * FROM orders) SELECT * FROM recent", "tsql"),
        ('WITH "Recent" AS (SELECT * FROM orders) SELECT * FROM recent', "trino"),
    ],
)
def test_cte_reference_the_database_would_bind_passes_strict_mode(sql, dialect):
    validate_sql_policy(
        parse_one(sql, dialect=dialect), _MODELS, WrenConfig(strict_mode=True), dialect
    )


def test_reader_can_never_be_opted_in_as_source_func():
    # allowed_source_functions must NEVER unblock a data reader — only
    # generators are opt-in-able. A reader on the allowlist is still blocked.
    sql = "SELECT * FROM read_csv('/etc/passwd') AS t(c)"
    ast = parse_one(sql, dialect="duckdb")
    config = WrenConfig(
        strict_mode=True, allowed_source_functions=frozenset(["read_csv"])
    )
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


# ── No false positives: legitimate queries still pass ─────────────────────


def test_legit_query_with_column_named_like_reader_passes():
    # An identifier that collides with a reader name (quoted column / alias) is
    # not a function call — _check_data_readers must only reject exp.Func nodes,
    # never plain identifiers.
    ast = parse_one('SELECT "read_csv" FROM "orders"', dialect="duckdb")
    validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    ast2 = parse_one('SELECT o_orderkey AS "read_csv" FROM "orders"', dialect="duckdb")
    validate_sql_policy(ast2, _MODELS, WrenConfig(strict_mode=True))


def test_legit_aggregate_and_scalar_funcs_pass():
    sql = 'SELECT COUNT(*), UPPER(o_status), SUM(o_total) FROM "orders"'
    ast = parse_one(sql, dialect="duckdb")
    validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))


def test_legit_join_and_cte_pass_with_strict():
    sql = (
        'WITH t AS (SELECT * FROM "orders") '
        'SELECT * FROM t JOIN "customers" c ON t.customer_id = c.id'
    )
    ast = parse_one(sql, dialect="duckdb")
    validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))


# ── Category B: synthetic generators (issue #2409) ────────────────────────


def test_generator_blocked_by_default():
    sql = "SELECT * FROM generate_series(1, 10) AS t(x)"
    ast = parse_one(sql, dialect="postgres")
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, WrenConfig(strict_mode=True))
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


def test_generator_allowed_when_opted_in():
    sql = "SELECT * FROM generate_series(1, 10) AS t(x)"
    config = WrenConfig(
        strict_mode=True, allowed_source_functions=frozenset(["generate_series"])
    )
    for dialect in ("postgres", "duckdb"):
        ast = parse_one(sql, dialect=dialect)
        validate_sql_policy(ast, _MODELS, config)


def test_generator_in_join_allowed_when_opted_in():
    sql = "SELECT * FROM orders JOIN generate_series(1, 10) AS g(x) ON true"
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(
        strict_mode=True, allowed_source_functions=frozenset(["generate_series"])
    )
    validate_sql_policy(ast, _MODELS, config)


def test_optin_generator_does_not_unblock_distinct_generator():
    # Opting in `generate_series` must not silently allow a generator that
    # parses to a DISTINCT class/name. On postgres `sequence` stays
    # exp.Anonymous(name="sequence"), distinct from generate_series's
    # ExplodingGenerateSeries, so it remains blocked.
    #
    # Caveat (documented, not a bug): on some dialects sqlglot collapses
    # `sequence`/`range`/`generate_series` onto the SAME class (e.g. trino
    # `sequence` -> exp.GenerateSeries). Where the AST cannot distinguish them,
    # opting one in opts in the class. That is acceptable for category B:
    # generators carry no exfiltration risk (only DoS), and an operator opting
    # in any generator has accepted bounded-range responsibility. Readers
    # (category C) are never affected — they can never be opted in.
    sql = "SELECT * FROM sequence(1, 10) AS t(x)"
    ast = parse_one(sql, dialect="postgres")
    config = WrenConfig(
        strict_mode=True, allowed_source_functions=frozenset(["generate_series"])
    )
    with pytest.raises(WrenError) as exc_info:
        validate_sql_policy(ast, _MODELS, config)
    assert exc_info.value.error_code == ErrorCode.MODEL_NOT_FOUND


# ── Read-only statement validation ────────────────────────────────────────
#
# This control is always on, independent of strict mode: strict mode governs
# *which tables* may be named, not *what may be done to them*. Planned SQL is
# executed verbatim by the connector, and several connectors run with
# ``autocommit=True``, so a write that gets through is durable.


def _plain_config() -> WrenConfig:
    """The CLI default: strict mode off, no denied functions."""
    return WrenConfig()


def _assert_blocked(sql: str, dialect: str = "postgres") -> WrenError:
    with pytest.raises(WrenError) as exc:
        validate_sql_policy(parse_one(sql, dialect=dialect), _MODELS, _plain_config())
    assert exc.value.error_code == ErrorCode.BLOCKED_STATEMENT
    return exc.value


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders",
        "SELECT a FROM orders UNION SELECT a FROM customers",
        "WITH c AS (SELECT 1 AS a) SELECT a FROM c",
        "(SELECT 1)",
        "VALUES (1), (2)",
    ],
)
def test_read_only_queries_pass(sql):
    validate_sql_policy(parse_one(sql, dialect="postgres"), _MODELS, _plain_config())


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE orders",
        "TRUNCATE TABLE orders",
        "DELETE FROM orders",
        "INSERT INTO orders VALUES (1)",
        "UPDATE orders SET a = 1",
        "CREATE TABLE t2 AS SELECT * FROM orders",
        "ALTER TABLE orders ADD COLUMN b int",
        "GRANT SELECT ON orders TO public",
        "COPY orders TO '/tmp/x.csv'",
        # Locking reads: not writes, but they request write-intent locks, and
        # the connector never commits the connection they would be held on.
        "SELECT * FROM orders FOR UPDATE",
        "SELECT * FROM orders FOR SHARE",
    ],
)
def test_writes_are_blocked_with_strict_mode_off(sql):
    """The CLI ships with strict mode off, so this must not depend on it."""
    _assert_blocked(sql)


@pytest.mark.parametrize(
    "sql",
    [
        # sqlglot folds anything it cannot model into one exp.Command node,
        # which is why this is an allow-list rather than a deny-list.
        "EXPLAIN SELECT 1",
        "EXPLAIN ANALYZE INSERT INTO orders VALUES (1)",
        "SHOW TABLES",
        "DO $$ BEGIN DROP TABLE orders; END $$",
    ],
)
def test_statements_sqlglot_cannot_model_are_blocked(sql):
    _assert_blocked(sql)


def test_data_modifying_cte_is_blocked():
    """Roots at SELECT, so the root check alone would let it through."""
    err = _assert_blocked("WITH x AS (DELETE FROM orders RETURNING id) SELECT * FROM x")
    assert "DELETE" in err.message


def test_tsql_select_into_is_blocked():
    """``SELECT * INTO t2 FROM t1`` creates t2 in T-SQL, and roots at SELECT."""
    err = _assert_blocked("SELECT * INTO t2 FROM orders", dialect="tsql")
    assert "INTO" in err.message


def test_multi_statement_input_is_blocked():
    _assert_blocked("SELECT 1; DROP TABLE orders")


def test_read_only_check_runs_before_strict_mode_checks():
    """A write against an unknown table reports the write, not the table."""
    err = _assert_blocked("DROP TABLE not_in_the_manifest")
    assert err.error_code == ErrorCode.BLOCKED_STATEMENT


# ── Planned-SQL validation ────────────────────────────────────────────────


def test_planned_sql_with_injected_write_is_blocked():
    """Planning inlines view statements, so output can mutate when input did not.

    A view whose statement is ``DROP TABLE public.orders`` turns an innocuous
    ``SELECT * FROM v`` into ``WITH v AS (DROP TABLE public.orders) SELECT ...``.
    """
    with pytest.raises(WrenError) as exc:
        validate_planned_sql(
            "WITH v AS (DROP TABLE public.orders) SELECT * FROM v", "postgres"
        )
    assert exc.value.error_code == ErrorCode.BLOCKED_STATEMENT


def test_planned_sql_that_is_read_only_passes():
    validate_planned_sql(
        'WITH orders AS (SELECT a FROM probe."public".orders) SELECT * FROM orders',
        "postgres",
    )


def test_planned_sql_fails_open_when_unparseable():
    """The caller does not author planned SQL.

    Rejecting a valid query because sqlglot cannot re-parse the transpiler's
    dialect-specific output would be a regression, so the output direction fails
    open where the input direction fails closed.
    """
    validate_planned_sql("SELCT a FRM orders", "postgres")


# ── resolve_model_name, case-insensitive fallback ──────────────────────────


def test_resolve_model_name_exact_match_wins():
    assert resolve_model_name("orders", False, {"orders", "Orders"}) == "orders"


def test_resolve_model_name_quoted_is_case_sensitive():
    assert resolve_model_name("Orders", True, {"orders"}) is None


def test_resolve_model_name_unquoted_case_insensitive_fallback():
    assert resolve_model_name("ORDERS", False, {"orders"}) == "orders"


def test_resolve_model_name_no_match_returns_none():
    assert resolve_model_name("missing", False, {"orders"}) is None


def test_resolve_model_name_case_collision_is_deterministic():
    """When two model names differ only in case, an unquoted reference that
    matches neither exactly must resolve the same way every time.

    Before the fix this depended on ``set`` iteration order, which varies by
    process under ``PYTHONHASHSEED``, not within one: a fixed hash seed makes
    iteration order stable for the lifetime of a process, so a same-process
    loop passes on the buggy code too, every time. The bug only shows up
    across fresh interpreters, so the regression spawns one per
    ``PYTHONHASHSEED`` instead, matching how this was reproduced originally
    (8 fresh subprocesses split 6/2 between ``'Orders'`` and ``'orders'``).
    Sorted order is an arbitrary tie-break (the two names are equally
    "right", this pair may legitimately be two distinct models, see
    test_case_sensitivity.py); the point is only that it no longer varies.
    """
    script = (
        "from wren.policy import resolve_model_name; "
        "print(resolve_model_name('ORDERS', False, {'Orders', 'orders'}))"
    )
    for seed in range(8):
        env = {**os.environ, "PYTHONHASHSEED": str(seed)}
        result = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == "Orders"
