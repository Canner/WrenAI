"""Regression cases for scoped metric SQL."""

import pytest

from wren.ontology_checks import check_sql
from wren.ontology_coverage import Measure, RatioBinding, _bind_ratio, _check_numerator
from wren.ontology_predicates import Predicate, simplify_predicates

pytestmark = pytest.mark.unit
SOURCE = {
    "models": [
        {"name": "events", "primaryKey": "id"},
        {"name": "adjustments", "primaryKey": "id"},
        {"name": "accounts", "primaryKey": "id"},
    ],
    "relationships": [
        {"condition": "adjustments.event_id = events.id", "joinType": "many_to_one"},
        {"condition": "events.account_id = accounts.id", "joinType": "many_to_one"},
    ],
}
MEASURE = Measure(
    description="Total",
    entity="account",
    unit="USD",
    required_fields=["events.amount"],
    grain="events",
    event_time="events.created",
    filters={"events.state": "final"},
)
SQL = """SELECT SUM(e.amount - COALESCE(a.total,0)) AS value FROM events e
LEFT JOIN (SELECT event_id,SUM(amount) AS total FROM adjustments GROUP BY event_id) a ON a.event_id=e.id
JOIN accounts u ON e.account_id=u.id
WHERE e.created>=:start AND e.created<:end AND e.state='final' AND (:entity IS NULL OR u.id=:entity)"""


def test_preaggregated_child_and_dimension_are_safe():
    check_sql(SQL, MEASURE, SOURCE)


@pytest.mark.parametrize(
    "bad",
    [
        SQL + " AND u.name IS NOT NULL",
        SQL + " AND e.amount > 0",
        SQL.replace("'final'", "'draft'"),
        SQL.replace("e.state='final' AND ", ""),
        SQL.replace("e.created<:end", "e.created<=:end"),
        SQL.replace("e.created>=:start", "e.modified>=:start"),
        SQL.replace("FROM adjustments", "FROM adjustments WHERE credited_on >= :start"),
        SQL.replace("GROUP BY event_id", "GROUP BY event_id, id"),
        SQL.replace("SUM(e.amount", "SUM(DISTINCT e.amount"),
        SQL.replace(
            "JOIN accounts", "JOIN adjustments b ON b.event_id=e.id JOIN accounts"
        ),
        SQL.replace("a.event_id=e.id", "a.event_id=e.account_id"),
        SQL + " GROUP BY e.id",
        SQL.replace("e.state='final'", "(e.state='final' OR TRUE)"),
    ],
)
def test_unapproved_filters_dates_and_fanout(bad):
    with pytest.raises(ValueError):
        check_sql(bad, MEASURE, SOURCE)


def test_assignment_window():
    measure = MEASURE.model_copy(
        update={
            "required_fields": ["assignments.valid_from", "assignments.valid_until"]
        }
    )
    query = SQL.replace(
        "JOIN accounts u ON e.account_id=u.id",
        "JOIN assignments u ON u.team=e.team AND u.valid_from<=e.created AND (u.valid_until IS NULL OR u.valid_until>e.created)",
    )
    check_sql(query, measure, SOURCE)
    for bad in [
        query.replace("WHERE ", "WHERE e.team IS NOT NULL AND "),
        query.replace("u.valid_from<=", "u.valid_from<"),
        query.replace("u.valid_until>", "u.valid_until>="),
        query.replace("u.valid_until IS NULL OR ", ""),
    ]:
        with pytest.raises(ValueError):
            check_sql(bad, measure, SOURCE)


@pytest.mark.parametrize(
    ("op", "value", "expr"),
    [
        ("is_null", None, "e.amount IS NULL"),
        ("is_not_null", None, "e.amount IS NOT NULL"),
        (">=", 15, "15 <= e.amount"),
        ("<", -2.5, "e.amount < -2.5"),
        ("!=", 4, "e.amount <> 4"),
        ("=", True, "e.flag = TRUE"),
    ],
)
def test_typed_scope_and_operand(op, value, expr):
    pred = dict(
        field="events.flag" if value is True else "events.amount", op=op, value=value
    )
    row = SQL.replace("e.state='final'", expr)
    indicator = SQL.replace("e.state='final' AND ", "").replace(
        "SUM(e.amount - COALESCE(a.total,0))", f"SUM(({expr})::int)"
    )
    for scope, good, bad in [("where", row, indicator), ("indicator", indicator, row)]:
        m = Measure.model_validate(
            {**MEASURE.model_dump(), "filters": [dict(**pred, scope=scope)]}
        )
        check_sql(good, m, SOURCE)
        with pytest.raises(ValueError):
            check_sql(bad, m, SOURCE)
        with pytest.raises(ValueError):
            check_sql(good.replace(expr, "e.amount >= 18"), m, SOURCE)


@pytest.mark.parametrize("value", ["NULL", None, "accounts.id", "events.state"])
def test_no_null_equality_or_column_as_value(value):
    with pytest.raises(ValueError):
        Measure.model_validate(
            {**MEASURE.model_dump(), "filters": {"events.state": value}}
        )


