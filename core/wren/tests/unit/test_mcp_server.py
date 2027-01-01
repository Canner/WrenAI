"""MCP handler tests for project context, capability gating, and query limits."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip("mcp")

import pyarrow as pa  # noqa: E402

from wren.mcp_server import (  # noqa: E402
    ProjectRegistry,
    ServeContext,
    _workflow_text,
    build_server,
)

pytestmark = pytest.mark.unit

V5_GOLDEN = Path(__file__).resolve().parents[4] / "examples" / "v5-jaffle"


def _get_tool(mcp, name: str):
    """Return a registered tool implementation for handler-level tests.

    FastMCP registry access is isolated here so the tests can call synchronous
    handlers without exercising transport serialization.
    """
    return mcp._tool_manager._tools[name].fn


def _make_ctx(tmp_path: Path, **overrides) -> ServeContext:
    defaults = dict(
        project=tmp_path,
        engine=Mock(),
        allow_write=False,
        no_connect=False,
    )
    defaults.update(overrides)
    return ServeContext(**defaults)


# ── Memory handlers use ServeContext.project ────────────────────────────────


def test_recall_queries_uses_ctx_project(tmp_path, monkeypatch):
    proj_a = tmp_path / "projA"
    proj_b = tmp_path / "projB"
    proj_a.mkdir()
    proj_b.mkdir()
    monkeypatch.chdir(proj_a)

    ctx = _make_ctx(proj_b)
    mcp = build_server(ctx)
    recall_queries = _get_tool(mcp, "recall_queries")

    captured = {}

    def fake_get_index(project, mem_path):
        captured["project"] = project
        captured["mem_path"] = mem_path
        return Mock(search=lambda question, limit: [])

    monkeypatch.setattr("wren.memory.index_backend.get_index", fake_get_index)

    recall_queries(question="revenue")

    assert captured["project"] == proj_b
    assert captured["mem_path"] == str(proj_b / ".wren" / "memory")
    assert captured["mem_path"] != str(proj_a / ".wren" / "memory")


def test_get_context_uses_ctx_project(tmp_path, monkeypatch):
    proj_a = tmp_path / "projA"
    proj_b = tmp_path / "projB"
    proj_a.mkdir()
    proj_b.mkdir()
    monkeypatch.chdir(proj_a)

    ctx = _make_ctx(proj_b)
    mcp = build_server(ctx)
    get_context = _get_tool(mcp, "get_context")

    monkeypatch.setattr("wren.context.build_json", lambda project: {})

    captured = {}

    class FakeStore:
        def __init__(self, path):
            captured["path"] = path

        def get_context(self, manifest, question, **kwargs):
            return {"strategy": "fake"}

    monkeypatch.setattr("wren.memory.store.MemoryStore", FakeStore)

    get_context(question="revenue")

    assert captured["path"] == str(proj_b / ".wren" / "memory")
    assert captured["path"] != str(proj_a / ".wren" / "memory")


def test_list_stored_queries_uses_ctx_project(tmp_path, monkeypatch):
    proj_a = tmp_path / "projA"
    proj_b = tmp_path / "projB"
    proj_a.mkdir()
    proj_b.mkdir()
    monkeypatch.chdir(proj_a)

    ctx = _make_ctx(proj_b)
    mcp = build_server(ctx)
    list_stored_queries = _get_tool(mcp, "list_stored_queries")

    captured = {}

    class FakeStore:
        def __init__(self, path):
            captured["path"] = path

        def list_queries(self, **kwargs):
            return [], 0

    monkeypatch.setattr("wren.memory.store.MemoryStore", FakeStore)

    list_stored_queries()

    assert captured["path"] == str(proj_b / ".wren" / "memory")
    assert captured["path"] != str(proj_a / ".wren" / "memory")


def test_list_stored_queries_fallback_applies_default_cap(tmp_path, monkeypatch):
    """The markdown fallback must apply the same default cap as the LanceDB path.

    ``store.list_queries`` is called with ``limit=MAX_ROW_LIMIT`` when the caller
    omits ``limit``; the fallback (taken on *any* MemoryStore error, not just a
    missing extra) must not return the whole corpus uncapped.
    """
    import wren.mcp_server as mcp_mod  # noqa: PLC0415

    ctx = _make_ctx(tmp_path)
    mcp = build_server(ctx)
    list_stored_queries = _get_tool(mcp, "list_stored_queries")

    class BrokenStore:
        def __init__(self, path):
            raise RuntimeError("memory extra unavailable")

    monkeypatch.setattr("wren.memory.store.MemoryStore", BrokenStore)
    monkeypatch.setattr(mcp_mod, "MAX_ROW_LIMIT", 3)
    monkeypatch.setattr(
        "wren.memory.markdown.load_query_pairs",
        lambda project: [{"nl": f"q{i}", "sql": f"SELECT {i}"} for i in range(10)],
    )

    result = list_stored_queries()

    assert len(result["queries"]) == 3


def test_list_stored_queries_fallback_honours_explicit_limit(tmp_path, monkeypatch):
    """Reverse anchor: an explicit limit below the cap must still win.

    Guards against "fix" that hard-caps the fallback at MAX_ROW_LIMIT and
    ignores the caller's smaller limit.
    """
    import wren.mcp_server as mcp_mod  # noqa: PLC0415

    ctx = _make_ctx(tmp_path)
    mcp = build_server(ctx)
    list_stored_queries = _get_tool(mcp, "list_stored_queries")

    class BrokenStore:
        def __init__(self, path):
            raise RuntimeError("memory extra unavailable")

    monkeypatch.setattr("wren.memory.store.MemoryStore", BrokenStore)
    monkeypatch.setattr(mcp_mod, "MAX_ROW_LIMIT", 3)
    monkeypatch.setattr(
        "wren.memory.markdown.load_query_pairs",
        lambda project: [{"nl": f"q{i}", "sql": f"SELECT {i}"} for i in range(10)],
    )

    assert len(list_stored_queries(limit=2)["queries"]) == 2


def test_store_query_uses_ctx_project(tmp_path, monkeypatch):
    proj_a = tmp_path / "projA"
    proj_b = tmp_path / "projB"
    proj_a.mkdir()
    proj_b.mkdir()
    monkeypatch.chdir(proj_a)

    ctx = _make_ctx(proj_b, allow_write=True)
    mcp = build_server(ctx)
    store_query = _get_tool(mcp, "store_query")

    captured = {}

    class FakeStore:
        def __init__(self, path):
            captured["path"] = path

        def store_query(self, *args, **kwargs):
            return None

    monkeypatch.setattr("wren.memory.store.MemoryStore", FakeStore)

    store_query(nl_query="revenue", sql_query="SELECT 1")

    assert captured["path"] == str(proj_b / ".wren" / "memory")
    assert captured["path"] != str(proj_a / ".wren" / "memory")


# ── Workflow prompt reflects registered tools ───────────────────────────────


def test_workflow_text_connected_writable_mentions_query_and_write_tools(tmp_path):
    ctx = _make_ctx(tmp_path, allow_write=True, no_connect=False)
    text = _workflow_text(ctx)
    assert "run_sql" in text
    assert "query_cube" in text
    assert "store_query" in text


def test_workflow_text_no_connect_omits_connect_tools(tmp_path):
    ctx = _make_ctx(tmp_path, allow_write=True, no_connect=True)
    text = _workflow_text(ctx)
    assert "run_sql" not in text
    assert "dry_run" not in text
    assert "query_cube" not in text
    assert "dry_plan" in text


def test_workflow_text_no_write_omits_store_query(tmp_path):
    ctx = _make_ctx(tmp_path, allow_write=False, no_connect=False)
    text = _workflow_text(ctx)
    assert "store_query" not in text


# ── Query limits reject invalid values ──────────────────────────────────────


def test_run_sql_negative_limit_rejected(tmp_path):
    engine = Mock()
    engine.query.return_value = pa.table({"value": []})
    ctx = _make_ctx(tmp_path, engine=engine)
    mcp = build_server(ctx)
    run_sql = _get_tool(mcp, "run_sql")

    with pytest.raises(ValueError, match="non-negative"):
        run_sql(sql="SELECT 1", limit=-1)

    engine.query.assert_not_called()


def test_run_sql_keeps_scale_zero_decimals_as_integers(tmp_path):
    engine = Mock()
    engine.query.return_value = pa.table(
        {
            "sum_qty": pa.array([Decimal("15")], pa.decimal128(38, 0)),
            "sum_price": pa.array([Decimal("15.00")], pa.decimal128(10, 2)),
        }
    )
    run_sql = _get_tool(build_server(_make_ctx(tmp_path, engine=engine)), "run_sql")

    rows = run_sql(sql="SELECT 1")["rows"]

    assert rows == [{"sum_qty": 15, "sum_price": 15.0}]
    assert isinstance(rows[0]["sum_qty"], int)


def test_run_sql_keeps_columns_that_share_a_name(tmp_path):
    engine = Mock()
    engine.query.return_value = pa.Table.from_arrays(
        [pa.array([1, 2]), pa.array([10, 20]), pa.array(["ann", "bob"])],
        names=["id", "id", "name"],
    )
    run_sql = _get_tool(build_server(_make_ctx(tmp_path, engine=engine)), "run_sql")

    result = run_sql(sql="SELECT 1")

    assert result["columns"] == ["id", "id_1", "name"]
    assert result["rows"] == [
        {"id": 1, "id_1": 10, "name": "ann"},
        {"id": 2, "id_1": 20, "name": "bob"},
    ]


# ── Cube queries embed truncation probes in generated SQL ──────────────────
#
# The generated SQL owns the row cap, and the connector receives `limit=None`.
# This preserves generated LIMIT/OFFSET ordering and bounds connectors that
# materialize results before slicing.


def test_query_cube_sql_only_uses_user_limit():
    """SQL-only output uses the user-requested limit."""
    ctx = _make_ctx(V5_GOLDEN, engine=Mock())
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    result = query_cube(
        cube="order_metrics",
        measures=["total_revenue", "order_count"],
        dimensions=["customer_id"],
        limit=5,
        sql_only=True,
    )

    sql = result["sql"].upper()
    assert "LIMIT 5" in sql
    assert "LIMIT 6" not in sql


def test_query_cube_offset_forwarded_in_sql_only():
    """Offset must survive into the displayed SQL alongside the user's limit."""
    ctx = _make_ctx(V5_GOLDEN, engine=Mock())
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    result = query_cube(
        cube="order_metrics",
        measures=["total_revenue"],
        dimensions=["customer_id"],
        limit=5,
        offset=10,
        sql_only=True,
    )

    assert "OFFSET 10" in result["sql"].upper()


