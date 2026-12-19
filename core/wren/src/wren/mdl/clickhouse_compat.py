"""Translate dialect-neutral SQL constructs ClickHouse rejects or answers wrongly.

Queries are written in dialect-neutral SQL and the engine translates them to the
target dialect (``skills_content/usage/references/wren-sql.md``, rule 2). sqlglot's
ClickHouse generator passes a few constructs through verbatim that ClickHouse
either rejects or evaluates differently from the SQL meaning. :func:`translate` rewrites exactly those, on the AST, right before the
rewriter renders the final ClickHouse SQL.

Every rewrite targets a construct that fails on ClickHouse today, or (``LAG`` /
``LEAD``) runs but returns a different answer than the SQL means:

* ``LAG`` / ``LEAD`` -> ``lagInFrame`` / ``leadInFrame`` over the whole partition.
  As emitted, ClickHouse evaluates them over a frame ending at the current row and
  fills a missing neighbour with the type's default: ``LEAD`` returns ``0`` for
  every row and ``LAG`` returns ``0`` instead of ``NULL`` at the first. The
  explicit frame and ``toNullable`` restore the SQL meaning. A column whose
  model type ClickHouse cannot wrap in ``Nullable`` (``Array``, ``Map``, ...) gets
  the frame only, and the missing neighbour is that type's default.
* ``CUME_DIST()`` -> ``count(*) OVER (same window) / count(*) OVER (partition)``.
  An ordered window's default frame includes peers, which is CUME_DIST's numerator.
* ``EXTRACT(DOW FROM d)`` -> ``toDayOfWeek(d) % 7`` (Sunday = 0);
  ``EXTRACT(ISODOW FROM d)`` -> ``toDayOfWeek(d)`` (Monday = 1 .. Sunday = 7).
* ``CAST(NULL AS T)`` -> ``CAST(NULL AS Nullable(T))`` for nullable-eligible
  types (including ``JSON``, ``SimpleAggregateFunction``, ``Nothing``,
  ``Tuple`` and ``Point``), and ``LowCardinality(T)`` ->
  ``LowCardinality(Nullable(T))`` when ``T`` can be inside ``Nullable``.
  ``Variant``, ``Dynamic`` and ``Geometry`` hold ``NULL`` natively on the 26.x
  versions checked and reject ``Nullable(...)`` there, so they are left as
  written. ``Array``, ``Map``, ``Nested``, ``AggregateFunction`` and the
  array-based Geo types cannot hold ``NULL`` at all; they are left as written
  too, so ClickHouse still rejects the cast (``CANNOT_CONVERT_TYPE``) instead of
  a non-null default being substituted.
* A correlated ``EXISTS`` over one table, correlated only by equalities, becomes a
  NULL-safe ``IN``. Any other shape is left as written.
* ``SUM(c) AS c ... HAVING SUM(c) > 0``: ClickHouse resolves the alias ``c``
  inside the aggregate and fails with ILLEGAL_AGGREGATION. A bare column inside an
  aggregate that an *aggregate* output alias shadows is qualified with its table,
  which an alias never is. Shadowing by a non-aggregate alias already runs on
  ClickHouse and is left alone.
"""

from __future__ import annotations

from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify_columns import qualify_columns
from sqlglot.schema import Schema

_DOW_UNITS = frozenset({"DOW", "DAYOFWEEK", "ISODOW"})

# Types ``toNullable`` rejects (ILLEGAL_TYPE_OF_ARGUMENT) on every ClickHouse version
# checked: 24.3 (WrenAI's connector tests), 25.3 and 26.10. Dropping ``toNullable``
# for a type that some version accepts would return a default instead of NULL
# there, so Geometry stays out (24.3 and 25.3 accept it), as do Tuple and Point
# (26.10 accepts them). JSON, LowCardinality and SimpleAggregateFunction are accepted.
_NOT_NULLABLE = frozenset(
    {
        exp.DataType.Type.ARRAY,
        exp.DataType.Type.MAP,
        exp.DataType.Type.NESTED,
        exp.DataType.Type.AGGREGATEFUNCTION,
        exp.DataType.Type.VARIANT,
        exp.DataType.Type.DYNAMIC,
        exp.DataType.Type.RING,
        exp.DataType.Type.LINESTRING,
        exp.DataType.Type.MULTILINESTRING,
        exp.DataType.Type.POLYGON,
        exp.DataType.Type.MULTIPOLYGON,
    }
)

