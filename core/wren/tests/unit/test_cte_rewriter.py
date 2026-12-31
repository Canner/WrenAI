"""Unit tests for CTERewriter — no database required."""

from __future__ import annotations

import base64
from copy import deepcopy

import duckdb
import orjson
import pytest
import sqlglot
from sqlglot import exp

from wren.config import WrenConfig
from wren.engine import WrenEngine
from wren.mdl import get_session_context
from wren.mdl.cte_rewriter import CTERewriter, get_sqlglot_dialect
from wren.model.data_source import DataSource
from wren.model.error import ErrorCode, ErrorPhase, WrenError

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Manifests
# ---------------------------------------------------------------------------

_SINGLE_MODEL_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "orders",
            "tableReference": {"schema": "main", "table": "orders"},
            "columns": [
                {"name": "o_orderkey", "type": "integer"},
                {"name": "o_custkey", "type": "integer"},
                {"name": "o_orderstatus", "type": "varchar"},
                {
                    "name": "order_cust_key",
                    "type": "varchar",
                    "expression": "concat(cast(o_orderkey as varchar), '_', cast(o_custkey as varchar))",
                },
            ],
            "primaryKey": "o_orderkey",
        }
    ],
}

_MULTI_MODEL_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "orders",
            "tableReference": {"schema": "main", "table": "orders"},
            "columns": [
                {"name": "o_orderkey", "type": "integer"},
                {"name": "o_custkey", "type": "integer"},
                {"name": "o_orderstatus", "type": "varchar"},
                {
                    "name": "order_cust_key",
                    "type": "varchar",
                    "expression": "concat(cast(o_orderkey as varchar), '_', cast(o_custkey as varchar))",
                },
            ],
            "primaryKey": "o_orderkey",
        },
        {
            "name": "customer",
            "tableReference": {"schema": "main", "table": "customer"},
            "columns": [
                {"name": "c_custkey", "type": "integer"},
                {"name": "c_name", "type": "varchar"},
            ],
            "primaryKey": "c_custkey",
        },
    ],
    "relationships": [
        {
            "name": "orders_customer",
            "models": ["orders", "customer"],
            "joinType": "many_to_one",
            "condition": '"orders".o_custkey = "customer".c_custkey',
        }
    ],
}


_VIEW_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": _MULTI_MODEL_MANIFEST["models"],
    "relationships": _MULTI_MODEL_MANIFEST["relationships"],
    "views": [
        {
            "name": "orders_with_customer",
            "statement": (
                "SELECT o.o_orderkey, o.o_orderstatus, c.c_name "
                'FROM "orders" o JOIN "customer" c ON o.o_custkey = c.c_custkey'
            ),
        }
    ],
}


def _b64(manifest: dict) -> str:
    return base64.b64encode(orjson.dumps(manifest)).decode()


def _make_rewriter(
    manifest: dict,
    data_source: DataSource = DataSource.duckdb,
    *,
    fallback: bool = False,
) -> CTERewriter:
    manifest_str = _b64(manifest)
    session = get_session_context(manifest_str, None, None, data_source.name)
    return CTERewriter(manifest_str, session, data_source, fallback=fallback)


class _RecordingSessionContext:
    """Wraps a real session context, recording every SQL string handed to
    ``transform_sql`` so a test can see whether a model was sent as a bare
    ``SELECT *`` (CLAC-controlled) or an explicit column list."""

    def __init__(self, inner):
        self._inner = inner
        self.calls: list[str] = []

    def transform_sql(self, sql: str) -> str:
        self.calls.append(sql)
        return self._inner.transform_sql(sql)

    def __getattr__(self, name):
        return getattr(self._inner, name)


# ---------------------------------------------------------------------------
# Helper: parse and check CTE presence
# ---------------------------------------------------------------------------


def _has_cte(sql: str, cte_name: str, dialect: str = "duckdb") -> bool:
    """Return True if *sql* contains a CTE named *cte_name*."""
    ast = sqlglot.parse_one(sql, dialect=dialect)
    with_clause = ast.args.get("with_")
    if not with_clause:
        return False
    for cte in with_clause.expressions:
        alias = cte.args.get("alias")
        if alias and alias.this.name == cte_name:
            return True
    return False


def _count_ctes(sql: str, dialect: str = "duckdb") -> int:
    ast = sqlglot.parse_one(sql, dialect=dialect)
    with_clause = ast.args.get("with_")
    if not with_clause:
        return 0
    return len(with_clause.expressions)


def _cte_body_sql(sql: str, cte_name: str, dialect: str = "duckdb") -> str | None:
    """Return the SQL body of a named CTE, or None if not found."""
    ast = sqlglot.parse_one(sql, dialect=dialect)
    with_clause = ast.args.get("with_")
    if not with_clause:
        return None
    for cte in with_clause.expressions:
        alias = cte.args.get("alias")
        if alias and alias.this.name == cte_name:
            return cte.this.sql(dialect=dialect)
    return None


# ---------------------------------------------------------------------------
# Tests: basic model resolution
# ---------------------------------------------------------------------------


class TestSingleModel:
    def test_single_model_generates_cte(self):
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        result = rw.rewrite('SELECT o_orderkey FROM "orders" LIMIT 1')
        assert _has_cte(result, "orders")
        assert isinstance(result, str)
        assert len(result) > 0

    def test_star_not_expanded(self):
        """SELECT * should pass star to wren-core so all columns are included."""
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        result = rw.rewrite('SELECT * FROM "orders"')
        assert _has_cte(result, "orders")
        cte_body = _cte_body_sql(result, "orders")
        assert cte_body is not None
        # wren-core expands SELECT * into all model columns — verify every
        # non-hidden, non-relationship column is present in the CTE body.
        body_lower = cte_body.lower()
        for col_name in ("o_orderkey", "o_custkey", "o_orderstatus", "order_cust_key"):
            assert col_name.lower() in body_lower, (
                f"Expected column {col_name!r} in CTE body: {cte_body}"
            )

    def test_alias_resolution(self):
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        result = rw.rewrite('SELECT o.o_orderkey FROM "orders" o')
        assert _has_cte(result, "orders")

    def test_calculated_column(self):
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        result = rw.rewrite('SELECT order_cust_key FROM "orders"')
        assert _has_cte(result, "orders")
        # The CTE should contain the expanded expression
        assert "concat" in result.lower() or "||" in result.lower()


class TestMultiModel:
    def test_join_generates_two_ctes(self):
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        result = rw.rewrite(
            "SELECT o.o_orderkey, c.c_name "
            'FROM "orders" o JOIN "customer" c ON o.o_custkey = c.c_custkey'
        )
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")
        assert _count_ctes(result) >= 2

    def test_qualified_star_not_expanded(self):
        """SELECT table.* should pass star to wren-core so all columns appear."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        result = rw.rewrite('SELECT "orders".* FROM "orders"')
        assert _has_cte(result, "orders")
        cte_body = _cte_body_sql(result, "orders")
        assert cte_body is not None
        body_lower = cte_body.lower()
        for col_name in ("o_orderkey", "o_custkey", "o_orderstatus", "order_cust_key"):
            assert col_name.lower() in body_lower, (
                f"Expected column {col_name!r} in CTE body: {cte_body}"
            )

    def test_mixed_star_and_explicit_columns(self):
        """orders.* should include all columns; customer CTE only referenced ones."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        result = rw.rewrite(
            'SELECT "orders".*, c.c_name '
            'FROM "orders" JOIN "customer" c ON "orders".o_custkey = c.c_custkey'
        )
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")
        # orders used star → all columns present
        orders_body = _cte_body_sql(result, "orders")
        assert orders_body is not None
        orders_lower = orders_body.lower()
        for col_name in ("o_orderkey", "o_custkey", "o_orderstatus", "order_cust_key"):
            assert col_name.lower() in orders_lower
        # customer used explicit column → only c_name (not necessarily c_custkey
        # in the select list, though it may appear in the subquery structure)
        customer_body = _cte_body_sql(result, "customer")
        assert customer_body is not None
        assert "c_name" in customer_body.lower()


