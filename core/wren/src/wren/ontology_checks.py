"""Static checks for a restricted scalar metric query over a single fact grain."""

from __future__ import annotations

import sqlglot
from sqlglot import exp

from wren.ontology_predicates import Predicate, simplify_predicates
from wren.ontology_semantics import _edges


def _parts(node, operator):
    node = node.unnest()
    if isinstance(node, operator):
        yield from _parts(node.left, operator)
        yield from _parts(node.right, operator)
    else:
        yield node


def _group_key(sub):
    query = sub.this
    group = query.args.get("group")
    if (
        not isinstance(query, exp.Select)
        or not group
        or len(group.expressions) != 1
        or query.args.get("joins")
    ):
        raise ValueError(
            "Grain: aggregate a single child table grouped only by its foreign key"
        )
    if not query.args.get("from_"):
        raise ValueError("Grain: missing child table")
    table = query.args["from_"].this
    key = group.expressions[0]
    if (
        not isinstance(table, exp.Table)
        or not isinstance(key, exp.Column)
        or not any(
            isinstance(item, exp.Column) and item.name == key.name
            for item in query.expressions
        )
    ):
        raise ValueError(
            "Grain: project and group by the child key without renaming it"
        )
    if any(
        query.args.get(k) for k in ("where", "having", "limit", "offset", "qualify")
    ):
        raise ValueError("Predicate: do not filter or limit the child aggregation")
    outputs = set()
    for item in query.expressions:
        if not item.alias_or_name or item.alias_or_name in outputs:
            raise ValueError("Grain: give each grouped output a unique alias")
        outputs.add(item.alias_or_name)
        for col in item.find_all(exp.Column):
            if col.name != key.name and not col.find_ancestor(exp.AggFunc):
                raise ValueError(
                    "Grain: aggregate all non-key columns in the grouped child"
                )
    outer = sub.parent.parent
    for col in outer.find_all(exp.Column):
        if (
            col.find_ancestor(exp.Select) is outer
            and col.table == sub.alias_or_name
            and col.name not in outputs
        ):
            raise ValueError(
                f"Unknown grouped output {col.table}.{col.name}. Use one of {sorted(outputs)}"
            )
    return table.name, key.name


def _ref(node, tables):
    if not isinstance(node, exp.Column):
        raise ValueError(f"Use a direct column, got {node.sql()}")
    table = tables.get(node.table)
    if not node.table and len(tables) == 1:
        table = next(iter(tables.values()))
    if not table:
        raise ValueError(f"Qualify {node.sql()} with its model alias")
    return f"{table}.{node.name}"


def _comparison(node, tables):
    """Canonicalize inequalities with a column on the left."""
    if not isinstance(node, (exp.LT, exp.LTE, exp.GT, exp.GTE, exp.EQ, exp.NEQ)):
        raise ValueError(f"Predicate: unsupported condition {node.sql()}")
    left, right = node.left, node.right
    op = type(node)
    if not isinstance(left, exp.Column):
        left, right = right, left
        op = {
            exp.LT: exp.GT,
            exp.GT: exp.LT,
            exp.LTE: exp.GTE,
            exp.GTE: exp.LTE,
            exp.EQ: exp.EQ,
            exp.NEQ: exp.NEQ,
        }[op]
    return _ref(left, tables), op, right


def _is_null(node):
    return isinstance(node, exp.Is) and isinstance(node.expression, exp.Null)


def _validity(node, tables, event, model):
    """Recognize an inclusive start and a nullable exclusive end on the fact date."""
    start, end = f"{model}.valid_from", f"{model}.valid_until"
    parts = list(_parts(node, exp.Or))
    if len(parts) == 2:
        for null, cond in (parts, parts[::-1]):
            if _is_null(null) and _ref(null.this, tables) == end:
                a, op, b = _comparison(cond, tables)
                if (a, op, _ref(b, tables)) in (
                    (event, exp.LT, end),
                    (end, exp.GT, event),
                ):
                    return "end"
    if isinstance(node, (exp.LTE, exp.GTE)):
        a, op, b = _comparison(node, tables)
        if isinstance(b, exp.Column) and (a, op, _ref(b, tables)) in (
            (event, exp.GTE, start),
            (start, exp.LTE, event),
        ):
            return "start"
    return None