# Whether ClickHouse accepts ``CAST(NULL AS Nullable(T))`` (``rej`` means
# ``ILLEGAL_TYPE_OF_ARGUMENT``, Code 43) across the supported version matrix
# (24.3 connector tests, 25.3, 26.4, 26.10):
#
#   Type                      24.3    25.3    26.4 (default)   26.10
#   -----------------------   -----   -----   --------------   -----
#   _NOT_NULLABLE (Array,     rej     rej     rej              rej
#     Map, Nested, AggFn,
#     Variant, Dynamic, Geo)
#   Tuple (STRUCT)            rej     rej     rej*             ok
#   Point                     rej     rej     rej*             ok
#   Geometry                  ok      ok      rej              rej
#   JSON                      rej+    ok      ok               ok
#   SimpleAggFn / Nothing     ok      ok      ok               ok
#
# * On 26.4, Tuple and Point require ``allow_experimental_nullable_tuple_type = 1``.
# + From the v24.3 source (JSON is the experimental ``Object`` type there, which
#   cannot be inside ``Nullable``), not from a server run. A bare ``Object`` has
#   no NULL either, so wrapping is not worse.
# Note: ``LowCardinality(T)`` is omitted from the table above because ClickHouse
# rejects ``Nullable(LowCardinality(T))``; ``_null_cast`` emits the inner form
# ``LowCardinality(Nullable(T))`` instead when ``T`` allows it.
#
# ``translate()`` has no server version metadata, so each type gets the form that
# fails on the fewest versions. Tuple and Point keep ``Nullable(...)``: the bare
# ``CAST(NULL AS Tuple/Point)`` raises ``CANNOT_CONVERT_TYPE`` (Code 70) on every
# version, and the wrapped form runs on 26.10. Geometry is left bare: on 26.4 and
# 26.10 it holds NULL natively, and ``Nullable(Geometry)`` is rejected. For the
# ``_NOT_NULLABLE`` types that cannot hold NULL at all, ClickHouse raises Code 70
# either way; we leave the cast as written rather than silently changing NULL to
# a default.
_CANNOT_BE_INSIDE_NULLABLE = _NOT_NULLABLE | frozenset({exp.DataType.Type.GEOMETRY})

_VALUE_TAG = "wren_window_value"

# The only parts of an EXISTS subquery the IN rewrite carries over. Anything else
# (aggregates aside) changes which rows exist: HAVING, QUALIFY, OFFSET, WITH,
# ClickHouse's PREWHERE, ... A subquery using one is left as written.
_EXISTS_KEEPS = frozenset({"expressions", "from_", "where", "distinct"})


def type_window_values(ast: exp.Expression, schema: Schema) -> None:
    """Type each ``LAG`` / ``LEAD`` value of the user's *ast* against *schema*.

    Call it before model CTEs are injected: column types resolve through the
    model schema here, and are lost once a reference points at a generated CTE.
    ``translate`` reads the type to keep ``toNullable`` off a value ClickHouse
    can't make nullable. A value that doesn't type (an unknown column) stays
    untyped, as does every value when a referenced column's type string doesn't
    parse; an untyped value keeps ``toNullable``.
    """
    fns = list(ast.find_all(exp.Lag, exp.Lead))
    if not fns:
        return
    # Paired by tag, not position: qualify_columns expands alias and positional
    # references (``QUALIFY v ...``, ``GROUP BY 1``), which copies LAG nodes.
    # The tag sits on the LAG itself because qualify_columns may replace its
    # value (``JOIN ... USING (id)`` turns ``id`` into a COALESCE).
    for i, fn in enumerate(fns):
        fn.meta[_VALUE_TAG] = i
    try:
        typed = _annotate(ast.copy(), schema)
        types = {
            t.meta[_VALUE_TAG]: t.this.type for t in typed.find_all(exp.Lag, exp.Lead)
        }
    except Exception:
        # Typing is best-effort, and sqlglot raises more than SqlglotError here
        # (the literal ``1.e`` raises ValueError or decimal.InvalidOperation). Any failure
        # leaves every value untyped, so the query renders as it does without it.
        return
    finally:
        for fn in fns:
            del fn.meta[_VALUE_TAG]
    for i, type_ in types.items():
        fns[i].this.type = type_


