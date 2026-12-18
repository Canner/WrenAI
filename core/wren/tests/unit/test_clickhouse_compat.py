"""ClickHouse translation of dialect-neutral SQL — no database required.

Every case goes through ``CTERewriter.rewrite`` with a ClickHouse data source, the
path ``WrenEngine.dry_plan`` takes, and asserts on the SQL it returns. Before
``clickhouse_compat`` each of these came back with the construct verbatim
(``lag(...)``, ``CUME_DIST()``, ``EXTRACT(DOW ...)``, ``CAST(NULL AS Float64)``,
a correlated ``EXISTS``, an aggregate alias shadowing its column), which ClickHouse
rejects.
"""

from __future__ import annotations

import base64

import orjson
import pytest
import sqlglot

from wren.mdl import get_session_context
from wren.mdl.clickhouse_compat import translate
from wren.mdl.cte_rewriter import CTERewriter
from wren.model.data_source import DataSource
from wren.model.error import ErrorCode, WrenError

pytestmark = pytest.mark.unit

_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "orders",
            "tableReference": {"schema": "main", "table": "orders"},
            "columns": [
                {"name": "o_orderkey", "type": "integer"},
                {"name": "o_custkey", "type": "integer"},
                {"name": "o_totalprice", "type": "double"},
                {"name": "o_orderdate", "type": "date"},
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
}


_COMPOSITE_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "models": [
        {
            "name": "events",
            "tableReference": {"schema": "main", "table": "events"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "price", "type": "double"},
                {"name": "tags", "type": "array<varchar>"},
                {"name": "grid", "type": "Array(Array(String))"},
                {"name": "attrs", "type": "map<varchar, integer>"},
                {"name": "totals", "type": "AggregateFunction(sum, Int32)"},
                {"name": "sums", "type": "SimpleAggregateFunction(sum, Int64)"},
            ],
            "primaryKey": "id",
        },
        {
            "name": "posts",
            "tableReference": {"schema": "main", "table": "posts"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "tags", "type": "varchar"},
            ],
            "primaryKey": "id",
        },
        {
            # Its physical table shares the name of the ``events`` model.
            "name": "archive",
            "tableReference": {"schema": "old", "table": "events"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "tags", "type": "varchar"},
                {"name": "kind", "type": "Enum8('a)"},
            ],
            "primaryKey": "id",
        },
    ],
}


def _rewrite(
    sql: str,
    data_source: DataSource = DataSource.clickhouse,
    manifest: dict = _MANIFEST,
) -> str:
    manifest_str = base64.b64encode(orjson.dumps(manifest)).decode()
    session = get_session_context(manifest_str, None, None, data_source.name)
    rewriter = CTERewriter(manifest_str, session, data_source, fallback=False)
    return " ".join(rewriter.rewrite(sql).split())


def _clickhouse(sql: str) -> str:
    return translate(sqlglot.parse_one(sql, dialect="clickhouse")).sql("clickhouse")


_WHOLE = "ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING"


