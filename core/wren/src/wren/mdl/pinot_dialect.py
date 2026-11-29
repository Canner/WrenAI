"""sqlglot dialect for Apache Pinot.

The same dialect is published as the ``sqlglot-pinot`` package
(https://github.com/hashroute3/sqlglot-pinot, Apache-2.0), where it is tested
against live Pinot 1.4, 1.5 and 1.6 clusters. It is kept in-tree here so Wren
does not take on another dependency; changes should go to both.

Importing this module registers the dialect with sqlglot under ``pinot``.
"""

from __future__ import annotations

from sqlglot import exp, generator
from sqlglot.dialects.trino import Trino
from sqlglot.helper import seq_get
from sqlglot.tokens import TokenType


def _unit_name(unit: exp.Expr | None, default: str = "DAY") -> str:
    """Return a date part as Pinot writes it: an upper-case name such as DAY."""
    if unit is None:
        return default
    return unit.name.upper() or default


def _date_diff(args: list) -> exp.Expr:
    # Pinot: DATEDIFF(unit, start, end) = end - start. sqlglot's DateDiff is
    # this - expression, so "this" is the end and "expression" the start.
    if len(args) == 3:
        return exp.DateDiff(
            this=seq_get(args, 2), expression=seq_get(args, 1), unit=seq_get(args, 0)
        )
    return exp.Anonymous(this="DATEDIFF", expressions=args)


def _timestamp_diff(args: list) -> exp.Expr:
    # TIMESTAMPDIFF(unit, start, end) = end - start, like DATEDIFF.
    if len(args) == 3:
        return exp.TimestampDiff(
            this=seq_get(args, 2), expression=seq_get(args, 1), unit=seq_get(args, 0)
        )
    return exp.Anonymous(this="TIMESTAMPDIFF", expressions=args)


def _json_extract_scalar(args: list) -> exp.Expr:
    # Pinot's JSON_EXTRACT_SCALAR(json, path, result_type[, default]) carries a
    # result type that sqlglot's two-argument JSONExtractScalar has no place
    # for, so the full call is kept as written.
    if len(args) >= 3:
        return exp.Anonymous(this="JSON_EXTRACT_SCALAR", expressions=args)
    return exp.JSONExtractScalar(this=seq_get(args, 0), expression=seq_get(args, 1))


def _concat(args: list) -> exp.Expr:
    # Pinot's CONCAT is not standard SQL's: CONCAT(a, b) joins two strings and
    # CONCAT(a, b, separator) joins two strings with a separator. It accepts
    # no other arity.
    if len(args) == 3:
        return exp.ConcatWs(expressions=[args[2], args[0], args[1]])
    return exp.Concat(expressions=args)


def _concat_sql(self: generator.Generator, expression: exp.Concat) -> str:
    # Standard CONCAT(a, b, c) becomes CONCAT(CONCAT(a, b), c): a third
    # argument would be read as a separator, and Pinot rejects more than three.
    values = expression.expressions
    if len(values) == 1:
        return self.sql(values[0])
    result = self.func("CONCAT", values[0], values[1])
    for value in values[2:]:
        result = f"CONCAT({result}, {self.sql(value)})"
    return result


def _concat_ws_sql(self: generator.Generator, expression: exp.ConcatWs) -> str:
    # CONCAT_WS(sep, a, b, c) becomes CONCAT(CONCAT(a, b, sep), c, sep): Pinot's
    # CONCAT_WS, like its three-argument CONCAT, joins only two values.
    separator, *values = expression.expressions
    if not values:
        return "''"
    if len(values) == 1:
        return self.sql(values[0])
    sep = self.sql(separator)
    result = self.func("CONCAT", values[0], values[1], separator)
    for value in values[2:]:
        result = f"CONCAT({result}, {self.sql(value)}, {sep})"
    return result


def _int(value: exp.Expr | None) -> int | None:
    """Return an integer literal's value, or None for anything else."""
    if isinstance(value, exp.Neg) and isinstance(value.this, exp.Literal):
        inner = _int(value.this)
        return -inner if inner is not None else None
    if isinstance(value, exp.Literal) and value.is_int:
        return int(value.name)
    return None