def test_query_cube_execution_bakes_probe_into_sql_not_connector():
    """Execution embeds N+1 in cube SQL and disables connector limiting."""
    engine = Mock()
    seen = {}

    def fake_query(sql, limit):
        seen["sql"] = sql
        seen["limit"] = limit
        return pa.table({"customer_id": list(range(3))})

    engine.query = fake_query

    ctx = _make_ctx(V5_GOLDEN, engine=engine)
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    query_cube(
        cube="order_metrics",
        measures=["total_revenue"],
        dimensions=["customer_id"],
        limit=3,
        offset=10,
    )

    # The generated SQL owns the probe limit, so the connector receives None.
    assert seen["limit"] is None
    sql = seen["sql"].upper()
    assert sql.count("LIMIT") == 1, f"expected exactly one LIMIT clause: {sql}"
    assert "LIMIT 4" in sql  # effective_limit(3) + 1
    assert "OFFSET 10" in sql


def test_query_cube_truncation_probe_detects_truncation():
    """An N+1 result is truncated and sliced to the requested size."""
    engine = Mock()

    def fake_query(sql, limit):
        assert limit is None
        assert "LIMIT 4" in sql.upper()  # effective_limit(3) + 1
        # Return the probe row alongside the requested rows.
        return pa.table({"customer_id": list(range(4))})

    engine.query = fake_query

    ctx = _make_ctx(V5_GOLDEN, engine=engine)
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    result = query_cube(
        cube="order_metrics",
        measures=["total_revenue", "order_count"],
        dimensions=["customer_id"],
        limit=3,
    )

    assert result["truncated"] is True
    assert result["row_count"] == 3