class _Unmodeled(Exception):
    """A ClickHouse construct whose types the LAG / LEAD typing doesn't follow."""


def _annotate(ast: exp.Expression, schema: Schema) -> exp.Expression:
    """Qualify and type *ast*, following ClickHouse's ``ARRAY JOIN``.

    sqlglot doesn't model ``ARRAY JOIN``: in its SELECT, ``ARRAY JOIN tags`` makes
    ``tags`` one element per row, and ``ARRAY JOIN grid AS cell`` makes ``cell``
    one, but sqlglot keeps ``tags`` an array and doesn't type ``cell``. So each
    such reference is cast to the element type before typing; aliases,
    expressions and derived tables built on it then type correctly. SELECTs are
    handled innermost first, since one may ARRAY JOIN a column an inner one
    already unwrapped. An ``ARRAY JOIN`` this can't follow (over a Map, or over
    something not typed as an Array) raises ``_Unmodeled``, so the whole query
    stays untyped and keeps ``toNullable``.
    """
    qualified = qualify_columns(
        ast, schema=schema, dialect="clickhouse", allow_partial_qualification=True
    )
    selects = [s for s in qualified.find_all(exp.Select) if _array_joins(s)]
    for select in sorted(selects, key=_depth, reverse=True):
        _retype(qualified, schema)
        for join in _array_joins(select):
            for item in (join.this, *join.expressions):
                _unwrap(select, join, item)
    return _retype(qualified, schema)


def _array_joins(select: exp.Select) -> list[exp.Join]:
    return [j for j in select.args.get("joins") or [] if j.args.get("kind") == "ARRAY"]


def _depth(node: exp.Expression) -> int:
    depth = 0
    while node.parent is not None:
        node, depth = node.parent, depth + 1
    return depth


def _retype(ast: exp.Expression, schema: Schema) -> exp.Expression:
    for node in ast.walk():
        node.type = None
    return annotate_types(ast, schema=schema, dialect="clickhouse")


def _unwrap(select: exp.Select, join: exp.Join, item: exp.Expression) -> None:
    """Cast what *item* of *join* names in *select* to the array's element type."""
    if isinstance(item, exp.Alias):
        array, name = item.this.type, ("", item.alias)
    elif isinstance(item, exp.Column):
        array, name = item.type, (item.table, item.name)
    else:
        raise _Unmodeled
    if array is None or array.this != exp.DataType.Type.ARRAY or not array.expressions:
        raise _Unmodeled
    element = array.expressions[0]
    for column in list(select.find_all(exp.Column)):
        if (
            column.find_ancestor(exp.Select) is select
            and column.find_ancestor(exp.Join) is not join
            and (column.table, column.name) == name
        ):
            column.replace(exp.Cast(this=column.copy(), to=element.copy()))


def translate(ast: exp.Expression) -> exp.Expression:
    """Rewrite *ast* in place for ClickHouse and return it."""
    _lag_lead(ast)
    _cume_dist(ast)
    _extract_dow(ast)
    _null_cast(ast)
    _correlated_exists(ast)
    _aggregate_alias_shadowing(ast)
    return ast


def _whole_partition() -> exp.WindowSpec:
    """``ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING``."""
    return exp.WindowSpec(
        kind="ROWS",
        start="UNBOUNDED",
        start_side="PRECEDING",
        end="UNBOUNDED",
        end_side="FOLLOWING",
    )