class TestWindowFunctions:
    def test_lag_reads_the_whole_partition_and_is_nullable(self):
        out = _rewrite(
            "SELECT o_orderkey, LAG(o_totalprice) OVER (ORDER BY o_orderkey) AS prev"
            " FROM orders"
        )
        assert "lag(" not in out
        assert (
            f"lagInFrame(toNullable(o_totalprice)) OVER (ORDER BY o_orderkey {_WHOLE})"
            in out
        )

    def test_lead_keeps_offset_and_default(self):
        out = _rewrite(
            "SELECT LEAD(o_totalprice, 2, 0) OVER (PARTITION BY o_custkey"
            " ORDER BY o_orderkey) AS nxt FROM orders"
        )
        assert (
            "leadInFrame(toNullable(o_totalprice), 2, 0) OVER (PARTITION BY o_custkey"
            f" ORDER BY o_orderkey {_WHOLE})"
        ) in out

    def test_cume_dist_counts_peers_over_the_partition(self):
        out = _rewrite(
            "SELECT CUME_DIST() OVER (PARTITION BY o_custkey ORDER BY o_totalprice)"
            " AS cd FROM orders"
        )
        assert "CUME_DIST" not in out
        assert (
            "(COUNT(*) OVER (PARTITION BY o_custkey ORDER BY o_totalprice)"
            " / COUNT(*) OVER (PARTITION BY o_custkey)) AS cd"
        ) in out

    def test_cume_dist_over_a_named_window_keeps_its_clauses(self):
        out = _rewrite(
            "SELECT CUME_DIST() OVER w AS cd FROM orders"
            " WINDOW w AS (PARTITION BY o_custkey ORDER BY o_totalprice)"
        )
        assert (
            "(COUNT(*) OVER (PARTITION BY o_custkey ORDER BY o_totalprice)"
            " / COUNT(*) OVER (PARTITION BY o_custkey)) AS cd"
        ) in out

    def test_cume_dist_follows_a_chain_of_named_windows(self):
        out = _clickhouse(
            "SELECT CUME_DIST() OVER (w2 ORDER BY b) FROM t"
            " WINDOW w1 AS (PARTITION BY a), w2 AS (w1)"
        )
        assert (
            "(COUNT(*) OVER (PARTITION BY a ORDER BY b)"
            " / COUNT(*) OVER (PARTITION BY a))"
        ) in out

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT CUME_DIST() OVER missing FROM t",
            "SELECT CUME_DIST() OVER w FROM t WINDOW w AS (v), v AS (w)",
        ],
    )
    def test_cume_dist_over_an_unresolved_window_is_left_alone(self, sql):
        assert "CUME_DIST" in _clickhouse(sql)

    @pytest.mark.parametrize(
        ("fn", "column"),
        [("LAG", "tags"), ("LEAD", "tags"), ("LAG", "attrs"), ("LAG", "totals")],
    )
    def test_lag_lead_over_a_column_clickhouse_cannot_make_nullable(self, fn, column):
        # ClickHouse rejects toNullable(Array/Map/AggregateFunction ...) with
        # ILLEGAL_TYPE_OF_ARGUMENT; the edge row gets the type's default instead.
        out = _rewrite(
            f"SELECT id, {fn}({column}) OVER (ORDER BY id) AS v FROM events",
            manifest=_COMPOSITE_MANIFEST,
        )
        name = "lagInFrame" if fn == "LAG" else "leadInFrame"
        assert f"{name}({column}) OVER (ORDER BY id {_WHOLE}) AS v" in out

    @pytest.mark.parametrize("fn", ["LAG", "LEAD"])
    def test_lag_lead_offset_and_default_over_an_array(self, fn):
        out = _rewrite(
            f"SELECT id, {fn}(tags, 1, []) OVER (ORDER BY id) AS v FROM events",
            manifest=_COMPOSITE_MANIFEST,
        )
        name = "lagInFrame" if fn == "LAG" else "leadInFrame"
        assert f"{name}(tags, 1, []) OVER (ORDER BY id {_WHOLE}) AS v" in out

    def test_lag_value_that_fails_to_type_renders_untyped(self):
        # Typing ``1.e`` raises ValueError here (decimal.InvalidOperation for other
        # column types), not a SqlglotError; the query must render as on main.
        out = _rewrite(
            "SELECT id, LAG(price * 1.e) OVER (ORDER BY id) AS v FROM events",
            manifest=_COMPOSITE_MANIFEST,
        )
        assert f"lagInFrame(toNullable(price * 1.e)) OVER (ORDER BY id {_WHOLE})" in out

    @pytest.mark.parametrize(
        ("sql", "value"),
        [
            (
                "WITH t AS (SELECT id, tags AS t2 FROM events)"
                " SELECT LAG(t2) OVER (ORDER BY id) AS v FROM t",
                "t2",
            ),
            (
                "SELECT LAG(arrayConcat(tags, tags)) OVER (ORDER BY id) AS v FROM events",
                "arrayConcat(tags, tags)",
            ),
            (
                "SELECT LAG(e.tags) OVER (ORDER BY p.id) AS v"
                " FROM posts AS p JOIN events AS e ON p.id = e.id",
                "e.tags",
            ),
        ],
    )
    def test_lag_types_the_value_through_aliases_and_expressions(self, sql, value):
        out = _rewrite(sql, manifest=_COMPOSITE_MANIFEST)
        assert f"lagInFrame({value}) OVER (" in out

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT id, LAG(price) OVER (ORDER BY id) AS v FROM events",
            # SimpleAggregateFunction accepts Nullable on ClickHouse.
            "SELECT id, LAG(sums) OVER (ORDER BY id) AS v FROM events",
            # ``events.tags`` is an Array; these read a scalar ``tags``.
            "SELECT id, LAG(tags) OVER (ORDER BY id) AS v FROM posts",
            "SELECT id, LAG(tags) OVER (ORDER BY id) AS v FROM archive",
            # USING makes qualify_columns replace ``id`` with a COALESCE.
            "SELECT LAG(id) OVER (ORDER BY events.id) AS v"
            " FROM events JOIN posts USING (id)",
            # ARRAY JOIN turns ``tags`` into one String element per row.
            "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events ARRAY JOIN tags",
            "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events LEFT ARRAY JOIN tags",
            # A derived table or CTE passes the unwrapped column up to the LAG.
            "SELECT LAG(tags) OVER (ORDER BY id) AS v"
            " FROM (SELECT id, tags FROM events ARRAY JOIN tags) AS s",
            "WITH s AS (SELECT id, tags FROM events ARRAY JOIN tags)"
            " SELECT LAG(tags) OVER (ORDER BY id) AS v FROM s",
            # ... also under an alias, or an alias of an alias.
            "SELECT LAG(t) OVER (ORDER BY id) AS v"
            " FROM (SELECT id, tags AS t FROM events ARRAY JOIN tags) AS s",
            "SELECT LAG(u) OVER (ORDER BY id) AS v FROM (SELECT id, t AS u FROM"
            " (SELECT id, tags AS t FROM events ARRAY JOIN tags) AS a) AS b",
            # ... and through a function whose type follows the element's.
            "SELECT LAG(u) OVER (ORDER BY id) AS v FROM"
            " (SELECT id, coalesce(tags, tags) AS u FROM events ARRAY JOIN tags) AS s",
            # An aliased ARRAY JOIN names the element by its alias.
            "SELECT LAG(t) OVER (ORDER BY id) AS v FROM events ARRAY JOIN tags AS t",
            # An ARRAY JOIN over a column an inner one already unwrapped: String.
            "SELECT LAG(grid) OVER (ORDER BY id) AS v"
            " FROM (SELECT id, grid FROM events ARRAY JOIN grid) AS s ARRAY JOIN grid",
            # The LAG itself sits in the filter subquery that ARRAY JOINs.
            "SELECT id FROM events WHERE id IN (SELECT LAG(tags) OVER (ORDER BY id)"
            " FROM events ARRAY JOIN tags)",
            "SELECT p.id, LAG(p.tags) OVER (ORDER BY p.id) AS v"
            " FROM posts AS p JOIN events AS e ON p.id = e.id",
        ],
    )
    def test_lag_over_a_nullable_scalar_keeps_to_nullable(self, sql):
        assert "lagInFrame(toNullable(" in _rewrite(sql, manifest=_COMPOSITE_MANIFEST)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events"
            " WHERE id IN (SELECT id FROM events ARRAY JOIN tags)",
            "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events"
            " WHERE EXISTS (SELECT 1 FROM events AS e ARRAY JOIN tags WHERE e.id = 1)",
            "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events"
            " WHERE id NOT IN (SELECT id FROM events ARRAY JOIN tags)",
            # The window is the left operand of the IN whose subquery ARRAY JOINs.
            "SELECT LAG(tags) OVER (ORDER BY id) IN (SELECT id FROM events"
            " ARRAY JOIN tags) AS v FROM events",
        ],
    )
    def test_array_join_in_a_filter_subquery_does_not_untype_the_outer_lag(self, sql):
        # The subquery's ARRAY JOIN feeds nothing outside it: the outer ``tags``
        # is still the Array, which ClickHouse can't wrap in toNullable.
        out = _rewrite(sql, manifest=_COMPOSITE_MANIFEST)
        assert f"lagInFrame(tags) OVER (ORDER BY id {_WHOLE})" in out

    @pytest.mark.parametrize(
        ("sql", "value"),
        [
            # An alias in a filter subquery is not the outer ``attrs`` Map.
            (
                "SELECT LAG(e.attrs) OVER (ORDER BY e.id) AS v FROM events AS e"
                " ARRAY JOIN tags WHERE EXISTS (SELECT tags AS attrs FROM events)",
                "e.attrs",
            ),
            # Another column of the ARRAY JOINed model is still its own type.
            (
                "SELECT LAG(attrs) OVER (ORDER BY id) AS v FROM events ARRAY JOIN tags",
                "attrs",
            ),
            # An expression that builds an array from the element is an Array.
            (
                "SELECT LAG(t) OVER (ORDER BY id) AS v FROM"
                " (SELECT id, [tags] AS t FROM events ARRAY JOIN tags) AS s",
                "t",
            ),
            # A nested SELECT over the same table is not the one that ARRAY JOINs.
            (
                "SELECT id FROM events ARRAY JOIN tags WHERE id IN"
                " (SELECT LAG(tags) OVER (ORDER BY id) FROM events)",
                "tags",
            ),
            # Only ``e.tags`` is unwrapped, not ``e2.tags`` of the same model.
            (
                "SELECT LAG(e2.tags) OVER (ORDER BY e.id) AS v FROM events AS e"
                " JOIN events AS e2 ON e.id = e2.id ARRAY JOIN e.tags",
                "e2.tags",
            ),
            # The element of an Array(Array(...)) is itself an Array, also when a
            # derived table passes it up under the name it had.
            (
                "SELECT LAG(grid) OVER (ORDER BY id) AS v FROM events ARRAY JOIN grid",
                "grid",
            ),
            (
                "SELECT LAG(grid) OVER (ORDER BY id) AS v"
                " FROM (SELECT id, grid FROM events ARRAY JOIN grid) AS s",
                "grid",
            ),
            # Under an alias, the alias is the element and the column stays an Array.
            (
                "SELECT LAG(cell) OVER (ORDER BY id) AS v FROM events ARRAY JOIN grid AS cell",
                "cell",
            ),
            (
                "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events ARRAY JOIN tags AS t",
                "tags",
            ),
        ],
    )
    def test_array_join_only_retypes_the_column_it_unwraps(self, sql, value):
        out = _rewrite(sql, manifest=_COMPOSITE_MANIFEST)
        assert f"lagInFrame({value}) OVER (" in out

    @pytest.mark.parametrize(
        ("sql", "column"),
        [
            ("SELECT missing FROM events ARRAY JOIN tags AS t", "missing"),
            ("SELECT t FROM events ARRAY JOIN missing AS t", "missing"),
            ("SELECT id FROM events ARRAY JOIN missing AS missing", "missing"),
            ("SELECT id FROM events ARRAY JOIN missing, tags AS missing", "missing"),
            # The alias is visible only in the SELECT whose ARRAY JOIN declares it.
            (
                "SELECT id FROM events"
                " WHERE id IN (SELECT t FROM events) AND id IN"
                " (SELECT id FROM events ARRAY JOIN tags AS t)",
                "t",
            ),
        ],
    )
    def test_array_join_alias_does_not_hide_unresolved_columns(self, sql, column):
        with pytest.raises(WrenError) as exc:
            _rewrite(sql, manifest=_COMPOSITE_MANIFEST)
        assert exc.value.error_code == ErrorCode.INVALID_SQL
        assert f"Column '{column}' could not be resolved" in exc.value.message

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT id, LAG(tags) OVER (ORDER BY id) AS v, LAG(price) OVER (ORDER BY id)"
            " AS p FROM events QUALIFY p IS NULL OR p > 0",
            "SELECT id, LAG(tags) OVER (ORDER BY id) AS v, LAG(price) OVER (ORDER BY id)"
            " AS p FROM events GROUP BY 1, tags, price",
        ],
    )
    def test_lag_referenced_again_by_alias_or_position(self, sql):
        # qualify_columns expands ``p`` / ``1`` into copies of the LAG nodes.
        out = _rewrite(sql, manifest=_COMPOSITE_MANIFEST)
        assert f"lagInFrame(tags) OVER (ORDER BY id {_WHOLE}) AS v" in out
        assert f"lagInFrame(toNullable(price)) OVER (ORDER BY id {_WHOLE}) AS p" in out

    @pytest.mark.parametrize(
        "sql",
        [
            # Over a Map (its element is a Tuple), and over an untyped expression.
            "SELECT LAG(tags) OVER (ORDER BY id) AS v FROM events ARRAY JOIN attrs",
            "SELECT LAG(tags) OVER (ORDER BY id) AS v"
            " FROM events ARRAY JOIN arrayEnumerate(tags) AS i",
        ],
    )
    def test_an_array_join_it_cannot_follow_leaves_the_query_untyped(self, sql):
        # Untyped keeps toNullable, as on main: a loud error, never a wrong NULL.
        out = _rewrite(sql, manifest=_COMPOSITE_MANIFEST)
        assert f"lagInFrame(toNullable(tags)) OVER (ORDER BY id {_WHOLE})" in out

    @pytest.mark.parametrize(
        ("type_", "nullable"),
        [
            ("Array(String)", False),
            ("Map(String, Int32)", False),
            ("Nested(a Int32)", False),
            ("AggregateFunction(sum, Int32)", False),
            ("Variant(String, UInt64)", False),
            ("Dynamic", False),
            ("Ring", False),
            ("LineString", False),
            ("MultiLineString", False),
            ("Polygon", False),
            ("MultiPolygon", False),
            ("Geometry", True),  # 24.3 and 25.3 accept it
            ("Float64", True),
            ("Tuple(a Int32)", True),
            ("JSON", True),
            ("Point", True),
            ("LowCardinality(String)", True),
            ("SimpleAggregateFunction(sum, Int64)", True),
        ],
    )
    def test_lag_wraps_only_types_clickhouse_can_make_nullable(self, type_, nullable):
        ast = sqlglot.parse_one(
            "SELECT LAG(x) OVER (ORDER BY y) FROM t", dialect="clickhouse"
        )
        ast.find(sqlglot.exp.Lag).this.type = sqlglot.exp.DataType.build(
            type_, dialect="clickhouse"
        )
        assert ("toNullable(x)" in translate(ast).sql("clickhouse")) is nullable

    def test_an_unparsable_manifest_type_keeps_to_nullable(self):
        # ``archive.kind`` is ``Enum8('a)``, which sqlglot can't tokenize.
        out = _rewrite(
            "SELECT LAG(kind) OVER (ORDER BY id) AS v FROM archive",
            manifest=_COMPOSITE_MANIFEST,
        )
        assert "lagInFrame(toNullable(kind)) OVER (" in out

    def test_lag_over_a_named_window_is_inlined(self):
        out = _clickhouse(
            "SELECT LAG(x) OVER w FROM t WINDOW w AS (PARTITION BY a ORDER BY b)"
        )
        assert (
            f"lagInFrame(toNullable(x)) OVER (PARTITION BY a ORDER BY b {_WHOLE})"
            in out
        )

    def test_percent_rank_is_left_alone(self):
        sql = "SELECT PERCENT_RANK() OVER (ORDER BY o_totalprice) AS pr FROM t"
        native = sqlglot.parse_one(sql, dialect="clickhouse").sql("clickhouse")
        assert _clickhouse(sql) == native


