"""Bounded syntax repair, never an alternate authorization or execution path.

Reorder ASOF's LEFT keyword, bind one unambiguous missing table alias, or lower
precisely bounded latest-prior scalar lookups to an ASOF LEFT JOIN.
Everything returned here must still pass AdHocSQL.prepare and service policy.
Repair constraints describe the worker's own failed SQL, not business-rule proof.
"""

import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects import Dialect
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.tokens import TokenType


def _has_original_binding(column, scopes, original_scopes):
    """Do not pin a qualifier-generated source alias into the original SQL."""
    scope = scopes.get(id(column.find_ancestor(exp.Select)))
    while scope is not None and column.table not in scope.sources:
        scope = scope.parent
    if scope is None:
        return False
    original = original_scopes.get(scope.expression.meta.get("latest_lookup_owner"))
    return original is not None and column.table in original.sources


def _latest_lookup_joins(tree, schema):
    """Lower projection-only, two-predicate latest-prior lookups, never arbitrary correlations.

    Qualification resolves shadowing before we move a predicate out of its scope. The
    original scalar expression (including CASE/COALESCE) keeps its NULL handling. Extra
    filters, tie breakers, offsets and non-column projections are deliberately unsupported.
    Grouped owners lower only aggregate arguments, and expanding projections or bindings
    that would require qualifier-invented aliases retain the original SQL.
    """
    if tree.find(exp.Subquery) is None:
        return tree, False
    originals = list(tree.find_all(exp.Subquery))
    for index, original in enumerate(originals):
        original.meta["latest_lookup_index"] = index
    for owner in tree.find_all(exp.Select):
        owner.meta["latest_lookup_owner"] = id(owner)
    columns = list(tree.find_all(exp.Column))
    for index, column in enumerate(columns):
        column.meta["latest_lookup_column"] = index
    original_scopes = {id(s.expression): s for s in traverse_scope(tree)}
    try:
        qualified = qualify(
            tree.copy(),
            dialect="duckdb",
            schema=schema,
            validate_qualify_columns=True,
            identify=True,
        )
    except sqlglot.errors.SqlglotError:
        return tree, False
    scopes = {id(s.expression): s for s in traverse_scope(qualified)}
    bindings = {}
    retained_columns = set()
    for column in qualified.find_all(exp.Column):
        index = column.meta.get("latest_lookup_column")
        if index is not None:
            retained_columns.add(index)
        if (
            index is not None
            and column.table
            and column.name.lower() == columns[index].name.lower()
        ):
            if not columns[index].table and not _has_original_binding(
                column, scopes, original_scopes
            ):
                # Pinning currently visits the whole statement. Validate every
                # binding before mutating anything, including unrelated scopes.
                return tree, False
            bindings.setdefault(index, {})[column.table] = column.args["table"]
    used = {t.alias_or_name.lower() for t in qualified.find_all(exp.Table)}
    changed = False
    done = set()
    for sub in list(qualified.find_all(exp.Subquery)):
        index = sub.meta.get("latest_lookup_index")
        if index is None or index in done:
            continue
        original = originals[index]
        owner = original.find_ancestor(exp.Select)
        inner = sub.this
        outer = sub.find_ancestor(exp.Select)
        if (
            not isinstance(inner, exp.Select)
            or outer is None
            or owner is None
            or outer.meta.get("latest_lookup_owner") != id(owner)
            or any(p.find(exp.Star, exp.Columns) is not None for p in owner.selects)
        ):
            continue
        if not any(any(n is sub for n in p.walk()) for p in outer.selects):
            continue
        aggregates = [
            a
            for a in outer.find_all(exp.AggFunc)
            if a.find_ancestor(exp.Select) is outer
            and not isinstance(a, (exp.Grouping, exp.GroupingId))
            and not isinstance(a.parent, exp.Window)
        ]
        if (outer.args.get("group") is not None or aggregates) and not any(
            any(n is sub for n in a.walk()) for a in aggregates
        ):
            # A scalar dependent on grouped keys is valid before lowering, but
            # the injected rate column is not itself grouped. A window aggregate
            # and GROUPING indicators cannot supply that grouping either.
            # Only grouping aggregate arguments lower.
            continue
        if any(
            v
            for k, v in inner.args.items()
            if k not in {"expressions", "from_", "where", "order", "limit"}
        ):
            continue
        source = inner.args.get("from_")
        source = source.this if source is not None else None
        if (
            not isinstance(source, exp.Table)
            or source.db
            or source.catalog
            or source.name not in schema
            or any(v for k, v in source.args.items() if k not in {"this", "alias"})
            or (source.args.get("alias") and source.args["alias"].args.get("columns"))
        ):
            continue
        if len(inner.selects) != 1:
            continue
        value = inner.selects[0].unalias()
        alias = source.alias_or_name
        if not isinstance(value, exp.Column) or value.table != alias:
            continue
        limit, order, where = (inner.args.get(k) for k in ("limit", "order", "where"))
        if (
            limit is None
            or limit.expression != exp.Literal.number(1)
            or any(v for k, v in limit.args.items() if k != "expression")
            or order is None
            or where is None
            or len(order.expressions) != 1
        ):
            continue
        ordered = order.expressions[0]
        if (
            not ordered.args.get("desc")
            or not isinstance(ordered.this, exp.Column)
            or ordered.this.table != alias
        ):
            continue
        terms = (
            list(where.this.flatten())
            if isinstance(where.this, exp.And)
            else [where.this]
        )
        if len(terms) != 2:
            continue
        eqs = [t for t in terms if isinstance(t, exp.EQ)]
        bounds = [t for t in terms if isinstance(t, (exp.LTE, exp.GTE))]
        if len(eqs) != 1 or len(bounds) != 1:
            continue
        scope = scopes[id(outer)]

        def external(node):
            if isinstance(node, exp.Cast) and node.to.this in {
                exp.DataType.Type.DATE,
                exp.DataType.Type.TIMESTAMP,
            }:
                node = node.this
            return (
                isinstance(node, exp.Column)
                and node.table != alias
                and node.table in scope.sources
            )

        equality = eqs[0]
        if not any(
            isinstance(a, exp.Column) and a.table == alias and external(b)
            for a, b in [
                (equality.this, equality.expression),
                (equality.expression, equality.this),
            ]
        ):
            continue
        bound = bounds[0]
        rate, txn = (
            (bound.this, bound.expression)
            if isinstance(bound, exp.LTE)
            else (bound.expression, bound.this)
        )
        if rate != ordered.this or not external(txn):
            continue
        # Freeze existing source-column bindings before adding a namespace that
        # may expose the same names. Copy only table identifiers: retain output
        # alias references and all unsupported constructs in the original AST.
        for index, column in enumerate(columns):
            tables = bindings.get(index, {})
            if not column.table and len(tables) == 1:
                column.set("table", next(iter(tables.values())).copy())
        fresh = "__wren_rate"
        while fresh.lower() in used:
            fresh += "_"
        used.add(fresh.lower())
        on = where.this.copy()
        for col in on.find_all(exp.Column):
            if col.table == alias:
                col.set("table", exp.to_identifier(fresh, quoted=True))
        joined = source.copy()
        joined.set("alias", exp.TableAlias(this=exp.to_identifier(fresh, quoted=True)))
        # Move only the proved lookup. Keep the rest of the original tree so
        # qualification cannot erase a construct the gate deliberately refuses.
        owner.append("joins", exp.Join(this=joined, method="ASOF", side="LEFT", on=on))
        replacement = value.copy()
        replacement.set("table", exp.to_identifier(fresh, quoted=True))
        original.replace(replacement)
        done.add(index)
        changed = True
    if changed:
        # Qualification expands GROUP BY/HAVING references to output expressions.
        # Pin those references too: the new rate source may expose an alias's name.
        # Do this after lowering, so a copied output expression uses the repaired lookup.
        for index, column in enumerate(columns):
            if column.table or index in retained_columns:
                continue
            owner = column.find_ancestor(exp.Select)
            if owner is not None:
                for projection in owner.selects:
                    if (
                        isinstance(projection, exp.Alias)
                        and projection.alias.lower() == column.name.lower()
                    ):
                        column.replace(projection.this.copy())
                        break
    return tree, changed