class TestUnresolvedModelColumns:
    @pytest.fixture
    def manifest(self):
        """Include a hidden column and distinct physical names for execution tests."""
        manifest = deepcopy(_MULTI_MODEL_MANIFEST)
        manifest["models"][0]["columns"].append(
            {"name": "secret", "type": "integer", "isHidden": True}
        )
        for model in manifest["models"]:
            model["tableReference"]["table"] = f"raw_{model['name']}"
        return manifest

    @pytest.mark.parametrize("column", ["definitely_missing_amount", "secret"])
    @pytest.mark.parametrize("qualifier", ["", "orders."])
    @pytest.mark.parametrize(
        "query",
        [
            "SELECT {column} FROM orders",
            "SELECT SUM({column}) FROM orders",
            "SELECT o_orderkey FROM orders WHERE {column} = 1",
            "SELECT o_orderkey FROM orders ORDER BY {column}",
        ],
    )
    def test_missing_or_hidden_column_fails_during_planning(
        self, manifest, column, qualifier, query
    ):
        """Reject unavailable model columns through the public planning entry point."""
        engine = WrenEngine(_b64(manifest), DataSource.duckdb, {})
        with pytest.raises(WrenError) as exc:
            engine.dry_plan(query.format(column=f"{qualifier}{column}"))
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING
        assert column in exc.value.message

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH unused AS (SELECT 1 AS x) SELECT missing FROM orders",
            "WITH c AS (SELECT missing FROM orders) SELECT * FROM c",
            "SELECT * FROM (SELECT missing FROM orders) AS d",
            "SELECT o_orderkey FROM orders WHERE EXISTS (SELECT missing FROM customer)",
            "SELECT o_orderkey FROM orders UNION ALL SELECT missing FROM orders",
            "SELECT missing FROM orders JOIN customer ON o_custkey = c_custkey",
            "SELECT (SELECT missing) FROM orders",
            "SELECT (SELECT (SELECT missing)) FROM orders",
        ],
    )
    def test_model_only_selects_are_checked_independently(self, manifest, sql):
        """Validate model references inside each nested or set-operation scope."""
        with pytest.raises(WrenError) as exc:
            _make_rewriter(manifest).rewrite(sql)
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING
        assert "missing" in exc.value.message

    @pytest.mark.parametrize(
        ("unpivot", "expected"),
        [
            (
                "UNPIVOT (v FOR k IN (o_orderkey, o_custkey))",
                [("F", "1_10", "o_custkey", 10), ("F", "1_10", "o_orderkey", 1)],
            ),
            (
                "UNPIVOT ((v1, v2) FOR k IN ((o_orderkey, o_custkey) AS pair))",
                [("F", "1_10", "pair", 1, 10)],
            ),
        ],
    )
    def test_unpivot_generated_columns_execute(self, manifest, unpivot, expected):
        """UNPIVOT output declarations do not need to exist in the MDL."""
        with WrenEngine(_b64(manifest), DataSource.duckdb, {}) as engine:
            planned_sql = engine.dry_plan(f"SELECT * FROM orders {unpivot} ORDER BY k")
        with duckdb.connect() as connection:
            connection.execute(
                "CREATE TABLE raw_orders (o_orderkey INTEGER, o_custkey INTEGER, "
                "o_orderstatus VARCHAR, secret INTEGER); "
                "INSERT INTO raw_orders VALUES (1, 10, 'F', 99)"
            )
            assert connection.execute(planned_sql).fetchall() == expected

    @pytest.mark.parametrize("column", ["definitely_missing", "secret", "v", "k"])
    def test_unpivot_unresolved_inputs_still_fail_during_planning(
        self, manifest, column
    ):
        """A source column is checked even if it shares an output declaration's name."""
        with WrenEngine(_b64(manifest), DataSource.duckdb, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(
                    f"SELECT * FROM orders UNPIVOT (v FOR k IN (o_orderkey, {column}))"
                )
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING
        assert f"Column '{column}' could not be resolved" in exc.value.message

    @pytest.mark.parametrize("column", ["USER", "orders"])
    def test_redshift_unpivot_still_checks_keyword_and_table_names(
        self, manifest, column
    ):
        """Neither a built-in nor a table alias can stand in for a missing input."""
        with WrenEngine(_b64(manifest), DataSource.redshift, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(
                    f"SELECT * FROM orders UNPIVOT (v FOR k IN (o_orderkey, {column}))"
                )
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING
        assert f"'{column}'" in exc.value.message

    @pytest.mark.parametrize("data_source", [DataSource.bigquery, DataSource.redshift])
    @pytest.mark.parametrize(("value", "name"), [("orders", "k"), ("v", "orders")])
    def test_unpivot_output_can_match_model_name(
        self, manifest, data_source, value, name
    ):
        """A declaration that matches its source alias is still an output name."""
        with WrenEngine(_b64(manifest), data_source, {}) as engine:
            planned_sql = engine.dry_plan(
                f"SELECT * FROM orders UNPIVOT ({value} FOR {name} "
                "IN (o_orderkey, o_custkey))"
            )
        pivot = sqlglot.parse_one(planned_sql, dialect=data_source.name).find(
            sqlglot.exp.Pivot
        )
        assert pivot.expressions[0].name == value
        assert pivot.fields[0].this.name == name

    def test_case_sensitive_collection_checks_model_scope(self):
        """The case-sensitive collector applies the same unresolved-column check."""
        rw = _make_rewriter(_CASE_COLLISION_MANIFEST, DataSource.postgres)
        with pytest.raises(WrenError) as exc:
            rw.rewrite("WITH unused AS (SELECT 1 AS x) SELECT missing FROM clash")
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING

    @pytest.mark.parametrize("data_source", [DataSource.postgres, DataSource.oracle])
    def test_keyword_with_case_distinct_columns(self, data_source):
        """Built-in keywords do not interfere with case-distinct model columns."""
        rw = _make_rewriter(_CASE_COLLISION_MANIFEST, data_source)
        rewritten = rw.rewrite('SELECT USER, "Year", "year" FROM clash')
        ast = sqlglot.parse_one(rewritten, dialect=data_source.name)
        assert ast.selects[0].sql(dialect=data_source.name) == "USER"
        body = sqlglot.parse_one(
            _cte_body_sql(rewritten, "clash", data_source.name),
            dialect=data_source.name,
        )
        assert [projection.alias_or_name for projection in body.selects] == [
            "Year",
            "year",
        ]

    @pytest.mark.parametrize("sql", ["SELECT missing", "SELECT (SELECT missing)"])
    def test_scalar_without_model_source_remains_database_validated(self, sql):
        """Without a model source, unresolved scalar names remain database concerns."""
        assert _make_rewriter(_SINGLE_MODEL_MANIFEST).rewrite(sql) == sql

    @pytest.mark.parametrize("data_source", [DataSource.duckdb, DataSource.oracle])
    def test_error_preserves_original_column_name(self, manifest, data_source):
        """Diagnostics retain the spelling authored in the user's SQL."""
        with pytest.raises(WrenError, match="Definitely_Missing") as exc:
            _make_rewriter(manifest, data_source).rewrite(
                "SELECT Definitely_Missing FROM orders"
            )
        assert exc.value.phase == ErrorPhase.SQL_PLANNING

    @pytest.mark.parametrize(
        ("data_source", "sql", "alias"),
        [
            (DataSource.duckdb, "SELECT o FROM orders o", "o"),
            (DataSource.duckdb, "SELECT orders FROM orders", "orders"),
            (DataSource.postgres, "SELECT o FROM orders o", "o"),
            (
                DataSource.bigquery,
                "SELECT TO_JSON_STRING(t) FROM orders AS t",
                "t",
            ),
        ],
    )
    def test_whole_model_row_reference_is_rejected(
        self, manifest, data_source, sql, alias
    ):
        """Unsupported whole-row references receive an actionable planning error."""
        with pytest.raises(WrenError) as exc:
            _make_rewriter(manifest, data_source).rewrite(sql)
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING
        assert f"Whole-row reference '{alias}'" in exc.value.message
        assert "explicit model columns" in exc.value.message

    @pytest.mark.parametrize("data_source", [DataSource.duckdb, DataSource.spark])
    @pytest.mark.parametrize("join", ["SEMI", "ANTI", "LEFT SEMI", "LEFT ANTI"])
    @pytest.mark.parametrize("aliased", [False, True])
    def test_model_semi_anti_join_suggests_qualification(
        self, manifest, data_source, join, aliased
    ):
        """Name the available join column and execute the suggested DuckDB fix."""
        sources = (
            "orders o {join} JOIN customer c"
            if aliased
            else ("orders {join} JOIN customer")
        )
        sql = (
            f"SELECT o_orderkey FROM {sources.format(join=join)} "
            "ON o_custkey = c_custkey ORDER BY o_orderkey"
        )
        qualified = "c.c_custkey" if aliased else "customer.c_custkey"
        with WrenEngine(_b64(manifest), data_source, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(sql)
            assert exc.value.error_code == ErrorCode.INVALID_SQL
            assert exc.value.phase == ErrorPhase.SQL_PLANNING
            assert "exists in an MDL model source" in exc.value.message
            assert f"Qualify it as {qualified}." in exc.value.message
            rewritten = engine.dry_plan(sql.replace("= c_custkey", f"= {qualified}"))

        if data_source == DataSource.duckdb:
            with duckdb.connect() as connection:
                connection.execute(
                    "CREATE TABLE raw_orders (o_orderkey INTEGER, o_custkey INTEGER); "
                    "INSERT INTO raw_orders VALUES (1, 10), (2, 20), (3, 30); "
                    "CREATE TABLE raw_customer (c_custkey INTEGER); "
                    "INSERT INTO raw_customer VALUES (10), (20)"
                )
                expected = [(3,)] if "ANTI" in join else [(1,), (2,)]
                assert connection.execute(rewritten).fetchall() == expected
        else:
            ast = sqlglot.parse_one(rewritten, dialect="spark")
            assert any(
                column.name == "c_custkey"
                and column.table == qualified.split(".", 1)[0]
                for column in ast.find_all(sqlglot.exp.Column)
            )

    def test_join_suggestion_preserves_quoted_alias(self, manifest):
        """Keep SQL quoting on aliases and the user's column spelling in the error."""
        sql = (
            'SELECT o_orderkey FROM orders o SEMI JOIN customer "Customer Alias" '
            "ON o.o_custkey = C_Custkey"
        )
        with WrenEngine(_b64(manifest), DataSource.postgres, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(sql)
            assert "Column 'C_Custkey' exists" in exc.value.message
            assert 'Qualify it as "Customer Alias".c_custkey.' in exc.value.message
            engine.dry_plan(sql.replace("C_Custkey", '"Customer Alias".c_custkey'))

    @pytest.mark.parametrize("join", ["SEMI", "ANTI"])
    def test_hidden_join_column_has_no_qualification_suggestion(self, manifest, join):
        """Do not advertise hidden fields from SEMI/ANTI JOIN sources."""
        manifest["models"][1]["columns"].append(
            {"name": "c_secret", "type": "integer", "isHidden": True}
        )
        with WrenEngine(_b64(manifest), DataSource.duckdb, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(
                    f"SELECT o_orderkey FROM orders {join} JOIN customer "
                    "ON o_custkey = c_secret"
                )
        assert exc.value.message == (
            "Column 'c_secret' could not be resolved in MDL model sources."
        )

    @pytest.mark.parametrize("data_source", [DataSource.duckdb, DataSource.postgres])
    def test_ambiguous_model_column_names_candidate_aliases(
        self, manifest, data_source
    ):
        """Distinguish ambiguity from a missing column and use actual query aliases."""
        sql = (
            "SELECT o_orderkey FROM orders o "
            "JOIN customer c ON o.o_custkey = c.c_custkey "
            "JOIN orders o2 USING (o_custkey)"
        )
        with WrenEngine(_b64(manifest), data_source, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(sql)
            assert exc.value.error_code == ErrorCode.INVALID_SQL
            assert exc.value.phase == ErrorPhase.SQL_PLANNING
            assert "Column 'o_orderkey' is ambiguous" in exc.value.message
            assert "o.o_orderkey" in exc.value.message
            assert "o2.o_orderkey" in exc.value.message
            assert "could not be resolved" not in exc.value.message
            assert "SELECT o.o_orderkey" in engine.dry_plan(
                sql.replace("SELECT o_orderkey", "SELECT o.o_orderkey")
            )

    def test_case_sensitive_ambiguity_preserves_identifier_quoting(self):
        """Suggested references preserve the exact case of case-distinct columns."""
        rw = _make_rewriter(_CASE_COLLISION_MANIFEST, DataSource.postgres)
        with pytest.raises(WrenError) as exc:
            rw.rewrite(
                'WITH unused AS (SELECT 1 AS x) SELECT "Year" '
                'FROM clash a JOIN clash b ON a."year" = b."year"'
            )
        assert "is ambiguous" in exc.value.message
        assert 'a."Year"' in exc.value.message
        assert 'b."Year"' in exc.value.message

    @pytest.mark.parametrize("column", ["secret", "definitely_missing", "c_custkey"])
    def test_missing_or_hidden_column_has_no_qualification_suggestion(
        self, manifest, column
    ):
        """Hidden columns and columns outside this scope never become suggestions."""
        with WrenEngine(_b64(manifest), DataSource.duckdb, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(f"SELECT {column} FROM orders")
        assert exc.value.message == (
            f"Column '{column}' could not be resolved in MDL model sources."
        )

    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            (
                "SELECT o_orderkey AS order_id FROM orders ORDER BY order_id",
                [(1,), (2,)],
            ),
            (
                "SELECT o_orderstatus AS status, COUNT(*) AS n FROM orders "
                "GROUP BY status HAVING n > 0 ORDER BY status",
                [("F", 1), ("O", 1)],
            ),
            (
                "SELECT o_orderkey, ROW_NUMBER() OVER (ORDER BY o_orderkey) AS rn "
                "FROM orders QUALIFY rn = 1",
                [(1, 1)],
            ),
            (
                "SELECT o_orderkey FROM orders WHERE EXISTS "
                "(SELECT 1 FROM customer WHERE c_custkey = o_custkey) "
                "ORDER BY o_orderkey",
                [(1,), (2,)],
            ),
            (
                "WITH c AS (SELECT 3 AS value) SELECT value FROM orders CROSS JOIN c",
                [(3,), (3,)],
            ),
            (
                "SELECT value FROM orders CROSS JOIN (SELECT 3 AS value) AS d",
                [(3,), (3,)],
            ),
            (
                "SELECT value FROM orders CROSS JOIN raw_external ORDER BY value",
                [(10,), (10,), (20,), (20,)],
            ),
            (
                "SELECT value FROM orders CROSS JOIN UNNEST([1, 2]) AS u(value) "
                "ORDER BY value",
                [(1,), (1,), (2,), (2,)],
            ),
            (
                "SELECT o_orderkey FROM orders WHERE EXISTS "
                "(SELECT 1 FROM raw_external WHERE value = 10) ORDER BY o_orderkey",
                [(1,), (2,)],
            ),
            (
                "SELECT value FROM raw_external WHERE EXISTS "
                "(SELECT 1 FROM orders WHERE value = o_custkey) ORDER BY value",
                [(10,), (20,)],
            ),
            (
                "SELECT (SELECT o_orderkey) FROM orders ORDER BY o_orderkey",
                [(1,), (2,)],
            ),
            (
                "SELECT (SELECT value) FROM orders CROSS JOIN raw_external "
                "ORDER BY value",
                [(10,), (10,), (20,), (20,)],
            ),
            (
                "WITH c AS (SELECT 3 AS value) "
                "SELECT (SELECT value) FROM orders CROSS JOIN c",
                [(3,), (3,)],
            ),
            (
                "SELECT (SELECT value) FROM orders CROSS JOIN (SELECT 3 AS value) d",
                [(3,), (3,)],
            ),
            (
                "SELECT (SELECT value) FROM orders "
                "CROSS JOIN UNNEST([1, 2]) AS u(value) ORDER BY value",
                [(1,), (1,), (2,), (2,)],
            ),
            (
                "SELECT o_orderkey FROM orders SEMI JOIN raw_external "
                "ON o_custkey = value ORDER BY o_orderkey",
                [(1,), (2,)],
            ),
        ],
    )
    def test_aliases_and_mixed_sources_still_execute(self, manifest, sql, expected):
        """Execute valid alias and correlated bindings against physical DuckDB data."""
        rewritten = _make_rewriter(manifest).rewrite(sql)
        with duckdb.connect() as connection:
            connection.execute(
                "CREATE TABLE raw_orders (o_orderkey INTEGER, o_custkey INTEGER, "
                "o_orderstatus VARCHAR, secret INTEGER); "
                "INSERT INTO raw_orders VALUES (1, 10, 'O', 7), (2, 20, 'F', 8); "
                "CREATE TABLE raw_customer (c_custkey INTEGER, c_name VARCHAR); "
                "INSERT INTO raw_customer VALUES (10, 'Alice'), (20, 'Bob'); "
                "CREATE TABLE raw_external (value INTEGER); "
                "INSERT INTO raw_external VALUES (10), (20)"
            )
            assert connection.execute(rewritten).fetchall() == expected

    @pytest.mark.parametrize(
        ("column", "suffix"),
        [
            ("ROWNUM", ""),
            ("LEVEL", " CONNECT BY LEVEL <= 3"),
            ("CONNECT_BY_ISLEAF", " CONNECT BY LEVEL <= 3"),
            (
                "CONNECT_BY_ISCYCLE",
                " CONNECT BY NOCYCLE PRIOR o_orderkey = o_custkey",
            ),
        ],
    )
    def test_oracle_pseudocolumns_are_preserved(self, column, suffix):
        """Oracle pseudocolumns remain unquoted in projections and query clauses."""
        rewritten = _make_rewriter(_SINGLE_MODEL_MANIFEST, DataSource.oracle).rewrite(
            f"SELECT {column}, o_orderkey FROM orders{suffix}"
        )
        ast = sqlglot.parse_one(rewritten, dialect="oracle")
        assert ast.selects[0].name == column
        assert not ast.selects[0].this.quoted
        for reference in ast.find_all(sqlglot.exp.Column):
            if reference.name.upper() in {column, "LEVEL"}:
                assert not reference.this.quoted
        assert _has_cte(rewritten, "orders", dialect="oracle")


@pytest.mark.parametrize(
    ("data_source", "keyword"),
    [
        (DataSource.oracle, "USER"),
        (DataSource.oracle, "UID"),
        (DataSource.oracle, "DBTIMEZONE"),
        (DataSource.oracle, "SESSIONTIMEZONE"),
        (DataSource.oracle, "ROWNUM"),
        (DataSource.postgres, "user"),
        (DataSource.postgres, "current_role"),
        (DataSource.redshift, "USER"),
        (DataSource.trino, "current_schema"),
    ],
)
class TestColumnKeywords:
    @staticmethod
    def _assert_unquoted_keyword(projection, keyword, dialect):
        """Check the emitted quoting without re-rendering a parsed identifier."""
        if isinstance(projection, sqlglot.exp.Column):
            assert projection.name == keyword
            assert not projection.table
            assert not projection.this.quoted
        else:
            assert projection.sql(dialect=dialect) == keyword

    def test_unquoted_keyword_is_preserved(self, data_source, keyword):
        """Dialect keywords survive planning without becoming quoted identifiers."""
        with WrenEngine(_b64(_SINGLE_MODEL_MANIFEST), data_source, {}) as engine:
            rewritten = engine.dry_plan(f"SELECT {keyword}, o_orderkey FROM orders")
        ast = sqlglot.parse_one(rewritten, dialect=data_source.name)
        self._assert_unquoted_keyword(ast.selects[0], keyword, data_source.name)
        assert "o_orderkey" in _cte_body_sql(rewritten, "orders", data_source.name)

    @pytest.mark.parametrize("reference", ['"{keyword}"', "orders.{keyword}"])
    def test_quoted_or_qualified_keyword_is_not_exempt(
        self, data_source, keyword, reference
    ):
        """Explicit column references never acquire the built-in keyword exemption."""
        with WrenEngine(_b64(_SINGLE_MODEL_MANIFEST), data_source, {}) as engine:
            with pytest.raises(WrenError) as exc:
                engine.dry_plan(
                    f"SELECT {reference.format(keyword=keyword)} FROM orders"
                )
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING

    @pytest.mark.parametrize("hidden", [False, True])
    def test_model_column_named_like_keyword_is_not_exempt(
        self, data_source, keyword, hidden
    ):
        """Declared columns keep their model binding and visibility restrictions."""
        manifest = deepcopy(_SINGLE_MODEL_MANIFEST)
        manifest["models"][0]["columns"].append(
            {"name": keyword, "type": "integer", "isHidden": hidden}
        )
        rw = _make_rewriter(manifest, data_source)
        sql = f"SELECT {keyword} FROM orders"
        if hidden:
            with pytest.raises(WrenError) as exc:
                rw.rewrite(sql)
            assert exc.value.error_code == ErrorCode.INVALID_SQL
            assert exc.value.phase == ErrorPhase.SQL_PLANNING
        else:
            rewritten = rw.rewrite(sql)
            body = sqlglot.parse_one(
                _cte_body_sql(rewritten, "orders", data_source.name),
                dialect=data_source.name,
            )
            assert [projection.alias_or_name for projection in body.selects] == [
                keyword
            ]

    def test_output_alias_named_like_keyword(self, data_source, keyword):
        """A keyword-shaped output alias still refers to its SELECT projection."""
        rewritten = _make_rewriter(_SINGLE_MODEL_MANIFEST, data_source).rewrite(
            f"SELECT o_orderkey AS {keyword} FROM orders ORDER BY {keyword}"
        )
        ast = sqlglot.parse_one(rewritten, dialect=data_source.name)
        assert ast.args["order"].expressions[0].this.name == keyword
        assert "o_orderkey" in _cte_body_sql(rewritten, "orders", data_source.name)

    def test_outer_output_alias_does_not_hide_subquery_keyword(
        self, data_source, keyword
    ):
        """An outer output alias does not shadow a built-in inside a subquery."""
        rewritten = _make_rewriter(_SINGLE_MODEL_MANIFEST, data_source).rewrite(
            f"SELECT o_orderkey AS {keyword} FROM orders ORDER BY (SELECT {keyword})"
        )
        ast = sqlglot.parse_one(rewritten, dialect=data_source.name)
        subquery = ast.args["order"].find(sqlglot.exp.Select)
        self._assert_unquoted_keyword(subquery.selects[0], keyword, data_source.name)


def test_postgres_session_user_still_plans():
    """Postgres SESSION_USER is already parsed as a built-in by sqlglot."""
    with WrenEngine(_b64(_SINGLE_MODEL_MANIFEST), DataSource.postgres, {}) as engine:
        planned_sql = engine.dry_plan("SELECT SESSION_USER, o_orderkey FROM orders")
    ast = sqlglot.parse_one(planned_sql, dialect="postgres")
    assert ast.selects[0].sql(dialect="postgres") == "SESSION_USER"


class TestScopedAliases:
    """Verify alias reuse preserves model columns across SQL scopes."""

    @pytest.fixture
    def database(self):
        """Provide local tables for executing rewritten regression queries."""
        with duckdb.connect() as connection:
            connection.execute(
                "CREATE TABLE orders (o_orderkey INTEGER, o_custkey INTEGER, "
                "o_orderstatus VARCHAR); "
                "INSERT INTO orders VALUES (1, 10, 'O'), (2, 20, 'F'); "
                "CREATE TABLE customer (c_custkey INTEGER, c_name VARCHAR); "
                "INSERT INTO customer VALUES (10, 'Alice'), (20, 'Bob')"
            )
            yield connection

    @pytest.mark.parametrize("operator", ["UNION ALL", "INTERSECT", "EXCEPT"])
    @pytest.mark.parametrize(
        "data_source",
        [
            DataSource.duckdb,
            DataSource.postgres,
            DataSource.oracle,
            DataSource.snowflake,
        ],
    )
    def test_alias_reused_in_set_operation(self, database, operator, data_source):
        """Each set-operation branch binds its own alias in every dialect."""
        sql = (
            f"SELECT t.o_custkey FROM orders t {operator} "
            "SELECT t.c_custkey FROM customer t"
        )
        rewritten = _make_rewriter(_MULTI_MODEL_MANIFEST, data_source).rewrite(sql)
        duckdb_sql = sqlglot.transpile(
            rewritten, read=get_sqlglot_dialect(data_source), write="duckdb"
        )[0]
        assert sorted(database.execute(duckdb_sql).fetchall()) == sorted(
            database.execute(sql).fetchall()
        )

    def test_alias_reused_in_independent_subquery(self, database):
        """An inner alias must not replace the outer query's model binding."""
        sql = (
            "SELECT t.o_orderkey FROM orders t WHERE EXISTS "
            "(SELECT 1 FROM customer t WHERE t.c_name = 'Alice')"
        )
        rewritten = _make_rewriter(_MULTI_MODEL_MANIFEST).rewrite(sql)
        assert database.execute(rewritten).fetchall() == [(1,), (2,)]

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT t.order_id FROM (SELECT t.o_orderkey AS order_id FROM orders t) t",
            "WITH summary AS (SELECT t.o_orderkey AS order_id FROM orders t) "
            "SELECT t.order_id FROM summary t",
        ],
    )
    def test_alias_reused_for_derived_source(self, database, sql):
        """A derived table or CTE exposes its output columns under its alias."""
        rewritten = _make_rewriter(_MULTI_MODEL_MANIFEST).rewrite(sql)
        assert database.execute(rewritten).fetchall() == [(1,), (2,)]

    def test_correlated_reference_keeps_outer_scope(self, database):
        """A correlated column still belongs to the outer model's scope."""
        sql = (
            "SELECT t.o_orderkey FROM orders t WHERE EXISTS "
            "(SELECT 1 FROM customer c WHERE c.c_custkey = t.o_custkey)"
        )
        rewritten = _make_rewriter(_MULTI_MODEL_MANIFEST).rewrite(sql)
        assert database.execute(rewritten).fetchall() == [(1,), (2,)]

    def test_qualified_star_uses_its_own_scope(self, database):
        """A qualified star expands the outer model despite an inner alias."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        sql = "SELECT t.* FROM orders t WHERE EXISTS (SELECT t.c_name FROM customer t)"
        rewritten = rw.rewrite(sql)
        assert 'SELECT * FROM "orders"' in rw.session_context.calls
        assert 'SELECT * FROM "customer"' not in rw.session_context.calls
        assert database.execute(rewritten).fetchall() == [
            (1, 10, "O", "1_10"),
            (2, 20, "F", "2_20"),
        ]

    def test_nested_star_routes_model_through_star_expansion(self, database):
        """A star inside a derived table reaches wren-core as SELECT *."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rewritten = rw.rewrite("SELECT x.o_orderkey FROM (SELECT t.* FROM orders t) x")
        assert 'SELECT * FROM "orders"' in rw.session_context.calls
        assert database.execute(rewritten).fetchall() == [(1,), (2,)]


class TestUnionStarDetection:
    """A star anywhere in a UNION/INTERSECT/EXCEPT must route that model
    through wren-core as ``SELECT *`` (so CLAC controls column visibility),
    not as an explicit column list, no matter which branch it is in."""

    def test_star_in_second_union_branch_still_routes_through_wren_core(self):
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rw.rewrite('SELECT o_orderkey FROM "orders" UNION ALL SELECT * FROM "orders"')
        assert any(
            s.strip() == 'SELECT * FROM "orders"' for s in rw.session_context.calls
        ), (
            f"expected a bare SELECT * transform_sql call, got: {rw.session_context.calls}"
        )

    def test_star_in_first_union_branch_still_detected(self):
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rw.rewrite('SELECT * FROM "orders" UNION ALL SELECT o_orderkey FROM "orders"')
        assert any(
            s.strip() == 'SELECT * FROM "orders"' for s in rw.session_context.calls
        ), (
            f"expected a bare SELECT * transform_sql call, got: {rw.session_context.calls}"
        )

    def test_plain_query_star_still_detected(self):
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rw.rewrite('SELECT * FROM "orders"')
        assert any(
            s.strip() == 'SELECT * FROM "orders"' for s in rw.session_context.calls
        ), (
            f"expected a bare SELECT * transform_sql call, got: {rw.session_context.calls}"
        )


# ---------------------------------------------------------------------------
# Tests: CTE edge cases
# ---------------------------------------------------------------------------


class TestCTEVisibility:
    """CTE declarations shadow models and views only where they are visible."""

    @pytest.fixture
    def manifest(self):
        """Use distinct physical names so a missed model expansion cannot pass."""
        manifest = deepcopy(_VIEW_MANIFEST)
        for model in manifest["models"]:
            model["tableReference"]["table"] = f"raw_{model['name']}"
        return manifest

    @pytest.fixture
    def database(self):
        """Provide only physical tables, never the semantic model names."""
        with duckdb.connect() as connection:
            connection.execute(
                "CREATE TABLE raw_orders (o_orderkey INTEGER, o_custkey INTEGER, "
                "o_orderstatus VARCHAR); "
                "INSERT INTO raw_orders VALUES (1, 10, 'O'), (2, 20, 'F'); "
                "CREATE TABLE raw_customer (c_custkey INTEGER, c_name VARCHAR); "
                "INSERT INTO raw_customer VALUES (10, 'Alice'), (20, 'Bob')"
            )
            yield connection

    @pytest.mark.parametrize("strict", [False, True])
    def test_nested_cte_does_not_shadow_outer_model(self, manifest, database, strict):
        """Default engine planning still expands the independently bound model."""
        engine = WrenEngine(
            _b64(manifest), DataSource.duckdb, {}, config=WrenConfig(strict_mode=strict)
        )
        sql = (
            "SELECT o.o_orderkey, c.c_name FROM orders o "
            "JOIN customer c ON o.o_custkey = c.c_custkey "
            "WHERE EXISTS (WITH orders AS (SELECT 99 AS id) SELECT 1 FROM orders) "
            "ORDER BY o.o_orderkey"
        )
        assert database.execute(engine.dry_plan(sql)).fetchall() == [
            (1, "Alice"),
            (2, "Bob"),
        ]

    def test_cte_in_sibling_union_branch_does_not_shadow_model(
        self, manifest, database
    ):
        """A branch-local CTE must not hide a model used by another branch."""
        sql = (
            "(WITH orders AS (SELECT 99 AS o_orderkey) SELECT o_orderkey FROM orders) "
            "UNION ALL SELECT o_orderkey FROM orders"
        )
        planned = _make_rewriter(manifest).rewrite(sql)
        assert sorted(database.execute(planned).fetchall()) == [(1,), (2,), (99,)]

    @pytest.mark.parametrize(
        "sql, expected",
        [
            ("WITH orders AS (SELECT 99 AS id) SELECT id FROM orders", [(99,)]),
            (
                "WITH Orders AS (SELECT 99 AS id) SELECT id FROM orders",
                [(99,)],
            ),
            (
                "SELECT c_name FROM customer WHERE EXISTS "
                "(WITH orders AS (SELECT 99 AS id) SELECT 1 FROM orders) ORDER BY c_name",
                [("Alice",), ("Bob",)],
            ),
            (
                "WITH RECURSIVE orders(id) AS (SELECT 1 UNION ALL "
                "SELECT id + 1 FROM orders WHERE id < 3) SELECT id FROM orders",
                [(1,), (2,), (3,)],
            ),
        ],
    )
    def test_visible_cte_still_shadows_model(self, manifest, database, sql, expected):
        """Ordinary, mixed-case, nested and recursive CTE bindings remain intact."""
        planned = _make_rewriter(manifest).rewrite(sql)
        assert database.execute(planned).fetchall() == expected

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH orders AS (SELECT o_orderkey FROM orders) SELECT * FROM orders",
            "WITH orders AS (SELECT orders.o_orderkey FROM orders) "
            "SELECT orders.o_orderkey FROM orders",
        ],
    )
    def test_nonrecursive_cte_can_read_same_named_model(self, manifest, database, sql):
        """A nonrecursive CTE is not visible within its own definition."""
        planned = _make_rewriter(manifest).rewrite(sql)
        assert database.execute(planned).fetchall() == [(1,), (2,)]

    def test_generated_cte_does_not_capture_an_existing_source(
        self, manifest, database
    ):
        """The replacement name must not shadow an unrelated physical table."""
        database.execute(
            "CREATE TABLE wren_model_orders (id INTEGER); "
            "INSERT INTO wren_model_orders VALUES (100)"
        )
        sql = (
            "WITH orders AS (SELECT o_orderkey FROM orders) "
            "SELECT o.o_orderkey, t.id FROM orders o "
            "CROSS JOIN wren_model_orders t ORDER BY o.o_orderkey"
        )
        planned = _make_rewriter(manifest).rewrite(sql)
        assert database.execute(planned).fetchall() == [(1, 100), (2, 100)]

    def test_later_cte_does_not_shadow_an_earlier_definition(self, manifest, database):
        """A later CTE name cannot hide the model referenced by an earlier CTE."""
        sql = (
            "WITH summary AS (SELECT o_orderkey FROM orders), "
            "orders AS (SELECT 99 AS o_orderkey) SELECT * FROM summary"
        )
        planned = _make_rewriter(manifest).rewrite(sql)
        assert database.execute(planned).fetchall() == [(1,), (2,)]

    def test_nested_cte_does_not_shadow_outer_view(self, manifest, database):
        """View references follow the same visibility rules as model references."""
        sql = (
            "SELECT o_orderkey FROM orders_with_customer WHERE EXISTS "
            "(WITH orders_with_customer AS (SELECT 99 AS id) "
            "SELECT 1 FROM orders_with_customer) ORDER BY o_orderkey"
        )
        planned = _make_rewriter(manifest).rewrite(sql)
        assert database.execute(planned).fetchall() == [(1,), (2,)]

    def test_nested_cte_inside_view_does_not_hide_its_model(self, manifest, database):
        """Model usage collection for a view also respects nested CTE scopes."""
        manifest["views"][0]["statement"] = (
            "SELECT o_orderkey FROM orders WHERE EXISTS "
            "(WITH orders AS (SELECT 99 AS id) SELECT 1 FROM orders)"
        )
        planned = _make_rewriter(manifest).rewrite(
            "SELECT o_orderkey FROM orders_with_customer ORDER BY o_orderkey"
        )
        assert database.execute(planned).fetchall() == [(1,), (2,)]

    def test_user_cte_does_not_replace_a_views_model(self, manifest, database):
        """A model CTE needed by a view must not collide with a user CTE."""
        sql = (
            "WITH orders AS (SELECT 99 AS o_orderkey) "
            "SELECT o_orderkey FROM orders_with_customer ORDER BY o_orderkey"
        )
        planned = _make_rewriter(manifest).rewrite(sql)
        assert database.execute(planned).fetchall() == [(1,), (2,)]

    def test_nested_cte_does_not_turn_external_table_into_passthrough(self, manifest):
        """An unresolved outer table still follows the configured fallback path."""
        sql = (
            "SELECT * FROM external WHERE EXISTS "
            "(WITH external AS (SELECT 1 AS id) SELECT 1 FROM external)"
        )
        with pytest.raises(ValueError, match="No model or view references found"):
            _make_rewriter(manifest, fallback=False).rewrite(sql)

    @pytest.mark.parametrize("table", ["main.orders", "memory.main.orders"])
    @pytest.mark.parametrize(
        "sql, expected",
        [
            (
                "WITH orders AS (SELECT 99 AS o_orderkey) "
                "SELECT o_orderkey FROM {table}",
                [(80,)],
            ),
            (
                "WITH orders AS (SELECT 99 AS o_orderkey) SELECT extra FROM {table}",
                [(800,)],
            ),
            (
                "WITH orders AS (SELECT extra FROM {table}) SELECT extra FROM orders",
                [(800,)],
            ),
            (
                "WITH orders AS (SELECT 99 AS o_orderkey) "
                "SELECT p.extra, c.c_name FROM {table} p CROSS JOIN customer c "
                "WHERE c.c_custkey = 10",
                [(800, "Alice")],
            ),
        ],
    )
    def test_qualified_physical_table_keeps_its_binding(
        self, manifest, database, table, sql, expected
    ):
        """A qualified physical source cannot bind to a same-named model CTE."""
        database.execute(
            "CREATE TABLE orders (o_orderkey INTEGER, extra INTEGER); "
            "INSERT INTO orders VALUES (80, 800)"
        )
        planned = _make_rewriter(manifest).rewrite(sql.format(table=table))
        assert database.execute(planned).fetchall() == expected


class TestCTEEdgeCases:
    def test_user_cte_references_model(self):
        """User CTE that references a model — model CTE should be prepended."""
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST)
        result = rw.rewrite(
            'WITH summary AS (SELECT o_orderkey FROM "orders") SELECT * FROM summary'
        )
        assert _has_cte(result, "orders")
        assert _has_cte(result, "summary")
        # Model CTE should come before user CTE
        ast = sqlglot.parse_one(result, dialect="duckdb")
        cte_names = [
            cte.args["alias"].this.name for cte in ast.args["with_"].expressions
        ]
        assert cte_names.index("orders") < cte_names.index("summary")

    def test_user_cte_shadows_model(self):
        """User CTE with same name as model — no model CTE generated for that name."""
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST, fallback=True)
        result = rw.rewrite("WITH orders AS (SELECT 1 AS id) SELECT * FROM orders")
        # The model name is shadowed by user CTE, so CTERewriter skips it
        # and falls back to session_context.transform_sql which processes
        # the whole query (wren-core handles user CTEs natively).
        assert isinstance(result, str)
        # No model-generated CTE named "orders" should be present
        # (wren-core may restructure the query but won't add a model CTE)
        assert not _has_cte(result, "orders") or _count_ctes(result) <= 1

    def test_user_cte_shadows_model_case_insensitive(self):
        """User CTE 'Orders' (mixed case) should shadow model 'orders'."""
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST, fallback=True)
        result = rw.rewrite(
            "WITH Orders AS (SELECT 1 AS o_orderkey, 'OPEN' AS o_orderstatus) "
            "SELECT * FROM Orders"
        )
        ast = sqlglot.parse_one(result, dialect="duckdb")
        with_clause = ast.args.get("with_")
        if with_clause:
            cte_names = [cte.args["alias"].this.name for cte in with_clause.expressions]
            orders_count = sum(1 for n in cte_names if n.lower() == "orders")
            assert orders_count <= 1, f"Duplicate 'orders' CTE: {result}"

    def test_nested_cte_shadows_model(self):
        """CTE defined in a subquery WITH should also shadow the model name."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST, fallback=True)
        result = rw.rewrite(
            "SELECT * FROM orders WHERE o_custkey IN ("
            "  WITH customer AS (SELECT 1 AS c_custkey) "
            "  SELECT c_custkey FROM customer"
            ")"
        )
        # "customer" is shadowed by the nested CTE — only "orders" should
        # get a model CTE, not "customer".
        assert _has_cte(result, "orders")
        assert not _has_cte(result, "customer")

    def test_recursive_cte_preserved(self):
        """WITH RECURSIVE keyword should be preserved after model CTE injection."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        result = rw.rewrite(
            "WITH RECURSIVE hierarchy AS ("
            '  SELECT o_orderkey, o_custkey FROM "orders" WHERE o_custkey = 1'
            "  UNION ALL"
            '  SELECT o.o_orderkey, o.o_custkey FROM "orders" o'
            "  JOIN hierarchy h ON o.o_custkey = h.o_orderkey"
            ") SELECT * FROM hierarchy"
        )
        assert _has_cte(result, "orders")
        assert _has_cte(result, "hierarchy")
        # RECURSIVE keyword must be preserved
        ast = sqlglot.parse_one(result, dialect="duckdb")
        assert ast.args["with_"].args.get("recursive")

    @pytest.mark.parametrize(
        ("sql", "data_source"),
        [
            ("SELECT 1", DataSource.postgres),
            ("SELECT 1 + 1 AS two", DataSource.postgres),
            ("SELECT CURRENT_DATE", DataSource.postgres),
            # Oracle forces identifier quoting (identify=True) on output; the
            # passthrough must still round-trip a scalar query cleanly.
            ("SELECT 1", DataSource.oracle),
            # A pure inline-row STRUCT spine — no model reference.
            (
                "SELECT stage, sort_order FROM UNNEST(["
                "STRUCT('Prospecting' AS stage, 1 AS sort_order), "
                "('Qualification', 2), ('Proposal', 3)])",
                DataSource.bigquery,
            ),
        ],
    )
    def test_scalar_or_pure_tvf_passes_through(self, sql, data_source):
        """SQL with no model/view reference is passed through, never rejected."""
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST, data_source, fallback=True)
        out = rw.rewrite(sql)

        # Nothing to expand — no model CTE is injected.
        assert "with" not in out.lower()
        # It round-trips to the same AST in the target dialect.
        dialect = get_sqlglot_dialect(data_source)
        assert sqlglot.parse_one(out, dialect=dialect) == sqlglot.parse_one(
            sql, dialect=dialect
        )

    def test_scalar_passes_through_without_fallback(self):
        """Pure scalar SQL passes through even when fallback is disabled."""
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST, fallback=False)
        out = rw.rewrite("SELECT 1")
        assert "with" not in out.lower()

    def test_unresolved_table_raises_without_fallback(self):
        """A non-model table reference raises when fallback is disabled.

        Only pure scalar / TVF SQL passes through unconditionally; a table
        reference that resolves to no MDL model or view is still a rewriter
        miss and must surface, not be silently passed on.
        """
        rw = _make_rewriter(_SINGLE_MODEL_MANIFEST, fallback=False)
        with pytest.raises(ValueError):
            rw.rewrite("SELECT * FROM unknown_table")