class TestDayOfWeek:
    def test_dow_counts_sunday_as_zero(self):
        out = _rewrite("SELECT EXTRACT(DOW FROM o_orderdate) AS dow FROM orders")
        assert "EXTRACT" not in out
        assert "(toDayOfWeek(o_orderdate) % 7) AS dow" in out

    def test_isodow_is_clickhouse_numbering(self):
        out = _rewrite("SELECT EXTRACT(ISODOW FROM o_orderdate) AS dow FROM orders")
        assert "toDayOfWeek(o_orderdate) AS dow" in out
        assert "% 7" not in out

    def test_other_extract_units_are_left_alone(self):
        assert "EXTRACT(YEAR FROM d)" in _clickhouse(
            "SELECT EXTRACT(YEAR FROM d) FROM t"
        )


class TestNullCast:
    def test_null_cast_targets_a_nullable_type(self):
        out = _rewrite("SELECT o_orderkey, CAST(NULL AS DOUBLE) AS x FROM orders")
        assert "CAST(NULL AS Nullable(Float64)) AS x" in out

    def test_non_null_cast_is_left_alone(self):
        assert _clickhouse("SELECT CAST(x AS DOUBLE) FROM t") == (
            "SELECT CAST(x AS Float64) FROM t"
        )

    def test_null_cast_to_low_cardinality_nests_nullable_inside(self):
        # Nullable(LowCardinality(T)) is ILLEGAL_TYPE_OF_ARGUMENT on ClickHouse.
        assert _clickhouse("SELECT CAST(NULL AS LowCardinality(String)) AS x") == (
            "SELECT CAST(NULL AS LowCardinality(Nullable(String))) AS x"
        )

    def test_null_cast_to_nothing_wraps_in_nullable(self):
        # ClickHouse natively allows Nullable(Nothing).
        assert _clickhouse("SELECT CAST(NULL AS Nothing) AS x") == (
            "SELECT CAST(NULL AS Nullable(Nothing)) AS x"
        )

    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            (
                "SELECT CAST(NULL AS JSON) AS x",
                "SELECT CAST(NULL AS Nullable(JSON)) AS x",
            ),
            (
                "SELECT CAST(NULL AS SimpleAggregateFunction(sum, Int64)) AS x",
                "SELECT CAST(NULL AS"
                " Nullable(SimpleAggregateFunction(sum, Int64))) AS x",
            ),
        ],
    )
    def test_null_cast_wraps_nullable_semi_structured_and_simple_agg(
        self, sql, expected
    ):
        assert _clickhouse(sql) == expected

    def test_null_cast_wraps_json_and_simple_agg_through_cte_rewriter(self):
        out_json = _rewrite("SELECT o_orderkey, CAST(NULL AS JSON) AS x FROM orders")
        assert "CAST(NULL AS Nullable(JSON)) AS x" in out_json
        out_agg = _rewrite(
            "SELECT o_orderkey,"
            " CAST(NULL AS SimpleAggregateFunction(sum, Int64)) AS x FROM orders"
        )
        assert "CAST(NULL AS Nullable(SimpleAggregateFunction(sum, Int64))) AS x" in (
            out_agg
        )

    def test_null_cast_to_already_nullable_is_unchanged(self):
        sql = "SELECT CAST(NULL AS Nullable(Tuple(Int32, String))) AS x"
        assert _clickhouse(sql) == sql
        assert _clickhouse("SELECT CAST(NULL AS Nullable(Int32)) AS x") == (
            "SELECT CAST(NULL AS Nullable(Int32)) AS x"
        )
        assert (
            _clickhouse("SELECT CAST(NULL AS LowCardinality(Nullable(String))) AS x")
            == "SELECT CAST(NULL AS LowCardinality(Nullable(String))) AS x"
        )

    def test_null_cast_to_bare_low_cardinality_without_inner_type_is_unchanged(self):
        ast = sqlglot.parse_one(
            "SELECT CAST(NULL AS String) AS x", dialect="clickhouse"
        )
        cast = ast.find(sqlglot.exp.Cast)
        cast.set(
            "to",
            sqlglot.exp.DataType(this=sqlglot.exp.DataType.Type.LOWCARDINALITY),
        )
        translate(ast)
        assert not cast.args["to"].args.get("nullable")

    def test_null_cast_to_low_cardinality_of_non_nullable_is_unchanged(self):
        # Guards the code path only: ClickHouse accepts LowCardinality of scalars.
        sql = "SELECT CAST(NULL AS LowCardinality(Array(String))) AS x"
        assert _clickhouse(sql) == sql

    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            (
                "SELECT CAST(NULL AS ARRAY<INT>) AS x",
                "SELECT CAST(NULL AS Array(Int32)) AS x",
            ),
            (
                "SELECT CAST(NULL AS MAP<VARCHAR, INT>) AS x",
                "SELECT CAST(NULL AS Map(String, Int32)) AS x",
            ),
            (
                "SELECT CAST(NULL AS AggregateFunction(sum, Int32)) AS x",
                "SELECT CAST(NULL AS AggregateFunction(sum, Int32)) AS x",
            ),
            (
                "SELECT CAST(NULL AS Nested(a Int32)) AS x",
                "SELECT CAST(NULL AS Nested(a Int32)) AS x",
            ),
            # sqlglot upper-cases Variant's arguments, which ClickHouse rejects
            # (Code 50). The test pins the missing wrapper, not the rendering.
            (
                "SELECT CAST(NULL AS Variant(Int32, String)) AS x",
                "SELECT CAST(NULL AS VARIANT(INT32, STRING)) AS x",
            ),
            (
                "SELECT CAST(NULL AS Dynamic) AS x",
                "SELECT CAST(NULL AS Dynamic) AS x",
            ),
            (
                "SELECT CAST(NULL AS Geometry) AS x",
                "SELECT CAST(NULL AS GEOMETRY) AS x",
            ),
        ],
    )
    def test_null_cast_leaves_non_nullable_types_unrewritten(self, sql, expected):
        """Option (b): leave non-nullable types unrewritten (no Code 43 or defaults)."""
        out = _clickhouse(sql)
        assert out == expected
        assert "Nullable(" not in out

    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            (
                "SELECT CAST(NULL AS STRUCT<a INT, b TEXT>) AS x",
                "SELECT CAST(NULL AS Nullable(Tuple(a Int32, b String))) AS x",
            ),
            (
                "SELECT CAST(NULL AS Tuple(Int32, String)) AS x",
                "SELECT CAST(NULL AS Nullable(Tuple(Int32, String))) AS x",
            ),
            (
                "SELECT CAST(NULL AS Point) AS x",
                "SELECT CAST(NULL AS Nullable(Point)) AS x",
            ),
        ],
    )
    def test_null_cast_wraps_tuple_and_point(self, sql, expected):
        # A bare Tuple/Point cannot hold NULL on any version (CANNOT_CONVERT_TYPE);
        # Nullable(Tuple/Point) runs on 26.10.
        assert _clickhouse(sql) == expected

    def test_null_cast_wraps_tuple_through_cte_rewriter(self):
        out = _rewrite(
            "SELECT o_orderkey, CAST(NULL AS STRUCT<a INT, b TEXT>) AS x FROM orders"
        )
        assert "CAST(NULL AS Nullable(Tuple(a Int32, b String))) AS x" in out

    @pytest.mark.parametrize(
        ("sql", "expected_fragment"),
        [
            (
                "SELECT o_orderkey, CAST(NULL AS ARRAY<INT>) AS x FROM orders",
                "Array(Int32)",
            ),
            (
                "SELECT o_orderkey, CAST(NULL AS MAP<VARCHAR, INT>) AS x FROM orders",
                "Map(String, Int32)",
            ),
        ],
    )
    def test_null_cast_composite_through_cte_rewriter(self, sql, expected_fragment):
        out = _rewrite(sql)
        assert f"CAST(NULL AS {expected_fragment}) AS x" in out
        assert "Nullable(" not in out


