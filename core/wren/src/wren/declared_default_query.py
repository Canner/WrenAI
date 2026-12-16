"""Fail-closed AST checks for project-declared time and set constraints.

No question parsing, expected answers, SQL rewriting or data access. These checks
prove specific declared forms; they do not establish arbitrary SQL equivalence.
"""

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from wren.declared_default_check import _unparen


def _ancestors(statement, scope):
    pending = [(scope, [])]
    while pending:
        current, path = pending.pop()
        if current in path:
            continue
        path = [*path, current]
        yield current, path
        pending += [
            (p, path) for p in statement._parents.get(id(current.expression), [])
        ]


def _converted(st, node, rule, refs, visiting=frozenset()):
    if not (st.taint(node) & refs):
        return True
    node = _unparen(node)
    if isinstance(node, exp.AtTimeZone):
        inner = _unparen(node.this)
        return (
            isinstance(node.args.get("zone"), exp.Literal)
            and node.args["zone"].this == rule.timezone
            and isinstance(inner, exp.AtTimeZone)
            and isinstance(inner.args.get("zone"), exp.Literal)
            and inner.args["zone"].this == rule.source_timezone
        )
    if isinstance(node, exp.Column):
        scope = st._scope_for(node)
        while scope is not None and node.table not in scope.sources:
            scope = scope.parent
        source = scope.sources.get(node.table) if scope else None
        if not isinstance(source, Scope):
            return False
        key = (id(source.expression), node.name)
        names = list(source.expression.named_selects)
        if key in visiting or node.name not in names:
            return False
        origins = st._nth(source, names.index(node.name))
        return bool(origins) and all(
            _converted(st, value.unalias(), rule, refs, visiting | {key})
            for value, _owner in origins
        )
    return all(
        _converted(st, child, rule, refs, visiting) for child in node.iter_expressions()
    )


def _timezone(st, checker, rule):
    refs = {checker.norm_pair(r) for r in rule.columns}
    applicable = False
    for scope in st.scopes:
        for node in scope.expression.walk():
            if st._scope_for(node) is not scope or not (st.taint(node) & refs):
                continue
            calendar = isinstance(
                node, (exp.Extract, exp.DateTrunc, exp.TimestampTrunc, exp.Group)
            )
            calendar |= (
                isinstance(node, exp.Cast) and node.to.this == exp.DataType.Type.DATE
            )
            comparison = isinstance(node, exp.Predicate) and any(
                isinstance(x, exp.Literal) for x in node.walk()
            )
            if comparison:
                literals = [x.this for x in node.find_all(exp.Literal)]
                # Explicit source sentinels are data-quality filters, not calendar bounds.
                if literals and all(v in rule.allow_values for v in literals):
                    comparison = False
            if calendar or comparison:
                applicable = True
                if not _converted(st, node, rule, refs):
                    return True, True
    return applicable, False


def _unique_union(st, checker, rule):
    ref = checker.norm_pair(rule.columns[0])
    applicable = False
    for scope in st.scopes:
        union = scope.expression
        if not isinstance(union, exp.Union) or union.args.get("distinct") is not False:
            continue
        if len(scope.union_scopes) != 2:
            continue

        def reads(branch):
            for child in st.scopes:
                ancestor = child
                while ancestor is not None and ancestor is not branch:
                    ancestor = ancestor.parent
                if ancestor is branch and any(
                    isinstance(source, exp.Table) and source.name == ref[0]
                    for source in child.sources.values()
                ):
                    return True
            return False

        if not all(reads(branch) for branch in scope.union_scopes):
            continue
        for consumer, path in _ancestors(st, scope):
            aggregates = [a for a in st.aggregates if st._scope_for(a) is consumer]
            if not aggregates:
                continue
            applicable = True
            deduplicated = any(
                isinstance(s.expression, exp.Select)
                and s.expression.args.get("distinct") is not None
                and len(s.expression.selects) == 1
                and st.direct(s.expression.selects[0].unalias()) == ref
                for s in path[:-1]
            )
            if deduplicated:
                continue
            if not all(
                isinstance(a, exp.Count)
                and isinstance(a.this, exp.Distinct)
                and len(a.this.expressions) == 1
                and st.direct(a.this.expressions[0]) == ref
                for a in aggregates
            ):
                return True, True
    return applicable, False


def _models_used(st, node):
    """Bound sources contributing to an operand, including CTE aggregate columns."""
    models, visited = set(), set()

    def source_models(source):
        if isinstance(source, exp.Table):
            models.add(source.name)
        elif isinstance(source, Scope) and id(source.expression) not in visited:
            visited.add(id(source.expression))
            read_names = {name for name, _ref in source.references}
            for name, value in source.sources.items():
                if name in read_names:
                    source_models(value)
            for branch in source.union_scopes:
                source_models(branch)

    for ref in node.find_all(exp.Column, exp.Table):
        scope = st._scope_for(ref)
        if scope is None or id(scope.expression) not in st._live_scopes:
            continue
        name = ref.table if isinstance(ref, exp.Column) else ref.alias_or_name
        source_models(scope.sources.get(name))
    return models


def _disjoint(st, checker, rule):
    refs = [checker.norm_pair(r) for r in rule.columns]
    if not st.aggregated or not {r[0] for r in refs} <= st.tables_read:
        return False, False
    # A relational join for migration reconciliation is not an additive union.
    # Only the declared additive forms require disjoint source partitions.
    combined = False
    for node in st.ast.find_all(exp.Union, exp.Add):
        if id(st._scope_for(node).expression) not in st._live_scopes:
            continue
        left, right = _models_used(st, node.this), _models_used(st, node.expression)
        if (refs[0][0] in left and refs[1][0] in right) or (
            refs[1][0] in left and refs[0][0] in right
        ):
            combined = True
            break
    if not combined:
        return False, False
    for ref in refs:
        safe = True
        for scope in st.scopes:
            for alias, source in scope.sources.items():
                if not isinstance(source, exp.Table) or source.name != ref[0]:
                    continue
                for path in st._read_paths(scope, alias, source):
                    restricting = st._restricting(scope, path, ref, exclusion_only=True)
                    found = False
                    for atom, owner in st._exclusion_filters:
                        atom = _unparen(atom)
                        if owner not in restricting or not isinstance(atom, exp.Is):
                            continue
                        if (
                            not isinstance(atom.expression, exp.Null)
                            or st.direct(atom.this) != ref
                        ):
                            continue
                        routes = st._column_routes(atom.this)
                        if any(
                            t == id(source) and st._route_fits(route, path)
                            for t, route in routes
                        ):
                            found = True
                    safe &= found
        if safe:
            return True, False
    return True, True


def judge_query_rule(statement, checker, rule):
    """Return (applicable, violated), using only consumed, qualified SQL scopes."""
    if rule.kind == "require_timezone":
        return _timezone(statement, checker, rule)
    if rule.kind == "unique_union":
        return _unique_union(statement, checker, rule)
    if rule.kind == "disjoint_sources":
        return _disjoint(statement, checker, rule)
    raise ValueError("unknown_query_rule")
