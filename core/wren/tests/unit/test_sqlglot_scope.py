"""Set-operation branches are read the same way on every supported sqlglot."""

import pytest
from sqlglot import parse_one
from sqlglot.optimizer.scope import build_scope

from wren._sqlglot_scope import set_operation_scopes

pytestmark = pytest.mark.unit


def _branch_sql(scope):
    return [branch.expression.sql() for branch in set_operation_scopes(scope)]


@pytest.mark.parametrize("operator", ["UNION ALL", "INTERSECT", "EXCEPT"])
def test_set_operation_lists_both_branches(operator):
    scope = build_scope(parse_one(f"SELECT a FROM x {operator} SELECT b FROM y"))

    assert _branch_sql(scope) == ["SELECT a FROM x", "SELECT b FROM y"]


def test_plain_select_has_no_branches():
    assert set_operation_scopes(build_scope(parse_one("SELECT a FROM x"))) == []


def test_reads_the_attribute_name_of_sqlglot_30_19():
    # sqlglot 30.19 renamed Scope.union_scopes to Scope.set_operation_scopes.
    # Rebuild that shape from whichever sqlglot is installed.
    scope = build_scope(parse_one("SELECT a FROM x UNION SELECT b FROM y"))
    branches = list(set_operation_scopes(scope))
    vars(scope).pop("union_scopes", None)
    scope.set_operation_scopes = branches

    assert not hasattr(scope, "union_scopes")
    assert set_operation_scopes(scope) == branches
