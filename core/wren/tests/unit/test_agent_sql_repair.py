import duckdb
import pytest

from wren.agent_sql_repair import (
    RepairScope,
    execution_diagnostic,
    repair_syntax,
    temporal_join_hint,
)

SCHEMA = {
    "events": {"amount": "DOUBLE", "currency": "VARCHAR", "dt": "DATE"},
    "rates": {"currency": "VARCHAR", "dt": "DATE", "rate": "DOUBLE"},
}
LOOKUP = """SELECT SUM(e.amount * CASE WHEN e.currency='USD' THEN 1 ELSE
(SELECT r.rate FROM rates r WHERE r.currency=e.currency AND r.dt<=e.dt
 ORDER BY r.dt DESC LIMIT 1) END) FROM events e"""
SCALAR_LOOKUP = """(SELECT r.rate FROM rates r
WHERE r.currency=e.currency AND r.dt<=e.dt ORDER BY r.dt DESC LIMIT 1)"""


@pytest.fixture
def lookup_db():
    with duckdb.connect() as db:
        db.execute("CREATE TABLE events(amount DOUBLE,currency VARCHAR,dt DATE)")
        db.execute("CREATE TABLE rates(currency VARCHAR,dt DATE,rate DOUBLE)")
        db.execute(
            "INSERT INTO events VALUES (10,'EUR','2025-01-06'),(20,'EUR','2025-01-06')"
        )
        db.execute("INSERT INTO rates VALUES ('EUR','2025-01-03',2)")
        yield db


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT e.amount * {SCALAR_LOOKUP}, k FROM events e CROSS JOIN (SELECT 1 AS k)",
        "WITH unrelated AS (SELECT k FROM (SELECT 1 AS k)) "
        f"SELECT e.amount * {SCALAR_LOOKUP} FROM events e",
        f"SELECT e.amount * {SCALAR_LOOKUP}, (SELECT k FROM (SELECT 1 AS k)) FROM events e",
        f"SELECT e.currency,e.dt,{SCALAR_LOOKUP} AS r FROM events e GROUP BY e.currency,e.dt",
        f"SELECT e.currency,e.dt,SUM(e.amount),{SCALAR_LOOKUP} AS r FROM events e GROUP BY e.currency,e.dt",
        f"SELECT e.currency,e.dt,{SCALAR_LOOKUP} AS r FROM events e GROUP BY ALL",
        f"SELECT e.currency,e.dt,SUM({SCALAR_LOOKUP}) OVER () AS r FROM events e GROUP BY e.currency,e.dt",
        f"SELECT GROUPING({SCALAR_LOOKUP}) FROM events e GROUP BY {SCALAR_LOOKUP}",
        f"SELECT GROUPING_ID({SCALAR_LOOKUP}) FROM events e GROUP BY {SCALAR_LOOKUP}",
        f"SELECT COLUMNS('.*'), {SCALAR_LOOKUP} AS v FROM events e",
        f"SELECT COLUMNS(c -> c <> 'amount'), {SCALAR_LOOKUP} AS v FROM events e",
        f"SELECT MAX(COLUMNS(c -> c <> 'amount')), SUM({SCALAR_LOOKUP}) AS v FROM events e",
    ],
    ids=[
        "invented-owner-alias",
        "invented-cte-alias",
        "invented-nested-alias",
        "grouped-lookup",
        "grouped-lookup-beside-aggregate",
        "group-by-all",
        "window-aggregate-is-not-group-aggregate",
        "grouping-indicator",
        "grouping-id-indicator",
        "columns-regex",
        "columns-lambda",
        "columns-inside-aggregate",
    ],
)
def test_unsafe_lookup_owners_keep_original_sql_and_result(sql, lookup_db):
    expected = lookup_db.execute(sql).fetchall()
    labels = [c[0] for c in lookup_db.description]
    fixed, codes = repair_syntax(sql, SCHEMA)
    assert (fixed, codes) == (sql, [])
    assert sorted(lookup_db.execute(fixed).fetchall()) == sorted(expected)
    assert [c[0] for c in lookup_db.description] == labels


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT e.amount * {SCALAR_LOOKUP}, k FROM events e CROSS JOIN (SELECT 1 AS k) AS declared",
        f"SELECT e.currency,SUM({SCALAR_LOOKUP}) AS r FROM events e GROUP BY e.currency",
    ],
)
def test_declared_alias_and_grouped_aggregate_lookup_still_lower(sql, lookup_db):
    expected = lookup_db.execute(sql).fetchall()
    fixed, codes = repair_syntax(sql, SCHEMA)
    assert codes == ["latest_prior_lookup"]
    assert sorted(lookup_db.execute(fixed).fetchall()) == sorted(expected)


