"""Declared checks run through the same evaluator used by the private SQL service."""

import pytest
from sqlglot import parse_one

from wren.declared_default_check import DefaultsChecker
from wren.declared_default_fx import evaluate
from wren.declared_defaults import ColumnRef, QueryRule, load_declarations_from_rules

pytestmark = pytest.mark.unit

MANIFEST = {
    "models": [
        {
            "name": "old",
            "columns": [{"name": n} for n in ["id", "placed", "shipped", "migrated"]],
        },
        {"name": "new", "columns": [{"name": n} for n in ["id", "legacy_id"]]},
    ]
}
TIME = QueryRule(
    "utc",
    "require_timezone",
    (ColumnRef("old", "placed"), ColumnRef("old", "shipped")),
    "America/Los_Angeles",
    "UTC",
    ("1970-01-01 00:00:00",),
)
UNIQUE = QueryRule("people", "unique_union", (ColumnRef("old", "id"),))
DISJOINT = QueryRule(
    "migration",
    "disjoint_sources",
    (ColumnRef("new", "legacy_id"), ColumnRef("old", "migrated")),
)


def check(rule, sql):
    checker = DefaultsChecker([rule], MANIFEST, "duckdb")
    verdict = evaluate(checker, parse_one(sql, read="duckdb"))
    assert verdict is not None
    return verdict


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT EXTRACT(YEAR FROM CAST(placed AS TIMESTAMP)) FROM old",
        "SELECT COUNT(*) FROM old WHERE placed >= '2020-01-01'",
        "WITH x AS (SELECT placed AS p FROM old) SELECT EXTRACT(YEAR FROM CAST(p AS TIMESTAMP)) FROM x",
        "WITH x AS (SELECT lower(placed) AS p FROM old) SELECT EXTRACT(YEAR FROM CAST(p AS TIMESTAMP)) FROM x",
    ],
)
def test_rejects_naive_calendar_operations(sql):
    assert check(TIME, sql).violations == ("utc",)


UTC = "CAST(placed AS TIMESTAMP) AT TIME ZONE 'America/Los_Angeles' AT TIME ZONE 'UTC'"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT EXTRACT(YEAR FROM ({UTC})) FROM old",
        f"SELECT COUNT(*) FROM old WHERE ({UTC}) >= TIMESTAMP '2020-01-01'",
        f"WITH x AS (SELECT ({UTC}) AS p FROM old) SELECT EXTRACT(YEAR FROM p) FROM x",
        "SELECT COUNT(*) FROM old WHERE shipped <> '1970-01-01 00:00:00'",
        "SELECT placed FROM old LIMIT 5",
    ],
)
def test_accepts_converted_calendar_operations_and_raw_diagnostics(sql):
    assert not check(TIME, sql).violations


@pytest.mark.parametrize(
    "sql,broken",
    [
        (
            "SELECT COUNT(*) FROM (SELECT id FROM old UNION ALL SELECT id FROM old) x",
            True,
        ),
        (
            "SELECT COUNT(*) FROM (SELECT DISTINCT id FROM old UNION ALL SELECT DISTINCT id FROM old) x",
            True,
        ),
        (
            "SELECT COUNT(DISTINCT id) FROM (SELECT id FROM old UNION ALL SELECT id FROM old) x",
            False,
        ),
        ("SELECT COUNT(*) FROM (SELECT id FROM old UNION SELECT id FROM old) x", False),
        (
            "SELECT COUNT(*) FROM (SELECT DISTINCT id FROM (SELECT id FROM old UNION ALL SELECT id FROM old) x) y",
            False,
        ),
        ("SELECT COUNT(*) FROM old", False),
    ],
)
def test_identity_union_requires_global_dedup(sql, broken):
    assert bool(check(UNIQUE, sql).violations) is broken


@pytest.mark.parametrize(
    "sql,broken",
    [
        ("SELECT (SELECT COUNT(*) FROM old)+(SELECT COUNT(*) FROM new)", True),
        (
            "SELECT (SELECT COUNT(*) FROM old)+(SELECT COUNT(*) FROM new WHERE legacy_id IS NULL)",
            False,
        ),
        (
            "SELECT (SELECT COUNT(*) FROM old WHERE migrated IS NULL)+(SELECT COUNT(*) FROM new)",
            False,
        ),
        (
            "SELECT (SELECT COUNT(*) FROM old)+(SELECT COUNT(*) FROM new WHERE legacy_id IS NULL OR id > 0)",
            True,
        ),
        (
            "WITH unused AS (SELECT * FROM new WHERE legacy_id IS NULL) SELECT (SELECT COUNT(*) FROM old)+(SELECT COUNT(*) FROM new)",
            True,
        ),
    ],
)
def test_migration_filter_must_restrict_real_source(sql, broken):
    assert bool(check(DISJOINT, sql).violations) is broken


def test_parser_is_closed_and_rejects_unknown_columns_and_timezones():
    rules, errors = load_declarations_from_rules(
        [
            (
                "rules.md",
                "---\ndefaults:\n- id: utc\n  kind: require_timezone\n  columns: [old.placed]\n  source_timezone: America/Los_Angeles\n  timezone: UTC\n---\n",
            )
        ],
        MANIFEST,
    )
    assert not errors and rules == [
        QueryRule(
            "utc",
            "require_timezone",
            (ColumnRef("old", "placed"),),
            "America/Los_Angeles",
            "UTC",
        )
    ]
    for bad in ["columns: [old.nope]", "timezone: Invalid/Timezone"]:
        text = "---\ndefaults:\n- id: utc\n  kind: require_timezone\n  columns: [old.placed]\n  source_timezone: America/Los_Angeles\n  timezone: UTC\n---\n"
        text = (
            text.replace("columns: [old.placed]", bad)
            if bad.startswith("columns")
            else text.replace("timezone: UTC", bad)
        )
        rules, errors = load_declarations_from_rules([("rules.md", text)], MANIFEST)
        assert not rules and errors


def test_timezone_conversion_cannot_be_reversed_after_a_correct_conversion():
    sql = f"SELECT EXTRACT(YEAR FROM (({UTC}) AT TIME ZONE 'America/Los_Angeles')) FROM old"
    assert check(TIME, sql).violations == ("utc",)


def test_unused_identity_union_is_not_a_consumed_constraint():
    sql = "WITH unused AS (SELECT id FROM old UNION ALL SELECT id FROM old) SELECT COUNT(*) FROM new"
    assert not check(UNIQUE, sql).violations


def test_filter_on_one_alias_cannot_protect_a_second_read_of_migrated_orders():
    sql = "SELECT (SELECT COUNT(*) FROM old)+(SELECT COUNT(*) FROM new a WHERE a.legacy_id IS NULL)+(SELECT COUNT(*) FROM new b)"
    assert check(DISJOINT, sql).violations == ("migration",)


def test_migration_reconciliation_join_is_not_an_additive_union():
    sql = "SELECT COUNT(*) FROM new n JOIN old o ON n.legacy_id=o.id"
    assert not check(DISJOINT, sql).violations


def test_additive_cte_totals_still_require_disjoint_sources():
    sql = "WITH a AS (SELECT COUNT(*) AS n FROM old), b AS (SELECT COUNT(*) AS n FROM new) SELECT a.n+b.n FROM a CROSS JOIN b"
    assert check(DISJOINT, sql).violations == ("migration",)


def test_unused_source_in_cte_scope_does_not_make_a_sum_cross_platform():
    sql = "WITH ignored AS (SELECT id FROM new), a AS (SELECT COUNT(*) AS n FROM old) SELECT a.n+a.n FROM a"
    assert not check(DISJOINT, sql).violations