def test_query_cube_not_truncated_when_rows_fit():
    """When the cube yields exactly `limit` rows (no n+1 overflow), the
    result must not be marked truncated."""
    engine = Mock()

    def fake_query(sql, limit):
        assert limit is None
        return pa.table({"customer_id": list(range(3))})

    engine.query = fake_query

    ctx = _make_ctx(V5_GOLDEN, engine=engine)
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    result = query_cube(
        cube="order_metrics",
        measures=["total_revenue", "order_count"],
        dimensions=["customer_id"],
        limit=3,
    )

    assert result["truncated"] is False
    assert result["row_count"] == 3


def test_query_cube_negative_limit_rejected_consistently():
    """Execution and SQL-only reject negative limits before SQL generation."""
    engine = Mock()
    engine.query = lambda sql, limit: pa.table({"customer_id": []})

    ctx = _make_ctx(V5_GOLDEN, engine=engine)
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    with pytest.raises(ValueError, match="non-negative"):
        query_cube(
            cube="order_metrics",
            measures=["total_revenue"],
            dimensions=["customer_id"],
            limit=-1,
        )

    with pytest.raises(ValueError, match="non-negative"):
        query_cube(
            cube="order_metrics",
            measures=["total_revenue"],
            dimensions=["customer_id"],
            limit=-1,
            sql_only=True,
        )


# ── query_cube ordering reaches the agent-facing surface ───────────────────
#
# The ordering itself is wren-core's; what these pin is that `order_by`
# survives the MCP hop on *both* paths — and that adding ORDER BY does not
# disturb the truncation probe, since core emits it before LIMIT.


def test_query_cube_order_by_in_sql_only():
    """Ordering reaches the generated SQL, ordered by output ordinal."""
    ctx = _make_ctx(V5_GOLDEN, engine=Mock())
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    result = query_cube(
        cube="order_metrics",
        measures=["total_revenue"],
        dimensions=["customer_id"],
        order_by=["total_revenue:desc"],
        limit=5,
        sql_only=True,
    )

    sql = result["sql"].upper()
    assert "ORDER BY 2 DESC" in sql
    assert sql.index("ORDER BY") < sql.index("LIMIT")


def test_query_cube_order_by_repeatable_matches_comma_form():
    """Both spec shapes the CLI accepts must produce identical SQL here too."""
    ctx = _make_ctx(V5_GOLDEN, engine=Mock())
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    def run(order_by):
        return query_cube(
            cube="order_metrics",
            measures=["total_revenue"],
            dimensions=["customer_id"],
            order_by=order_by,
            limit=5,
            sql_only=True,
        )["sql"]

    assert run(["total_revenue:desc,customer_id:asc"]) == run(
        ["total_revenue:desc", "customer_id:asc"]
    )


def test_query_cube_order_by_survives_execution_probe():
    """ORDER BY and the N+1 probe coexist; the connector still gets no limit."""
    engine = Mock()
    engine.query.return_value = pa.table(
        {"customer_id": [1, 2], "total_revenue": [9.0, 8.0]}
    )

    ctx = _make_ctx(V5_GOLDEN, engine=engine)
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    query_cube(
        cube="order_metrics",
        measures=["total_revenue"],
        dimensions=["customer_id"],
        order_by=["total_revenue:desc"],
        limit=5,
    )

    sql, connector_limit = engine.query.call_args[0]
    assert "ORDER BY 2 DESC" in sql.upper()
    assert sql.upper().endswith("LIMIT 6")
    assert connector_limit is None


