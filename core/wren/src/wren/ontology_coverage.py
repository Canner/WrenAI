"""Freeze business requirements independently of SQL generation."""

from __future__ import annotations

import re
from typing import Literal

import sqlglot
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlglot import exp

from wren.ontology_components import complete_components
from wren.ontology_predicates import Predicate, simplify_predicates
from wren.ontology_semantics import (
    Binding,
    _edges,
    _identity,
    _name_field,
    compile_bindings,
)


class RatioBinding(BaseModel):
    """A conditional row count or sum over an explicit denominator population."""

    model_config = ConfigDict(extra="forbid")
    numerator: Literal["indicator", "sum"]
    numerator_field: str | None = None
    denominator: Literal["count_all", "count_non_null", "sum"]
    denominator_field: str | None = None


class Measure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str
    unit: str
    entity: str
    grain: str
    event_time: str
    filters: list[Predicate]
    numerator: str | None = None
    ratio: RatioBinding | None = None
    average_field: str | None = None
    population_from: str | None = None
    required_fields: list[str] = Field(min_length=1)

    @field_validator("filters", mode="before")
    @classmethod
    def legacy_equalities(cls, value):
        if isinstance(value, dict):
            return [
                dict(field=k, scope="where", op="=", value=v) for k, v in value.items()
            ]
        return value


class MetricErrors(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))


