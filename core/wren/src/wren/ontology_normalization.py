"""Normalize structural MDL references before strict requirement validation."""

import re
from copy import deepcopy

from wren.ontology_semantics import _edges


def normalize_requirements(raw, source):
    """Only rewrite known structural conditions. Leave malformed inputs for validation."""
    result = deepcopy(raw)
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("metrics"), dict)
        or not isinstance(result.get("entities"), dict)
    ):
        return result
    allowed = result.get("approved_models")
    if not isinstance(allowed, list):
        return result
    models = {m["name"]: m for m in source["models"] if m["name"] in allowed}
    fields = {f"{t}.{c['name']}" for t, m in models.items() for c in m["columns"]}
    edges = {frozenset(".".join(ref) for ref in edge) for edge in _edges(source)}
    rules = "\n".join(source.get("rules", []))
    _normalize_roles(result["entities"], fields, rules)
    ignored_dates = {}
    for table, model in models.items():
        noun = re.escape(table.removesuffix("s").replace("_", " "))
        if not re.search(rf"\bregardless of (?:the )?{noun} date\b", rules, re.I):
            continue
        dates = [
            f"{table}.{c['name']}"
            for c in model["columns"]
            if c.get("type", "").upper().startswith(("DATE", "TIMESTAMP"))
        ]
        if len(dates) == 1:
            ignored_dates[table] = dates[0]
    for metric_name, metric in result["metrics"].items():
        if not isinstance(metric, dict) or not all(
            isinstance(metric.get(k), str) for k in ("entity", "event_time", "grain")
        ):
            continue
        binding = result["entities"].get(metric["entity"])
        # Fact names are sometimes proposed as entities. Resolve an explicitly
        # required interval to the one reporting role named by policy first.
        if metric["entity"] in models and isinstance(
            metric.get("required_fields"), list
        ):
            roles = []
            for name, candidate in result["entities"].items():
                if not isinstance(candidate, dict) or not isinstance(
                    candidate.get("canonical_key"), str
                ):
                    continue
                table, _, col = candidate["canonical_key"].partition(".")
                if all(
                    f"{table}.{bound}" in metric["required_fields"]
                    for bound in ("valid_from", "valid_until")
                ) and re.search(
                    rf"\b{re.escape(col.replace('_', ' '))}\s+reporting\b", rules, re.I
                ):
                    roles.append(name)
            if len(roles) == 1 and (not binding or metric["entity"] == metric["grain"]):
                metric["entity"] = roles[0]
                binding = result["entities"][roles[0]]
        # A physical fact may still be rebound to its reporting dimension in
        # _bind_dimensions. Minimize grain identifiers even in that case.
        if binding is None and metric["entity"] == metric["grain"]:
            key = ""
        elif isinstance(binding, dict) and isinstance(
            binding.get("canonical_key"), str
        ):
            key = binding["canonical_key"]
        else:
            continue
        role = key.partition(".")[0]
        event = metric["event_time"]
        fact = event.partition(".")[0]
        grain = metric["grain"]
        required = metric.get("required_fields")
        if not isinstance(required, list) or not all(
            isinstance(x, str) for x in required
        ):
            continue
        if event not in fields or grain not in models:
            continue
        # An explicitly excluded date cannot be the reporting date. Only use
        # a parent event already selected by a sibling in the same policy.
        if ignored_dates.get(fact) == event and grain == fact:
            siblings = (
                {
                    name
                    for names in result.get("coverage", {}).values()
                    if isinstance(names, list) and metric_name in names
                    for name in names
                    if isinstance(name, str)
                }
                if isinstance(result.get("coverage"), dict)
                else set()
            )
            candidates = set()
            for name in siblings:
                sibling = result["metrics"].get(name)
                if not isinstance(sibling, dict) or not isinstance(
                    sibling.get("event_time"), str
                ):
                    continue
                other = sibling["event_time"]
                table = other.partition(".")[0]
                if (
                    table == fact
                    or other not in fields
                    or sibling.get("grain") != table
                ):
                    continue
                pk = f"{table}.{models[table].get('primaryKey')}"
                for edge in edges:
                    if pk in edge and any(
                        x.startswith(fact + ".") and x in required for x in edge
                    ):
                        candidates.add((other, edge))
            if len(candidates) == 1:
                event, _ = candidates.pop()
                fact = event.partition(".")[0]
                metric["event_time"] = event
                required = [*required, event]
        # A single declared child FK to the event's PK establishes parent attribution.
        parent = f"{fact}.{models[fact].get('primaryKey')}"
        links = [
            e
            for e in edges
            if parent in e
            and any(x.startswith(grain + ".") and x in required for x in e)
        ]
        if grain != fact and event in required and len(links) == 1 and parent in fields:
            metric["grain"] = fact
        # Primary keys identifying fact/child rows are not mandatory SQL references
        # for additive sums. Preserve filter, identity, count and distinct keys.
        description = str(metric.get("description", "")).lower()
        if re.search(r"\b(sum|total|additive)\b", description) and not re.search(
            r"\b(distinct|count|unique|minimum|maximum|min|max)\b", description
        ):
            ids = {
                f"{t}.{m['primaryKey']}"
                for t, m in models.items()
                if m.get("primaryKey")
                and (
                    t == fact
                    or any(
                        parent in e and any(x.startswith(t + ".") for x in e)
                        for e in edges
                    )
                )
            }
            protected = [key, event, metric.get("average_field")]
            ratio = metric.get("ratio")
            if isinstance(ratio, dict):
                protected.extend(
                    [ratio.get("numerator_field"), ratio.get("denominator_field")]
                )
            if isinstance(metric.get("filters"), list):
                protected.extend(
                    p.get("field")
                    for p in metric["filters"]
                    if isinstance(p, dict)
                    and not (isinstance(p.get("value"), str) and p["value"] in fields)
                )
            required = [
                x
                for x in required
                if x not in ids or x in protected or x.lower() in description
            ]
        # Ignore a child timestamp only for parent-attributed measures with
        # an explicit policy exclusion and a declared child-to-parent link.
        for child, date in ignored_dates.items():
            if child == fact or date not in required or parent not in fields:
                continue
            if any(
                parent in edge
                and any(ref.startswith(child + ".") and ref in required for ref in edge)
                for edge in edges
            ):
                required = [ref for ref in required if ref != date]
        metric["required_fields"] = list(dict.fromkeys(required))
        if not metric.get("ratio") and not metric.get("average_field"):
            operands = [
                f
                for f in metric["required_fields"]
                if f in fields
                and re.search(
                    rf"\b(?:avg|mean|average)\s*(?:\(\s*|of\s+)?(?:recorded\s+)?(?:\w+\.)?{re.escape(f.split('.')[-1])}\b",
                    description,
                    re.I,
                )
            ]
            if len(operands) == 1:
                metric["average_field"] = operands[0]
        filters = metric.get("filters")
        if not isinstance(filters, list):
            continue
        start, end = f"{role}.valid_from", f"{role}.valid_until"
        interval = set()
        if {start, end, key} <= fields and role != fact:
            interval = {
                (event, ">=", start),
                (start, "<=", event),
                (event, "<", end),
                (end, ">", event),
            }
            if any(
                isinstance(p, dict)
                and p.get("scope") == "where"
                and (p.get("field"), p.get("op"), p.get("value")) in tuple(interval)
                for p in filters
            ):
                interval.add((end, "is_null", None))
        joins = edges.copy()
        if interval:
            for field in required:
                table, _, col = field.partition(".")
                other = f"{role}.{col}"
                if (
                    table == fact
                    and other in required
                    and other not in (key, start, end)
                ):
                    joins.add(frozenset((field, other)))
        entity_keys = {key}
        for edge in edges:
            if key in edge:
                entity_keys.update(edge)
        metric["filters"] = [
            p
            for p in filters
            if not _structural(p, fields, joins, interval)
            and not _entity_placeholder(p, entity_keys, rules)
        ]
    return result