# ---------------------------------------------------------------------------
# Tests: correlated subquery (the key fix)
# ---------------------------------------------------------------------------


class TestCorrelatedSubquery:
    def test_exists_subquery(self):
        """Correlated subquery with EXISTS — both models should get CTEs."""
        rw = _make_rewriter(_MULTI_MODEL_MANIFEST)
        result = rw.rewrite(
            'SELECT * FROM "orders" WHERE EXISTS '
            '(SELECT 1 FROM "customer" WHERE c_custkey = o_custkey)'
        )
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")


# ---------------------------------------------------------------------------
# Tests: MDL views
# ---------------------------------------------------------------------------


class TestView:
    @pytest.mark.parametrize(
        ("data_source", "keyword", "suffix"),
        [
            (DataSource.postgres, "USER", ""),
            (DataSource.postgres, "CURRENT_ROLE", ""),
            (DataSource.trino, "CURRENT_SCHEMA", ""),
            (DataSource.oracle, "USER", ""),
            (DataSource.oracle, "UID", ""),
            (DataSource.oracle, "DBTIMEZONE", ""),
            (DataSource.oracle, "SESSIONTIMEZONE", ""),
            (DataSource.oracle, "ROWNUM", ""),
            (DataSource.oracle, "LEVEL", " CONNECT BY LEVEL <= 3"),
            (DataSource.oracle, "CONNECT_BY_ISLEAF", " CONNECT BY LEVEL <= 3"),
            (
                DataSource.oracle,
                "CONNECT_BY_ISCYCLE",
                " CONNECT BY NOCYCLE PRIOR o_orderkey = o_custkey",
            ),
        ],
    )
    def test_view_keyword_collection(self, data_source, keyword, suffix):
        """Isolate view collection from wren-core's earlier view registration.

        The locked engine wheel rejects these native view expressions during
        SessionContext construction. A models-only session exercises Python's
        collection contract without asserting public dry_plan support.
        """
        statement = f'SELECT o_orderkey, {keyword} FROM "orders"{suffix}'
        manifest = dict(
            _SINGLE_MODEL_MANIFEST,
            views=[{"name": "keyword_view", "statement": statement}],
        )
        session = get_session_context(
            _b64(_SINGLE_MODEL_MANIFEST), None, None, data_source.name
        )
        rw = CTERewriter(_b64(manifest), session, data_source, fallback=False)
        used_columns, table_refs, quoting = {}, {}, {}

        rw._collect_view_model_usage(
            {"keyword_view": ("keyword_view", False)}, used_columns, table_refs, quoting
        )

        expected = ["o_orderkey", "o_custkey"] if "PRIOR" in suffix else ["o_orderkey"]
        if data_source == DataSource.oracle:
            expected = [name.upper() for name in expected]
        assert used_columns == {"orders": expected}
        assert table_refs == {"orders": ("orders", True)}
        # Collection's AST changes must not leak into the freshly parsed view body.
        body = rw._build_view_ctes({"keyword_view": ("keyword_view", False)})[0].this
        assert body == sqlglot.parse_one(statement, dialect=data_source.name)
        assert rw.view_dict["keyword_view"]["statement"] == statement

    @pytest.mark.parametrize("data_source", [DataSource.postgres, DataSource.oracle])
    @pytest.mark.parametrize("reference", ['"USER"', "missing"])
    def test_view_column_collection_still_rejects_unresolved_references(
        self, data_source, reference
    ):
        """View keyword handling does not exempt quoted or unknown column names."""
        manifest = dict(
            _SINGLE_MODEL_MANIFEST,
            views=[
                {
                    "name": "keyword_view",
                    "statement": f"SELECT o_orderkey, {reference} FROM orders",
                }
            ],
        )
        session = get_session_context(
            _b64(_SINGLE_MODEL_MANIFEST), None, None, data_source.name
        )
        rw = CTERewriter(_b64(manifest), session, data_source, fallback=False)
        with pytest.raises(WrenError) as exc:
            rw.rewrite("SELECT * FROM keyword_view")
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert exc.value.phase == ErrorPhase.SQL_PLANNING

    def test_view_only_query(self):
        """A view-only query expands the view as a verbatim CTE, plus the
        model CTEs the view statement references."""
        rw = _make_rewriter(_VIEW_MANIFEST)
        result = rw.rewrite('SELECT o_orderkey FROM "orders_with_customer"')
        assert _has_cte(result, "orders_with_customer")
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")

    def test_model_ctes_precede_view_cte(self):
        """The models a view references must be defined before the view CTE."""
        rw = _make_rewriter(_VIEW_MANIFEST)
        result = rw.rewrite('SELECT c_name FROM "orders_with_customer"')
        ast = sqlglot.parse_one(result, dialect="duckdb")
        cte_names = [
            cte.args["alias"].this.name for cte in ast.args["with_"].expressions
        ]
        view_idx = cte_names.index("orders_with_customer")
        assert cte_names.index("orders") < view_idx
        assert cte_names.index("customer") < view_idx

    def test_view_body_kept_verbatim(self):
        """The view CTE body is the native-SQL statement, not a wren-core
        expansion — it still references the models by name and keeps the join."""
        rw = _make_rewriter(_VIEW_MANIFEST)
        result = rw.rewrite('SELECT c_name FROM "orders_with_customer"')
        body = _cte_body_sql(result, "orders_with_customer")
        assert body is not None
        body_lower = body.lower()
        assert "orders" in body_lower
        assert "customer" in body_lower
        assert "join" in body_lower

    def test_view_select_star(self):
        rw = _make_rewriter(_VIEW_MANIFEST)
        result = rw.rewrite('SELECT * FROM "orders_with_customer"')
        assert _has_cte(result, "orders_with_customer")
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")

    def test_view_join_model(self):
        rw = _make_rewriter(_VIEW_MANIFEST)
        result = rw.rewrite(
            "SELECT v.c_name, o.o_orderstatus "
            'FROM "orders_with_customer" v '
            'JOIN "orders" o ON v.o_orderkey = o.o_orderkey'
        )
        assert _has_cte(result, "orders_with_customer")
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")

    def test_user_cte_references_view_and_model(self):
        rw = _make_rewriter(_VIEW_MANIFEST)
        result = rw.rewrite(
            "WITH summary AS ("
            "  SELECT v.c_name, o.o_orderkey "
            '  FROM "orders_with_customer" v '
            '  JOIN "orders" o ON v.o_orderkey = o.o_orderkey'
            ") SELECT * FROM summary"
        )
        assert _has_cte(result, "orders_with_customer")
        assert _has_cte(result, "orders")
        assert _has_cte(result, "customer")
        assert _has_cte(result, "summary")


