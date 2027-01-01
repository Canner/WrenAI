"""``--session-property`` on the query commands, against a real DuckDB file."""

import json

import duckdb
import pytest
import typer
from typer.testing import CliRunner

from wren.cli import app
from wren.session_properties import parse_session_properties, rule_property_names

pytestmark = pytest.mark.unit

MANIFEST = {
    "catalog": "wren",
    "schema": "public",
    "dataSource": "DUCKDB",
    "models": [
        {
            "name": "deals",
            "tableReference": {"catalog": "t", "schema": "main", "table": "deals"},
            "columns": [
                {"name": "id", "type": "integer"},
                {"name": "region", "type": "varchar"},
                {"name": "amount", "type": "integer"},
                {
                    "name": "margin",
                    "type": "integer",
                    "columnLevelAccessControl": {
                        "name": "margin_access",
                        "requiredProperties": [
                            {"name": "Session_Level", "required": False}
                        ],
                        "operator": "GREATER_THAN_OR_EQUALS",
                        "threshold": "3",
                    },
                },
            ],
            "primaryKey": "id",
            "rowLevelAccessControls": [
                {
                    "name": "region_access",
                    "requiredProperties": [
                        {"name": "session_region", "required": True}
                    ],
                    "condition": "region = @session_region",
                }
            ],
        }
    ],
    "cubes": [
        {
            "name": "pipeline",
            "baseObject": "deals",
            "measures": [
                {"name": "total", "expression": "SUM(amount)", "type": "BIGINT"}
            ],
            "dimensions": [
                {"name": "region", "expression": "region", "type": "VARCHAR"}
            ],
        }
    ],
}

EMEA = ["--session-property", "session_region='EMEA'"]
SQL = ["--sql", "SELECT id, region FROM deals ORDER BY id"]


@pytest.fixture
def project(tmp_path):
    """Arguments that point a command at the deals project."""
    (tmp_path / "db").mkdir()
    with duckdb.connect(str(tmp_path / "db" / "t.duckdb")) as con:
        con.execute(
            "CREATE TABLE deals AS SELECT * FROM (VALUES "
            "(1, 'EMEA', 100, 10), (2, 'APAC', 900, 20), (3, 'EMEA', 50, 30)"
            ") AS t(id, region, amount, margin)"
        )
    mdl = tmp_path / "mdl.json"
    mdl.write_text(json.dumps(MANIFEST))
    connection = tmp_path / "connection.json"
    connection.write_text(
        json.dumps(
            {"datasource": "duckdb", "url": str(tmp_path / "db"), "format": "duckdb"}
        )
    )
    return ["--mdl", str(mdl), "--connection-file", str(connection)]


def _run(*args):
    return CliRunner().invoke(app, list(args))


def _rows(result) -> list[dict]:
    assert result.exit_code == 0, result.output
    return [json.loads(line) for line in result.stdout.splitlines() if line]


JSON = ["--output", "json"]


@pytest.mark.parametrize("command", [["query", "--quiet"], ["--quiet"]])
def test_query_returns_only_the_rows_of_the_given_region(project, command):
    denied = _run(*command, *SQL, *JSON, *project)
    assert denied.exit_code == 1
    assert "session property session_region is required" in denied.output

    for region, ids in (("EMEA", [1, 3]), ("APAC", [2]), ("LATAM", [])):
        flag = ["--session-property", f"session_region='{region}'"]
        rows = _rows(_run(*command, *SQL, *JSON, *project, *flag))
        assert [row["id"] for row in rows] == ids


def test_cube_query_totals_only_the_given_region(project):
    args = ["cube", "query", "--cube", "pipeline", "--measures", "total"]
    assert _run(*args, *JSON, *project).exit_code == 1
    assert _rows(_run(*args, *JSON, *project, *EMEA)) == [{"total": 150}]


def test_dry_run_applies_the_rule(project):
    assert _run("dry-run", *SQL, *project).exit_code == 1
    assert _run("dry-run", *SQL, *project, *EMEA).stdout.strip() == "OK"


def test_dry_plan_applies_the_rule(project, tmp_path, monkeypatch):
    profiles = tmp_path / "profiles.yml"
    profiles.write_text("active: p\nprofiles:\n  p:\n    datasource: duckdb\n")
    monkeypatch.setattr("wren.profile._PROFILES_FILE", profiles)

    # The data source comes from the flag, the connection file or the profile.
    for source in (["--datasource", "duckdb"], project[2:], []):
        plan = ["dry-plan", *SQL, *project[:2], *source]
        assert _run(*plan).exit_code == 1
        planned = _run(*plan, *EMEA)
        assert planned.exit_code == 0, planned.output
        assert "'EMEA'" in planned.stdout


def test_name_matches_the_rule_in_any_case(project):
    """A rule skips an optional property it cannot find, which would show margin."""
    margin = ["--sql", "SELECT margin FROM deals ORDER BY id"]
    query = ["query", "--quiet", *margin, *JSON, *project, *EMEA]

    allowed = _run(*query, "--session-property", "SESSION_level=3")
    assert [row["margin"] for row in _rows(allowed)] == [10, 30]
    assert _run(*query, "--session-property", "SESSION_level=2").exit_code == 1


def test_negative_number_works_in_a_column_rule_only(project):
    margin = ["--sql", "SELECT margin FROM deals ORDER BY id", *JSON, *project]
    denied = _run("query", *margin, *EMEA, "--session-property", "session_level=-1")
    assert 'Access denied to column "deals"."margin"' in denied.output

    row = ["--session-property", "session_region=-1"]
    refused = _run("query", *SQL, *JSON, *project, *row)
    assert refused.exit_code == 1
    assert "allow only literal value" in refused.output


def test_option_before_a_subcommand_is_refused(project):
    result = _run(*EMEA, "query", *SQL, *project)
    assert result.exit_code == 2
    assert "place --session-property after the subcommand" in result.output


@pytest.mark.parametrize(
    "value",
    [
        "'EMEA'",
        "'O''Brien'",
        "''",
        "3",
        "-1.5",
        "true",
        "FALSE",
        "[1, 2]",
        "ARRAY['EMEA', 'APAC']",
    ],
)
def test_literals_are_accepted(value):
    assert parse_session_properties([f" Region = {value} "]) == {"region": value}


def test_value_may_contain_an_equals_sign():
    assert parse_session_properties(["k='a=b'"]) == {"k": "'a=b'"}


@pytest.mark.parametrize(
    "entries, message",
    [
        (["region"], "Expected --session-property NAME=VALUE"),
        (["='EMEA'"], "Expected --session-property NAME=VALUE"),
        (["region="], "needs a SQL literal"),
        (["region=EMEA"], "needs a SQL literal"),
        (['region="EMEA"'], "needs a SQL literal"),
        (["region='EMEA' OR 1=1"], "needs a SQL literal"),
        (["region='EMEA"], "needs a SQL literal"),
        (["region=[EMEA]"], "needs a SQL literal"),
        (["level=[-1, 2]"], "no negative numbers in a list"),
        (["level=\u0663"], "needs a SQL literal"),  # the Arabic digit 3
        (["region='EMEA'", "REGION='APAC'"], "'region' is given twice"),
    ],
)
def test_malformed_entries_are_refused(entries, message):
    with pytest.raises(typer.BadParameter, match=message):
        parse_session_properties(entries)


def test_rule_property_names_reads_row_and_column_rules():
    assert rule_property_names(MANIFEST) == {"session_region", "session_level"}
    assert rule_property_names({"models": [{"name": "plain", "columns": None}]}) == (
        set()
    )
