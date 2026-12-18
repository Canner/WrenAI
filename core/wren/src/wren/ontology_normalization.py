"""Normalize structural MDL references before strict requirement validation."""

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
    for metric in result["metrics"].values():
        if not isinstance(metric, dict) or not all(
            isinstance(metric.get(k), str) for k in ("entity", "event_time", "grain")
        ):
            continue
        binding = result["entities"].get(metric["entity"])
        if not isinstance(binding, dict) or not isinstance(
            binding.get("canonical_key"), str
        ):
            continue
        key = binding["canonical_key"]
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
        if (
            "sum" in description
            and "distinct" not in description
            and "count(" not in description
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
            required = [
                x
                for x in required
                if x not in ids or x in (key, event) or x in description
            ]
        metric["required_fields"] = list(dict.fromkeys(required))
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
        metric["filters"] = [
            p for p in filters if not _structural(p, fields, joins, interval)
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
