"""Check identity and filter lineage in the restricted ontology SQL dialect."""

from __future__ import annotations

import re

import sqlglot
from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp

from wren.ontology import Metric, Ontology

Column = tuple[str, str]
Edge = frozenset[Column]


def _edges(manifest: dict) -> set[Edge]:
    edges = set()
    for rel in manifest.get("relationships", []):
        if rel.get("joinType", "").lower() not in {
            "many_to_one",
            "one_to_many",
            "one_to_one",
        }:
            continue
        condition = sqlglot.parse_one(rel["condition"], read="postgres")
        if isinstance(condition, exp.EQ) and all(
            isinstance(c, exp.Column) and c.table
            for c in (condition.left, condition.right)
        ):
            edges.add(
                frozenset((c.table, c.name) for c in (condition.left, condition.right))
            )
    return edges


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str
    canonical_key: str
    display_label: str
    alternate_name: str


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved_models: list[str]
    entities: dict[str, Binding] = Field(min_length=1)
    metrics: dict[str, Metric] = Field(min_length=1)


def compile_bindings(candidate: dict, source: dict) -> dict:
    """Compile only direct MDL fields. The model never supplies lookup SQL."""
    draft = Draft.model_validate(candidate)
    fields = {
        f"{m['name']}.{c['name']}": (m["name"], c["name"])
        for m in source["models"]
        if m["name"] in draft.approved_models
        for c in m["columns"]
    }
    edges = _edges(source)
    catalog = draft.model_dump()
    # Extra entity drafts have no approved reporting purpose. Keep only metric
    # bindings, so unused lookups cannot expose unrelated names through MCP.
    used = {metric.entity for metric in draft.metrics.values()}
    catalog["entities"] = {}
    for name, b in draft.entities.items():
        if name not in used:
            continue
        refs = [b.canonical_key, b.display_label, b.alternate_name]
        for ref in refs:
            if ref not in fields:
                raise ValueError(
                    f"Entity {name}: {ref} must be an approved model.column"
                )
        key, label, alias = (fields[r] for r in refs)
        if label[0] != key[0]:
            raise ValueError(f"Entity {name}: label must belong to the canonical model")

        def col(ref: Column):
            return exp.column(ref[1], table=ref[0], quoted=True)

        lookup = (
            exp.select(
                col(key).as_("entity_id"),
                col(label).as_("label"),
                col(alias).as_("alias_name"),
            )
            .distinct()
            .from_(exp.Table(this=exp.to_identifier(key[0], quoted=True)))
        )
        if alias[0] != key[0]:
            matches = [
                end
                for edge in edges
                if key in edge
                for end in edge
                if end[0] == alias[0]
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"Entity {name}: {alias} needs one declared MDL join to {key}. "
                    "Use the parent primary key and child alternate name, never the reverse. "
                    "Remove redundant child entities."
                )
            lookup = lookup.join(
                exp.Table(this=exp.to_identifier(alias[0], quoted=True)),
                on=col(key).eq(col(matches[0])),
                join_type="LEFT",
            )
        catalog["entities"][name] = {
            "description": b.description,
            "lookup": lookup.sql(dialect="postgres"),
        }
    return catalog


def _column(expr: exp.Expression, scope: exp.Select) -> Column:
    """Resolve only direct references in this SELECT, never guess derived lineage."""
    while isinstance(expr, (exp.Alias, exp.Cast, exp.Paren)):
        expr = expr.this
    if not isinstance(expr, exp.Column):
        raise ValueError("Use a direct model column for each identity and filter")
    tables = [
        t for t in scope.find_all(exp.Table) if t.find_ancestor(exp.Select) is scope
    ]
    sources = [
        t.name for t in tables if not expr.table or t.alias_or_name == expr.table
    ]
    if len(sources) != 1:
        raise ValueError(f"Use a qualified physical column for {expr.sql()}")
    return sources[0], expr.name


def _name_field(column: Column) -> bool:
    return bool(
        set(re.split(r"[_\W]+", column[1].lower()))
        & {"name", "alias", "nickname", "label", "synonym"}
    )


def _joined(tree: exp.Select, edge: Edge) -> bool:
    for join in tree.args.get("joins", []):
        condition = join.args.get("on")
        if not condition:
            continue
        for term in (
            condition.flatten() if isinstance(condition, exp.And) else [condition]
        ):
            if (
                isinstance(term, exp.EQ)
                and isinstance(term.left, exp.Column)
                and isinstance(term.right, exp.Column)
            ):
                if (
                    frozenset((_column(term.left, tree), _column(term.right, tree)))
                    == edge
                ):
                    return True
    return False


def _identity(tree: exp.Select, primary: dict, edges: set[Edge]) -> Column:
    cols = {e.alias_or_name: _column(e, tree) for e in tree.expressions}
    key, label, alias = cols["entity_id"], cols["label"], cols["alias_name"]
    pk = primary.get(key[0])
    if label != key and (key[1] != pk or label[0] != key[0] or not _name_field(label)):
        raise ValueError(
            f"{key} and {label} must identify the same object. For a role use the role holder as ID and label."
        )
    if alias in (label, key):
        return key
    # A relationship alone gives no evidence of an alternate name. Require
    # naming attributes and, across models, a declared direct key binding.
    if not (_name_field(alias) and _name_field(label)):
        raise ValueError(
            f"{alias} is not an alias for {label}. Model roles separately and apply assignments in metric SQL."
        )
    if alias[0] == key[0]:
        # A second name on one row may denote another participant.
        if not set(alias[1].lower().split("_")) & {"alias", "nickname", "synonym"}:
            raise ValueError(
                f"{alias} must be an explicit alias field, not another participant's name"
            )
    else:
        if key[1] != pk or not any(
            key in edge and any(t == alias[0] for t, _ in edge) and _joined(tree, edge)
            for edge in edges
        ):
            raise ValueError(
                f"Alias {alias} must join to canonical key {key} using a declared MDL relationship"
            )
    return key


def validate_semantics(runtime: Ontology, manifest: dict) -> None:
    """Reject ambiguous lookup projections and mismatched entity parameters."""
    primary = {m["name"]: m.get("primaryKey") for m in manifest["models"]}
    edges = _edges(manifest)
    keys = {}
    for name, lookup in runtime.lookups.items():
        try:
            keys[name] = _identity(lookup, primary, edges)
        except ValueError as exc:
            raise ValueError(f"Entity {name}: {exc}") from exc
    for name, tree in runtime.queries.items():
        key = keys[runtime.catalog.metrics[name].entity]
        comparisons = 0
        for param in tree.find_all(exp.Placeholder):
            if param.name != "entity":
                continue
            node = param.parent
            if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
                continue
            if not isinstance(node, exp.EQ):
                raise ValueError(f"Metric {name}: compare :entity directly with {key}")
            other = node.left if node.right is param else node.right
            ref = _column(other, param.find_ancestor(exp.Select))
            if ref != key and frozenset((ref, key)) not in edges:
                raise ValueError(
                    f"Metric {name}: filter {ref} is not the entity key {key} or a declared equivalent"
                )
            comparisons += 1
        if not comparisons:
            raise ValueError(f"Metric {name}: missing equality filter on {key}")