class TestCorrelatedExists:
    def test_exists_becomes_a_null_safe_in(self):
        out = _rewrite(
            "SELECT c.c_name FROM customer AS c WHERE EXISTS (SELECT 1 FROM orders AS o"
            " WHERE o.o_custkey = c.c_custkey AND o.o_totalprice > 100)"
        )
        assert "EXISTS" not in out
        assert "c.c_custkey IN (SELECT o.o_custkey FROM orders AS o WHERE" in out
        assert "o.o_totalprice > 100" in out
        # Both sides exclude NULL keys, so NOT EXISTS keeps a NULL key unmatched.
        assert out.count("IS NULL") == 2

    def test_not_exists_keeps_a_null_key_unmatched(self):
        out = _clickhouse(
            "SELECT 1 FROM c WHERE NOT EXISTS (SELECT 1 FROM o WHERE o.k = c.k)"
        )
        assert "EXISTS" not in out
        assert out.startswith("SELECT 1 FROM c WHERE NOT (NOT (c.k IS NULL) AND c.k IN")

    def test_two_keys_use_a_tuple(self):
        out = _clickhouse(
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.a = c.a AND o.b = c.b)"
        )
        assert "(c.a, c.b) IN (SELECT o.a, o.b FROM o WHERE" in out

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o JOIN p ON o.k = p.k"
            " WHERE o.k = c.k)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.k > c.k)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.k = c.k OR o.x = 1)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.x = 1)",
        ],
    )
    def test_shapes_it_does_not_understand_are_left_alone(self, sql):
        assert "EXISTS" in _clickhouse(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            # One row whatever WHERE keeps: EXISTS is always true.
            "SELECT 1 FROM c WHERE EXISTS (SELECT COUNT(*) FROM o WHERE o.k = c.k)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.k = c.k"
            " HAVING COUNT(*) > 5)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.k = c.k"
            " QUALIFY ROW_NUMBER() OVER (ORDER BY o.x) > 1)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o WHERE o.k = c.k"
            " LIMIT 1 OFFSET 2)",
            "SELECT 1 FROM c WHERE EXISTS (WITH w AS (SELECT 1) SELECT 1 FROM o"
            " WHERE o.k = c.k)",
            "SELECT 1 FROM c WHERE EXISTS (SELECT 1 FROM o PREWHERE o.x = 1"
            " WHERE o.k = c.k)",
        ],
    )
    def test_clauses_the_rewrite_would_drop_leave_it_alone(self, sql):
        assert "EXISTS" in _clickhouse(sql)

    def test_distinct_does_not_change_existence(self):
        out = _clickhouse(
            "SELECT 1 FROM c WHERE EXISTS (SELECT DISTINCT 1 FROM o WHERE o.k = c.k)"
        )
        assert "EXISTS" not in out


