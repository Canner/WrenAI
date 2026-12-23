"""Exercise the example ontology against an in-memory SQL database."""

import base64
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pytest
import yaml

from wren.ontology import Ontology

pytestmark = pytest.mark.unit
SPEC = Path(__file__).resolve().parents[4] / "examples/ontology-poc/ontology.yml"
START, END = date(2025, 1, 1), date(2025, 2, 1)


@pytest.fixture
def engine():
    models = yaml.safe_load(SPEC.read_text())["approved_models"]
    manifest = {"models": [{"name": m, "tableReference": {"table": m}} for m in models]}
    with duckdb.connect() as db:
        db.execute("""
        CREATE TABLE customer_master AS SELECT * FROM (VALUES (1,'École'), (2,'Acme West'), (3,'Acme East')) t(master_id,legal_name);
        CREATE TABLE customer_accounts AS SELECT * FROM (VALUES (1,1,'School'), (2,1,'ＳＣＨＯＯＬ')) t(account_id,master_id,account_name);
        CREATE TABLE invoices AS SELECT * FROM (VALUES (1,1,DATE '2025-01-02','posted',50),(2,2,DATE '2025-01-01','posted',30),(3,1,DATE '2025-02-01','posted',40)) t(invoice_id,account_id,issued_on,status,amount_usd);
        CREATE TABLE credits AS SELECT * FROM (VALUES (1,5),(1,3)) t(invoice_id,amount_usd);
        CREATE TABLE branch_assignment AS SELECT * FROM (VALUES ('A','Lee',DATE '2025-01-10',DATE '2025-01-15')) t(branch,area_vp,valid_from,valid_until);
        CREATE TABLE daily_labor AS SELECT * FROM (VALUES ('A',DATE '2025-01-09',8,1),('A',DATE '2025-01-10',10,3),('A',DATE '2025-01-15',8,2)) t(branch,work_date,actual_hours,overtime_hours);
        """)
        yield SimpleNamespace(
            manifest_str=base64.b64encode(json.dumps(manifest).encode()).decode(),
            query=Mock(
                side_effect=lambda sql, limit: db.sql(sql).limit(limit).to_arrow_table()
            ),
        )


def test_metrics(engine):
    o = Ontology(engine, SPEC)
    assert o.query_metric("net_revenue", START, END, "School")["value"] == 72
    assert o.query_metric("gross_revenue", START, END, "Ecole")["value"] == 80
    assert o.query_metric("overtime_rate", START, END, "Lee")["value"] == 30
    assert o.query_metric("overtime_hours", START, END, "Lee")["value"] == 3
    assert (
        o.query_metric("gross_revenue", date(2024, 1, 1), START)["status"] == "no_data"
    )


def test_unresolved_names_do_not_fall_back_to_totals(engine):
    o = Ontology(engine, SPEC)
    refused = o.query_metric("unknown", START, END)
    listing = o.list_concepts(requested_metric="unknown")
    assert refused == {**listing["policy"]["unsupported_metric"], "metric": "unknown"}
    assert refused["status"] == "unsupported"
    assert refused["reason"] == "NO_APPROVED_DATA_SOURCE"
    with pytest.raises(ValueError, match="End"):
        o.query_metric("net_revenue", END, START)
    engine.query.assert_not_called()
    for name, status in [("Acme", "ambiguous"), ("Other", "not_found")]:
        assert o.query_metric("net_revenue", START, END, name)["status"] == status
    assert engine.query.call_count == 2
    assert o.resolve_entity("customer", "Schoool")["candidates"][0]["id"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        "SELECT * FROM sales_kpi",
        "SELECT * FROM public.invoices",
        "DELETE FROM invoices",
        "SELECT * FROM invoices; SELECT * FROM credits",
    ],
)
def test_unapproved_lookup(engine, tmp_path, bad):
    config = yaml.safe_load(SPEC.read_text())
    config["entities"]["customer"]["lookup"] = bad
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError):
        Ontology(engine, path)
    engine.query.assert_not_called()


def test_bind_exact_typed_ids(engine):
    o = Ontology(engine, SPEC)
    for metric, entity, name, expected in [
        ("net_revenue", "customer", "School", 72),
        ("overtime_hours", o.catalog.metrics["overtime_hours"].entity, "Lee", 3),
    ]:
        key = o.resolve_entity(entity, name)["candidates"][0]["id"]
        assert o.query_metric(metric, START, END, entity_id=key)["value"] == expected
    for bad in ["1", 99, "Lee", "1' OR 1=1"]:
        assert (
            o.query_metric("net_revenue", START, END, entity_id=bad)["status"]
            == "not_found"
        )
    for bad in ["", True]:
        with pytest.raises(ValueError):
            o.query_metric("net_revenue", START, END, entity_id=bad)
    with pytest.raises(ValueError):
        o.query_metric("net_revenue", START, END, "School", entity_id=1)


def test_scope_is_verified_per_fact(engine, tmp_path):
    manifest = json.loads(base64.b64decode(engine.manifest_str))
    for m in manifest["models"]:
        if m["name"] == "invoices":
            m["columns"] = [{"name": "status"}]
    engine.manifest_str = base64.b64encode(json.dumps(manifest).encode()).decode()
    data = yaml.safe_load(SPEC.read_text())
    scope = {
        "column": "status",
        "values": ["posted"],
        "population": "Posted invoices",
        "source": "Source manual",
    }
    data["dataset_scope"] = {"invoices": scope}
    path = tmp_path / "ontology.yml"
    path.write_text(yaml.safe_dump(data))
    metrics = Ontology(engine, path).list_concepts()["metrics"]
    assert metrics["gross_revenue"]["dataset_scope"] == scope
    assert "dataset_scope" not in metrics["overtime_hours"]
    for values in [["draft"], ["draft", "posted"]]:
        scope["values"] = values
        path.write_text(yaml.safe_dump(data))
        assert (
            "dataset_scope"
            not in Ontology(engine, path).list_concepts()["metrics"]["gross_revenue"]
        )
    scope["column"] = "unapproved"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="scope column"):
        Ontology(engine, path)


def test_execution_check_has_no_data_or_secrets(engine):
    o = Ontology(engine, SPEC)
    engine.dry_run = Mock()
    o.validate_execution()
    assert engine.dry_run.call_count == len(o.lookups) + len(o.queries)
    assert all(":start" not in c.args[0] for c in engine.dry_run.call_args_list)
    engine.query.assert_not_called()
    engine.dry_run.side_effect = RuntimeError("PRIVATE_SENTINEL")
    with pytest.raises(ValueError, match="PostgreSQL rejected") as exc:
        o.validate_execution()
    assert "PRIVATE_SENTINEL" not in str(exc.value)


def test_dry_run_checks_bound_entity_without_reading_rows(engine):
    manifest = json.loads(base64.b64decode(engine.manifest_str))
    for model in manifest["models"]:
        if model["name"] == "customer_master":
            model["columns"] = [{"name": "master_id", "type": "integer"}]
    engine.manifest_str = base64.b64encode(json.dumps(manifest).encode()).decode()
    engine.dry_run = Mock()
    ontology = Ontology(engine, SPEC)
    ontology.validate_execution()
    queries = [call.args[0] for call in engine.dry_run.call_args_list]
    assert any("a.master_id = 1" in sql for sql in queries)
    assert any("a.master_id = NULL" in sql for sql in queries)
    engine.query.assert_not_called()
