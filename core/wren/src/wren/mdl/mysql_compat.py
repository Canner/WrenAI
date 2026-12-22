"""Translate dialect-neutral SQL that sqlglot renders wrongly for MySQL.

``DATE_TRUNC`` has no MySQL equivalent, so sqlglot spells it out per unit. Its
MySQL generator covers DAY and larger; for any other unit it logs a warning and
emits ``DATE(x)``, which drops the time and returns one row per day. This module
rewrites HOUR, MINUTE and SECOND on the AST, right before the rewriter renders
the final MySQL SQL.
"""

from __future__ import annotations

from sqlglot import exp

_TIME_FORMATS = {
    "HOUR": "%Y-%m-%d %H:00:00",
    "MINUTE": "%Y-%m-%d %H:%i:00",
    "SECOND": "%Y-%m-%d %H:%i:%s",
}


def translate(ast: exp.Expression) -> exp.Expression:
    """Rewrite *ast* in place for MySQL and return it.

    ``DATE_TRUNC('hour', x)`` becomes
    ``CAST(DATE_FORMAT(x, '%Y-%m-%d %H:00:00') AS DATETIME)``. The cast keeps the
    result a DATETIME; ``DATE_FORMAT`` alone returns a string.
    """
    # Innermost first, so a DATE_TRUNC nested in another one is already
    # rewritten when its parent is replaced.
    for node in reversed(list(ast.find_all(exp.DateTrunc))):
        fmt = _TIME_FORMATS.get(node.text("unit").upper())
        if fmt is None:
            continue
        formatted = exp.Anonymous(
            this="DATE_FORMAT", expressions=[node.this, exp.Literal.string(fmt)]
        )
        truncated = exp.Cast(this=formatted, to=exp.DataType.build("DATETIME"))
        if node is ast:
            ast = truncated
        else:
            node.replace(truncated)
    return ast