def test_query_cube_order_by_unselected_member_surfaces_core_error():
    """Ordering validation stays in core; query_cube must not duplicate it."""
    ctx = _make_ctx(V5_GOLDEN, engine=Mock())
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    with pytest.raises(ValueError, match="is not selected by the query"):
        query_cube(
            cube="order_metrics",
            measures=["total_revenue"],
            dimensions=["customer_id"],
            order_by=["order_count:desc"],
            sql_only=True,
        )


def test_query_cube_order_by_bad_spec_is_readable():
    """A malformed spec reaches the caller as the parser's own message.

    query_cube shares cube_cli's spec parsers, so the error is raised there —
    same as the pre-existing `filters` / `time_dimension` behaviour.
    """
    ctx = _make_ctx(V5_GOLDEN, engine=Mock())
    mcp = build_server(ctx)
    query_cube = _get_tool(mcp, "query_cube")

    with pytest.raises(Exception, match="member:direction"):
        query_cube(
            cube="order_metrics",
            measures=["total_revenue"],
            dimensions=["customer_id"],
            order_by=["total_revenue"],
            sql_only=True,
        )

    # An empty entry alongside a valid one is rejected, not dropped.
    with pytest.raises(Exception, match="member:direction"):
        query_cube(
            cube="order_metrics",
            measures=["total_revenue"],
            dimensions=["customer_id"],
            order_by=["", "total_revenue:desc"],
            sql_only=True,
        )


# ── serve mcp never reads files, strict or not ──────────────────────────────


def _orders_manifest():
    return {
        "catalog": "wren",
        "schema": "public",
        "dataSource": "DUCKDB",
        "models": [
            {
                "name": "orders",
                "tableReference": {"catalog": "t", "schema": "main", "table": "orders"},
                "columns": [{"name": "o_orderkey", "type": "integer"}],
                "primaryKey": "o_orderkey",
            }
        ],
    }


def _serve_tool(tmp_path, monkeypatch, name: str, *flags: str):
    """Run ``wren serve mcp`` up to the transport and return one tool handler."""
    return _get_tool(
        build_server(_serve_context(tmp_path, monkeypatch, *flags)[0]), name
    )


def _serve_context(
    tmp_path, monkeypatch, *flags: str, manifest: dict | None = None, ddl=()
):
    """Run ``wren serve mcp`` up to the transport; return its context and output."""
    duckdb = pytest.importorskip("duckdb")
    import json  # noqa: PLC0415

    from typer.testing import CliRunner  # noqa: PLC0415

    import wren.mcp_server as mcp_server  # noqa: PLC0415
    from wren.cli import app  # noqa: PLC0415

    project = tmp_path / "project"
    (project / "target").mkdir(parents=True)
    (project / "wren_project.yml").write_text("schema_version: 5\n")
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    con = duckdb.connect(str(db_dir / "t.duckdb"))
    con.execute("CREATE TABLE orders AS SELECT 1 AS o_orderkey")
    con.execute("CREATE TABLE raw_events AS SELECT 'outside-mdl' AS note")
    con.execute("CREATE SCHEMA other")
    con.execute("CREATE TABLE other.orders AS SELECT 999 AS o_orderkey")
    for statement in ddl:
        con.execute(statement)
    con.close()
    manifest = manifest or _orders_manifest()
    (project / "target" / "mdl.json").write_text(json.dumps(manifest))
    home = tmp_path / "home"
    home.mkdir()
    (home / "profiles.yml").write_text(
        "active: local\nprofiles:\n  local:\n    datasource: duckdb\n"
        f"    url: {db_dir}\n    format: duckdb\n"
    )
    monkeypatch.setattr("wren.cli._WREN_HOME", home)
    monkeypatch.setattr("wren.profile._WREN_HOME", home)
    monkeypatch.setattr("wren.profile._PROFILES_FILE", home / "profiles.yml")

    captured = {}
    monkeypatch.setattr(
        mcp_server,
        "run_server",
        lambda ctx, **kwargs: captured.update(ctx=ctx),
    )
    result = CliRunner().invoke(
        app, ["serve", "mcp", "--project", str(project), "--quiet", *flags]
    )
    assert result.exit_code == 0, result.output
    return captured["ctx"], result


_FILE_READS = [
    "SELECT o.o_orderkey, s.* FROM orders o, read_csv('{path}') s",
    "SELECT o_orderkey, (SELECT content FROM read_text('{path}')) c FROM orders",
    "SELECT * FROM orders o, '{path}' s",
    "SELECT * FROM orders o, query('SELECT * FROM read_csv(''{path}'')') s",
]


@pytest.mark.parametrize("template", _FILE_READS)
def test_serve_mcp_run_sql_refuses_file_reads_by_default(
    tmp_path, monkeypatch, template
):
    secret = tmp_path / "secret.csv"
    secret.write_text("k,v\napi_key,MARKER-7f3a91\n")
    run_sql = _serve_tool(tmp_path, monkeypatch, "run_sql")

    with pytest.raises(Exception) as raised:
        run_sql(template.format(path=secret))

    assert "is not allowed" in str(raised.value)
    assert "MARKER-7f3a91" not in str(raised.value)
    assert run_sql("SELECT * FROM orders")["rows"] == [{"o_orderkey": 1}]