def test_policy_and_literal_types():
    pred = Predicate(field="events.amount", op=">=", scope="where", value=15)
    pred.check_evidence({"events.amount": "INT"}, ["at least 15"])
    for dtype, rule in [("INT", "at least 150"), ("VARCHAR", "at least 15")]:
        with pytest.raises(ValueError):
            pred.check_evidence({"events.amount": dtype}, [rule])
    with pytest.raises(ValueError):
        check_sql(
            SQL.replace("e.amount - COALESCE(a.total,0)", "(e.amount>10)::int"),
            MEASURE,
            SOURCE,
        )


def test_missing_value_evidence_is_field_specific():
    pred = Predicate(field="events.amount", scope="indicator", op="is_null")
    pred.check_evidence({"events.amount": "INT"}, ["missing amount"])
    with pytest.raises(ValueError):
        pred.check_evidence({"events.amount": "INT"}, ["missing label"])


def test_conditional_ratio_requires_numerator_condition():

    ratio = MEASURE.model_copy(update={"numerator": "count", "filters": []})
    with pytest.raises(ValueError, match="Missing numerator"):
        _check_numerator("rate", ratio, {"count": MEASURE})
    ratio.filters = [MEASURE.filters[0].model_copy(update={"scope": "indicator"})]
    _check_numerator("rate", ratio, {"count": MEASURE})
    with pytest.raises(ValueError, match="separate"):
        _check_numerator("rate", ratio, {"count": ratio})


def test_reject_child_total_outside_sum():
    broken = SQL.replace(
        "SUM(e.amount - COALESCE(a.total,0))", "SUM(e.amount) - COALESCE(a.total,0)"
    )
    with pytest.raises(ValueError, match="aggregate every"):
        check_sql(broken, MEASURE, SOURCE)


def test_simplify_only_conjunctive_filters():
    def pred(op, value=None, scope="where"):
        return Predicate(field="events.amount", scope=scope, op=op, value=value)

    low, high = pred(">", 3), pred("<", 7)
    indicator = pred(">=", 3, "indicator")
    items = [
        pred("is_not_null"),
        low,
        pred(">=", 3),
        high,
        high,
        pred("<", 8),
        indicator,
    ]
    assert simplify_predicates(items) == [low, high, indicator]
    assert simplify_predicates([*items, pred("=", 5)]) == [indicator, pred("=", 5)]
    for conflict in [pred("<=", 3), pred("is_null"), pred("=", 7)]:
        with pytest.raises(ValueError, match="Contradictory"):
            simplify_predicates([*items, conflict])


def indicator_sql(condition):
    return SQL.replace("e.state='final' AND ", "").replace(
        "SUM(e.amount - COALESCE(a.total,0))", f"SUM(({condition})::int)"
    )


def test_compound_indicator_is_one_conjunction():
    measure = MEASURE.model_copy(
        update={
            "filters": [
                Predicate(field="events.amount", op=">=", value=15, scope="indicator"),
                Predicate(field="events.amount", op="is_not_null", scope="indicator"),
            ]
        }
    )
    query = indicator_sql("e.amount IS NOT NULL AND (e.amount >= 15)")
    check_sql(query, measure, SOURCE)
    for bad in [
        query.replace(" AND (e.amount", " OR (e.amount"),
        query.replace(">= 15", "> 15"),
        query.replace(" AND (e.amount >= 15)", ")::int) + SUM((e.amount >= 15"),
        query.replace("e.amount IS NOT NULL", "e.state IS NOT NULL"),
    ]:
        with pytest.raises(ValueError):
            check_sql(bad, measure, SOURCE)


def test_indicator_simplification_preserves_null_groups():
    lower = Predicate(field="events.amount", op=">=", value=15, scope="indicator")
    weaker = lower.model_copy(update={"value": 10})
    present = Predicate(field="events.amount", op="is_not_null", scope="indicator")
    assert simplify_predicates([weaker, lower, lower, present]) == [lower, present]
    guard = present.model_copy(update={"scope": "where"})
    assert simplify_predicates([lower, present, guard]) == [lower, guard]
    check_sql(
        indicator_sql("e.amount>=10 AND e.amount>=15"),
        MEASURE.model_copy(update={"filters": [lower]}),
        SOURCE,
    )
    with pytest.raises(ValueError, match="Contradictory"):
        simplify_predicates([lower, lower.model_copy(update={"op": "<"})])