def repair_syntax(sql: str, schema: dict) -> tuple[str, list[str]]:
    codes = []
    try:
        tokens = Dialect.get_or_raise("duckdb").tokenize(sql)
    except sqlglot.errors.SqlglotError:
        return sql, codes
    edits = []
    for a, b, c in zip(tokens, tokens[1:], tokens[2:]):
        if (a.token_type, b.token_type, c.token_type) == (
            TokenType.LEFT,
            TokenType.ASOF,
            TokenType.JOIN,
        ) and re.fullmatch(r"LEFT\s+ASOF\s+JOIN", sql[a.start : c.end + 1], re.I):
            edits.append((a.start, c.end + 1))
    for start, end in reversed(edits):
        sql = sql[:start] + "ASOF LEFT JOIN" + sql[end:]
    if edits:
        codes.append("asof_keyword_order")
    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return sql, codes
    # Missing-alias repair never infers across CTEs, subqueries or self joins.
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return sql, codes
    tree = statements[0]
    tree, lowered = _latest_lookup_joins(tree, schema)
    if lowered:
        sql = tree.sql(dialect="duckdb")
        codes.append("latest_prior_lookup")
    scopes = list(traverse_scope(tree))
    if len(scopes) != 1:
        return sql, codes
    scope = scopes[0]
    names = [t.name for t in tree.find_all(exp.Table)]
    if len(names) != len(set(names)):
        return sql, codes
    unknown = {
        c.table for c in scope.columns if c.table and c.table not in scope.sources
    }
    if len(unknown) != 1:
        return sql, codes
    alias = next(iter(unknown))
    columns = {c.name for c in scope.columns if c.table == alias}
    candidates = [
        table
        for table in scope.sources.values()
        if isinstance(table, exp.Table)
        and not table.alias
        and not table.db
        and not table.catalog
        and table.name in schema
        and columns <= set(schema[table.name])
        and not any(c.table == table.name for c in scope.columns)
    ]
    if len(candidates) == 1:
        # Retain the identifier's quoting; never interpret its text as SQL.
        identifier = next(c.args["table"] for c in scope.columns if c.table == alias)
        candidates[0].set("alias", exp.TableAlias(this=identifier.copy()))
        sql = tree.sql(dialect="duckdb")
        codes.append("missing_table_alias")
    return sql, codes