def test_serve_mcp_dry_run_refuses_file_reads_by_default(tmp_path, monkeypatch):
    dry_run = _serve_tool(tmp_path, monkeypatch, "dry_run")
    with pytest.raises(Exception, match="is not allowed"):
        dry_run("SELECT * FROM orders o, read_csv('/etc/passwd') s")


_NON_MDL_TABLE = "SELECT o.o_orderkey, r.note FROM orders o, t.main.raw_events r"


def test_serve_mcp_default_still_reads_tables_outside_the_mdl(tmp_path, monkeypatch):
    run_sql = _serve_tool(tmp_path, monkeypatch, "run_sql")
    assert run_sql(_NON_MDL_TABLE)["rows"] == [{"o_orderkey": 1, "note": "outside-mdl"}]


def test_serve_mcp_strict_refuses_tables_outside_the_mdl(tmp_path, monkeypatch):
    run_sql = _serve_tool(tmp_path, monkeypatch, "run_sql", "--strict")
    with pytest.raises(Exception, match="Qualified table name"):
        run_sql(_NON_MDL_TABLE)
    with pytest.raises(Exception, match="Qualified table name"):
        run_sql("SELECT * FROM t.other.orders")
    assert run_sql("SELECT * FROM orders")["rows"] == [{"o_orderkey": 1}]


# ── --session-property reaches every query tool ─────────────────────────────

_DEALS_MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "dataSource": "DUCKDB",
    "models": [
        {
            "name": "deals",
            "tableReference": {"catalog": "t", "schema": "main", "table": "deals"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "region", "type": "varchar"},
                {"name": "amount", "type": "integer"},
            ],
            "primaryKey": "id",
            "rowLevelAccessControls": [
                {
                    "name": "region_access",
                    "requiredProperties": [
                        {"name": "session_region", "required": True}
                    ],
                    "condition": "region = @session_region",
                }
            ],
        }
    ],
    "cubes": [
        {
            "name": "pipeline",
            "baseObject": "deals",
            "measures": [
                {"name": "total", "expression": "SUM(amount)", "type": "BIGINT"}
            ],
            "dimensions": [],
        }
    ],
}
_DEALS_DDL = [
    "CREATE TABLE deals AS SELECT * FROM (VALUES "
    "(1, 'EMEA', 100), (2, 'APAC', 900), (3, 'EMEA', 50)) AS d(id, region, amount)"
]
_EMEA = ("--session-property", "session_region='EMEA'")
_RAW_DEALS = "SELECT d.id FROM t.main.deals d ORDER BY d.id"


def _serve_deals(tmp_path, monkeypatch, *flags: str):
    ctx, _ = _serve_context(
        tmp_path, monkeypatch, *flags, manifest=_DEALS_MANIFEST, ddl=_DEALS_DDL
    )
    monkeypatch.setattr("wren.context.build_json", lambda project: _DEALS_MANIFEST)
    server = build_server(ctx)
    return lambda name, *args, **kwargs: _get_tool(server, name)(*args, **kwargs)


def _call_every_query_tool(call) -> dict:
    sql = "SELECT id FROM deals ORDER BY id"
    return {
        "run_sql": lambda: call("run_sql", sql)["rows"],
        "dry_run": lambda: call("dry_run", sql),
        "dry_plan": lambda: "'EMEA'" in call("dry_plan", sql),
        "query_cube": lambda: call("query_cube", cube="pipeline", measures=["total"])[
            "rows"
        ],
    }


def test_session_property_applies_to_every_query_tool(tmp_path, monkeypatch):
    call = _serve_deals(tmp_path, monkeypatch, *_EMEA)
    assert {name: run() for name, run in _call_every_query_tool(call).items()} == {
        "run_sql": [{"id": 1}, {"id": 3}],
        "dry_run": {"ok": True},
        "dry_plan": True,
        "query_cube": [{"total": 150}],
    }


def test_every_query_tool_fails_without_a_required_property(tmp_path, monkeypatch):
    call = _serve_deals(tmp_path, monkeypatch)
    for run in _call_every_query_tool(call).values():
        with pytest.raises(Exception, match="session_region is required"):
            run()


def test_session_property_applies_to_dry_plan_without_a_connection(
    tmp_path, monkeypatch
):
    call = _serve_deals(tmp_path, monkeypatch, "--no-connect", *_EMEA)
    assert "'EMEA'" in call("dry_plan", "SELECT id FROM deals")


def test_no_tool_lets_the_client_choose_the_session_properties(tmp_path):
    import asyncio  # noqa: PLC0415

    ctx = _make_ctx(tmp_path, session_properties={"session_region": "'EMEA'"})
    for tool in asyncio.run(build_server(ctx).list_tools()):
        assert not [arg for arg in tool.inputSchema["properties"] if "propert" in arg]