def _structural(p, fields, joins, interval):
    if (
        not isinstance(p, dict)
        or p.get("scope") != "where"
        or p.keys() - {"field", "scope", "op", "value"}
    ):
        return False
    field, op, value = p.get("field"), p.get("op"), p.get("value")
    if not isinstance(field, str) or field not in fields:
        return False
    if (field, op, value) in tuple(interval):
        return True
    return (
        op == "="
        and isinstance(value, str)
        and value in fields
        and frozenset((field, value)) in joins
    )


def _normalize_roles(entities, fields, rules):
    """Only promote a unique policy-named reporting role on a validity table."""
    for b in entities.values():
        if not isinstance(b, dict) or not isinstance(b.get("canonical_key"), str):
            continue
        table = b["canonical_key"].partition(".")[0]
        if not {f"{table}.valid_from", f"{table}.valid_until"} <= fields:
            continue
        roles = [
            ref
            for ref in fields
            if ref.startswith(table + ".")
            and re.search(
                rf"\b{re.escape(ref.split('.')[-1].replace('_', ' '))}\s+reporting\b",
                rules,
                re.I,
            )
        ]
        if len(roles) != 1:
            continue
        role = roles[0]
        # The holder is its own identity. The site it manages is not an alias,
        # even when a separate site binding appears in the same draft.
        if b["canonical_key"] == role:
            b.update(display_label=role, alternate_name=role)
        elif role in (b.get("alternate_name"), b.get("display_label")) and not any(
            isinstance(other, dict) and other.get("canonical_key") == role
            for other in entities.values()
        ):
            b.update(canonical_key=role, display_label=role, alternate_name=role)


def _entity_placeholder(p, keys, rules):
    if (
        not isinstance(p, dict)
        or p.get("scope") != "where"
        or not isinstance(p.get("field"), str)
        or p["field"] not in keys
    ):
        return False
    value = p.get("value")
    if p.get("op") == "is_not_null" and value is None:
        # Entity selection is optional; do not invent mandatory key filters.
        return not any(
            p["field"].partition(".")[2].lower() in line.lower()
            and re.search(
                r"\b(?:missing|present|non[- ]?null|not null|exclude|without|known)\b",
                line,
                re.I,
            )
            for line in rules.splitlines()
        )
    return (
        p.get("op") == "="
        and isinstance(value, str)
        and value not in rules
        and (value == ":entity" or bool(re.fullmatch(r"<[\w ]+>", value)))
    )