def _constraints(sql):
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
        scopes = list(traverse_scope(tree))
    except (sqlglot.errors.SqlglotError, ValueError):
        return None
    # Complex query equivalence is deliberately not inferred here.
    if not isinstance(tree, exp.Select) or len(scopes) != 1:
        return None
    scope = scopes[0]
    if any(not isinstance(t, exp.Table) for t in scope.sources.values()):
        return None

    def canonical(node):
        node = node.copy()
        for col in node.find_all(exp.Column):
            source = scope.sources.get(col.table)
            if source is not None:
                col.set("table", source.this.copy())
        return node.sql(dialect="duckdb", normalize=True)

    joins = set()
    for join in tree.args.get("joins") or []:
        if join.args.get("method") == "ASOF" and join.args.get("side") == "LEFT":
            if join.args.get("on") is None:
                return None
            joins.add((join.this.name.lower(), canonical(join.args["on"])))
    windows = set()
    where = tree.args.get("where")
    if where is not None:
        # Only plain conjunctive bounds; never mistake an OR arm for mandatory scope.
        predicates = (
            list(where.this.flatten())
            if isinstance(where.this, exp.And)
            else [where.this]
        )
        for predicate in predicates:
            if isinstance(
                predicate, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)
            ) and any(
                x.is_string and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T].*)?", x.this)
                for x in predicate.find_all(exp.Literal)
            ):
                windows.add(canonical(predicate))
    return joins, windows


class RepairScope:
    """Keep temporal joins/windows across retries of a failed statement.

    Reset after a successful query: the analyst may legitimately refine its next query.
    This is not an oracle for the first statement or arbitrary SQL equivalence.
    """

    def __init__(self):
        self.pending = None

    def failed(self, sql):
        if self.pending is None:
            self.pending = _constraints(sql)

    def changed(self, sql):
        if self.pending is None or not any(self.pending):
            return False
        current = _constraints(sql)
        return (
            current is None
            or not self.pending[0] <= current[0]
            or (bool(self.pending[1]) and self.pending[1] != current[1])
        )

    def succeeded(self):
        self.pending = None


def execution_diagnostic(error):
    """Fixed private hints only; never relay driver text, data or physical paths."""
    message = str(error)
    if "must appear in the GROUP BY" in message:
        return (
            "grouping_expression",
            "Every selected expression must be grouped or aggregated. Group by the exact selected bucket expression and requested dimensions; a bucket alias may collide with a source column. Aggregate the entire numeric measure expression using the metric definition (for an additive total, SUM of the row-level expression). Do not add measure inputs to GROUP BY or use ANY_VALUE to hide the error: that changes the requested grain. Preserve the source, metric, date window and joins.",
        )
    return (
        None,
        "Check bound columns and declared table aliases. Use ASOF LEFT JOIN in that order for a row-preserving temporal lookup. Preserve the metric, conversion, date window and joins while repairing syntax. Return at most 100 rows and 20 columns; never infer data from an error.",
    )


def temporal_join_hint(sql):
    """Diagnose a missing ASOF inequality without inventing its column bindings."""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return None
    for join in tree.find_all(exp.Join):
        if join.args.get("method") != "ASOF":
            continue
        on = join.args.get("on")
        if on is None or not any(on.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE)):
            return (
                "The ASOF join has no temporal inequality in its ON clause. Equality alone cannot select the latest prior row. "
                "For a latest-prior lookup, retain the matching key equality AND add the bound transaction timestamp >= the bound lookup timestamp in that same ON clause, using authorized column definitions. "
                "Keep LEFT to preserve unmatched base rows, retain existing filters and conversion, and do not join unrelated fact tables to repair this condition."
            )
    return None