# ---------------------------------------------------------------------------
# Tests: dialect mapping
# ---------------------------------------------------------------------------


class TestDialectMapping:
    def test_postgres(self):
        assert get_sqlglot_dialect(DataSource.postgres) == "postgres"

    def test_mssql_maps_to_tsql(self):
        assert get_sqlglot_dialect(DataSource.mssql) == "tsql"

    def test_starrocks_uses_its_own_sqlglot_dialect(self):
        # Doris and StarRocks differ in DATE_TRUNC argument order and in
        # ARRAY_AGG / GROUP_CONCAT spelling, so StarRocks must not reuse "doris".
        assert get_sqlglot_dialect(DataSource.starrocks) == "starrocks"
        assert get_sqlglot_dialect(DataSource.doris) == "doris"

    def test_starrocks_date_trunc_argument_order(self):
        sql = "SELECT date_trunc('month', d) FROM t"
        starrocks = get_sqlglot_dialect(DataSource.starrocks)
        doris = get_sqlglot_dialect(DataSource.doris)
        out = sqlglot.transpile(sql, read=starrocks, write=starrocks)[0]
        assert out == "SELECT DATE_TRUNC('MONTH', d) FROM t"
        # The doris dialect swaps the arguments, which StarRocks rejects.
        out_doris = sqlglot.transpile(sql, read=doris, write=doris)[0]
        assert out_doris == "SELECT DATE_TRUNC(d, 'MONTH') FROM t"

    def test_canner_maps_to_trino(self):
        assert get_sqlglot_dialect(DataSource.canner) == "trino"

    def test_local_file_maps_to_duckdb(self):
        assert get_sqlglot_dialect(DataSource.local_file) == "duckdb"