def _joins(tree, tables, source, event, temporal, planned):
    expected = {(step["left"], step["right"]): step["kind"] for step in planned}
    primary = {m["name"]: m.get("primaryKey") for m in source["models"]}
    edges = _edges(source)
    for join in tree.args.get("joins", []):
        target = join.this
        grouped = None
        if isinstance(target, exp.Subquery):
            model, grouped = _group_key(target)
        elif isinstance(target, exp.Table):
            model = target.name
        else:
            raise ValueError("Grain: expected a physical model or preaggregated child")
        alias = target.alias_or_name
        if (
            not alias
            or alias in tables
            or not join.args.get("on")
            or join.side in {"RIGHT", "FULL"}
        ):
            raise ValueError(
                "Grain: use a distinct alias and explicit INNER or LEFT JOIN ON"
            )
        tables[alias] = model
        interval = set()
        linked = False
        for term in _parts(join.args["on"], exp.And):
            if model in temporal:
                bound = _validity(term, tables, event, model)
                if bound:
                    interval.add(bound)
                    continue
            if not isinstance(term, exp.EQ) or not all(
                isinstance(c, exp.Column) for c in (term.left, term.right)
            ):
                raise ValueError("Predicate: join on keys and validity bounds only")
            a, b = term.left, term.right
            if b.table == alias:
                a, b = b, a
            if a.table != alias or b.table == alias or b.table not in tables:
                raise ValueError("Grain: each join must connect to an existing model")
            edge = frozenset(((model, a.name), (tables[b.table], b.name)))
            if model in temporal:
                if a.name != b.name and edge not in edges:
                    raise ValueError("Grain: missing assignment key")
            elif grouped:
                if a.name != grouped or edge not in edges:
                    raise ValueError(
                        "Grain: join grouped child on its declared foreign key"
                    )
            elif primary.get(model) != a.name or edge not in edges:
                raise ValueError(
                    f"Grain: unsafe join to {model}. Preaggregate children by foreign key before joining"
                )
            pair = (f"{tables[b.table]}.{b.name}", f"{model}.{a.name}")
            kind = (
                "assignment"
                if model in temporal
                else "preaggregate"
                if grouped
                else "parent"
            )
            if pair in expected:
                if expected.pop(pair) != kind or (
                    kind == "preaggregate" and join.side != "LEFT"
                ):
                    raise ValueError(f"Grain: incorrect join strategy for {model}")
            linked = True
        if not linked:
            raise ValueError("Grain: missing join key")
        if model in temporal and interval != {"start", "end"}:
            raise ValueError(
                "Temporal: join on valid_from <= event and (valid_until IS NULL OR event < valid_until)"
            )
    if expected:
        raise ValueError(f"Grain: missing planned join keys {sorted(expected)}")


_OPS = {
    exp.EQ: "=",
    exp.NEQ: "!=",
    exp.LT: "<",
    exp.LTE: "<=",
    exp.GT: ">",
    exp.GTE: ">=",
}


def _predicate(node, tables, scope):
    node = node.unnest()
    negated = isinstance(node, exp.Not)
    inner = node.this.unnest() if negated else node
    if _is_null(inner):
        return Predicate(
            field=_ref(inner.this, tables),
            scope=scope,
            op="is_not_null" if negated else "is_null",
        )
    field, op, right = _comparison(node, tables)
    if (
        isinstance(right, exp.Neg)
        and isinstance(right.this, exp.Literal)
        and right.this.is_number
    ):
        value = -right.this.to_py()
    elif isinstance(right, (exp.Literal, exp.Boolean)):
        value = right.to_py()
    else:
        raise ValueError(
            "Predicate: require a literal. Keep column relationships in JOIN ON"
        )
    return Predicate(field=field, op=_OPS[op], value=value, scope=scope)


def _indicators(tree, tables):
    """Require all indicator terms to be ANDed inside one aggregate."""
    aggregate = None
    for node in tree.expressions[0].walk():
        if not isinstance(node, (exp.Predicate, exp.And, exp.Or, exp.Not)):
            continue
        cast = node.find_ancestor(exp.Cast)
        parent = cast.parent if cast else None
        while isinstance(parent, exp.Paren):
            parent = parent.parent
        if not (cast and cast.to.is_type("int") and isinstance(parent, exp.Sum)):
            raise ValueError(
                "Predicate: use SUM((condition)::int) for aggregate indicators"
            )
        if aggregate is not None:
            if aggregate is not parent:
                raise ValueError("Predicate: combine indicators in one SUM with AND")
            continue
        aggregate = parent
        for term in _parts(cast.this, exp.And):
            yield _predicate(term, tables, "indicator")