class Requirements(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved_models: list[str] = Field(min_length=1)
    entities: dict[str, Binding] = Field(min_length=1)
    metrics: dict[str, Measure] = Field(min_length=1)
    # Each policy paragraph is assigned to specific bindings or runtime behavior.
    coverage: dict[str, list[str]]


def policy_lines(source: dict) -> dict[str, str]:
    return {
        str(i): line
        for i, line in enumerate(
            (
                s.strip()
                for doc in source["rules"]
                for s in doc.splitlines()
                if s.strip()
                and not s.lstrip().startswith(
                    (
                        "#",
                        "Add custom rules or guidelines for LLM-based query generation here.",
                    )
                )
            ),
            1,
        )
    }


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _drop_assignment_placeholder(metric, binding, fields, rules):
    """Keep the assignment join key without inventing a population restriction."""
    role, _, holder = binding.canonical_key.partition(".")
    if role == metric.grain:
        return None
    pairs = [
        ref
        for ref in fields
        if ref.startswith(metric.grain + ".")
        and (col := ref.split(".")[1]) not in {holder, "valid_from", "valid_until"}
        and f"{role}.{col}" in fields
    ]
    if len(pairs) != 1:
        return None
    key = pairs[0]
    column = key.split(".")[1]
    if not {key, f"{role}.{column}"} <= set(metric.required_fields):
        return None
    tests = [p for p in metric.filters if p.field == key]
    if not tests or any(p.scope != "where" or p.op != "is_not_null" for p in tests):
        return None
    # Preserve explicit policy, including unsupported wording, for evidence checks.
    if any(
        (
            column.lower() in line.lower()
            or column.lower().replace("_", " ") in line.lower()
        )
        and re.search(
            r"\b(?:missing|present|non[- ]?null|not null|null|exclude|without|known|recorded|unknown|absent|blank|empty|required)\b",
            line,
            re.I,
        )
        for line in rules.values()
    ):
        return None
    metric.filters = [p for p in metric.filters if p.field != key]
    return key


def _bind_population(plan, rules, columns):
    """Bind explicit 'X includes <state> <records> only' clauses by metric name."""
    changes = []
    for index, text in rules.items():
        for table in {m.grain for m in plan.metrics.values()}:
            field = f"{table}.status"
            if field not in columns or not columns[field].lower().startswith(
                ("varchar", "text", "string")
            ):
                continue
            noun = re.escape(table.replace("_", " "))
            match = re.search(
                rf"(?:^|[.!?]\s+)([\w ]+?)\s+includes\s+(\w+ed)\s+{noun}\s+only(?=[.]|$| by | based on )",
                text,
                re.I,
            )
            if not match:
                continue
            subjects = [match[1]]
            for sentence in re.split(r"[.!?]\s+", text[match.end() :]):
                derived = re.match(
                    rf"([\w ]+?)\s+(?:deducts|subtracts)\b.*\bthose {noun}\b",
                    sentence,
                    re.I,
                )
                if derived:
                    subjects.append(derived[1])
            for key in plan.coverage[index]:
                metric = plan.metrics.get(key)
                if not metric or metric.grain != table:
                    continue
                if not any(
                    _tokens(subject)
                    in (_tokens(key), _tokens(key) - _tokens(metric.unit))
                    for subject in subjects
                ):
                    continue
                predicate = Predicate(
                    field=field, scope="where", op="=", value=match[2]
                )
                existing = [
                    p for p in metric.filters if p.field == field and p.scope == "where"
                ]
                # A required equality already excludes NULL rows.
                if any(p != predicate and p.op != "is_not_null" for p in existing):
                    raise ValueError(
                        f"Rule {index}: conflicting population filter for {key} on {field}"
                    )
                if predicate not in existing:
                    metric.filters = [p for p in metric.filters if p not in existing]
                    metric.filters.append(predicate)
                    changes.append(f"{key}: bind {field} from rule {index}")
    resolved = set()

    def inherit(name, visiting):
        if name in resolved:
            return
        if name in visiting:
            raise ValueError(f"Cyclic population binding at {name}")
        metric = plan.metrics[name]
        base_key = metric.population_from
        if base_key is not None:
            base = plan.metrics.get(base_key)
            if base is None or (base.grain, base.entity, base.event_time) != (
                metric.grain,
                metric.entity,
                metric.event_time,
            ):
                raise ValueError(
                    f"{name}: population_from must name a metric with the same grain, entity and event time"
                )
            inherit(base_key, visiting | {name})
            for p in base.filters:
                if p.scope != "where" or p in metric.filters:
                    continue
                if any(
                    q.field == p.field
                    and q.scope == "where"
                    and q not in base.filters
                    and (q.op != "is_not_null" or p.op == "is_null")
                    for q in metric.filters
                ):
                    raise ValueError(
                        f"{name}: conflicting population filter on {p.field}"
                    )
                metric.filters.append(p)
                changes.append(f"{name}: inherit {p.field} from {base_key}")
        resolved.add(name)

    for name in plan.metrics:
        inherit(name, set())
    return changes


def _bind_dimensions(
    plan: Requirements, source: dict, fields: set[str], rules: dict[str, str]
) -> list[str]:
    """Match a fact to a unique policy dimension, never choose between competing paths."""
    changes = []
    allowed = set(plan.approved_models)
    primary = {
        m["name"]: m.get("primaryKey") for m in source["models"] if m["name"] in allowed
    }
    words = set().union(*(_tokens(s) for s in rules.values()))
    edges = _edges(source)
    # Qualify shorthand references only when the model is known or unambiguous.
    for name, b in plan.entities.items():
        for attr in ("canonical_key", "display_label", "alternate_name"):
            ref = getattr(b, attr)
            if not ref and attr == "alternate_name":
                ref = b.display_label
            if "." not in ref:
                matches = [f for f in fields if f.endswith("." + ref)]
                if f"{name}.{ref}" in fields:
                    ref = f"{name}.{ref}"
                elif len(matches) == 1:
                    ref = matches[0]
            setattr(b, attr, ref)
        child, _, fk = b.canonical_key.partition(".")
        parent = b.display_label.partition(".")[0]
        pk = primary.get(parent)
        if (
            child != parent
            and pk
            and child in allowed
            and primary[child] != fk
            and b.canonical_key in fields
            and b.display_label in fields
            and frozenset(((child, fk), (parent, pk))) in edges
        ):
            b.canonical_key = f"{parent}.{pk}"
            changes.append(f"{name}: bind declared parent key {b.canonical_key}")
    parents = {t: set() for t in allowed}
    for edge in edges:
        for table, col in edge:
            if table not in allowed or primary[table] != col:
                continue
            for child, _ in edge - {(table, col)}:
                if child in allowed:
                    parents[child].add(table)
    dimensions = {}
    for name, b in plan.entities.items():
        table, _, col = b.canonical_key.partition(".")
        if table not in allowed:
            continue
        if {table + ".valid_from", table + ".valid_until"} <= fields and any(
            re.search(rf"\b{re.escape(col.replace('_', ' '))}\s+reporting\b", s, re.I)
            for s in rules.values()
        ):
            dimensions[name] = {
                t
                for t in allowed
                if t == table
                or any(
                    f.startswith(table + ".")
                    and f"{t}.{f.split('.')[1]}" in fields
                    and f.split(".")[1] not in {col, "valid_from", "valid_until"}
                    for f in fields
                )
            }
        if (
            primary[table] == col
            and any(
                table in parents[child]
                and _tokens(child) & words
                and any(
                    f.startswith(child + ".") and _name_field((child, f.split(".")[1]))
                    for f in fields
                )
                for child in allowed
            )
            and _name_field((table, b.display_label.split(".")[-1]))
            and any(
                _tokens(s) & _tokens(table)
                and _tokens(s) & {"linked", "aliases", "variants", "languages"}
                for s in rules.values()
            )
        ):
            reachable = {table}
            while True:
                more = {t for t, p in parents.items() if p & reachable} - reachable
                if not more:
                    break
                reachable.update(more)
            dimensions[name] = reachable
    for key, m in plan.metrics.items():
        for i, ref in enumerate(m.required_fields):
            if "." not in ref:
                matches = [f for f in fields if f.endswith("." + ref)]
                if f"{m.entity}.{ref}" in fields:
                    m.required_fields[i] = f"{m.entity}.{ref}"
                elif len(matches) == 1:
                    m.required_fields[i] = matches[0]
        tables = {f.partition(".")[0] for f in m.required_fields}
        candidates = [n for n, reachable in dimensions.items() if tables <= reachable]
        if len(candidates) == 1 and m.entity != candidates[0]:
            changes.append(
                f"{key}: bind reporting dimension {candidates[0]} instead of {m.entity}"
            )
            m.entity = candidates[0]
        binding = plan.entities.get(m.entity)
        if binding:
            model = binding.canonical_key.partition(".")[0]
            interval = [f"{model}.{col}" for col in ("valid_from", "valid_until")]
            if set(interval) <= fields:
                if candidates == [m.entity]:
                    removed = _drop_assignment_placeholder(m, binding, fields, rules)
                    if removed:
                        changes.append(
                            f"{key}: remove unsupported assignment filter on {removed}"
                        )
                m.required_fields = list(
                    dict.fromkeys(
                        [*m.required_fields, binding.canonical_key, *interval]
                    )
                )
    used = {m.entity for m in plan.metrics.values()}
    # Resolve policy references only against approved, actually consumed fields.
    named = set(plan.metrics) | set(plan.entities) | {"sources", "runtime"}
    by_column = {}
    for ref in fields:
        by_column.setdefault(ref.partition(".")[2], []).append(ref)
    for rule, targets in plan.coverage.items():
        expanded = []
        for item in targets:
            if item == "entities" and re.search(
                r"\b(?:aliases|names|spellings|variants)\b", rules.get(rule, ""), re.I
            ):
                candidates = [
                    k
                    for k, b in plan.entities.items()
                    if k in used
                    and b.canonical_key.partition(".")[0]
                    != b.alternate_name.partition(".")[0]
                ]
                if len(candidates) == 1:
                    item = candidates[0]
            if item == "approved_models":
                item = "sources"
            parts = item.split(".")
            if (
                len(parts) == 2
                and parts[1] == "ratio"
                and item not in fields
                and parts[0] in plan.metrics
                and plan.metrics[parts[0]].ratio is not None
            ):
                item = parts[0]
            if len(parts) == 2 and parts[0] == "metrics" and parts[1] in plan.metrics:
                item = parts[1]
            if (
                len(parts) in (2, 3)
                and parts[0] == "entities"
                and parts[1] in used
                and (len(parts) == 2 or parts[2] in Binding.model_fields)
            ):
                item = parts[1]
            if item not in named and item in by_column:
                matches = by_column[item]
                if len(matches) != 1:
                    raise ValueError(
                        f"Rule {rule}: ambiguous field {item}. Qualify using {sorted(matches)}"
                    )
                item = matches[0]
            if item in fields:
                bound = [
                    k
                    for k, m in plan.metrics.items()
                    if item in m.required_fields
                    or item == m.event_time
                    or any(p.field == item for p in m.filters)
                ]
                bound.extend(
                    k
                    for k, b in plan.entities.items()
                    if k in used
                    and item in (b.canonical_key, b.display_label, b.alternate_name)
                )
                table, column = item.split(".")
                if not bound and primary.get(table) == column:
                    # An explicit parent key can be enforced through its declared
                    # foreign key. Require SQL to reference both ends of that join.
                    for key, metric in plan.metrics.items():
                        links = {
                            f"{child}.{fk}"
                            for edge in edges
                            if (table, column) in edge
                            for child, fk in edge
                            if child == metric.grain and child != table
                        }
                        if len(links) == 1 and links <= set(metric.required_fields):
                            metric.required_fields.append(item)
                            bound.append(key)
                            changes.append(f"{key}: require declared parent key {item}")
                if not bound:
                    raise ValueError(
                        f"Rule {rule}: no metric or entity uses {item}. Bind the field or correct the target."
                    )
                expanded.extend(bound)
            elif item in plan.entities and item not in used:
                expanded.extend(
                    k
                    for k, m in plan.metrics.items()
                    if any(f.startswith(item + ".") for f in m.required_fields)
                )
            else:
                expanded.append(item)
        plan.coverage[rule] = list(dict.fromkeys(expanded))
    plan.entities = {k: v for k, v in plan.entities.items() if k in used}
    return changes


def _check_measure(m, plan, allowed, fields, columns, rules):
    if (
        m.grain not in allowed
        or m.event_time not in fields
        or m.event_time.split(".")[0] != m.grain
    ):
        raise ValueError("grain must be the approved model owning event_time")
    event_type = columns[m.event_time]
    if not event_type.upper().startswith(("DATE", "TIMESTAMP")):
        raise ValueError("event_time must be a date or timestamp")
    if m.average_field:
        if m.ratio or m.average_field not in m.required_fields:
            raise ValueError(
                "AVG must reference a required physical field on a non-ratio measure"
            )
        m.filters = [
            p
            for p in m.filters
            if not (p.field == m.average_field and p.op == "is_not_null")
        ]
    m.filters = simplify_predicates(m.filters)
    for predicate in m.filters:
        predicate.check_evidence(columns, rules.values())
    entity = plan.entities[m.entity]
    # Labels used for lookup do not impose predicates on the measure.
    labels = {entity.display_label, entity.alternate_name} - {
        entity.canonical_key,
        *(p.field for p in m.filters),
    }
    m.required_fields = [field for field in m.required_fields if field not in labels]
    if not m.required_fields:
        raise ValueError("missing calculation fields")
    missing = set(m.required_fields) - fields
    if missing:
        raise ValueError(f"unknown or unapproved required fields {missing}")


def _bind_ratio(metric, base):
    ratio = metric.ratio
    if not ratio:
        if metric.unit.lower().strip() in {"%", "percent", "percentage", "ratio"}:
            raise ValueError("Ratio: declare both operands in ratio")
        return
    for kind, field in (
        (ratio.numerator, ratio.numerator_field),
        (ratio.denominator, ratio.denominator_field),
    ):
        if kind in ("sum", "count_non_null"):
            if not field or field not in metric.required_fields:
                raise ValueError(f"Ratio: bind {kind} to a qualified required field")
        elif field is not None:
            raise ValueError(f"Ratio: {kind} takes no field")
    if ratio.numerator == "sum":
        if base and ratio.numerator_field not in base.required_fields:
            raise ValueError("Ratio: sum must reference the numerator base field")
        if any(p.scope == "indicator" for p in metric.filters):
            raise ValueError("Ratio: unconditional sum cannot contain indicators")
    elif not any(p.scope == "indicator" for p in metric.filters):
        raise ValueError("Ratio: missing numerator indicator condition")
    if ratio.denominator == "count_non_null":
        field = ratio.denominator_field
        # COUNT(field) excludes NULL. The numerator must also exclude these rows.
        if any(p.field == field and p.op == "is_null" for p in metric.filters):
            raise ValueError(
                "Ratio: missing values cannot qualify for a recorded population"
            )
        if ratio.numerator == "indicator" and any(
            p.scope == "indicator" and p.field == field and p.op != "is_not_null"
            for p in metric.filters
        ):
            metric.filters = [
                p
                for p in metric.filters
                if not (p.field == field and p.op == "is_not_null")
            ]
        elif not any(p.scope == "where" and p.field == field for p in metric.filters):
            raise ValueError(
                "Ratio: constrain numerator to the denominator population with a shared non-null WHERE"
            )


def _check_numerator(name, metric, measures):
    """A conditional numerator restricts the sum, not the denominator population."""
    if metric.numerator is None:
        return
    base = measures.get(metric.numerator)
    if not base or base is metric or name == metric.numerator or base.numerator:
        raise ValueError("numerator must name a separate base metric")
    if (base.grain, base.event_time, base.entity) != (
        metric.grain,
        metric.event_time,
        metric.entity,
    ):
        raise ValueError("Use the same fact, time and entity as the numerator")
    for condition in base.filters:
        indicator = condition.model_copy(update={"scope": "indicator"})
        if (
            metric.ratio
            and metric.ratio.denominator == "count_non_null"
            and condition.field == metric.ratio.denominator_field
            and condition.op == "is_not_null"
        ):
            continue
        if indicator not in metric.filters and condition not in metric.filters:
            raise ValueError(
                f"Missing numerator condition. Include {indicator.model_dump()} for the conditional numerator, or a shared WHERE only if the denominator requires it too"
            )


def check_requirements(plan: Requirements, source: dict) -> list[str]:
    """Verify evidence, model references and independently discover linked names."""
    repairs = []
    rules = policy_lines(source)
    if not rules:
        raise ValueError("No substantive policy rules")
    models = {m["name"]: m for m in source["models"]}
    allowed = set(plan.approved_models)
    if not allowed <= models.keys():
        raise ValueError(f"Unknown approved models {allowed - models.keys()}")
    fields = {f"{t}.{c['name']}" for t in allowed for c in models[t]["columns"]}
    repairs.extend(_bind_dimensions(plan, source, fields, rules))
    original = set(plan.metrics)
    complete_components(plan, source)
    if set(plan.metrics) != original:
        repairs.extend(_bind_dimensions(plan, source, fields, rules))
    keys = set(plan.entities) | set(plan.metrics) | {"sources", "runtime"}
    if set(plan.coverage) != set(rules):
        raise ValueError(f"Map every rule ID exactly once: {list(rules)}")
    for i, names in plan.coverage.items():
        if not names or not set(names) <= keys:
            raise ValueError(
                f"Rule {i} has missing or unknown coverage targets {names}. Allowed: {sorted(keys)}"
            )
        text = rules[i]
        if re.search(
            r"\b(deducts?|divided by|percentage of|sum of|ratio of)\b",
            text,
            re.I,
        ) and not set(names).intersection(plan.metrics):
            raise ValueError(f"Rule {i} requires an executable measure")
        match = re.search(r"approved sources are\s+([^.\n]+)", text, re.I)
        if match:
            specified = {
                t for t in models if re.search(rf"\b{re.escape(t)}\b", match[1])
            }
            if specified and specified != allowed:
                raise ValueError(
                    f"Use exactly the explicit approved sources {sorted(specified)}"
                )
    used = {m.entity for m in plan.metrics.values()}
    if used != set(plan.entities):
        raise ValueError("Define exactly the entities referenced by required measures")
    columns = {
        f"{t}.{c['name']}": c["type"] for t in allowed for c in models[t]["columns"]
    }
    repairs.extend(_bind_population(plan, rules, columns))
    for name, metric in plan.metrics.items():
        ratio = metric.ratio
        if not ratio or ratio.numerator != "sum" or metric.numerator is not None:
            continue
        candidates = [
            key
            for key, b in plan.metrics.items()
            if not b.ratio
            and not b.numerator
            and (b.grain, b.event_time, b.entity)
            == (metric.grain, metric.event_time, metric.entity)
            and b.filters == metric.filters
            and ratio.numerator_field in b.required_fields
            and ratio.denominator_field not in b.required_fields
            and re.search(r"\bsum\b", b.description, re.I)
        ]
        if len(candidates) == 1:
            metric.numerator = candidates[0]
            repairs.append(f"{name}: bind matching numerator {metric.numerator}")
    # A missing base measure can require adding a key, which a metric-only patch
    # cannot do. Request a contract repair before freezing the dictionary.
    missing_bases = [
        name
        for name, m in plan.metrics.items()
        if m.ratio
        and (m.numerator not in plan.metrics or plan.metrics[m.numerator].ratio)
    ]
    if missing_bases:
        raise ValueError(
            f"Add standalone numerator metrics and set their exact keys in top-level numerator for {missing_bases}"
        )
    errors = {}
    for name, m in plan.metrics.items():
        try:
            _check_measure(m, plan, allowed, fields, columns, rules)
        except ValueError as exc:
            errors[name] = str(exc)
    for name, m in plan.metrics.items():
        if name in errors or m.numerator in errors:
            continue
        try:
            base = plan.metrics.get(m.numerator)
            if base and len(base.filters) == 1:
                condition = base.filters[0]
                if (
                    condition.field in m.required_fields
                    and not any(p.field == condition.field for p in m.filters)
                    and (condition.scope == "indicator" or condition.op == "is_null")
                ):
                    m.filters.append(
                        condition.model_copy(update={"scope": "indicator"})
                    )
                    repairs.append(
                        f"{name}: inherit numerator condition from {m.numerator}"
                    )
            _check_numerator(name, m, plan.metrics)
            _bind_ratio(m, base)
        except ValueError as exc:
            errors[name] = str(exc)
    if errors:
        raise MetricErrors(errors)
    for name, b in plan.entities.items():
        for ref in [b.canonical_key, b.display_label, b.alternate_name]:
            if ref not in fields:
                raise ValueError(f"{name}: unknown or unapproved field {ref}")
        key = tuple(b.canonical_key.split("."))
        if b.display_label.split(".")[0] != key[0]:
            raise ValueError(f"{name}: label must be on canonical model")
        if models[key[0]].get("primaryKey") != key[1]:
            if (
                b.canonical_key != b.display_label
                or b.display_label != b.alternate_name
            ):
                raise ValueError(
                    f"{name}: use the same natural role key for all three columns"
                )
    required_aliases = {}
    for i, text in rules.items():
        words = _tokens(text)
        if not words & {
            "linked",
            "aliases",
            "alias",
            "variants",
            "spellings",
            "languages",
        }:
            continue
        for edge in _edges(source):
            for parent in edge:
                if (
                    parent[0] not in allowed
                    or models[parent[0]].get("primaryKey") != parent[1]
                ):
                    continue
                for table, _ in edge - {parent}:
                    if table not in allowed or not (_tokens(table) & words):
                        continue
                    names = [
                        f"{table}.{c['name']}"
                        for c in models[table]["columns"]
                        if _name_field((table, c["name"]))
                    ]
                    if not names:
                        continue
                    parent_key = ".".join(parent)
                    bindings = [
                        b
                        for b in plan.entities.values()
                        if b.canonical_key == parent_key
                    ]
                    if not bindings:
                        raise ValueError(
                            f"Rule {i}: missing canonical entity {parent_key} for linked names"
                        )
                    if len(names) > 1:
                        if not all(b.alternate_name in names for b in bindings):
                            raise ValueError(
                                f"Rule {i}: select a supported alternate name from {names}"
                            )
                        continue
                    if required_aliases.setdefault(parent_key, names[0]) != names[0]:
                        raise ValueError(
                            f"Multiple required alias sources for {parent_key} exceed the single-alias runtime"
                        )
                    for binding in bindings:
                        # Preserve the declared parent name before installing the
                        # linked alias. An ID is not a display name for that alias.
                        if binding.display_label == parent_key:
                            labels = [
                                (parent[0], c["name"])
                                for c in models[parent[0]]["columns"]
                                if _name_field((parent[0], c["name"]))
                            ]
                            if len(labels) == 1 and binding.alternate_name == ".".join(
                                labels[0]
                            ):
                                binding.display_label = binding.alternate_name
                                repairs.append(
                                    f"Rule {i}: retained label {binding.display_label}"
                                )
                        if binding.alternate_name != names[0]:
                            repairs.append(
                                f"Rule {i}: bound {names[0]} to {parent_key}"
                            )
                            binding.alternate_name = names[0]
    # An explicit role named by policy on a validity interval is a reporting
    # dimension in its own right. Check its presence even if the plan omits it.
    for t in allowed:
        cols = {c["name"] for c in models[t]["columns"]}
        if not {"valid_from", "valid_until"} <= cols:
            continue
        for col in cols - {"valid_from", "valid_until"}:
            if any(
                re.search(
                    rf"\b{re.escape(col.replace('_', ' '))}\s+reporting\b", s, re.I
                )
                for s in rules.values()
            ):
                if not any(
                    b.canonical_key == f"{t}.{col}" for b in plan.entities.values()
                ):
                    raise ValueError(
                        f"Missing reporting role {t}.{col}. Bind it independently."
                    )

    # Verify lookup lineage before requesting any metric SQL.
    draft = plan.model_dump(exclude={"coverage"})
    for metric in draft["metrics"].values():
        metric.pop("required_fields")
        for field in (
            "grain",
            "event_time",
            "filters",
            "numerator",
            "ratio",
            "average_field",
            "population_from",
        ):
            metric.pop(field)
        metric["sql"] = ""
    bindings = compile_bindings(draft, source)["entities"]
    for name, entity in bindings.items():
        try:
            _identity(
                sqlglot.parse_one(entity["lookup"], read="postgres"),
                {t: m.get("primaryKey") for t, m in models.items()},
                _edges(source),
            )
        except ValueError as exc:
            raise ValueError(f"Entity {name}: {exc}") from exc
    return repairs


def check_metric(sql: str, requirement: Measure) -> None:
    """Check actual SQL references, ignoring comments and output aliases."""
    tree = sqlglot.parse_one(sql, read="postgres")
    seen = set()
    for scope in tree.find_all(exp.Select):
        tables = {
            t.alias_or_name: t.name
            for t in scope.find_all(exp.Table)
            if t.find_ancestor(exp.Select) is scope
        }
        for col in scope.find_all(exp.Column):
            if col.find_ancestor(exp.Select) is not scope:
                continue
            if col.table in tables:
                seen.add(f"{tables[col.table]}.{col.name}")
            elif not col.table and len(tables) == 1:
                seen.add(f"{next(iter(tables.values()))}.{col.name}")
    missing = set(requirement.required_fields) - seen
    if missing:
        raise ValueError(
            f"Missing required policy columns {sorted(missing)}. Qualify columns with table aliases."
        )