def _extract_column_manifest(part: str, column_type: str = "timestamp") -> dict:
    return {
        "catalog": "wren",
        "schema": "public",
        "models": [
            {
                "name": "orders",
                "tableReference": {"schema": "main", "table": "orders"},
                "columns": [
                    {"name": "o_orderkey", "type": "integer"},
                    {"name": "o_orderdate", "type": column_type},
                    {
                        "name": "order_part",
                        "type": "integer",
                        "expression": f"EXTRACT({part} FROM o_orderdate)",
                        "isCalculated": True,
                    },
                ],
                "primaryKey": "o_orderkey",
            }
        ],
    }


def _plan_extract(
    part: str, data_source: DataSource, column_type: str = "timestamp"
) -> str:
    manifest = _b64(_extract_column_manifest(part, column_type))
    with WrenEngine(manifest, data_source, {}) as engine:
        return engine.dry_plan("SELECT order_part FROM orders")


class TestDatePartRendering:
    """wren-core plans ``EXTRACT(part FROM x)`` as ``date_part('PART', x)``.

    Trino has no ``date_part`` function (#1559), so a model CTE planned for
    Trino must render it as ``EXTRACT``. Other dialects keep ``date_part``.
    """

    @pytest.mark.parametrize("data_source", [DataSource.trino, DataSource.canner])
    def test_trino_model_cte_renders_extract(self, data_source):
        planned_sql = _plan_extract("YEAR", data_source)
        assert "date_part" not in planned_sql.lower()
        assert "EXTRACT(YEAR FROM orders.o_orderdate) AS order_part" in planned_sql

    @pytest.mark.parametrize(
        ("part", "expected"),
        [
            # Same meaning in both engines.
            ("quarter", "EXTRACT(QUARTER FROM orders.o_orderdate)"),
            ("DOY", "EXTRACT(DOY FROM orders.o_orderdate)"),
            # DataFusion counts Sunday as 0, Trino as 7.
            ("DOW", "(EXTRACT(DOW FROM orders.o_orderdate) % 7)"),
            # DataFusion's ISO parts have other names in Trino.
            ("ISODOW", "EXTRACT(DOW FROM orders.o_orderdate)"),
            ("ISOYEAR", "EXTRACT(YEAR_OF_WEEK FROM orders.o_orderdate)"),
            # No cast: CAST(x AS TIMESTAMP) would drop a time zone.
            ("EPOCH", "TO_UNIXTIME(orders.o_orderdate)"),
            ("epoch", "TO_UNIXTIME(orders.o_orderdate)"),
        ],
    )
    def test_trino_part_mapping(self, part, expected):
        assert f"SELECT {expected} AS order_part" in _plan_extract(
            part, DataSource.trino
        )

    @pytest.mark.parametrize(
        ("part", "field"),
        [
            # DataFusion accepts these spellings; wren-core keeps them as written.
            ("QTR", "QUARTER"),
            ("years", "YEAR"),
            ("MONS", "MONTH"),
            ("WEEKS", "WEEK"),
            ("DAYS", "DAY"),
            ("HRS", "HOUR"),
            ("MIN", "MINUTE"),
            ("mins", "MINUTE"),
            ("SEC", "SECOND"),
            ("SECS", "SECOND"),
        ],
    )
    def test_trino_part_alias_mapping(self, part, field):
        assert (
            f"SELECT EXTRACT({field} FROM orders.o_orderdate) AS order_part"
            in _plan_extract(part, DataSource.trino)
        )

    def test_trino_epoch_of_date_column(self):
        # Trino coerces DATE to timestamp with time zone implicitly.
        planned_sql = _plan_extract("EPOCH", DataSource.trino, column_type="date")
        assert "SELECT TO_UNIXTIME(orders.o_orderdate) AS order_part" in planned_sql

    @pytest.mark.parametrize(
        "part", ["MILLISECOND", "MICROSECOND", "CENTURY", "TIMEZONE_HOUR"]
    )
    def test_trino_unsupported_part_raises(self, part):
        with pytest.raises(
            WrenError, match=f"date part '{part}' is not supported on Trino"
        ) as exc:
            _plan_extract(part, DataSource.trino)
        assert exc.value.error_code == ErrorCode.INVALID_SQL

    def test_postgres_model_cte_keeps_date_part(self):
        planned_sql = _plan_extract("YEAR", DataSource.postgres)
        assert "DATE_PART('YEAR', orders.o_orderdate) AS order_part" in planned_sql


