"""Offline tests for the isolation boundary and generation stages."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

from wren import ontology_generation as gen
from wren.ontology_predicates import Predicate

pytestmark = pytest.mark.unit


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "target").mkdir(parents=True)
    (root / "knowledge/rules").mkdir(parents=True)
    (root / "knowledge/sql").mkdir()
    (root / "knowledge/rules/policy.md").write_text("Use approved models.")
    for name in ("knowledge/sql/example.md", "ontology.yml", "cases.json", "gold.sql"):
        (root / name).write_text("PRIVATE_SENTINEL")
    mdl = {
        "catalog": "wren",
        "schema": "public",
        "models": [
            {
                "name": "orders",
                "tableReference": {"schema": "public", "table": "orders"},
                "columns": [
                    {"name": "id", "type": "INT", "expression": "PRIVATE_SENTINEL"},
                    {"name": "dt", "type": "DATE"},
                ],
            }
        ],
        "views": [{"name": "v", "statement": "PRIVATE_SENTINEL"}],
    }
    (root / "target/mdl.json").write_text(json.dumps(mdl))
    return root


def _contract(data):
    return dict(
        approved_models=data["approved_models"],
        entities=data["entities"],
        metrics={
            key: {
                **{k: v for k, v in metric.items() if k != "sql"},
                "grain": "daily_labor" if metric["entity"] == "area_vp" else "invoices",
                "event_time": "daily_labor.work_date"
                if metric["entity"] == "area_vp"
                else "invoices.issued_on",
                "filters": {},
                "numerator": "overtime_hours" if key == "overtime_rate" else None,
                "ratio": dict(
                    numerator="sum",
                    numerator_field="daily_labor.overtime_hours",
                    denominator="sum",
                    denominator_field="daily_labor.actual_hours",
                )
                if key == "overtime_rate"
                else None,
                "required_fields": [
                    "daily_labor.work_date",
                    "daily_labor.overtime_hours",
                    "daily_labor.actual_hours",
                ]
                if key == "overtime_rate"
                else ["daily_labor.work_date", "daily_labor.overtime_hours"]
                if key == "overtime_hours"
                else [
                    "daily_labor.work_date"
                    if metric["entity"] == "area_vp"
                    else "invoices.amount_usd"
                ],
            }
            for key, metric in data["metrics"].items()
        },
        coverage={"1": list(data["metrics"])},
    )


def test_bounded_generation_and_review(project, monkeypatch):
    contract = {
        "approved_models": ["orders"],
        "entities": {
            "order": dict(
                canonical_key="orders.id",
                display_label="orders.id",
                alternate_name="orders.id",
                description="Order",
            )
        },
        "metrics": {
            name: dict(
                entity="order",
                description=name,
                unit="count",
                required_fields=["orders.id"],
                grain="orders",
                event_time="orders.dt",
                filters={},
            )
            for name in ("one", "two")
        },
        "coverage": {"1": ["one", "two"]},
    }
    ask = Mock(
        side_effect=[
            {},
            contract,
            {"sql": {"one": "valid", "two": "invalid"}},
            {"sql": {"two": "fixed", "one": "unrequested"}},
            {"issues": {"two": "revise"}},
            {"sql": {"two": "revised", "one": "unexpected"}},
        ]
    )

    def validate(engine, draft, *, source):
        metrics = {k: v["sql"] for k, v in draft["metrics"].items()}
        if "invalid" in metrics.values():
            raise ValueError("invalid")
        return json.dumps(metrics).encode()

    monkeypatch.setattr(gen, "validate", validate)
    monkeypatch.setattr(gen, "check_metric", Mock())
    monkeypatch.setattr(gen, "check_sql", Mock())
    output = project / "new.yml"
    receipt = gen.generate(project, output, ask=ask)
    assert json.loads(output.read_bytes()) == {"one": "valid", "two": "revised"}
    assert receipt["draft_sha256"] != receipt["ontology_sha256"]
    for idx in [3, 5]:
        assert list(ask.call_args_list[idx].args[2]["requested"]) == ["two"]
    assert "PRIVATE_SENTINEL" not in str(ask.call_args_list)
    with pytest.raises(FileExistsError):
        gen.generate(project, output, ask=ask)
    assert ask.call_count == 6


def test_invalid_payload_never_written(project):
    ask = Mock(return_value={})
    out = project / "new.yml"
    with pytest.raises(ValueError):
        gen.generate(project, out, ask=ask)
    assert ask.call_count == 4
    assert not out.exists()


def test_rules_cannot_link_out(project):
    (project / "knowledge/rules/link.md").symlink_to(project / "gold.sql")
    with pytest.raises(ValueError, match="outside"):
        gen.inputs(project)


@pytest.fixture
def example():
    spec = Path(__file__).resolve().parents[4] / "examples/ontology-poc/ontology.yml"
    data = yaml.safe_load(spec.read_text())
    fields = {
        "customer_master": ["master_id", "legal_name"],
        "customer_accounts": ["account_name", "master_id"],
        "branch_assignment": ["area_vp", "branch", "valid_from", "valid_until"],
        "invoices": ["amount_usd", "issued_on"],
        "daily_labor": ["work_date", "branch", "actual_hours", "overtime_hours"],
    }
    engine = Mock()
    engine.manifest_str = base64.b64encode(
        json.dumps(
            {
                "models": [
                    {
                        "name": k,
                        "tableReference": {"table": k},
                        "columns": [
                            {
                                "name": c,
                                "type": "DATE"
                                if c in {"work_date", "issued_on"}
                                else "TEXT",
                            }
                            for c in fields.get(k, [])
                        ],
                        "primaryKey": "master_id" if k == "customer_master" else None,
                    }
                    for k in data["approved_models"]
                ],
                "relationships": [
                    {
                        "condition": "customer_accounts.master_id = customer_master.master_id",
                        "joinType": "many_to_one",
                    }
                ],
            }
        ).encode()
    )
    return engine, data


def test_validate_example_offline(example):
    engine, data = example
    assert yaml.safe_load(gen.validate(engine, data))["metrics"] == data["metrics"]
    engine.query.assert_not_called()
    assert engine.dry_plan.call_count == len(data["metrics"]) + len(data["entities"])
    data["entities"]["customer"]["lookup"] = "SELECT * FROM customer_master"
    with pytest.raises(ValueError, match="alias_name"):
        gen.validate(engine, data)


def test_reject_unsupported_source_before_api(project):
    path = project / "target/mdl.json"
    path.write_text(
        json.dumps({**json.loads(path.read_text()), "dataSource": "duckdb"})
    )
    ask = Mock()
    with pytest.raises(ValueError, match="PostgreSQL"):
        gen.generate(project, project / "draft.yml", ask=ask)
    ask.assert_not_called()


@pytest.mark.parametrize(
    "label,alias",
    [
        ("branch", "area_vp"),
        ("area_vp", "area_vp"),
        ("branch", "COALESCE(area_vp, branch)"),
        ("branch", "CAST(area_vp AS TEXT)"),
    ],
)
def test_reject_role_as_alias(example, label, alias):
    engine, data = example
    data["entities"]["area_vp"]["lookup"] = (
        f"SELECT branch AS entity_id, {label} AS label, {alias} AS alias_name FROM branch_assignment"
    )
    with pytest.raises(ValueError, match="Entity area_vp"):
        gen.validate(engine, data)


def test_filter_cannot_mix_identity_and_related_object(example):
    engine, data = example
    metric = data["metrics"]["overtime_hours"]
    metric["sql"] = metric["sql"].replace(
        "b.area_vp = :entity", "(b.area_vp = :entity OR b.branch = :entity)"
    )
    with pytest.raises(ValueError, match="Metric overtime_hours"):
        gen.validate(engine, data)


def test_alias_join_must_follow_declared_key(example):
    engine, data = example
    lookup = data["entities"]["customer"]
    lookup["lookup"] = lookup["lookup"].replace("a.master_id", "a.account_id")
    with pytest.raises(ValueError, match="declared MDL relationship"):
        gen.validate(engine, data)


def test_second_name_is_not_automatically_an_alias(example):
    engine, data = example
    data["entities"]["customer"]["lookup"] = (
        "SELECT master_id AS entity_id, legal_name AS label, manager_name AS alias_name FROM customer_master"
    )
    with pytest.raises(ValueError, match="explicit alias"):
        gen.validate(engine, data)


@pytest.fixture
def draft_project(example, project):
    engine, data = example
    (project / "target/mdl.json").write_bytes(base64.b64decode(engine.manifest_str))
    data["entities"] = {
        "customer": dict(
            description="Customer",
            canonical_key="customer_master.master_id",
            display_label="customer_master.legal_name",
            alternate_name="customer_accounts.account_name",
        ),
        "area_vp": dict(
            description="Manager",
            canonical_key="branch_assignment.area_vp",
            display_label="branch_assignment.area_vp",
            alternate_name="branch_assignment.area_vp",
        ),
    }
    return engine, data, project


def test_generation_repairs_semantic_error_before_review(draft_project):
    engine, data, project = draft_project
    contract = _contract(data)
    invalid = json.loads(json.dumps(contract))
    invalid["entities"]["area_vp"].update(
        canonical_key="branch_assignment.branch",
        display_label="branch_assignment.branch",
    )
    ask = Mock(
        side_effect=[
            {},
            invalid,
            contract,
            {"sql": {k: m["sql"] for k, m in data["metrics"].items()}},
            {"issues": {}},
        ]
    )
    out = project / "repaired.yml"
    with patch.object(gen, "WrenEngine") as factory, patch.object(gen, "check_sql"):
        factory.return_value.__enter__.return_value = engine
        receipt = gen.generate(project, out, ask=ask)
    assert receipt["attempts"] == 1
    assert "natural role key" in ask.call_args_list[2].args[2]["validation_error"]
    entities = yaml.safe_load(out.read_bytes())["entities"]
    assert 'LEFT JOIN "customer_accounts"' in entities["customer"]["lookup"]
    assert '"area_vp" AS entity_id' in entities["area_vp"]["lookup"]


def test_alias_coverage_repairs_unique_linked_name(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["Include naming variants across linked accounts."]
    requirements = gen.Requirements.model_validate(_contract(data))
    customer = requirements.entities["customer"]
    customer.alternate_name = customer.display_label
    assert gen.check_requirements(requirements, source)
    assert customer.alternate_name == "customer_accounts.account_name"
    assert not gen.check_requirements(requirements, source)


def test_coverage_rejects_omitted_rules_and_roles(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = [
        "Use approved sources.",
        "For area VP reporting use effective dates.",
    ]
    req = gen.Requirements.model_validate(_contract(data))
    with pytest.raises(ValueError, match="every rule"):
        gen.check_requirements(req, source)
    req.coverage["2"] = ["runtime"]
    req.entities.pop("area_vp")
    req.metrics = {k: v for k, v in req.metrics.items() if v.entity != "area_vp"}
    req.coverage["1"] = list(req.metrics)
    with pytest.raises(ValueError, match="Missing reporting role"):
        gen.check_requirements(req, source)


def test_metric_coverage_ignores_sql_comments(draft_project):
    _, data, _ = draft_project
    req = gen.Requirements.model_validate(_contract(data)).metrics["gross_revenue"]
    sql = data["metrics"]["gross_revenue"]["sql"]
    gen.check_metric(sql, req)
    with pytest.raises(ValueError, match="Missing required"):
        gen.check_metric(
            sql.replace("i.amount_usd", "i.invoice_id") + " -- invoices.amount_usd", req
        )


def test_policy_fields_are_bound_to_their_reporting_entities(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = [
        "Customer names include linked accounts.",
        "For area VP reporting use validity dates.",
    ]
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {
        "1": ["customer_master.legal_name", "customer_accounts.account_name"],
        "2": ["daily_labor.work_date"],
    }
    source["relationships"].append(
        {
            "condition": "invoices.account_id = customer_accounts.account_id",
            "joinType": "many_to_one",
        }
    )
    next(t for t in source["models"] if t["name"] == "customer_accounts")[
        "primaryKey"
    ] = "account_id"
    next(t for t in source["models"] if t["name"] == "daily_labor")["columns"].append(
        {"name": "branch", "type": "TEXT"}
    )
    req.metrics["gross_revenue"].entity = "invoices"
    req.metrics["overtime_hours"].entity = "daily_labor"
    changes = gen.check_requirements(req, source)
    assert len(changes) == 2
    assert req.metrics["gross_revenue"].entity == "customer"
    assert req.metrics["overtime_hours"].entity == "area_vp"
    assert (
        "branch_assignment.valid_until" in req.metrics["overtime_hours"].required_fields
    )
    assert req.coverage["1"] == ["customer"]
    assert "overtime_hours" in req.coverage["2"]


def test_unresolved_policy_reference_fails(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {"1": ["unlisted.field"]}
    with pytest.raises(ValueError, match="unknown coverage"):
        gen.check_requirements(req, source)


def test_exhausted_patch_never_publishes_partial_catalog(draft_project):
    _, data, project = draft_project
    out = project / "draft.yml"
    ask = Mock(side_effect=[{}, _contract(data), {}, {}, {}])
    with pytest.raises(ValueError, match="Targeted repair exhausted"):
        gen.generate(project, out, ask=ask)
    assert not out.exists()
    assert ask.call_count == 5


def test_scoped_requirement_repair_and_exhaustion(project):
    _, source = gen.inputs(project)
    source["models"][0]["primaryKey"] = "id"
    item = dict(
        entity="order",
        description="Total",
        unit="count",
        required_fields=["orders.id"],
        grain="orders",
        event_time="orders.dt",
        filters=[],
    )
    contract = dict(
        approved_models=["orders"],
        entities={
            "order": dict(
                canonical_key="orders.id",
                display_label="orders.id",
                alternate_name="orders.id",
                description="Order",
            )
        },
        metrics={"one": item, "two": dict(item, filters={"orders.id": "orders.id"})},
        coverage={"1": ["one", "two"]},
    )
    ask = Mock(
        side_effect=[
            contract,
            {"metrics": {"one": {}, "two": dict(item, event_time="orders.id")}},
            {"metrics": {"two": item, "three": item}},
        ]
    )
    errors = []
    result, _ = gen._requirements(source, {}, "offline", ask, errors)
    assert len(errors) == 2
    assert list(result.metrics) == ["one", "two"]
    assert result.metrics["one"].model_dump(exclude_none=True) == item
    for call in ask.call_args_list[1:]:
        assert list(call.args[2]["requested"]) == ["two"]
    ask = Mock(side_effect=[contract, {}, {}])
    with pytest.raises(ValueError):
        gen._requirements(source, {}, "offline", ask, [])
    assert ask.call_count == 3


def test_local_scope_not_in_generation_payload(draft_project):
    engine, data, project = draft_project
    scope = {
        "daily_labor": dict(
            column="branch", values=["B", "A"], population="LOCAL_ONLY", source="manual"
        )
    }
    (project / "knowledge/dataset_scope.yml").write_text(yaml.safe_dump(scope))
    ask = Mock(
        side_effect=[
            {},
            _contract(data),
            {"sql": {k: m["sql"] for k, m in data["metrics"].items()}},
            {"issues": {}},
        ]
    )
    out = project / "scoped.yml"
    with patch.object(gen, "WrenEngine") as factory, patch.object(gen, "check_sql"):
        factory.return_value.__enter__.return_value = engine
        receipt = gen.generate(project, out, ask=ask)
    assert receipt["scope_sha256"]
    assert "LOCAL_ONLY" not in str(ask.call_args_list)
    assert yaml.safe_load(out.read_text())["dataset_scope"]["daily_labor"][
        "values"
    ] == ["A", "B"]
    engine.query.assert_not_called()


def test_inherit_single_policy_backed_numerator(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["Use missing amount_usd as the numerator."]
    req = gen.Requirements.model_validate(_contract(data))
    base = req.metrics["gross_revenue"]
    base.filters = [Predicate(field="invoices.amount_usd", scope="where", op="is_null")]
    rate = req.metrics["net_revenue"]
    rate.numerator = "gross_revenue"
    gen.check_requirements(req, source)
    assert rate.filters == [base.filters[0].model_copy(update={"scope": "indicator"})]
    gen.check_requirements(req, source)
    assert len(rate.filters) == 1


def test_missing_base_requires_contract_repair(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    complete = _contract(data)
    incomplete = _contract(data)
    del incomplete["metrics"]["overtime_hours"]
    incomplete["metrics"]["overtime_rate"]["numerator"] = None
    incomplete["coverage"]["1"].remove("overtime_hours")
    ask = Mock(side_effect=[incomplete, complete])
    errors = []
    requirements, _ = gen._requirements(source, {}, "offline", ask, errors)
    assert "standalone numerator" in errors[0]
    assert "validation_error" in ask.call_args_list[1].args[2]
    assert requirements.metrics["overtime_rate"].numerator == "overtime_hours"


def test_infer_unique_same_grain_numerator(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.metrics["overtime_hours"].description = "Sum of overtime hours"
    req.metrics["overtime_rate"].numerator = None
    gen.check_requirements(req, source)
    assert req.metrics["overtime_rate"].numerator == "overtime_hours"
    req.metrics["second"] = req.metrics["overtime_hours"].model_copy(deep=True)
    req.metrics["overtime_rate"].numerator = None
    with pytest.raises(ValueError, match="standalone numerator"):
        gen.check_requirements(req, source)


def test_unambiguous_average_preserves_other_conditions(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    raw = _contract(data)
    source["rules"] = ["Only posted invoices. Average of recorded amount_usd."]
    source["models"][
        next(i for i, m in enumerate(source["models"]) if m["name"] == "invoices")
    ]["columns"].append({"name": "status", "type": "TEXT"})
    raw["metrics"]["gross_revenue"].update(
        description="Average of recorded amount_usd",
        filters=[
            dict(scope="indicator", field="invoices.amount_usd", op="is_not_null"),
            dict(scope="where", field="invoices.status", op="=", value="posted"),
        ],
    )
    req, _ = gen._requirements(source, {}, "offline", Mock(return_value=raw), [])
    metric = req.metrics["gross_revenue"]
    assert metric.average_field == "invoices.amount_usd"
    assert [p.field for p in metric.filters] == ["invoices.status"]


def test_missing_sum_components_recovered_from_policy_units(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = [
        "Overtime rate is total overtime hours divided by total actual hours."
    ]
    req = gen.Requirements.model_validate(_contract(data))
    del req.metrics["overtime_hours"]
    req.metrics["overtime_rate"].numerator = None
    gen.check_requirements(req, source)
    assert req.metrics["overtime_rate"].numerator == "overtime_hours"
    for name in ("overtime_hours", "actual_hours"):
        base = req.metrics[name]
        assert base.unit == "hours" and not base.ratio
        assert "daily_labor." + name in base.required_fields
        assert name in req.coverage["1"]
    before = req.model_dump()
    gen.check_requirements(req, source)
    assert before == req.model_dump()


def test_missing_conditional_count_is_independent_of_rate(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["For missing amount_usd, report the percentage of all invoices."]
    raw = _contract(data)
    raw["metrics"]["missing_rate"] = dict(
        raw["metrics"]["gross_revenue"],
        unit="percent",
        description="Percentage of invoices with missing amount_usd",
        ratio={"numerator": "indicator", "denominator": "count_all"},
    )
    raw["coverage"]["1"].append("missing_rate")
    req = gen.Requirements.model_validate(raw)
    gen.check_requirements(req, source)
    rate = req.metrics["missing_rate"]
    count = req.metrics[rate.numerator]
    assert count.unit == "count" and count.ratio is None
    assert (
        count.filters
        == rate.filters
        == [Predicate(field="invoices.amount_usd", scope="indicator", op="is_null")]
    )
    assert req.metrics["invoices_row_count"].filters == []


def test_coverage_resolves_only_real_ratio_paths(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {"1": ["overtime_rate.ratio", "overtime_rate"]}
    gen.check_requirements(req, source)
    assert req.coverage["1"].count("overtime_rate") == 1
    req.coverage = {"1": ["gross_revenue.ratio"]}
    with pytest.raises(ValueError, match="unknown coverage"):
        gen.check_requirements(req, source)


def test_foreign_key_requires_declared_parent_label(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.entities["customer"].canonical_key = "customer_accounts.master_id"
    gen.check_requirements(req, source)
    assert req.entities["customer"].canonical_key == "customer_master.master_id"
    req.entities["customer"].canonical_key = "customer_accounts.account_name"
    with pytest.raises(ValueError, match="canonical model"):
        gen.check_requirements(req, source)


def test_policy_role_corrects_assignment_alias_without_retry(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["For area VP reporting use work date."]
    raw = _contract(data)
    raw["entities"]["area_vp"]["alternate_name"] = "branch_assignment.branch"
    ask = Mock(return_value=raw)
    plan, _ = gen._requirements(source, {}, "offline", ask, [])
    assert ask.call_count == 1
    assert plan.entities["area_vp"].alternate_name == "branch_assignment.area_vp"
    assert raw["entities"]["area_vp"]["alternate_name"] == "branch_assignment.branch"


def test_binding_keeps_distinct_roles_and_rejects_ambiguous_repairs(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["For area VP reporting use work date."]
    raw = _contract(data)
    role = raw["entities"]["area_vp"]
    role["alternate_name"] = "branch_assignment.branch"
    raw["entities"]["site"] = dict(
        role,
        canonical_key="branch_assignment.branch",
        display_label="branch_assignment.branch",
        alternate_name="branch_assignment.area_vp",
    )
    bound = gen.normalize_requirements(raw, source)["entities"]
    assert bound["site"]["canonical_key"] == "branch_assignment.branch"
    assert bound["area_vp"]["alternate_name"] == "branch_assignment.area_vp"
    source["rules"].append("For branch reporting use work date.")
    assert gen.normalize_requirements(raw, source)["entities"] == raw["entities"]


def test_restore_parent_label_before_linking_alias(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["Include naming variants across linked accounts."]
    req = gen.Requirements.model_validate(_contract(data))
    customer = req.entities["customer"]
    customer.alternate_name = customer.display_label
    customer.display_label = customer.canonical_key
    gen.check_requirements(req, source)
    assert customer.display_label == "customer_master.legal_name"
    assert customer.alternate_name == "customer_accounts.account_name"


@pytest.fixture
def assignment_filter(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = ["For area VP reporting use the assignment on each work date."]
    raw = _contract(data)
    metric = raw["metrics"]["overtime_hours"]
    metric["required_fields"].extend(["daily_labor.branch", "branch_assignment.branch"])
    metric["filters"] = [
        dict(field="daily_labor.branch", scope="where", op="is_not_null")
    ]
    return raw, source


def test_temporal_join_key_is_not_a_population_filter(assignment_filter):
    raw, source = assignment_filter
    ask = Mock(return_value=raw)
    req, repairs = gen._requirements(source, {}, "test", ask, [])
    assert ask.call_count == 1
    assert any("daily_labor.branch" in change for change in repairs)
    metric = req.metrics["overtime_hours"]
    assert metric.filters == []
    assert "daily_labor.branch" in metric.required_fields
    assert "branch_assignment.branch" in metric.required_fields
    assert not gen.check_requirements(req, source)


@pytest.mark.parametrize("case", ["ambiguous", "indicator", "unpaired", "no_role"])
def test_assignment_cleanup_requires_unambiguous_role_and_key(assignment_filter, case):
    raw, source = assignment_filter
    metric = raw["metrics"]["overtime_hours"]
    if case == "ambiguous":
        for model in source["models"]:
            if model["name"] in {"daily_labor", "branch_assignment"}:
                model["columns"].append({"name": "region", "type": "TEXT"})
    elif case == "indicator":
        metric["filters"][0]["scope"] = "indicator"
    elif case == "unpaired":
        metric["required_fields"].remove("branch_assignment.branch")
    else:
        source["rules"] = ["Use assignment dates."]
    req = gen.Requirements.model_validate(gen.normalize_requirements(raw, source))
    with pytest.raises(
        ValueError, match="Missing policy evidence for daily_labor.branch"
    ):
        gen.check_requirements(req, source)


def test_assignment_filter_keeps_explicit_policy(assignment_filter):
    raw, source = assignment_filter
    source["rules"][0] += " Require a known branch."
    for metric in raw["metrics"].values():
        if metric["entity"] == "area_vp":
            metric["filters"] = raw["metrics"]["overtime_hours"]["filters"]
    req = gen.Requirements.model_validate(gen.normalize_requirements(raw, source))
    gen.check_requirements(req, source)
    assert req.metrics["overtime_hours"].filters[0].op == "is_not_null"


def test_coverage_binds_unique_shorthand_and_event_time(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {"1": ["issued_on", "entities.area_vp.canonical_key"]}
    gen.check_requirements(req, source)
    assert {"gross_revenue", "net_revenue", "area_vp"} <= set(req.coverage["1"])
    assert not gen.check_requirements(req, source)


def test_coverage_must_not_silently_drop_unbound_field(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {"1": ["gross_revenue", "daily_labor.branch"]}
    with pytest.raises(ValueError, match="daily_labor.branch"):
        gen.check_requirements(req, source)


def test_coverage_ambiguous_field_must_be_qualified(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {"1": ["branch"]}
    with pytest.raises(ValueError, match="ambiguous.*branch"):
        gen.check_requirements(req, source)


def test_rule_population_applies_to_base_and_derived_measure(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    source["rules"] = [
        "Gross revenue includes settled invoices only. Net revenue deducts returns linked to those invoices."
    ]
    invoices = next(m for m in source["models"] if m["name"] == "invoices")
    invoices["columns"].append({"name": "status", "type": "varchar"})
    req = gen.Requirements.model_validate(_contract(data))
    gen.check_requirements(req, source)
    for key in ("gross_revenue", "net_revenue"):
        assert req.metrics[key].filters[0].value == "settled"
    assert not req.metrics["overtime_hours"].filters
    assert not gen.check_requirements(req, source)
    source["rules"][0] += " Do not include void invoices."
    req.metrics["net_revenue"].filters[0] = (
        req.metrics["net_revenue"].filters[0].model_copy(update={"value": "void"})
    )
    with pytest.raises(ValueError, match="conflict"):
        gen.check_requirements(req, source)


def test_rule_binds_parent_pk_through_required_foreign_key(draft_project):
    _, data, project = draft_project
    _, source = gen.inputs(project)
    for model in source["models"]:
        if model["name"] in {"invoices", "customer_accounts"}:
            model["columns"].append({"name": "account_id", "type": "integer"})
        if model["name"] == "customer_accounts":
            model["primaryKey"] = "account_id"
    source["relationships"].append(
        dict(
            joinType="many_to_one",
            condition="invoices.account_id = customer_accounts.account_id",
        )
    )
    req = gen.Requirements.model_validate(_contract(data))
    req.coverage = {"1": ["customer_accounts.account_id"]}
    req.metrics["gross_revenue"].required_fields.append("invoices.account_id")
    gen.check_requirements(req, source)
    assert req.coverage["1"] == ["gross_revenue"]
    assert (
        "customer_accounts.account_id" in req.metrics["gross_revenue"].required_fields
    )
