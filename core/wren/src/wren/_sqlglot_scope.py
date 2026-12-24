"""Read sqlglot ``Scope`` attributes that differ between sqlglot releases.

The package accepts ``sqlglot>=29`` while the lock file pins an older release,
so code here must work on both sides of an upstream rename.
"""

from __future__ import annotations

from sqlglot.optimizer.scope import Scope


def set_operation_scopes(scope: Scope) -> list[Scope]:
    """Return the branch scopes of a UNION, INTERSECT or EXCEPT scope.

    sqlglot 30.19 renamed ``Scope.union_scopes`` to
    ``Scope.set_operation_scopes``. The list is empty for any other scope.
    """
    try:
        return scope.set_operation_scopes
    except AttributeError:
        return scope.union_scopes