def _lag_lead(ast: exp.Expression) -> None:
    """``LAG`` / ``LEAD`` -> ``lagInFrame`` / ``leadInFrame`` over the partition."""
    for window in list(ast.find_all(exp.Window)):
        fn = window.this
        if not isinstance(fn, exp.Lag | exp.Lead):
            continue
        resolved = _named_window(window)
        if resolved is None:
            continue
        partition, order = resolved
        name = "lagInFrame" if isinstance(fn, exp.Lag) else "leadInFrame"
        value = fn.this.copy()
        # ``type`` comes from ``type_window_values``; unset means unknown.
        if fn.this.type is None or fn.this.type.this not in _NOT_NULLABLE:
            value = exp.Anonymous(this="toNullable", expressions=[value])
        args: list[exp.Expression] = [value]
        offset, default = fn.args.get("offset"), fn.args.get("default")
        if offset is not None or default is not None:
            args.append(offset.copy() if offset is not None else exp.Literal.number(1))
        if default is not None:
            args.append(default.copy())
        window.set("this", exp.Anonymous(this=name, expressions=args))
        # Inline a named window: the frame is replaced, so ``OVER w`` cannot stay.
        window.set("alias", None)
        window.set("partition_by", [p.copy() for p in partition])
        window.set("order", order.copy() if order is not None else None)
        window.set("spec", _whole_partition())


def _named_window(
    window: exp.Window,
) -> tuple[list[exp.Expression], exp.Order | None] | None:
    """Effective ``PARTITION BY`` and ``ORDER BY`` of *window*, or None.

    ``OVER w`` and ``OVER (w ORDER BY ...)`` keep the clauses in the owning SELECT's
    ``WINDOW w AS (...)``, which may itself extend another named window. A window
    names its base in ``alias``. None when a name does not resolve, so the caller
    leaves the query as written.
    """
    partition = list(window.args.get("partition_by") or [])
    order = window.args.get("order")
    base = window.args.get("alias")
    if base is None:
        return partition, order
    select = window.find_ancestor(exp.Select)
    definitions = {
        w.this.name: w
        for w in (select.args.get("windows") or [] if select else [])
        if isinstance(w.this, exp.Identifier)
    }
    seen: set[str] = set()
    while base is not None:
        definition = definitions.get(base.name)
        if definition is None or base.name in seen:
            return None
        seen.add(base.name)
        partition = partition or list(definition.args.get("partition_by") or [])
        order = order if order is not None else definition.args.get("order")
        base = definition.args.get("alias")
    return partition, order


def _cume_dist(ast: exp.Expression) -> None:
    """``CUME_DIST()`` -> rows up to and including peers / rows in the partition."""
    for window in list(ast.find_all(exp.Window)):
        if not isinstance(window.this, exp.CumeDist):
            continue
        resolved = _named_window(window)
        if resolved is None:
            continue
        partition, order = resolved
        upto = exp.Window(
            this=exp.Count(this=exp.Star()),
            partition_by=[p.copy() for p in partition],
            order=order.copy() if order is not None else None,
        )
        total = exp.Window(
            this=exp.Count(this=exp.Star()),
            partition_by=[p.copy() for p in partition],
        )
        window.replace(exp.Paren(this=exp.Div(this=upto, expression=total)))


def _extract_dow(ast: exp.Expression) -> None:
    """``EXTRACT(DOW | DAYOFWEEK | ISODOW FROM d)`` -> ``toDayOfWeek``."""
    for node in list(ast.find_all(exp.Extract)):
        unit = node.this.name.upper() if isinstance(node.this, exp.Var) else ""
        if unit not in _DOW_UNITS:
            continue
        day = exp.Anonymous(this="toDayOfWeek", expressions=[node.expression.copy()])
        if unit == "ISODOW":
            node.replace(day)
        else:
            seven = exp.Literal.number(7)
            node.replace(exp.Paren(this=exp.Mod(this=day, expression=seven)))


def _null_cast(ast: exp.Expression) -> None:
    """``CAST(NULL AS T)`` -> ``CAST(NULL AS Nullable(T))`` when ``T`` allows it."""
    for cast in list(ast.find_all(exp.Cast)):
        to = cast.args.get("to")
        if not isinstance(cast.this, exp.Null) or not isinstance(to, exp.DataType):
            continue
        # sqlglot's ClickHouse dialect carries Nullable(T) as T with nullable=True.
        if to.args.get("nullable"):
            continue
        nullable = to.copy()
        # ClickHouse only accepts the nullable inside: LowCardinality(Nullable(T)).
        if to.this == exp.DataType.Type.LOWCARDINALITY:
            if not nullable.expressions or not isinstance(
                nullable.expressions[0], exp.DataType
            ):
                continue
            target = nullable.expressions[0]
        else:
            target = nullable
        if target.args.get("nullable") or target.this in _CANNOT_BE_INSIDE_NULLABLE:
            continue
        target.set("nullable", True)
        cast.set("to", nullable)