def _substr(args: list) -> exp.Expr:
    # Pinot's SUBSTR(s, start, end) is 0-based with an exclusive end, and an end
    # of -1 means the end of the string. Standard SUBSTRING(s, start, length) is
    # 1-based. Integer literals are converted; anything else keeps Pinot's call.
    start, end = _int(seq_get(args, 1)), _int(seq_get(args, 2))
    if len(args) in (2, 3) and start is not None and start >= 0:
        if len(args) == 2 or end == -1:
            return exp.Substring(this=args[0], start=exp.Literal.number(start + 1))
        if end is not None and end >= start:
            return exp.Substring(
                this=args[0],
                start=exp.Literal.number(start + 1),
                length=exp.Literal.number(end - start),
            )
    return exp.Anonymous(this="SUBSTR", expressions=args)


def _substring_sql(self: generator.Generator, expression: exp.Substring) -> str:
    # Pinot's SUBSTRING is the standard 1-based (start, length) form.
    return self.func(
        "SUBSTRING",
        expression.this,
        expression.args.get("start"),
        expression.args.get("length"),
    )


def _strpos(args: list) -> exp.Expr:
    # Pinot's STRPOS(s, sub) is 0-based and returns -1 when sub is absent;
    # the standard position is 1-based with 0 for absent, so Pinot's value is
    # the standard one minus 1. A third argument is an occurrence number, which
    # has no standard equivalent, so that call is kept as written.
    if len(args) == 2:
        return exp.Sub(
            this=exp.StrPosition(this=args[0], substr=args[1]),
            expression=exp.Literal.number(1),
        )
    return exp.Anonymous(this="STRPOS", expressions=args)


def _strpos_sql(self: generator.Generator, expression: exp.StrPosition) -> str:
    if expression.args.get("position") or expression.args.get("occurrence"):
        self.unsupported("Pinot's STRPOS takes no start position")
    return f"{self.func('STRPOS', expression.this, expression.args.get('substr'))} + 1"


def _sub_sql(self: generator.Generator, expression: exp.Sub) -> str:
    # STRPOS parsed from Pinot is StrPosition - 1; write it back as Pinot's
    # STRPOS rather than (STRPOS(...) + 1) - 1.
    position = expression.this
    if isinstance(position, exp.StrPosition) and _int(expression.expression) == 1:
        if not position.args.get("position") and not position.args.get("occurrence"):
            return self.func("STRPOS", position.this, position.args.get("substr"))
    return self.binary(expression, "-")


def _scale(value: exp.Expr, factor: float) -> exp.Expr:
    """Multiply a percentile by factor, folding it when it is a literal."""
    if value.is_number:
        scaled = round(float(value.name) * factor, 10)
        return exp.Literal.number(int(scaled) if scaled.is_integer() else scaled)
    return exp.Mul(this=value.copy(), expression=exp.Literal.number(factor))


def _approx_quantile(args: list) -> exp.Expr:
    # PERCENTILETDIGEST(x, 90): Pinot's percentiles are on a 0-100 scale;
    # sqlglot's ApproxQuantile, like Trino's APPROX_PERCENTILE, uses 0-1.
    if len(args) == 2:
        return exp.ApproxQuantile(this=seq_get(args, 0), quantile=_scale(args[1], 0.01))
    return exp.Anonymous(this="PERCENTILETDIGEST", expressions=args)


def _percentile(self: generator.Generator, expression: exp.ApproxQuantile) -> str:
    return self.func(
        "PERCENTILETDIGEST", expression.this, _scale(expression.args["quantile"], 100)
    )