def test_access_rules_need_strict_to_cover_the_database_tables(tmp_path, monkeypatch):
    """The rules belong to the model. Only --strict closes the way around it."""
    call = _serve_deals(tmp_path / "default", monkeypatch, *_EMEA)
    assert [row["id"] for row in call("run_sql", _RAW_DEALS)["rows"]] == [1, 2, 3]

    call = _serve_deals(tmp_path / "strict", monkeypatch, "--strict", *_EMEA)
    with pytest.raises(Exception, match="Qualified table name"):
        call("run_sql", _RAW_DEALS)
    assert call("run_sql", "SELECT id FROM deals")["row_count"] == 2


def test_unused_session_property_is_reported_at_startup(tmp_path, monkeypatch):
    from loguru import logger  # noqa: PLC0415

    messages = []
    sink = logger.add(messages.append, format="{message}")
    try:
        _serve_context(
            tmp_path,
            monkeypatch,
            *_EMEA,
            "--session-property",
            "sesion_level=3",
            manifest=_DEALS_MANIFEST,
            ddl=_DEALS_DDL,
        )
    finally:
        logger.remove(sink)
    assert [m.strip() for m in messages if "session property" in m] == [
        "No access rule uses the session property 'sesion_level'"
    ]


def test_registration_command_keeps_the_session_properties():
    from wren.serve_cli import _serve_args  # noqa: PLC0415

    args = _serve_args(
        Path("p"), None, False, False, session_properties={"session_region": "'EMEA'"}
    )
    assert args[-2:] == list(_EMEA)


def test_startup_banner_prints_the_session_properties(tmp_path, monkeypatch):
    from typer.testing import CliRunner  # noqa: PLC0415

    from wren import mcp_server, serve_cli  # noqa: PLC0415

    contexts = [_make_ctx(tmp_path), _make_ctx(tmp_path / "other")]
    for ctx in contexts:
        ctx.engine.manifest_str = "e30="  # {}
    monkeypatch.setattr(serve_cli, "_load_mcp_context", Mock(side_effect=contexts))
    monkeypatch.setattr(serve_cli, "_required_project_profile", lambda path: "pinned")
    monkeypatch.setattr(mcp_server, "run_server", Mock())
    args = ["mcp", "--project", "finance=main", "--project", "sales=other", *_EMEA]
    result = CliRunner().invoke(serve_cli.serve_app, args)

    assert result.exit_code == 0, result.output
    assert '"--session-property"' in result.output
    assert "\"session_region='EMEA'\"" in result.output
    for ctx in contexts:
        assert ctx.session_properties == {"session_region": "'EMEA'"}


def test_governed_mode_refuses_session_properties(tmp_path, monkeypatch):
    from typer.testing import CliRunner  # noqa: PLC0415

    from wren import agent_service, serve_cli  # noqa: PLC0415

    launch = Mock()
    monkeypatch.setattr(agent_service, "launch", launch)
    governed = ["mcp"]
    for flag in ("--service-config", "--agent-profile", "--runtime"):
        governed += [flag, str(tmp_path)]
    runner = CliRunner()
    assert runner.invoke(serve_cli.serve_app, governed).exit_code == 0
    launch.assert_called_once()
    refused = runner.invoke(serve_cli.serve_app, [*governed, *_EMEA])
    assert refused.exit_code == 1
    assert "--session-property are unsupported" in refused.output
    launch.assert_called_once()


def test_project_routing_schema_and_dispatch(tmp_path):
    import asyncio  # noqa: PLC0415

    default = _make_ctx(tmp_path)
    other = _make_ctx(tmp_path / "other")
    single = build_server(default)
    multi = build_server(ProjectRegistry({"default": default, "sales": other}))
    tools = {tool.name: tool for tool in asyncio.run(multi.list_tools())}
    assert not {"store_query", "recall_queries", "list_stored_queries"} & tools.keys()
    assert _get_tool(multi, "list_projects")() == {
        "projects": ["default", "sales"],
    }
    for tool in asyncio.run(single.list_tools()):
        assert "project" not in tool.inputSchema["properties"]
        if tool.name in tools:
            assert "project" in tools[tool.name].inputSchema["required"]
            assert (
                "list_projects"
                in tools[tool.name].inputSchema["properties"]["project"]["description"]
            )
    asyncio.run(multi.call_tool("dry_run", {"project": "sales", "sql": "SELECT 1"}))
    other.engine.dry_run.assert_called_once_with("SELECT 1")
    with pytest.raises(ValueError, match="default, sales"):
        _get_tool(multi, "dry_run")("SELECT 2", project="../other")
    default.engine.dry_run.assert_not_called()
    with pytest.raises(ValueError, match="default, sales"):
        asyncio.run(multi.call_tool("dry_run", {"sql": "SELECT 3"}))
    default.engine.dry_run.assert_not_called()
    asyncio.run(multi.call_tool("dry_run", {"sql": "SELECT 3", "project": "default"}))
    default.engine.dry_run.assert_called_once_with("SELECT 3")


