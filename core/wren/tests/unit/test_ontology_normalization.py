import pytest

from wren.ontology_normalization import normalize_requirements

pytestmark = pytest.mark.unit


def test_normalize_declared_join_and_attribution_only():
    source = {
        "models": [
            {"name": name, "primaryKey": "id", "columns": [{"name": k} for k in cols]}
            for name, cols in [
                ("orders", ["id", "dt", "state"]),
                ("items", ["id", "order_id", "amount"]),
            ]
        ],
        "relationships": [
            {"joinType": "many_to_one", "condition": "items.order_id=orders.id"}
        ],
    }
    fields = ["orders.dt", "items.order_id", "items.amount", "items.id", "items.amount"]
    filters = [
        dict(field="items.order_id", scope="where", op="=", value="orders.id"),
        dict(field="orders.state", scope="where", op="=", value="final"),
        dict(field="items.id", scope="where", op="=", value="orders.id"),
    ]
    raw = dict(
        approved_models=["items", "orders"],
        entities={"order": {"canonical_key": "orders.id"}},
        metrics={
            "amount": dict(
                description="Sum of item amounts",
                entity="order",
                grain="items",
                event_time="orders.dt",
                required_fields=fields,
                filters=filters,
            )
        },
    )
    normalized = normalize_requirements(raw, source)
    assert normalized == normalize_requirements(normalized, source)
    metric = normalized["metrics"]["amount"]
    assert metric["filters"] == filters[1:]
    assert metric["required_fields"] == fields[:3]
    assert metric["grain"] == "orders"
    assert raw["metrics"]["amount"]["grain"] == "items"
    source["relationships"] = []
    assert normalize_requirements(raw, source)["metrics"]["amount"]["grain"] == "items"