class Pinot(Trino):
    """Apache Pinot's SQL, as accepted by its multi-stage (Calcite) engine.

    Pinot quotes identifiers with double quotes and strings with single quotes,
    like Trino, and accepts most of the SQL Trino's generator writes. This
    dialect starts from Trino and changes what Pinot spells differently, so that
    Pinot SQL round-trips unchanged and SQL from other dialects runs on Pinot.
    """

    # Pinot's function names are case-insensitive, and its documentation uses
    # camelCase (ToDateTime, ago). Keep names as the query wrote them.
    NORMALIZE_FUNCTIONS: bool | str = False

    class Tokenizer(Trino.Tokenizer):
        KEYWORDS = {
            **Trino.Tokenizer.KEYWORDS,
            "BIG_DECIMAL": TokenType.BIGDECIMAL,
            "BYTES": TokenType.VARBINARY,
            "LONG": TokenType.BIGINT,
            "STRING": TokenType.TEXT,
        }

    class Parser(Trino.Parser):
        FUNCTIONS = {
            **Trino.Parser.FUNCTIONS,
            "CONCAT": _concat,
            "STRPOS": _strpos,
            "SUBSTR": _substr,
            "DATEDIFF": _date_diff,
            "TIMESTAMPDIFF": _timestamp_diff,
            "JSON_EXTRACT_SCALAR": _json_extract_scalar,
            "NOW": lambda args: exp.CurrentTimestamp(),
            "DISTINCTCOUNTHLL": lambda args: (
                exp.ApproxDistinct(this=seq_get(args, 0))
                if len(args) == 1
                else exp.Anonymous(this="DISTINCTCOUNTHLL", expressions=args)
            ),
            "PERCENTILETDIGEST": _approx_quantile,
            "STARTSWITH": lambda args: exp.StartsWith(
                this=seq_get(args, 0), expression=seq_get(args, 1)
            ),
        }

    class Generator(Trino.Generator):
        TYPE_MAPPING = {
            **Trino.Generator.TYPE_MAPPING,
            exp.DataType.Type.BIGINT: "LONG",
            exp.DataType.Type.BIGDECIMAL: "BIG_DECIMAL",
            exp.DataType.Type.DECIMAL: "BIG_DECIMAL",
            exp.DataType.Type.CHAR: "STRING",
            exp.DataType.Type.NCHAR: "STRING",
            exp.DataType.Type.NVARCHAR: "STRING",
            exp.DataType.Type.TEXT: "STRING",
            exp.DataType.Type.VARCHAR: "STRING",
            exp.DataType.Type.BINARY: "BYTES",
            exp.DataType.Type.VARBINARY: "BYTES",
            exp.DataType.Type.TIMESTAMPTZ: "TIMESTAMP",
            exp.DataType.Type.TIMESTAMPLTZ: "TIMESTAMP",
        }

        TRANSFORMS = {
            **Trino.Generator.TRANSFORMS,
            exp.ApproxDistinct: lambda self, e: self.func("DISTINCTCOUNTHLL", e.this),
            exp.ApproxQuantile: _percentile,
            exp.Concat: _concat_sql,
            exp.ConcatWs: _concat_ws_sql,
            exp.CurrentTimestamp: lambda self, e: "NOW()",
            exp.DateDiff: lambda self, e: self.func(
                "DATEDIFF", exp.Literal.string(_unit_name(e.unit)), e.expression, e.this
            ),
            exp.TimestampDiff: lambda self, e: self.func(
                "TIMESTAMPDIFF", exp.var(_unit_name(e.unit)), e.expression, e.this
            ),
            exp.JSONExtractScalar: lambda self, e: self.func(
                "JSON_EXTRACT_SCALAR",
                e.this,
                e.expression,
                exp.Literal.string("STRING"),
            ),
            exp.StartsWith: lambda self, e: self.func(
                "STARTSWITH", e.this, e.expression
            ),
            exp.Substring: _substring_sql,
            exp.StrPosition: _strpos_sql,
            exp.Sub: _sub_sql,
            exp.DPipe: lambda self, e: self.binary(e, "||"),
            exp.Stddev: lambda self, e: self.func("STDDEV_SAMP", e.this),
            exp.StddevSamp: lambda self, e: self.func("STDDEV_SAMP", e.this),
            exp.StddevPop: lambda self, e: self.func("STDDEV_POP", e.this),
            exp.Variance: lambda self, e: self.func("VAR_SAMP", e.this),
            exp.VariancePop: lambda self, e: self.func("VAR_POP", e.this),
        }

        def datatype_sql(self, expression: exp.DataType) -> str:
            # Pinot has one TIMESTAMP type, stored as UTC milliseconds, so a
            # time-zone-aware timestamp maps to it.
            if expression.this in (
                exp.DataType.Type.TIMESTAMPTZ,
                exp.DataType.Type.TIMESTAMPLTZ,
            ):
                return "TIMESTAMP"
            # Pinot's types take no parameters: VARCHAR(10) is just STRING.
            if expression.this in (
                exp.DataType.Type.CHAR,
                exp.DataType.Type.NCHAR,
                exp.DataType.Type.NVARCHAR,
                exp.DataType.Type.TEXT,
                exp.DataType.Type.VARCHAR,
                exp.DataType.Type.DECIMAL,
                exp.DataType.Type.BIGDECIMAL,
            ):
                return self.TYPE_MAPPING[expression.this]
            return super().datatype_sql(expression)

        def offset_limit_modifiers(
            self, expression: exp.Expr, fetch: bool, limit: exp.Fetch | exp.Limit | None
        ) -> list[str]:
            # Trino writes OFFSET before LIMIT; Pinot's docs write LIMIT n OFFSET m.
            return generator.Generator.offset_limit_modifiers(
                self, expression, fetch, limit
            )