def check_sql(sql, measure, source, *, numerator_for=(), planned=()):
    """Reject unsupported shapes instead of assuming they preserve the contract."""
    tree = sqlglot.parse_one(sql, read="postgres")
    if not isinstance(tree, exp.Select) or not tree.args.get("from_"):
        raise ValueError("Grain: expected SELECT over fact model")
    fact = tree.args["from_"].this
    if not isinstance(fact, exp.Table) or fact.name != measure.grain:
        raise ValueError(
            f"Grain: start FROM {measure.grain} and aggregate at that grain"
        )
    if any(
        tree.args.get(k)
        for k in ("group", "having", "limit", "offset", "qualify", "with_")
    ) or tree.find(exp.Window, exp.Filter, exp.Distinct):
        raise ValueError(
            "Grain: no outer grouping, pagination, DISTINCT, windows or filtered aggregates"
        )
    if not any(a.find_ancestor(exp.Select) is tree for a in tree.find_all(exp.AggFunc)):
        raise ValueError("Grain: expected a scalar aggregate")
    for column in tree.expressions[0].find_all(exp.Column):
        if column.find_ancestor(exp.Select) is tree and not column.find_ancestor(
            exp.AggFunc
        ):
            raise ValueError(
                "Grain: aggregate every projected column. Subtract grouped child totals inside the parent SUM"
            )
    for nested in tree.find_all(exp.Select):
        if nested is not tree and not (
            isinstance(nested.parent, exp.Subquery)
            and isinstance(nested.parent.parent, exp.Join)
        ):
            raise ValueError(
                "Grain: use grouped child joins instead of scalar subqueries"
            )
    for param in tree.find_all(exp.Placeholder):
        if (
            not param.find_ancestor(exp.Where)
            or param.find_ancestor(exp.Select) is not tree
        ):
            raise ValueError("Predicate: bind all parameters in the outer WHERE")
    if tree.find(exp.Case, exp.If):
        raise ValueError(
            "Predicate: no conditional measures. Use NULLIF for zero denominators"
        )
    event = measure.event_time
    temporal = {
        f.rsplit(".", 1)[0]
        for f in measure.required_fields
        if f.endswith(".valid_from")
    }
    tables = {fact.alias_or_name: fact.name}
    _joins(tree, tables, source, event, temporal, planned)
    if not temporal <= set(tables.values()):
        raise ValueError("Temporal: missing assignment join")
    _validate_ratio(tree, measure, tables)
    for ratio in numerator_for:
        aggregates = list(tree.expressions[0].find_all(exp.AggFunc))
        if len(aggregates) != 1 or tree.expressions[0].find(exp.Div):
            raise ValueError("Return a standalone base aggregate, not a ratio")
        aggregate = aggregates[0]
        if ratio.numerator == "sum":
            if not _ratio_operand(aggregate, "sum", ratio.numerator_field, tables):
                raise ValueError(
                    f"Sum exactly {ratio.numerator_field} for this numerator"
                )
        elif not (
            isinstance(aggregate, exp.Count)
            or _ratio_operand(aggregate, "indicator", None, tables)
        ):
            raise ValueError("Use a standalone conditional count for the numerator")
    dates = set()
    filters = list(_indicators(tree, tables))
    guard = False
    if not tree.args.get("where"):
        raise ValueError("Predicate: missing WHERE")
    for term in _parts(tree.args["where"].this, exp.And):
        if isinstance(term, exp.Or):
            pair = list(_parts(term, exp.Or))
            if len(pair) == 2:
                if _is_null(pair[1]):
                    pair.reverse()
                null, cond = pair
                if (
                    _is_null(null)
                    and isinstance(null.this, exp.Placeholder)
                    and null.this.name == "entity"
                ):
                    _, op, right = _comparison(cond, tables)
                    if (
                        op is exp.EQ
                        and isinstance(right, exp.Placeholder)
                        and right.name == "entity"
                    ):
                        guard = True
                        continue
            raise ValueError("Predicate: only the optional entity filter may use OR")
        if term.find(exp.Placeholder):
            field, op, right = _comparison(term, tables)
            if not isinstance(right, exp.Placeholder):
                raise ValueError("Predicate: invalid placeholder")
            if field != event or (op, right.name) not in (
                (exp.GTE, "start"),
                (exp.LT, "end"),
            ):
                raise ValueError(
                    f"Temporal: bind both date bounds only to {event}, inclusive start and exclusive end"
                )
            dates.add(right.name)
        else:
            filters.append(_predicate(term, tables, "where"))
    if dates != {"start", "end"}:
        raise ValueError(f"Temporal: missing date range on {event}")
    expected = {p.signature() for p in simplify_predicates(measure.filters)}
    actual = {p.signature() for p in simplify_predicates(filters)}
    if measure.average_field:
        aggregates = list(tree.expressions[0].find_all(exp.AggFunc))
        if len(aggregates) != 1 or not isinstance(aggregates[0], exp.Avg):
            raise ValueError("Average requires one AVG aggregate")
        operand = aggregates[0].this.unnest()
        while isinstance(operand, exp.Cast):
            operand = operand.this.unnest()
        if _ref(operand, tables) != measure.average_field:
            raise ValueError(f"Average must use {measure.average_field}")
        actual.discard(
            Predicate(
                field=measure.average_field, scope="where", op="is_not_null"
            ).signature()
        )
    if measure.ratio and measure.ratio.denominator == "count_non_null":
        field = measure.ratio.denominator_field
        if any(
            p.scope == "indicator"
            and p.field == field
            and p.op not in ("is_null", "is_not_null")
            for p in measure.filters
        ):
            for scope in ("indicator", "where"):
                actual.discard(
                    Predicate(scope=scope, field=field, op="is_not_null").signature()
                )
    if not guard or actual != expected:
        raise ValueError(
            f"Predicate: require optional entity guard and exactly these conditions: {measure.filters}"
        )


