"""Reconcile ratio operands with independently queryable base measures."""

import re

from wren.ontology_predicates import Predicate


def _same_scope(a, b):
    return (a.grain, a.entity, a.event_time) == (b.grain, b.entity, b.event_time)


def _qualifiers(metric):
    return [p for p in metric.filters if p.scope == "indicator"]


def _condition_hint(rate):
    """Recover only explicit, simple conditions on the named field."""
    found = []
    for field in rate.required_fields:
        column = re.escape(field.split(".")[-1])
        if re.search(
            rf"\bmissing\s+(?:\w+\.)?{column}\b|\b{column}\s+is\s+null\b",
            rate.description,
            re.I,
        ):
            found.append(Predicate(scope="indicator", field=field, op="is_null"))
        for op, number in re.findall(
            rf"\b{column}\s*(>=|<=|>|<|(?:of\s+)?at least|(?:of\s+)?at most)\s*(-?\d+(?:\.\d+)?)\b",
            rate.description.lower(),
        ):
            found.append(
                Predicate(
                    scope="indicator",
                    field=field,
                    op=">="
                    if op.endswith("least")
                    else "<="
                    if op.endswith("most")
                    else op,
                    value=float(number) if "." in number else int(number),
                )
            )
    return found[0] if len(found) == 1 else None


def _complete_indicator(metric):
    # A non-null denominator guard alone cannot identify a conditional numerator.
    r = metric.ratio
    meaningful = [
        p
        for p in _qualifiers(metric)
        if not (
            r.denominator == "count_non_null"
            and p.field == r.denominator_field
            and p.op == "is_not_null"
        )
    ]
    if not meaningful:
        hint = _condition_hint(metric)
        if hint and hint not in metric.filters:
            metric.filters.append(hint)


def _sum_unit(field, text):
    suffix = field.split(".")[-1].split("_")[-1]
    if suffix.lower() in {
        "hours",
        "minutes",
        "seconds",
        "days",
        "miles",
        "units",
        "kg",
        "usd",
        "eur",
    } and re.search(rf"\b{suffix}\b", text, re.I):
        return suffix
    return None


def _component(plan, name, rate, side, rules):
    ratio = rate.ratio
    kind = getattr(ratio, side)
    field = getattr(ratio, side + "_field")
    other = ratio.denominator_field if side == "numerator" else ratio.numerator_field
    shared = [p for p in rate.filters if p.scope == "where"]
    filters = list(rate.filters) if kind == "indicator" else shared
    candidates = []
    for k, b in plan.metrics.items():
        if b.ratio or b.numerator or b.average_field or not _same_scope(rate, b):
            continue
        if kind == "sum":
            if (
                field not in b.required_fields
                or other in b.required_fields
                or b.filters != shared
            ):
                continue
            if (
                not re.search(r"\b(sum|total)\b", b.description, re.I)
                and k != field.split(".")[-1]
            ):
                continue
        elif kind == "indicator":
            if not b.filters or not set(shared) <= set(b.filters):
                continue
            terms = [
                p.model_copy(update={"scope": "indicator"})
                for p in b.filters
                if p not in shared
            ]
            if not terms or any(p.field not in rate.required_fields for p in terms):
                continue
            if _qualifiers(rate) and set(terms) != set(_qualifiers(rate)):
                continue
            if not _qualifiers(rate) and not re.search(
                rf"\b{re.escape(k)}\b", rate.description
            ):
                continue
        else:
            if not re.search(
                r"\bcount\b", b.description + " " + k.replace("_", " "), re.I
            ):
                continue
            if b.filters != shared or (
                kind == "count_non_null" and field not in b.required_fields
            ):
                continue
            if kind == "count_all" and re.search(
                r"non.null|recorded|nonmissing", b.description, re.I
            ):
                continue
        candidates.append(k)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        return None
    if kind == "sum":
        if not field or field not in rate.required_fields:
            return None
        unit = _sum_unit(field, rules)
        if not unit:
            return None
        key = field.split(".")[-1]
        description = f"Sum of {field} in {unit}"
    else:
        unit = "count"
        if kind == "indicator":
            if not _qualifiers(rate) or all(
                p.op == "is_not_null" and p.field == ratio.denominator_field
                for p in _qualifiers(rate)
            ):
                return None
            key = (
                re.sub(r"_(rate|pct|percent|percentage)(_(percent|pct))?$", "", name)
                + "_count"
            )
            description = (
                f"Count of {rate.grain} rows qualifying for {name}: "
                + " AND ".join(f"{p.field} {p.op} {p.value}" for p in _qualifiers(rate))
            )
        elif kind == "count_non_null":
            if not field or field not in rate.required_fields:
                return None
            key = field.split(".")[-1] + "_recorded_count"
            description = f"Count of recorded {field} values using COUNT(column)"
        else:
            key = rate.grain + "_row_count"
            description = f"Count of all rows of {rate.grain} using COUNT(1)"
    if key in plan.metrics:
        return None
    required = list(
        dict.fromkeys(
            [
                rate.event_time,
                *([field] if field else []),
                *(p.field for p in filters),
                *(
                    f
                    for f in rate.required_fields
                    if f.endswith((".valid_from", ".valid_until"))
                ),
            ]
        )
    )
    plan.metrics[key] = rate.model_copy(
        deep=True,
        update=dict(
            description=description,
            unit=unit,
            filters=filters,
            required_fields=required,
            numerator=None,
            ratio=None,
            average_field=None,
        ),
    )
    return key


def complete_components(plan, source):
    """Only add components backed by typed ratio operands; never generate SQL here."""
    rules = "\n".join(source["rules"])
    for name, rate in list(plan.metrics.items()):
        if not rate.ratio:
            continue
        if rate.ratio.numerator == "indicator":
            _complete_indicator(rate)
        if rate.numerator not in plan.metrics:
            rate.numerator = _component(plan, name, rate, "numerator", rules)
        base = plan.metrics.get(rate.numerator)
        if (
            base
            and rate.ratio.numerator == "indicator"
            and not _qualifiers(rate)
            and _same_scope(rate, base)
        ):
            for p in base.filters:
                if p not in rate.filters and p.field in rate.required_fields:
                    rate.filters.append(p.model_copy(update={"scope": "indicator"}))
        denominator = _component(plan, name, rate, "denominator", rules)
        for targets in plan.coverage.values():
            if name in targets:
                for ref in (rate.numerator, denominator):
                    if ref and ref not in targets:
                        targets.append(ref)
