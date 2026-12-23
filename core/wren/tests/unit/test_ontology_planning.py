"""Planning uses schema and policy evidence, never retrieved rows."""

from types import SimpleNamespace

import pytest

from wren.ontology_coverage import Measure, _bind_population
from wren.ontology_normalization import normalize_requirements
from wren.ontology_planning import (
    join_plan,
    minimize_sum_key,
    normalize_grouped_aliases,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def schema():
    return {
        "models": [
            {
                "name": name,
                "primaryKey": pk,
                "columns": [{"name": c} for c in cols.split()],
            }
            for name, pk, cols in [
                ("orders", "id", "id dt buyer status amount"),
                ("buyers", "id", "id region"),
                ("regions", "id", "id"),
                ("returns", "id", "id order_id refund"),
            ]
        ],
        "relationships": [
            {"joinType": "many_to_one", "condition": condition}
            for condition in [
                "orders.buyer=buyers.id",
                "buyers.region=regions.id",
                "returns.order_id=orders.id",
            ]
        ],
    }


def measure(**opts):
    return Measure.model_validate(
        dict(
            description="Total order amount",
            unit="USD",
            grain="orders",
            event_time="orders.dt",
            entity="region",
            required_fields=[
                "orders.id",
                "orders.dt",
                "orders.amount",
                "returns.id",
                "returns.refund",
            ],
            filters=[],
        )
        | opts
    )


def test_minimize_after_binding_without_losing_operands(schema):
    metric = measure().model_dump()
    raw = dict(
        approved_models=[m["name"] for m in schema["models"]],
        entities={"region": {"canonical_key": "regions.id"}},
        metrics={"total": metric},
    )

    def fields():
        return normalize_requirements(raw, schema)["metrics"]["total"][
            "required_fields"
        ]

    assert fields() == ["orders.dt", "orders.amount", "returns.refund"]
    metric["average_field"] = "returns.id"
    assert "returns.id" in fields()
    metric["filters"] = [dict(field="orders.id", op=">", scope="where", value=0)]
    assert "orders.id" in fields()
    metric.update(description="Distinct order count")
    assert "returns.id" in fields()


def test_unique_declared_paths(schema):

    allowed = [m["name"] for m in schema["models"]]
    m = measure()
    m.required_fields.append("regions.id")
    paths = join_plan(m, "regions.id", allowed, schema)
    assert [(s["left"], s["right"], s["kind"]) for s in paths] == [
        ("orders.buyer", "buyers.id", "parent"),
        ("buyers.region", "regions.id", "parent"),
        ("orders.id", "returns.order_id", "preaggregate"),
    ]
    schema["relationships"].reverse()
    assert join_plan(m, "regions.id", allowed, schema) == paths
    schema["models"][0]["columns"].append({"name": "recipient"})
    schema["relationships"].append(
        {"joinType": "many_to_one", "condition": "orders.recipient=buyers.id"}
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        join_plan(measure(), "regions.id", allowed, schema)


def test_shared_population_only_inherits_where():
    base = measure(filters={"orders.status": "settled"})
    derived = measure(population_from="base")
    plan = SimpleNamespace(
        metrics={"base": base, "net": derived}, coverage={"1": ["base", "net"]}
    )
    _bind_population(plan, {"1": "Use settled orders."}, {"orders.status": "text"})
    assert derived.filters == base.filters
    derived.filters = measure(filters={"orders.status": "void"}).filters
    with pytest.raises(ValueError, match="conflict"):
        _bind_population(plan, {"1": "Use settled orders."}, {"orders.status": "text"})


def test_population_never_copies_indicators_or_crosses_scope():
    base = measure(
        filters=[dict(scope="indicator", field="orders.amount", op=">", value=0)]
    )
    derived = measure(population_from="base")
    plan = SimpleNamespace(metrics={"base": base, "net": derived}, coverage={})
    _bind_population(plan, {}, {})
    assert not derived.filters
    base.population_from = "net"
    with pytest.raises(ValueError, match="Cyclic"):
        _bind_population(plan, {}, {})
    base.population_from = None
    base.event_time = "orders.shipped"
    with pytest.raises(ValueError, match="same grain"):
        _bind_population(plan, {}, {})


def test_parent_date_and_keys_for_related_amount(schema):
    schema["models"][3]["columns"].append({"name": "returned", "type": "date"})
    schema["rules"] = ["Associate returns with orders regardless of return date."]
    base = measure(required_fields=["orders.amount", "orders.dt"])
    child = measure(
        entity="returns",
        grain="returns",
        event_time="returns.returned",
        description="Sum of return amounts",
        required_fields=[
            "returns.id",
            "returns.refund",
            "returns.order_id",
            "returns.returned",
        ],
    )
    raw = dict(
        approved_models=[m["name"] for m in schema["models"]],
        entities={"region": {"canonical_key": "regions.id"}},
        metrics={"gross": base.model_dump(), "refund": child.model_dump()},
        coverage={"1": ["gross", "refund"]},
    )
    normalized = normalize_requirements(raw, schema)
    item = normalized["metrics"]["refund"]
    assert item["grain"] == "orders"
    assert item["event_time"] == "orders.dt"
    assert item["required_fields"] == [
        "returns.refund",
        "returns.order_id",
        "orders.dt",
    ]
    assert normalize_requirements(normalized, schema) == normalized


def test_temporal_assignment_and_canonical_fk_shortcut(schema):
    allowed = [m["name"] for m in schema["models"]]
    metric = measure(required_fields=["orders.amount"])
    assert join_plan(metric, "buyers.id", allowed, schema) == []
    schema["models"].append(
        dict(
            name="assignments",
            columns=[
                {"name": key} for key in ("buyer", "lead", "valid_from", "valid_until")
            ],
        )
    )
    metric.required_fields.extend(["assignments.valid_from", "assignments.valid_until"])
    assert join_plan(metric, "assignments.lead", [*allowed, "assignments"], schema) == [
        dict(
            kind="assignment",
            left="orders.buyer",
            right="assignments.buyer",
            event="orders.dt",
            start="assignments.valid_from",
            end="assignments.valid_until",
        )
    ]


def test_actual_sum_proves_grain_key_redundant(schema):
    sql = "SELECT SUM(o.amount) AS value FROM orders o"
    m = measure(
        description="Order value", required_fields=["orders.id", "orders.amount"]
    )
    assert minimize_sum_key(sql, m, "regions.id", schema) == ["orders.amount"]
    assert minimize_sum_key(sql, m, "orders.id", schema) == m.required_fields
    assert (
        minimize_sum_key(sql.replace("SUM", "COUNT"), m, "regions.id", schema)
        == m.required_fields
    )
    m.description = "Distinct orders"
    assert minimize_sum_key(sql, m, "regions.id", schema) == m.required_fields


def test_resolve_one_grouped_sum_alias():
    sql = (
        "SELECT SUM(r.refund) AS value FROM orders o LEFT JOIN "
        "(SELECT order_id,SUM(refund) AS returned FROM returns GROUP BY order_id) r ON r.order_id=o.id"
    )
    plan = [dict(kind="preaggregate", right="returns.order_id")]
    sql += " WHERE o.dt >= :start AND (:entity IS NULL OR o.buyer = :entity)"
    fixed = normalize_grouped_aliases(sql, plan)
    assert fixed == sql.replace("SUM(r.refund)", "SUM(r.returned)")
    assert "SUM(r.returned)" in fixed
    assert normalize_grouped_aliases(fixed, plan) == fixed
    ambiguous = sql.replace(" AS returned", " AS returned, SUM(refund) AS total")
    assert normalize_grouped_aliases(ambiguous, plan) == ambiguous
    assert normalize_grouped_aliases(sql, []) == sql