def test_concurrent_cube_projects(tmp_path, monkeypatch):
    import base64  # noqa: PLC0415
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
    from threading import Barrier  # noqa: PLC0415

    import wren_core  # noqa: PLC0415

    barrier = Barrier(2)

    def compile_cube(query, mdl):
        barrier.wait(timeout=5)
        return mdl

    monkeypatch.setattr(wren_core, "cube_query_to_sql", compile_cube)
    contexts = {name: _make_ctx(tmp_path / name) for name in ("sales", "finance")}
    for name, ctx in contexts.items():
        manifest = '{"name": "' + name + '"}'
        ctx.engine.manifest_str = base64.b64encode(manifest.encode()).decode()
        ctx.engine.query.return_value = pa.table({"amount": [1]})
    mcp = build_server(ProjectRegistry(contexts))
    query = _get_tool(mcp, "query_cube")
    with ThreadPoolExecutor(2) as pool:
        calls = [
            pool.submit(query, cube="orders", measures=["amount"], **kwargs)
            for kwargs in ({"project": "sales"}, {"project": "finance"})
        ]
        for call in calls:
            call.result()
    for name, ctx in contexts.items():
        ctx.engine.query.assert_called_once_with('{"name": "' + name + '"}', None)


def test_peer_project_cli(tmp_path, monkeypatch):
    from typer.testing import CliRunner  # noqa: PLC0415

    from wren import mcp_server, serve_cli  # noqa: PLC0415

    load = Mock(side_effect=[_make_ctx(tmp_path), _make_ctx(tmp_path / "other")])
    run = Mock()
    monkeypatch.setattr(serve_cli, "_load_mcp_context", load)
    monkeypatch.setattr(mcp_server, "run_server", run)
    monkeypatch.setattr(serve_cli, "_required_project_profile", lambda path: "pinned")
    args = ["mcp", "--project", "finance=main", "--project", "sales=other"]
    runner = CliRunner()
    for flags in (
        ["--allow-write"],
        ["--no-connect"],
        ["--transport", "http"],
        ["--project", "sales=again"],
        ["--profile", "bad"],
        ["--project", "unnamed"],
    ):
        assert runner.invoke(serve_cli.serve_app, args + flags).exit_code == 2
    load.assert_not_called()
    result = runner.invoke(serve_cli.serve_app, args)
    assert result.exit_code == 0, result.output
    load.assert_called_with(Path("other"), "pinned", False, False, False)
    assert list(run.call_args.args[0].projects) == ["finance", "sales"]
    for alias, path in (("finance", "main"), ("sales", "other")):
        assert f"{alias}={Path(path).absolute()}" in result.output


def test_multi_project_rejects_http_before_build(tmp_path, monkeypatch):
    from wren import mcp_server  # noqa: PLC0415

    build = Mock()
    monkeypatch.setattr(mcp_server, "build_server", build)
    with pytest.raises(ValueError, match="stdio"):
        mcp_server.run_server(
            ProjectRegistry(
                {"sales": _make_ctx(tmp_path), "other": _make_ctx(tmp_path / "other")}
            ),
            transport="http",
        )
    build.assert_not_called()


@pytest.mark.parametrize("missing", ["main", "other"])
def test_multi_project_requires_explicit_profiles(tmp_path, monkeypatch, missing):
    from typer.testing import CliRunner  # noqa: PLC0415

    from wren import cli, mcp_server, profile, serve_cli  # noqa: PLC0415

    for name in ("main", "other"):
        root = tmp_path / name
        (root / "target").mkdir(parents=True)
        (root / "wren_project.yml").write_text("schema_version: 5\n")
        (root / "target" / "mdl.json").write_text("{}")
    build = Mock(side_effect=AssertionError("Unexpected fallback to active profile"))
    monkeypatch.setattr(cli, "_build_engine", build)
    monkeypatch.setattr(profile, "get_active_profile", build)
    run = Mock()
    monkeypatch.setattr(mcp_server, "run_server", run)
    args = [
        "mcp",
        "--project",
        f"main={tmp_path / 'main'}",
        "--project",
        f"other={tmp_path / 'other'}",
    ]
    if missing == "other":
        (tmp_path / "main" / "wren_project.yml").write_text("profile: sales\n")
    result = CliRunner().invoke(serve_cli.serve_app, args)
    assert result.exit_code == 2, result.output
    assert "profile" in result.output
    build.assert_not_called()
    run.assert_not_called()


def test_single_project_rejects_selector_before_fastmcp_filters_it(tmp_path):
    import asyncio  # noqa: PLC0415

    ctx = _make_ctx(tmp_path)
    server = build_server(ctx)
    with pytest.raises(ValueError, match="single-project"):
        asyncio.run(
            server.call_tool("dry_run", {"sql": "SELECT 1", "project": "finance"})
        )
    ctx.engine.dry_run.assert_not_called()


def test_multiple_spark_projects_rejected(tmp_path):
    from wren.model.data_source import DataSource  # noqa: PLC0415

    first, second = _make_ctx(tmp_path), _make_ctx(tmp_path / "other")
    first.engine.data_source = DataSource.spark
    second.engine.data_source = DataSource.duckdb
    build_server(ProjectRegistry({"sales": first, "other": second}))
    second.engine.data_source = DataSource.spark
    with pytest.raises(ValueError, match="Spark"):
        build_server(ProjectRegistry({"sales": first, "other": second}))