def _single_table(select: exp.Select) -> exp.Table | None:
    """The only table *select* reads, or None for a join or a derived table."""
    from_ = select.args.get("from_")
    if from_ is None or select.args.get("joins"):
        return None
    return from_.this if isinstance(from_.this, exp.Table) else None


def _correlation(
    cond: exp.Expression, inner: str
) -> tuple[exp.Column, exp.Column] | None:
    """``(outer, inner)`` columns of an ``inner.k = outer.k`` equality, else None."""
    if not isinstance(cond, exp.EQ):
        return None
    left, right = cond.this, cond.expression
    if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
        return None
    if left.table == inner and right.table and right.table != inner:
        return right, left
    if right.table == inner and left.table and left.table != inner:
        return left, right
    return None


def _not_null(column: exp.Column) -> exp.Expression:
    """``NOT column IS NULL``."""
    return exp.Not(this=exp.Is(this=column.copy(), expression=exp.Null()))


def _row_preserving(sub: exp.Select) -> bool:
    """Whether *sub* has a row for exactly the rows its WHERE keeps.

    An aggregate without GROUP BY always yields one row, so ``EXISTS (SELECT
    COUNT(*) ...)`` is always true; any clause outside ``_EXISTS_KEEPS`` would be
    dropped by the rewrite.
    """
    if any(value for key, value in sub.args.items() if key not in _EXISTS_KEEPS):
        return False
    return not any(e.find(exp.AggFunc) for e in sub.expressions)


def _correlated_exists(ast: exp.Expression) -> None:
    """A correlated ``EXISTS`` -> a NULL-safe ``IN``, for the shapes it can prove."""
    for node in list(ast.find_all(exp.Exists)):
        sub = node.this
        if not isinstance(sub, exp.Select) or not _row_preserving(sub):
            continue
        table = _single_table(sub)
        where = sub.args.get("where")
        if table is None or where is None:
            continue
        inner = table.alias_or_name
        conds = (
            list(where.this.flatten())
            if isinstance(where.this, exp.And)
            else [where.this]
        )
        keys: list[tuple[exp.Column, exp.Column]] = []
        local: list[exp.Expression] = []
        understood = True
        for cond in conds:
            pair = _correlation(cond, inner)
            if pair is not None:
                keys.append(pair)
            elif all(c.table == inner for c in cond.find_all(exp.Column)):
                local.append(cond)
            else:
                understood = False
                break
        if not understood or not keys:
            continue
        outer = [o for o, _ in keys]
        inner_cols = [i.copy() for _, i in keys]
        filters = [c.copy() for c in local] + [_not_null(c) for c in inner_cols]
        subquery = exp.select(*inner_cols).from_(table.copy()).where(exp.and_(*filters))
        lhs: exp.Expression = (
            outer[0].copy()
            if len(outer) == 1
            else exp.Tuple(expressions=[o.copy() for o in outer])
        )
        present = exp.and_(
            *[_not_null(o) for o in outer],
            exp.In(this=lhs, query=exp.Subquery(this=subquery)),
        )
        # ``NOT EXISTS`` is the parent's NOT around this node, so it becomes
        # NOT (keys IS NOT NULL AND keys IN (...)): a NULL key stays unmatched.
        node.replace(exp.Paren(this=present))


def _aggregate_alias_shadowing(ast: exp.Expression) -> None:
    """Qualify a column inside an aggregate that an aggregate output alias shadows."""
    for select in list(ast.find_all(exp.Select)):
        table = _single_table(select)
        if table is None:
            continue
        aliases = {
            e.alias
            for e in select.expressions
            if isinstance(e, exp.Alias) and e.this.find(exp.AggFunc) is not None
        }
        if not aliases:
            continue
        qualifier = exp.to_identifier(table.alias_or_name)
        for agg in list(select.find_all(exp.AggFunc)):
            if agg.find_ancestor(exp.Select) is not select:
                continue
            for column in agg.find_all(exp.Column):
                if (
                    column.find_ancestor(exp.Select) is select
                    and not column.table
                    and column.name in aliases
                ):
                    column.set("table", qualifier.copy())