# ---------------------------------------------------------------------------
# Tests: case-insensitive column & model binding
# ---------------------------------------------------------------------------

_MIXED_CASE_COL_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "events",
            "tableReference": {"schema": "main", "table": "events"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "Amount", "type": "integer"},
            ],
            "primaryKey": "id",
        }
    ],
}

_MIXED_CASE_MODEL_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "CaseModel",
            "tableReference": {"schema": "main", "table": "case_model"},
            "columns": [{"name": "id", "type": "integer"}],
            "primaryKey": "id",
        }
    ],
}

_CASE_COLLISION_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "clash",
            "tableReference": {"schema": "main", "table": "clash"},
            "columns": [
                {"name": "Year", "type": "integer"},
                {"name": "year", "type": "integer"},
            ],
        }
    ],
}


class TestCaseSensitiveBinding:
    def test_scoped_aliases_with_case_distinct_columns(self):
        """Case-sensitive column collection keeps branch aliases separate."""
        manifest = dict(
            _CASE_COLLISION_MANIFEST,
            models=_CASE_COLLISION_MANIFEST["models"]
            + [_MULTI_MODEL_MANIFEST["models"][1]],
        )
        rw = _make_rewriter(manifest, DataSource.postgres)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rewritten = rw.rewrite(
            'SELECT t."Year" FROM clash t UNION ALL SELECT t.c_custkey FROM customer t'
        )
        assert 'SELECT "clash"."Year" FROM "clash"' in rw.session_context.calls
        assert (
            'SELECT "customer"."c_custkey" FROM "customer"' in rw.session_context.calls
        )
        assert _has_cte(rewritten, "clash", dialect="postgres")
        assert _has_cte(rewritten, "customer", dialect="postgres")

    def test_force_identify_detected_from_dialect(self):
        """Upper-folding dialects force-quote output; others do not."""
        assert _make_rewriter(_SINGLE_MODEL_MANIFEST, DataSource.oracle)._force_identify
        assert _make_rewriter(
            _SINGLE_MODEL_MANIFEST, DataSource.snowflake
        )._force_identify
        assert not _make_rewriter(
            _SINGLE_MODEL_MANIFEST, DataSource.postgres
        )._force_identify
        assert not _make_rewriter(
            _SINGLE_MODEL_MANIFEST, DataSource.bigquery
        )._force_identify

    def test_case_only_column_collision_rejected_on_ci_dialect(self):
        """Case-distinct columns are rejected on a case-insensitive dialect."""
        with pytest.raises(WrenError) as exc:
            _make_rewriter(_CASE_COLLISION_MANIFEST, DataSource.bigquery)
        assert exc.value.error_code == ErrorCode.INVALID_MDL

    def test_case_distinct_columns_allowed_on_case_sensitive_dialect(self):
        """Postgres can hold case-distinct columns — build succeeds, refs bind."""
        rw = _make_rewriter(_CASE_COLLISION_MANIFEST, DataSource.postgres)
        assert rw._case_sensitive_columns
        # Quoted refs select each case-distinct column exactly.
        out = rw.rewrite('SELECT "Year", "year" FROM clash')
        assert _has_cte(out, "clash", dialect="postgres")
        assert "select 1" not in out.lower()

    def test_quoted_wrong_case_column_rejected_on_case_sensitive_dialect(self):
        """A quoted ref to a non-existent case variant fails loudly."""
        rw = _make_rewriter(_CASE_COLLISION_MANIFEST, DataSource.postgres)
        with pytest.raises(WrenError) as exc:
            rw.rewrite('SELECT "YEAR" FROM clash')
        assert exc.value.error_code == ErrorCode.INVALID_SQL

    def test_ambiguous_unquoted_ref_rejected_on_case_sensitive_dialect(self):
        """An unquoted ref matching multiple case-distinct columns is ambiguous."""
        rw = _make_rewriter(_CASE_COLLISION_MANIFEST, DataSource.postgres)
        with pytest.raises(WrenError) as exc:
            rw.rewrite("SELECT YEAR FROM clash")
        assert exc.value.error_code == ErrorCode.INVALID_SQL

    def test_quoted_mixed_case_column_binds(self):
        """A quoted mixed-case column reference binds to the model CTE."""
        rw = _make_rewriter(_MIXED_CASE_COL_MANIFEST, DataSource.postgres)
        out = rw.rewrite('SELECT "Amount" FROM events')
        assert _has_cte(out, "events", dialect="postgres")
        # The CTE exposes the column with the user's quoting and does not
        # collapse to a column-less SELECT 1.
        assert "Amount" in out
        assert "select 1" not in out.lower()

    def test_unquoted_mixed_case_column_binds(self):
        """An unquoted mixed-case column reference binds via dialect folding."""
        rw = _make_rewriter(_MIXED_CASE_COL_MANIFEST, DataSource.postgres)
        out = rw.rewrite("SELECT Amount FROM events")
        assert _has_cte(out, "events", dialect="postgres")
        assert "select 1" not in out.lower()

    def test_quoted_mixed_case_model_binds(self):
        """A quoted mixed-case model name binds to its CTE (not SELECT 1)."""
        rw = _make_rewriter(_MIXED_CASE_MODEL_MANIFEST, DataSource.postgres)
        out = rw.rewrite('SELECT id FROM "CaseModel"')
        assert _has_cte(out, "CaseModel", dialect="postgres")
        assert "select 1" not in out.lower()

    def test_quoting_does_not_leak_across_sources(self):
        """A quoted same-name column elsewhere must not flip a model CTE alias.

        ``events`` has a mixed-case ``Amount`` and is referenced unquoted; a
        user CTE also exposes ``amount`` referenced quoted. Quoting is scoped
        per model, so the ``events`` CTE still mirrors the unquoted reference
        (``AS Amount``) and the user's ``e.Amount`` binds on Postgres — the
        CTE's quoted ``"amount"`` does not force-quote it.
        """
        rw = _make_rewriter(_MIXED_CASE_COL_MANIFEST, DataSource.postgres)
        out = rw.rewrite(
            "WITH c AS (SELECT 1 AS amount) "
            'SELECT e.Amount, c."amount" FROM events e JOIN c ON 1=1'
        )
        ast = sqlglot.parse_one(out, dialect="postgres")
        events_cte = next(
            cte for cte in ast.args["with_"].expressions if cte.alias == "events"
        )
        proj = events_cte.this.expressions[0]
        assert isinstance(proj, sqlglot.exp.Alias)
        assert not proj.args["alias"].quoted, (
            f"events CTE alias should be unquoted (mirroring e.Amount), got: {out}"
        )

    def test_case_insensitive_ref_on_upper_folding_dialect(self):
        """Oracle: a lower-case ref to a mixed-case column is canonicalized."""
        rw = _make_rewriter(_MIXED_CASE_COL_MANIFEST, DataSource.oracle)
        out = rw.rewrite("SELECT amount FROM events")
        # Output is force-quoted; the manifest-case column survives.
        assert "Amount" in out
        assert "select 1" not in out.lower()


