"""Round trips and dispatch for embedded MDL entities and bindings."""

import pytest
import yaml

from wren import context
from wren.mdl_bindings import validate_bindings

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