class TestAggregateAliasShadowing:
    def test_having_reads_the_column_not_the_aggregate_alias(self):
        out = _rewrite(
            "SELECT o_custkey, SUM(o_totalprice) AS o_totalprice FROM orders"
            " GROUP BY o_custkey HAVING SUM(o_totalprice) > 10"
        )
        assert "HAVING SUM(orders.o_totalprice) > 10" in out

    def test_order_by_the_alias_still_means_the_alias(self):
        out = _clickhouse(
            "SELECT k, SUM(c) AS c FROM t GROUP BY k HAVING SUM(c) > 0 ORDER BY c DESC"
        )
        assert out.endswith("HAVING SUM(t.c) > 0 ORDER BY c DESC")

    def test_a_non_aggregate_alias_keeps_clickhouse_semantics(self):
        # ``SUM(c)`` here already runs on ClickHouse (it reads the alias); not ours to change.
        sql = "SELECT a + 1 AS c, SUM(c) AS s FROM t GROUP BY a"
        assert "t.c" not in _clickhouse(sql)

    def test_joins_are_left_alone(self):
        sql = (
            "SELECT SUM(o.x) AS x FROM o JOIN p ON o.k = p.k GROUP BY o.k"
            " HAVING SUM(x) > 0"
        )
        assert "HAVING SUM(x) > 0" in _clickhouse(sql)


class TestOnlyClickHouse:
    def test_other_dialects_are_untouched(self):
        out = _rewrite(
            "SELECT LAG(o_totalprice) OVER (ORDER BY o_orderkey) AS prev,"
            " EXTRACT(DOW FROM o_orderdate) AS dow FROM orders",
            DataSource.duckdb,
        )
        assert "LAG(" in out.upper() and "lagInFrame" not in out
        assert "toDayOfWeek" not in out

    def test_plain_clickhouse_sql_is_unchanged(self):
        out = _rewrite(
            "SELECT o_custkey, SUM(o_totalprice) AS total FROM orders GROUP BY o_custkey"
        )
        # Only the user's statement is checked; the model CTE before it is wren-core's.
        assert out.endswith(
            "SELECT o_custkey, SUM(o_totalprice) AS total FROM orders GROUP BY o_custkey"
        )