def test_latest_prior_scalar_lookup_is_lowered_without_changing_values():
    fixed, codes = repair_syntax(LOOKUP, SCHEMA)
    assert codes == ["latest_prior_lookup"]
    with duckdb.connect() as db:
        db.execute("CREATE TABLE events(amount DOUBLE,currency VARCHAR,dt DATE)")
        db.execute("CREATE TABLE rates(currency VARCHAR,dt DATE,rate DOUBLE)")
        db.execute(
            "INSERT INTO events VALUES (10,'USD','2025-01-06'),(10,'EUR','2025-01-06'),(10,'GBP','2025-01-06'),(10,'EUR','2025-01-10')"
        )
        db.execute(
            "INSERT INTO rates VALUES ('EUR','2025-01-03',2),('EUR','2025-01-08',3),('EUR','2025-02-03',9)"
        )
        assert (
            db.execute(LOOKUP).fetchall() == db.execute(fixed).fetchall() == [(60.0,)]
        )
    assert repair_syntax(fixed, SCHEMA) == (fixed, [])


@pytest.mark.parametrize(
    "sql",
    [
        LOOKUP.replace("DESC", "ASC"),
        LOOKUP.replace("LIMIT 1", "LIMIT 2"),
        LOOKUP.replace("LIMIT 1", "LIMIT 1 OFFSET 1"),
        LOOKUP.replace("LIMIT 1", "LIMIT 1 PERCENT"),
        LOOKUP.replace("FROM rates r", "FROM rates r TABLESAMPLE SYSTEM (50)"),
        LOOKUP.replace("r.dt<=e.dt", "r.dt>=e.dt"),
        LOOKUP.replace(" AND ", " OR "),
        LOOKUP.replace("r.rate FROM", "MAX(r.rate) FROM"),
        LOOKUP.replace("r.dt DESC", "r.dt DESC, r.rate DESC"),
        LOOKUP.replace("r.dt<=e.dt", "r.dt<=e.dt AND r.rate>0"),
        LOOKUP.replace("r.currency=e.currency", "r.currency='EUR'"),
        LOOKUP.replace("r.rate FROM", "r.secret FROM"),
        "SELECT e.*, (SELECT r.rate FROM rates r WHERE r.currency=e.currency AND r.dt<=e.dt ORDER BY r.dt DESC LIMIT 1) FROM events e",
    ],
)
def test_other_scalar_queries_are_not_rewritten(sql):
    assert repair_syntax(sql, SCHEMA) == (sql, [])


@pytest.mark.parametrize(
    "sql",
    [
        LOOKUP.replace("r.dt<=e.dt", "CAST(e.dt AS DATE)>=r.dt"),
        LOOKUP.replace("e.", "__wren_rate.").replace("events e", "events __wren_rate"),
        LOOKUP.replace("r.rate FROM rates r", "rate FROM rates")
        .replace("r.currency", "currency")
        .replace("r.dt", "dt"),
        "WITH rows AS (SELECT * FROM events) "
        + LOOKUP.replace("FROM events e", "FROM rows e"),
    ],
)
def test_lookup_lowering_keeps_bindings_under_casts_aliases_and_ctes(sql):
    fixed, codes = repair_syntax(sql, SCHEMA)
    assert codes == ["latest_prior_lookup"]
    with duckdb.connect() as db:
        db.execute("CREATE TABLE events(amount DOUBLE,currency VARCHAR,dt DATE)")
        db.execute("CREATE TABLE rates(currency VARCHAR,dt DATE,rate DOUBLE)")
        db.execute(
            "INSERT INTO events VALUES (10,'USD','2025-01-06'),(10,'EUR','2025-01-06')"
        )
        db.execute(
            "INSERT INTO rates VALUES ('EUR','2025-01-03',2),('EUR','2025-02-03',9)"
        )
        assert db.execute(sql).fetchall() == db.execute(fixed).fetchall() == [(30.0,)]


SQL = """SELECT SUM(e.amount * CASE WHEN e.currency='USD' THEN 1 ELSE r.rate END)
FROM events LEFT ASOF JOIN rates r ON e.currency=r.currency AND e.dt>=r.dt
WHERE e.dt >= DATE '2025-01-01' AND e.dt < DATE '2025-02-01'"""