def _ratio_operand(node, kind, field, tables):
    node = node.unnest()
    while isinstance(node, exp.Cast):
        node = node.this.unnest()
    if kind == "indicator":
        return (
            isinstance(node, exp.Sum)
            and isinstance(node.this.unnest(), exp.Cast)
            and bool(node.find(exp.Predicate))
        )
    if kind == "count_all":
        return isinstance(node, exp.Count) and (
            isinstance(node.this, exp.Star) or node.this == exp.Literal.number(1)
        )
    expected = exp.Sum if kind == "sum" else exp.Count
    return (
        isinstance(node, expected)
        and isinstance(node.this, exp.Column)
        and _ref(node.this, tables) == field
    )


def _validate_ratio(tree, measure, tables):
    binding = measure.ratio
    if not binding:
        if measure.unit.lower().strip() in {"%", "percent", "percentage", "ratio"}:
            raise ValueError("Ratio: missing numerator and denominator binding")
        return
    if len(list(tree.expressions[0].find_all(exp.AggFunc))) != 2:
        raise ValueError("Ratio: expected exactly two aggregate operands")
    divisions = list(tree.expressions[0].find_all(exp.Div))
    if len(divisions) != 1:
        raise ValueError("Ratio: require a single division")
    div = divisions[0]
    numerator = div.left.unnest()
    if measure.unit.strip().lower() in {"%", "percent", "percentage"}:
        if not isinstance(numerator, exp.Mul) or not any(
            isinstance(x, exp.Literal) and x.is_number and x.to_py() == 100
            for x in (numerator.left, numerator.right)
        ):
            raise ValueError(
                "Ratio: use 100.0 * numerator / NULLIF(denominator, 0) for percentages"
            )
    if isinstance(numerator, exp.Mul):
        if isinstance(numerator.left, exp.Literal) and numerator.left.is_number:
            numerator = numerator.right
        elif isinstance(numerator.right, exp.Literal) and numerator.right.is_number:
            numerator = numerator.left
    denominator = div.right.unnest()
    if not isinstance(
        denominator, exp.Nullif
    ) or denominator.expression != exp.Literal.number(0):
        raise ValueError("Ratio: protect denominator with NULLIF(aggregate, 0)")
    if not _ratio_operand(
        numerator, binding.numerator, binding.numerator_field, tables
    ):
        raise ValueError(
            f"Ratio: incorrect numerator, expected {binding.numerator} {binding.numerator_field}"
        )
    if not _ratio_operand(
        denominator.this, binding.denominator, binding.denominator_field, tables
    ):
        raise ValueError(
            f"Ratio: incorrect denominator, expected {binding.denominator} {binding.denominator_field}"
        )
