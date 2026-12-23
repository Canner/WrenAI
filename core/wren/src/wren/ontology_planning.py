"""Plan approved many-to-one paths, grouped children and dated assignments."""

import re
from collections import defaultdict

import sqlglot
from sqlglot import exp

from wren.ontology_semantics import _edges


def join_plan(metric, canonical_key, approved, source):
    """Resolve only unambiguous paths. Do not fabricate links for missing MDL edges."""
    models = {m["name"]: m for m in source["models"] if m["name"] in approved}
    columns = {t: {c["name"] for c in m["columns"]} for t, m in models.items()}
    graph = defaultdict(list)
    children = defaultdict(list)
    for edge in _edges(source):
        if len(edge) != 2 or not all(c in columns.get(t, ()) for t, c in edge):
            continue
        for parent, pk in edge:
            if models[parent].get("primaryKey") != pk:
                continue
            ((child, fk),) = edge - {(parent, pk)}
            left, right = f"{child}.{fk}", f"{parent}.{pk}"
            graph[child].append((parent, left, right))
            if parent == metric.grain:
                children[child].append((right, left))

    required = set(metric.required_fields) | {p.field for p in metric.filters}
    destinations = {f.partition(".")[0] for f in required | {canonical_key}}
    fact = metric.grain
    steps = {}

    def paths(table, target, seen):
        if table == target:
            yield []
            return
        for parent, left, right in sorted(graph[table]):
            if parent not in seen:
                for rest in paths(parent, target, seen | {parent}):
                    yield [(left, right), *rest]

    for table in sorted(destinations - {fact}):
        routes = paths(fact, table, {fact})
        route = next(routes, None)
        temporal = {f"{table}.valid_from", f"{table}.valid_until"} <= required
        if route and not temporal:
            if next(routes, None) is not None:
                raise ValueError(f"Ambiguous MDL paths from {fact} to {table}")
            # A canonical ID is also available on the final foreign key.
            if route[-1][1] == canonical_key and not any(
                ref.startswith(table + ".") for ref in required
            ):
                route = route[:-1]
            for left, right in route:
                steps[left, right] = dict(kind="parent", left=left, right=right)
        elif temporal:
            keys = (columns[fact] & columns[table]) - {
                canonical_key.partition(".")[2],
                "valid_from",
                "valid_until",
            }
            if route and len(route) == 1:
                if next(routes, None) is not None:
                    raise ValueError(f"Ambiguous assignment keys for {table}")
                left, right = route[0]
            elif len(keys) > 1:
                raise ValueError(f"Ambiguous assignment keys for {table}")
            elif keys:
                key = next(iter(keys))
                left, right = f"{fact}.{key}", f"{table}.{key}"
            else:
                continue
            steps[left, right] = dict(
                kind="assignment",
                left=left,
                right=right,
                event=metric.event_time,
                start=f"{table}.valid_from",
                end=f"{table}.valid_until",
            )
        elif children[table]:
            if len(children[table]) != 1:
                raise ValueError(f"Ambiguous child keys for {table}")
            left, right = children[table][0]
            steps[left, right] = dict(
                kind="preaggregate", left=left, right=right, group_by=right
            )
    return list(steps.values())


def minimize_sum_key(sql, metric, canonical_key, source):
    """Discharge a grain-only PK when the generated aggregate proves its operand."""
    refs = metric.required_fields
    pk = next(
        (m.get("primaryKey") for m in source["models"] if m["name"] == metric.grain),
        None,
    )
    key = f"{metric.grain}.{pk}"
    if (
        not pk
        or key not in refs
        or metric.ratio
        or metric.average_field
        or key in (metric.event_time, canonical_key)
        or any(p.field == key for p in metric.filters)
        or re.search(
            rf"\b(?:count|distinct|unique|{re.escape(pk)})\b", metric.description, re.I
        )
        or any(key.lower() in line.lower() for line in source.get("rules", []))
    ):
        return refs
    tree = sqlglot.parse_one(sql, read="postgres")
    if (
        not isinstance(tree, exp.Select)
        or not tree.args.get("from_")
        or len(tree.expressions) != 1
    ):
        return refs
    fact = tree.args["from_"].this
    agg = tree.expressions[0].unalias()
    if (
        not isinstance(fact, exp.Table)
        or fact.name != metric.grain
        or not isinstance(agg, exp.Sum)
    ):
        return refs
    col = agg.this
    if (
        isinstance(col, exp.Column)
        and col.table == fact.alias_or_name
        and col.name != pk
        and f"{fact.name}.{col.name}" in refs
        and not any(
            c.name == pk and c.table in ("", fact.alias_or_name)
            for c in tree.find_all(exp.Column)
        )
    ):
        return [ref for ref in refs if ref != key]
    return refs


def normalize_grouped_aliases(sql, plan):
    """Resolve a grouped child's input name only to its unique SUM output."""
    children = {
        s["right"].partition(".")[0] for s in plan if s["kind"] == "preaggregate"
    }
    if not children:
        return sql
    statements = sqlglot.parse(sql, read="postgres")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        return sql
    tree = statements[0]
    edits = {}
    for join in tree.args.get("joins", []):
        sub = join.this
        if not isinstance(sub, exp.Subquery) or not isinstance(sub.this, exp.Select):
            continue
        query = sub.this
        if (
            not query.args.get("from_")
            or not query.args.get("group")
            or query.args.get("joins")
        ):
            continue
        table = query.args["from_"].this
        if not isinstance(table, exp.Table) or table.name not in children:
            continue
        sums = defaultdict(list)
        for item in query.expressions:
            if (
                isinstance(item, exp.Alias)
                and isinstance(item.this, exp.Sum)
                and isinstance(item.this.this, exp.Column)
            ):
                sums[item.this.this.name].append(item.args["alias"])
        for col in tree.expressions[0].find_all(exp.Column):
            if (
                col.table == sub.alias_or_name
                and col.find_ancestor(exp.Select) is tree
                and col.name not in query.named_selects
                and len(sums[col.name]) == 1
            ):
                # Patch just the identifier. Rendering the tree in PostgreSQL
                # dialect would also change :start and :entity to pyformat.
                meta = col.this.meta
                if "start" in meta and "end" in meta:
                    edits[meta["start"], meta["end"]] = sums[col.name][0].sql(
                        dialect="postgres"
                    )
    for (start, end), alias in sorted(edits.items(), reverse=True):
        sql = sql[:start] + alias + sql[end + 1 :]
    return sql