_MIXED_CASE_VIEW_MANIFEST = {
    **_MIXED_CASE_MODEL_MANIFEST,
    "views": [{"name": "CaseView", "statement": 'SELECT id FROM "CaseModel"'}],
}


def _refs_outside_generated_ctes(sql: str, dialect: str) -> list[exp.Table]:
    """Return the unqualified table references in *sql*.

    A model CTE body reads its physical table by a schema-qualified name, so
    what is left is every reference that has to bind to a generated CTE.
    """
    ast = sqlglot.parse_one(sql, dialect=dialect)
    return [t for t in ast.find_all(exp.Table) if t.name and not t.db]


def _cte_spellings(sql: str, dialect: str) -> set[tuple[str, bool]]:
    ast = sqlglot.parse_one(sql, dialect=dialect)
    return {
        (cte.args["alias"].this.name, bool(cte.args["alias"].this.quoted))
        for cte in ast.args["with_"].expressions
    }


class TestMixedSpellingBinding:
    """Two spellings of one model in a query bind to the same generated CTE."""

    @pytest.mark.parametrize(
        "data_source",
        [DataSource.postgres, DataSource.snowflake, DataSource.duckdb],
    )
    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT a.id, b.id FROM "CaseModel" a JOIN casemodel b ON a.id = b.id',
            'SELECT a.id, b.id FROM casemodel a JOIN "CaseModel" b ON a.id = b.id',
            'SELECT id FROM "CaseModel" UNION ALL SELECT id FROM casemodel',
            'SELECT id FROM "CaseModel" WHERE id IN (SELECT id FROM CASEMODEL)',
            "WITH u AS (SELECT id FROM casemodel) "
            'SELECT u.id FROM u JOIN "CaseModel" c ON u.id = c.id',
        ],
    )
    def test_every_reference_uses_the_cte_spelling(self, data_source, sql):
        dialect = get_sqlglot_dialect(data_source)
        out = _make_rewriter(_MIXED_CASE_MODEL_MANIFEST, data_source).rewrite(sql)

        model_ctes = _cte_spellings(out, dialect) - {("u", False), ("u", True)}
        assert len(model_ctes) == 1
        refs = [
            (t.name, bool(t.this.quoted))
            for t in _refs_outside_generated_ctes(out, dialect)
            if t.name != "u"
        ]
        assert len(refs) == 2
        assert set(refs) == model_ctes

    def test_unaliased_reference_keeps_its_qualifier(self):
        """The rewritten reference is aliased as written, so ``casemodel.id``
        still resolves."""
        out = _make_rewriter(_MIXED_CASE_MODEL_MANIFEST, DataSource.postgres).rewrite(
            'SELECT "CaseModel".id FROM "CaseModel" '
            "UNION ALL SELECT casemodel.id FROM casemodel"
        )
        first, second = _refs_outside_generated_ctes(out, "postgres")
        assert (first.name, first.alias) == ("CaseModel", "")
        assert (second.name, second.this.quoted) == ("CaseModel", True)
        assert (second.alias, second.args["alias"].this.quoted) == ("casemodel", False)

    @pytest.mark.parametrize(
        "data_source",
        [DataSource.postgres, DataSource.snowflake, DataSource.duckdb],
    )
    def test_view_body_reference_uses_the_cte_spelling(self, data_source):
        """A view statement names the model its own way; the model CTE is
        named after the query's reference, and the view body has to follow."""
        dialect = get_sqlglot_dialect(data_source)
        out = _make_rewriter(_MIXED_CASE_VIEW_MANIFEST, data_source).rewrite(
            'SELECT m.id FROM casemodel m JOIN "CaseView" v ON m.id = v.id'
        )
        ctes = _cte_spellings(out, dialect)
        assert {name for name, _ in ctes} == {"casemodel", "CaseView"}
        refs = _refs_outside_generated_ctes(out, dialect)
        assert len(refs) == 3
        assert {(t.name, bool(t.this.quoted)) for t in refs} == ctes

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT id FROM "CaseModel" UNION ALL SELECT x.id FROM ('
            'WITH "CaseModel" AS (SELECT 99 AS id) SELECT id FROM casemodel n) x',
            'WITH "CASEMODEL" AS (SELECT 0 AS id) '
            'SELECT id FROM "CaseModel" UNION ALL SELECT x.id FROM ('
            'WITH "CaseModel" AS (SELECT 99 AS id) SELECT id FROM casemodel n) x',
        ],
    )
    def test_nested_user_cte_does_not_capture_the_reference(self, sql):
        """Postgres reads ``casemodel`` as the model, not as the nested CTE
        ``"CaseModel"``; rewriting it to that spelling would bind it there."""
        out = _make_rewriter(_MIXED_CASE_MODEL_MANIFEST, DataSource.postgres).rewrite(
            sql
        )
        ast = sqlglot.parse_one(out, dialect="postgres")
        generated = ast.args["with_"].expressions[0].alias
        assert [cte.alias for cte in ast.find_all(exp.CTE)].count(generated) == 1
        refs = _refs_outside_generated_ctes(out, "postgres")
        assert [ref.name for ref in refs] == [generated, generated]

    def test_view_named_like_a_model_spelling_does_not_hide_the_model(self):
        """``casemodel`` is the model here (a model wins over a view), even
        though a view has exactly that name."""
        manifest = {
            **_MIXED_CASE_MODEL_MANIFEST,
            "views": [{"name": "casemodel", "statement": 'SELECT id FROM "CaseModel"'}],
        }
        out = _make_rewriter(manifest, DataSource.postgres).rewrite(
            'SELECT a.id, b.id FROM casemodel a JOIN "CaseModel" b ON a.id = b.id'
        )
        assert _cte_spellings(out, "postgres") == {("casemodel", False)}
        refs = _refs_outside_generated_ctes(out, "postgres")
        assert [(t.name, bool(t.this.quoted)) for t in refs] == [
            ("casemodel", False)
        ] * 2

    @pytest.mark.parametrize(
        ("sql", "name", "quoted"),
        [
            ('SELECT id FROM "CaseModel"', "CaseModel", True),
            ("SELECT id FROM casemodel", "casemodel", False),
            (
                "SELECT a.id FROM casemodel a JOIN casemodel b ON a.id = b.id",
                "casemodel",
                False,
            ),
        ],
    )
    def test_single_spelling_is_left_as_written(self, sql, name, quoted):
        out = _make_rewriter(_MIXED_CASE_MODEL_MANIFEST, DataSource.postgres).rewrite(
            sql
        )
        assert _cte_spellings(out, "postgres") == {(name, quoted)}
        for ref in _refs_outside_generated_ctes(out, "postgres"):
            assert (ref.name, bool(ref.this.quoted)) == (name, quoted)
        # No alias is added to a reference that already matches.
        assert parse_one_from(out).alias == parse_one_from(sql).alias