def test_recorded_denominator_and_threshold():
    metric = Measure.model_validate(
        {
            **MEASURE.model_dump(),
            "unit": "percent",
            "ratio": dict(
                numerator="indicator",
                denominator="count_non_null",
                denominator_field="events.amount",
            ),
            "filters": [
                dict(field="events.amount", scope="indicator", op=">=", value=15),
                dict(field="events.amount", scope="indicator", op="is_not_null"),
            ],
        }
    )
    _bind_ratio(metric, None)
    assert len(metric.filters) == 1
    for cond in ("e.amount >= 15", "e.amount >= 15 AND e.amount IS NOT NULL"):
        query = (
            indicator_sql(cond)
            .replace("SELECT SUM", "SELECT 100.0 * SUM")
            .replace(" AS value", " / NULLIF(COUNT(e.amount),0) AS value")
        )
        check_sql(query, metric, SOURCE)
        for bad in ("COUNT(1)", "COUNT(e.state)", "SUM(e.amount)"):
            with pytest.raises(ValueError, match="denominator"):
                check_sql(query.replace("COUNT(e.amount)", bad), metric, SOURCE)
        with pytest.raises(ValueError, match="percentages"):
            check_sql(query.replace("100.0", "10.0"), metric, SOURCE)


def test_bound_sum_operands_cannot_be_swapped():
    metric = Measure.model_validate(
        {
            **MEASURE.model_dump(),
            "required_fields": ["events.amount", "events.hours"],
            "ratio": dict(
                numerator="sum",
                numerator_field="events.amount",
                denominator="sum",
                denominator_field="events.hours",
            ),
        }
    )
    _bind_ratio(metric, None)
    query = SQL.replace(
        "SUM(e.amount - COALESCE(a.total,0))", "SUM(e.amount)/NULLIF(SUM(e.hours),0)"
    )
    check_sql(query, metric, SOURCE)
    with pytest.raises(ValueError, match="numerator"):
        check_sql(query.replace("e.amount", "e.hours"), metric, SOURCE)
    with pytest.raises(ValueError, match="denominator"):
        check_sql(query.replace("e.hours", "e.amount"), metric, SOURCE)


def test_average_ignores_only_its_own_non_null_guard():
    measure = MEASURE.model_copy(update={"average_field": "events.amount"})
    sql = SQL.replace(
        "SUM(e.amount - COALESCE(a.total,0))", "ROUND(AVG(e.amount::numeric),2)"
    )
    check_sql(sql, measure, SOURCE)
    check_sql(sql + " AND e.amount IS NOT NULL", measure, SOURCE)
    for bad in [
        sql + " AND u.name IS NOT NULL",
        sql.replace("AVG(", "SUM("),
        sql.replace("AVG(e.amount", "AVG(e.other"),
        sql.replace("e.amount::numeric", "COALESCE(e.amount,0)"),
    ]:
        with pytest.raises(ValueError):
            check_sql(bad, measure, SOURCE)


def test_base_aggregate_must_match_ratio_operand():
    binding = RatioBinding(
        numerator="sum",
        numerator_field="events.amount",
        denominator="sum",
        denominator_field="events.units",
    )
    sql = SQL.replace("SUM(e.amount - COALESCE(a.total,0))", "SUM(e.amount)")
    check_sql(sql, MEASURE, SOURCE, numerator_for=[binding])
    for wrong in ("SUM(e.units)", "AVG(e.amount)", "SUM(e.amount)/10"):
        with pytest.raises(ValueError):
            check_sql(
                sql.replace("SUM(e.amount)", wrong),
                MEASURE,
                SOURCE,
                numerator_for=[binding],
            )


def test_parenthesized_indicator_is_still_one_sum():
    ratio = RatioBinding(
        numerator="indicator",
        denominator="count_non_null",
        denominator_field="events.amount",
    )
    base = MEASURE.model_copy(
        update={
            "filters": [
                Predicate(field="events.amount", op=">=", value=15, scope="indicator")
            ]
        }
    )
    sql = (
        indicator_sql("e.amount >= 15")
        .replace("SUM((", "SUM((((")
        .replace("::int)", "::int)))")
    )
    check_sql(sql, base, SOURCE, numerator_for=[ratio])
    rate = base.model_copy(update={"unit": "percent", "ratio": ratio})
    query = sql.replace("SELECT SUM", "SELECT 100.0 * SUM").replace(
        " AS value", " / NULLIF(COUNT(e.amount),0) AS value"
    )
    check_sql(query, rate, SOURCE)
    with pytest.raises(ValueError):
        check_sql(query.replace("::int", "::int + 1"), rate, SOURCE)


def test_child_aggregate_must_export_referenced_columns():
    with pytest.raises(ValueError, match="a.missing"):
        check_sql(SQL.replace("a.total", "a.missing"), MEASURE, SOURCE)
    with pytest.raises(ValueError, match="grouped"):
        check_sql(SQL.replace("SUM(amount)", "amount"), MEASURE, SOURCE)


def test_sql_must_follow_planned_child_join():
    plan = [dict(kind="preaggregate", left="events.id", right="adjustments.event_id")]
    check_sql(SQL, MEASURE, SOURCE, planned=plan)
    with pytest.raises(ValueError, match="incorrect join strategy"):
        check_sql(SQL.replace("LEFT JOIN", "JOIN"), MEASURE, SOURCE, planned=plan)
    with pytest.raises(ValueError, match="missing planned join"):
        check_sql(
            SQL,
            MEASURE,
            SOURCE,
            planned=[dict(kind="parent", left="events.team", right="teams.id")],
        )
