"""Round trips and dispatch for embedded MDL entities and bindings."""

import base64
import json
from unittest.mock import Mock

import pytest
import yaml

from wren import context
from wren.mdl_bindings import BoundMetrics, validate_bindings

pytestmark = pytest.mark.unit


@pytest.fixture
def mdl():
    return {
        "catalog": "wren",
        "schema": "public",
        "dataSource": "POSTGRES",
        "layoutVersion": 3,
        "models": [
            dict(
                name="orders",
                tableReference={"table": "orders"},
                columns=[
                    dict(name=n, type=t)
                    for n, t in [
                        ("owner", "INTEGER"),
                        ("contact", "VARCHAR"),
                        ("nickname", "VARCHAR"),
                        ("day", "DATE"),
                        ("amount", "INTEGER"),
                    ]
                ],
            )
        ],
        "entities": [
            dict(
                name="person",
                source="orders",
                id="owner",
                label="contact",
                aliases=["nickname"],
            )
        ],
        "bindings": [
            dict(
                name="total_sales",
                cube="sales",
                measure="total",
                entity="person",
                dimension="owner",
                date="period",
                unit="EUR",
            )
        ],
        "cubes": [
            dict(
                name="sales",
                baseObject="orders",
                measures=[dict(name="total", expression="SUM(amount)", type="DOUBLE")],
                dimensions=[
                    dict(name="owner", expression="owner", type="INTEGER"),
                    dict(name="day", expression="day", type="DATE"),
                ],
                timeDimensions=[dict(name="period", expression="day", type="DATE")],
            )
        ],
    }


def test_round_trip(tmp_path, mdl):
    for f in context.convert_mdl_to_project(mdl, default_name="project"):
        path = tmp_path / f.relative_path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(f.content)
    assert not context.validate_project(tmp_path)
    manifest = context.build_json(tmp_path)
    for key in ["entities", "bindings"]:
        assert manifest[key] == mdl[key]
    assert validate_bindings(manifest)[1]["total_sales"].date == "day"
    cfg = yaml.safe_load((tmp_path / "wren_project.yml").read_text())
    cfg["bindings"][0]["date"] = "nonexistent"
    context.save_project_config(tmp_path, cfg)
    assert any("DATE dimension" in str(e) for e in context.validate_project(tmp_path))
    with pytest.raises(ValueError):
        context.build_json(tmp_path)


@pytest.mark.parametrize("field", ["cube", "measure", "entity", "dimension", "date"])
def test_stale_binding(mdl, field):
    mdl["bindings"][0][field] = "unknown"
    with pytest.raises(ValueError):
        validate_bindings(mdl)


def test_ambiguous_time_dimension(mdl):
    mdl["cubes"][0]["dimensions"].append(
        dict(name="another", expression="day", type="DATE")
    )
    with pytest.raises(ValueError, match="one matching"):
        validate_bindings(mdl)


def test_invalid_entity(mdl):
    mdl["entities"][0]["aliases"] = ["absent"]
    with pytest.raises(ValueError, match="absent"):
        validate_bindings(mdl)
    mdl["entities"][0]["aliases"] = []
    mdl["entities"] *= 2
    with pytest.raises(ValueError, match="Duplicate"):
        validate_bindings(mdl)


def test_ambiguous_and_unsupported_never_query_metric(mdl):
    engine = Mock()
    engine.query.return_value.to_pylist.return_value = [
        dict(owner=1, contact="Alice", nickname="A"),
        dict(owner=2, contact="Ann", nickname="A"),
    ]
    rt = BoundMetrics(engine, mdl)
    assert (
        rt.query_metric("unknown", "2024-01-01", "2025-01-01")["status"]
        == "unsupported"
    )
    engine.query.assert_not_called()
    assert (
        rt.query_metric("total_sales", "2024-01-01", "2025-01-01", "A")["status"]
        == "ambiguous"
    )
    assert engine.query.call_count == 1


def test_mcp_bound_filter(tmp_path, mdl, monkeypatch):
    pytest.importorskip("mcp")
    from wren.mcp_server import ServeContext, build_server  # noqa: PLC0415

    engine = Mock()
    engine.manifest_str = base64.b64encode(json.dumps(mdl).encode()).decode()
    lookup, scalar = Mock(), Mock()
    lookup.to_pylist.return_value = [dict(owner=7, contact="Alice", nickname="A")]
    scalar.to_pylist.return_value = [dict(total=84)]
    engine.query.side_effect = [lookup, scalar]
    compiler = Mock(return_value="SELECT 84 AS total")
    monkeypatch.setattr("wren_core.cube_query_to_sql", compiler)
    mcp = build_server(ServeContext(tmp_path, engine, False, False))
    tool = mcp._tool_manager._tools["query_metric"]
    assert tool.fn("total_sales", "2024-01-01", "2025-01-01", "A")["value"] == 84
    assert json.loads(compiler.call_args.args[0])["filters"] == [
        dict(dimension="day", operator="gte", value="2024-01-01"),
        dict(dimension="day", operator="lt", value="2025-01-01"),
        dict(dimension="owner", operator="eq", value=7),
    ]
    offline = build_server(ServeContext(tmp_path, engine, False, True))
    assert "query_metric" not in offline._tool_manager._tools