def parse_one_from(sql: str) -> exp.Table:
    return sqlglot.parse_one(sql, dialect="postgres").find(exp.From).this


# Mixed-case names that are not plain identifiers. sqlglot's schema leaves them
# unfolded while the (unquoted) reference folds, so they used to never bind.
_SYMBOL_COL_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "pallets",
            "tableReference": {"schema": "main", "table": "pallets"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "Pallet.No", "type": "varchar"},
                {"name": "a|B", "type": "varchar"},
                {"name": "a-B", "type": "varchar"},
                {"name": "a B", "type": "varchar"},
                {"name": "値|位置X1", "type": "varchar"},
                {"name": "pallet_no.", "type": "varchar"},
                {"name": "PalletNo", "type": "varchar"},
            ],
        },
        {
            "name": "lots",
            "tableReference": {"schema": "main", "table": "lots"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "Pallet.No", "type": "varchar"},
                {"name": "pallet_no.", "type": "varchar"},
                {"name": "PalletNo", "type": "varchar"},
                # Same name, other case, as the user CTEs' own "Foo" below.
                {"name": "foo", "type": "varchar"},
            ],
        },
    ],
}


class TestSymbolMixedCaseColumns:
    @pytest.mark.parametrize(
        "data_source", [DataSource.postgres, DataSource.snowflake, DataSource.oracle]
    )
    def test_unqualified_columns_bind_on_folding_dialects(self, data_source):
        rw = _make_rewriter(_SYMBOL_COL_MANIFEST, data_source)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rw.rewrite(
            'SELECT "Pallet.No", "a|B", "値|位置X1" FROM pallets '
            'WHERE "a-B" = \'x\' ORDER BY "a B"'
        )
        assert rw.session_context.calls == [
            'SELECT "pallets"."Pallet.No", "pallets"."a|B", "pallets"."値|位置X1", '
            '"pallets"."a-B", "pallets"."a B" FROM "pallets"'
        ]

    @pytest.mark.parametrize(
        "data_source", [DataSource.postgres, DataSource.snowflake, DataSource.oracle]
    )
    def test_ambiguous_hint_quotes_the_column(self, data_source):
        """Each suggested qualification is one valid column that plans."""
        dialect = get_sqlglot_dialect(data_source)
        rw = _make_rewriter(_SYMBOL_COL_MANIFEST, data_source)
        sql = 'SELECT "Pallet.No" FROM pallets p JOIN lots l ON p.id = l.id'
        with pytest.raises(WrenError) as exc:
            rw.rewrite(sql)
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        hints = exc.value.message.split("Qualify it as one of: ")[1]
        hints = hints.removesuffix(".").split(", ")
        assert len(hints) == 2
        for hint in hints:
            column = sqlglot.parse_one(hint, dialect=dialect)
            assert isinstance(column, sqlglot.exp.Column)
            assert column.name == "Pallet.No"
            out = rw.rewrite(sql.replace('"Pallet.No"', hint, 1))
            assert _has_cte(out, "pallets", dialect=dialect)

    @pytest.mark.parametrize(
        "data_source", [DataSource.postgres, DataSource.snowflake, DataSource.oracle]
    )
    @pytest.mark.parametrize("column", ["Pallet.No", "pallet_no.", "PalletNo"])
    @pytest.mark.parametrize("projection", ["p.id", "*"])
    def test_join_using_binds(self, data_source, column, projection):
        """``USING`` names are bare identifiers and must fold like column refs."""
        rw = _make_rewriter(_SYMBOL_COL_MANIFEST, data_source)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        dialect = get_sqlglot_dialect(data_source)
        out = rw.rewrite(
            f'SELECT {projection} FROM pallets p JOIN lots l USING ("{column}")'
        )
        assert _has_cte(out, "pallets", dialect=dialect)
        assert _has_cte(out, "lots", dialect=dialect)
        if projection != "*":
            assert any(
                f'"lots"."{column}"' in call for call in rw.session_context.calls
            )

    @pytest.mark.parametrize(
        "data_source", [DataSource.postgres, DataSource.snowflake, DataSource.oracle]
    )
    def test_join_using_user_cte_column_keeps_quoting(self, data_source):
        """A user CTE's own quoted ``USING`` name is not folded to a model column.

        ``lots`` declares ``foo``; the CTEs join on their own ``"Foo"``.
        """
        rw = _make_rewriter(_SYMBOL_COL_MANIFEST, data_source)
        out = rw.rewrite(
            'WITH c AS (SELECT 1 AS "Foo"), d AS (SELECT 1 AS "Foo") '
            'SELECT l.id FROM lots l, c JOIN d USING ("Foo")'
        )
        assert _has_cte(out, "lots", dialect=get_sqlglot_dialect(data_source))

    @pytest.mark.parametrize(
        "data_source", [DataSource.postgres, DataSource.snowflake, DataSource.oracle]
    )
    @pytest.mark.parametrize(
        "sql",
        [
            'WITH c AS (SELECT "Pallet.No" FROM pallets) '
            'SELECT l.id FROM lots l JOIN c USING ("Pallet.No")',
            'SELECT x.id FROM (SELECT id, "Pallet.No" FROM pallets) x '
            'JOIN lots USING ("Pallet.No")',
            'WITH c AS (SELECT "Pallet.No" FROM pallets), '
            'd AS (SELECT "Pallet.No" FROM lots) '
            'SELECT * FROM c JOIN d USING ("Pallet.No")',
        ],
    )
    def test_join_using_derived_from_model_binds(self, data_source, sql):
        """A CTE or derived table over a model exposes the column folded."""
        rw = _make_rewriter(_SYMBOL_COL_MANIFEST, data_source)
        rw.session_context = _RecordingSessionContext(rw.session_context)
        rw.rewrite(sql)
        assert any('"pallets"."Pallet.No"' in c for c in rw.session_context.calls)
        assert any('"lots"' in c for c in rw.session_context.calls)