@pytest.mark.parametrize(
    "sql",
    [
        LOOKUP.replace("e.amount", "amount").replace(
            "CASE WHEN e.currency", "CASE WHEN currency"
        ),
        LOOKUP + " WHERE currency='EUR' AND dt<DATE '2025-02-01'",
        LOOKUP.replace("SELECT SUM", "SELECT currency, SUM", 1)
        + " GROUP BY currency ORDER BY currency",
        LOOKUP.replace("SELECT SUM", "SELECT currency AS bucket, SUM", 1)
        + " GROUP BY bucket ORDER BY bucket",
        LOOKUP.replace("SELECT SUM", "SELECT LOWER(currency) AS bucket, SUM", 1)
        + " GROUP BY bucket ORDER BY bucket",
        LOOKUP.replace("SELECT SUM", "SELECT LOWER(e.currency) AS currency, SUM", 1)
        + " GROUP BY LOWER(e.currency) ORDER BY currency",
        LOOKUP.replace("SELECT SUM", "SELECT LOWER(e.currency) AS currency, SUM", 1)
        + " GROUP BY LOWER(e.currency) HAVING currency<>'gbp' ORDER BY currency",
        LOOKUP.replace("END) FROM", "END) AS rate FROM") + " HAVING rate>0",
        "WITH rows AS (SELECT * FROM events) "
        + LOOKUP.replace("FROM events e", "FROM rows e").replace(
            "CASE WHEN e.currency", "CASE WHEN currency"
        ),
        "SELECT e.amount AS currency, (SELECT r.rate FROM rates r WHERE r.currency=e.currency AND r.dt<=e.dt ORDER BY r.dt DESC LIMIT 1) AS value FROM events e ORDER BY currency",
        "SELECT currency, (SELECT r.rate FROM rates r WHERE r.currency=e.currency AND r.dt<=e.dt ORDER BY r.dt DESC LIMIT 1) AS value FROM events e ORDER BY dt, currency",
    ],
)
def test_lowering_preserves_existing_column_and_output_alias_bindings(sql):
    fixed, codes = repair_syntax(sql, SCHEMA)
    assert codes == ["latest_prior_lookup"]
    with duckdb.connect() as db:
        db.execute("CREATE TABLE events(amount DOUBLE,currency VARCHAR,dt DATE)")
        db.execute("CREATE TABLE rates(currency VARCHAR,dt DATE,rate DOUBLE)")
        db.execute(
            "INSERT INTO events VALUES (10,'USD','2025-01-06'),(20,'EUR','2025-01-06')"
        )
        db.execute(
            "INSERT INTO rates VALUES ('EUR','2025-01-03',2),('EUR','2025-02-03',9)"
        )
        assert db.execute(sql).fetchall() == db.execute(fixed).fetchall()


def test_bounded_repairs_execute_without_dropping_base_currency():
    fixed, codes = repair_syntax(SQL, SCHEMA)
    assert codes == ["asof_keyword_order", "missing_table_alias"]
    with duckdb.connect() as db:
        db.execute("CREATE TABLE events(amount DOUBLE,currency VARCHAR,dt DATE)")
        db.execute("CREATE TABLE rates(currency VARCHAR,dt DATE,rate DOUBLE)")
        db.execute(
            "INSERT INTO events VALUES (10,'USD','2025-01-06'),(10,'EUR','2025-01-06')"
        )
        db.execute(
            "INSERT INTO rates VALUES ('EUR','2025-01-03',2),('EUR','2025-02-03',9)"
        )
        assert db.execute(fixed).fetchone()[0] == 30
        assert (
            db.execute(fixed.replace("ASOF LEFT JOIN", "ASOF JOIN")).fetchone()[0] == 20
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'LEFT ASOF JOIN' FROM events",
        'SELECT "LEFT", "ASOF", "JOIN" FROM events',
        "SELECT amount FROM events -- LEFT ASOF JOIN\n",
        "SELECT e.amount FROM events; SELECT e.amount FROM events",
        "WITH x AS (SELECT amount FROM events) SELECT e.amount FROM x",
        "SELECT e.amount FROM events a JOIN events b ON a.dt=b.dt",
        "SELECT e.amount, events.dt FROM events",
        "SELECT e.secret FROM events",
    ],
)
def test_does_not_guess_or_rewrite_other_constructs(sql):
    assert repair_syntax(sql, SCHEMA) == (sql, [])


def test_ambiguous_missing_alias_is_not_inferred():
    sql = "SELECT x.currency FROM events CROSS JOIN rates"
    assert repair_syntax(sql, SCHEMA) == (sql, [])


def test_repair_scope_preserves_temporal_join_and_window_but_not_alias_spelling():
    fixed, _ = repair_syntax(SQL, SCHEMA)
    guard = RepairScope()
    guard.failed(fixed)
    assert not guard.changed(fixed.replace("e.", "evt.").replace("AS e ", "AS evt "))
    assert guard.changed(fixed.replace("ASOF LEFT JOIN", "ASOF JOIN"))
    assert guard.changed(fixed.replace("2025-02-01", "2025-01-15"))
    assert guard.changed("SELECT SUM(amount) FROM events")
    guard.succeeded()
    assert not guard.changed("SELECT COUNT(*) FROM events")


def test_engine_diagnostic_never_echoes_driver_data():
    code, hint = execution_diagnostic(
        ValueError(
            "PRIVATE_PATH column must appear in the GROUP BY clause PRIVATE_VALUE"
        )
    )
    assert code == "grouping_expression"
    assert "entire numeric measure expression" in hint
    assert "requested grain" in hint
    assert "PRIVATE" not in hint
    code, hint = execution_diagnostic(ValueError("PRIVATE_PATH PRIVATE_VALUE"))
    assert code is None
    assert "PRIVATE" not in hint


def test_missing_asof_inequality_has_specific_binding_free_feedback():
    fixed, _ = repair_syntax(SQL, SCHEMA)
    assert temporal_join_hint(fixed) is None
    hint = temporal_join_hint(fixed.replace(" AND e.dt >= r.dt", ""))
    assert "no temporal inequality" in hint
    assert "events" not in hint and "rates" not in hint
    assert temporal_join_hint("SELECT FROM") is None
    assert temporal_join_hint("SELECT amount FROM events") is None
