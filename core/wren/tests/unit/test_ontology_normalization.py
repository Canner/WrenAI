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


def test_optional_entity_key_and_literal_filters():
    source = {
        "models": [
            {
                "name": "orders",
                "columns": [{"name": col} for col in ["customer", "dt", "status"]],
            }
        ],
        "rules": ["Every row counts."],
    }
    filters = [
        dict(field="orders.customer", scope="where", op="=", value="<customer code>"),
        dict(field="orders.customer", scope="where", op="is_not_null"),
        dict(field="orders.status", scope="where", op="=", value="paid"),
    ]
    raw = {
        "approved_models": ["orders"],
        "entities": {"customer": {"canonical_key": "orders.customer"}},
        "metrics": {
            "gross": dict(
                entity="customer",
                event_time="orders.dt",
                grain="orders",
                filters=filters,
                required_fields=["orders.dt"],
            )
        },
    }
    assert (
        normalize_requirements(raw, source)["metrics"]["gross"]["filters"]
        == filters[2:]
    )
    source["rules"] = ["Exclude missing customer records."]
    assert (
        normalize_requirements(raw, source)["metrics"]["gross"]["filters"]
        == filters[1:]
    )


def test_only_unique_reporting_role_is_promoted():
    source = {
        "models": [
            {
                "name": "assignments",
                "columns": [
                    {"name": col}
                    for col in [
                        "team",
                        "area_head",
                        "manager",
                        "valid_from",
                        "valid_until",
                    ]
                ],
            }
        ],
        "rules": ["Use area head reporting."],
    }
    raw = {
        "approved_models": ["assignments"],
        "entities": {
            "lead": {
                "canonical_key": "assignments.team",
                "display_label": "assignments.team",
                "alternate_name": "assignments.area_head",
            }
        },
        "metrics": {},
    }
    assert (
        normalize_requirements(raw, source)["entities"]["lead"]["canonical_key"]
        == "assignments.area_head"
    )
    source["rules"].append("Use manager reporting.")
    assert normalize_requirements(raw, source) == raw


def test_excluded_child_date_not_required_for_parent_sum():
    source = {
        "models": [
            {
                "name": "sales",
                "primaryKey": "id",
                "columns": [{"name": "id"}, {"name": "sold", "type": "date"}],
            },
            {
                "name": "returns",
                "columns": [
                    {"name": "sale_id"},
                    {"name": "amount"},
                    {"name": "returned", "type": "timestamp"},
                ],
            },
        ],
        "rules": ["Deduct all returns regardless of return date."],
        "relationships": [
            {"joinType": "many_to_one", "condition": "sales.id=returns.sale_id"}
        ],
    }
    raw = {
        "approved_models": ["sales", "returns"],
        "entities": {"sale": {"canonical_key": "sales.id"}},
        "metrics": {
            "net": dict(
                entity="sale",
                grain="sales",
                event_time="sales.sold",
                filters=[],
                required_fields=[
                    "sales.sold",
                    "returns.sale_id",
                    "returns.amount",
                    "returns.returned",
                ],
            )
        },
    }
    fields = raw["metrics"]["net"]["required_fields"]
    assert (
        normalize_requirements(raw, source)["metrics"]["net"]["required_fields"]
        == fields[:-1]
    )
    source["models"][1]["columns"].append({"name": "other", "type": "date"})
    assert (
        normalize_requirements(raw, source)["metrics"]["net"]["required_fields"]
        == fields
    )