def test_multi_project_cube_uses_startup_manifest(tmp_path):
    import base64  # noqa: PLC0415
    import json  # noqa: PLC0415

    from wren.context import build_json  # noqa: PLC0415

    manifest = build_json(V5_GOLDEN)
    other = _make_ctx(tmp_path / "other")
    other.engine.manifest_str = base64.b64encode(json.dumps(manifest).encode()).decode()
    server = build_server(
        ProjectRegistry({"sales": _make_ctx(tmp_path), "other": other})
    )
    # The live project directory is unavailable after startup.
    assert _get_tool(server, "get_mdl")(project="other") == manifest
    assert (
        _get_tool(server, "get_data_source")(project="other")["data_source"]
        == manifest["dataSource"]
    )
    model = manifest["models"][0]
    models = _get_tool(server, "list_models")(project="other")["models"]
    assert models[0]["name"] == model["name"]
    details = _get_tool(server, "describe_model")(project="other", name=model["name"])
    assert details["primary_key"] == model["primaryKey"]
    assert details["columns"][0]["name"] == model["columns"][0]["name"]
    cube = manifest["cubes"][0]
    cubes = _get_tool(server, "list_cubes")(project="other")["cubes"]
    assert cubes[0]["base_object"] == cube["baseObject"]
    details = _get_tool(server, "describe_cube")(project="other", name=cube["name"])
    assert details["measures"][0]["name"] == cube["measures"][0]["name"]
    result = _get_tool(server, "query_cube")(
        project="other",
        cube="order_metrics",
        measures=["total_revenue"],
        sql_only=True,
        limit=5,
    )
    assert "LIMIT 5" in result["sql"].upper()


def test_peer_stdio_duckdb(tmp_path, monkeypatch):
    import asyncio  # noqa: PLC0415
    import json  # noqa: PLC0415
    import sys  # noqa: PLC0415

    from mcp import ClientSession, StdioServerParameters  # noqa: PLC0415
    from mcp.client.stdio import stdio_client  # noqa: PLC0415

    duckdb = pytest.importorskip("duckdb")
    from wren.serve_cli import _serve_args  # noqa: PLC0415

    monkeypatch.chdir(tmp_path)
    projects = {}
    profiles = ["profiles:"]
    for name, value in (("sales", 1), ("finance", 42)):
        root = tmp_path / name
        (root / "target").mkdir(parents=True)
        (root / "target" / "mdl.json").write_text(json.dumps(_orders_manifest()))
        (root / "wren_project.yml").write_text(f"schema_version: 5\nprofile: {name}\n")
        rules = root / "knowledge" / "rules"
        rules.mkdir(parents=True)
        (rules / "policy.md").write_text(f"Rules for {name}")
        db = root / "db"
        db.mkdir()
        with duckdb.connect(str(db / "t.duckdb")) as con:
            con.execute(f"CREATE TABLE orders AS SELECT {value} AS o_orderkey")
        profiles.extend(
            [
                f"  {name}:",
                "    datasource: duckdb",
                f"    url: {db}",
                "    format: duckdb",
            ]
        )
        projects[name] = Path(name)
    # Register relative paths, then launch the generated command from another cwd.
    args = _serve_args(projects, profile=None, allow_write=False, no_connect=False)
    client_dir = tmp_path / "client"
    client_dir.mkdir()
    (tmp_path / "profiles.yml").write_text("\n".join(profiles))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from wren.cli import app; app()", *args, "--quiet"],
        cwd=client_dir,
        env={"WREN_HOME": str(tmp_path), "PYTHONUTF8": "1"},
    )

    async def exercise():
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            result = await client.call_tool("list_projects", {})
            assert json.loads(result.content[0].text) == {
                "projects": ["sales", "finance"]
            }
            sql = {"sql": "SELECT o_orderkey FROM orders"}
            for invalid in ({}, {"project": "unknown"}):
                result = await client.call_tool("run_sql", {**sql, **invalid})
                assert result.isError and "sales, finance" in result.content[0].text
            for project, expected in (("sales", 1), ("finance", 42), ("sales", 1)):
                rules = await client.call_tool("get_instructions", {"project": project})
                assert (
                    f"Rules for {project}"
                    in json.loads(rules.content[0].text)["instructions"]
                )
                result = await client.call_tool("run_sql", {**sql, "project": project})
                assert not result.isError, result.content
                assert json.loads(result.content[0].text)["rows"] == [
                    {"o_orderkey": expected}
                ]

    asyncio.run(exercise())


def test_peer_cli_configuration_errors(tmp_path, monkeypatch):
    from typer.testing import CliRunner  # noqa: PLC0415

    from wren import serve_cli  # noqa: PLC0415
    from wren.model.data_source import DataSource  # noqa: PLC0415

    runner = CliRunner()
    args = ["mcp", "--project", f"a={tmp_path}", "--project", f"b={tmp_path / 'b'}"]
    result = runner.invoke(serve_cli.serve_app, args)
    assert result.exit_code == 2
    assert "Project file not found" in result.output
    ctx = _make_ctx(tmp_path)
    ctx.engine.data_source = DataSource.spark
    monkeypatch.setattr(serve_cli, "_required_project_profile", lambda _: "spark")
    monkeypatch.setattr(serve_cli, "_load_mcp_context", Mock(return_value=ctx))
    result = runner.invoke(serve_cli.serve_app, args)
    assert result.exit_code == 2
    assert "Only one Spark project" in result.output
