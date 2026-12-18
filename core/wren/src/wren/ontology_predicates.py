"""Policy-backed row filters and aggregate indicators, distinct from MDL join keys."""

from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator


class Predicate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    field: str
    scope: Literal["where", "indicator"]
    op: Literal["=", "!=", ">", ">=", "<", "<=", "is_null", "is_not_null"]
    value: str | int | float | bool | None = None

    @model_validator(mode="after")
    def validate_operand(self):
        if self.op in ("is_null", "is_not_null"):
            if self.value is not None:
                raise ValueError("Null tests have no operand")
        elif (
            self.value is None
            or isinstance(self.value, str)
            and (
                not self.value.strip()
                or self.value.strip().lower() == "null"
                or re.fullmatch(r"[a-zA-Z_]\w*\.\w+", self.value)
            )
        ):
            raise ValueError(
                "Use is_null for missing values. Keep column joins and entity bindings out of filters"
            )
        elif isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("Expected finite literal")
        return self

    def signature(self):
        kind = (
            "number" if type(self.value) in (int, float) else type(self.value).__name__
        )
        return self.scope, self.field, self.op, kind, self.value

    def check_evidence(self, columns, rules):
        if self.field not in columns:
            raise ValueError(f"Unknown predicate field {self.field}")
        dtype = columns[self.field].upper()
        if self.value is None:
            pattern = (
                r"missing|null|absent|unrecorded|unknown"
                if self.op == "is_null"
                else r"recorded|non[- ]?null|not null|present|known"
            )
        else:
            numeric = dtype.startswith(
                (
                    "INT",
                    "BIGINT",
                    "SMALLINT",
                    "FLOAT",
                    "DOUBLE",
                    "DECIMAL",
                    "REAL",
                    "NUMERIC",
                )
            )
            if numeric != (type(self.value) in (int, float)) or dtype.startswith(
                "BOOL"
            ) != isinstance(self.value, bool):
                raise ValueError(f"Use a {dtype} literal for {self.field}")
            pattern = re.escape(str(self.value))
            if numeric:
                pattern = rf"(?<![.\d]){pattern}(?![.]\d)"
        if self.value is None:
            column = self.field.split(".")[-1].lower()
            rules = [
                line
                for line in rules
                if column in line.lower() or column.replace("_", " ") in line.lower()
            ]
        if not any(
            re.search(rf"(?<!\w)(?:{pattern})(?!\w)", line, re.I) for line in rules
        ):
            raise ValueError(
                f"Missing policy evidence for {self.field} {self.op} {self.value}"
            )


def simplify_predicates(predicates: list[Predicate]) -> list[Predicate]:
    """Simplify each conjunction separately, preserving SQL NULL semantics."""
    unique = {p.signature(): p for p in predicates}
    groups = {}
    for p in unique.values():
        groups.setdefault((p.scope, p.field), []).append(p)
    omit = set()
    for (scope, field), group in groups.items():
        if len(group) < 2:
            continue
        if any(p.op == "is_null" for p in group):
            raise ValueError(f"Contradictory null test on {field}")
        # Every comparison rejects NULL under SQL three-valued WHERE semantics.
        # SUM(NULL) and SUM(FALSE::int) differ for all-null groups.
        if scope == "where" or any(
            p.scope == "where" and p.field == field and p.op != "is_null"
            for p in unique.values()
        ):
            omit.update(p.signature() for p in group if p.op == "is_not_null")
        numeric = [p for p in group if type(p.value) in (int, float)]
        lower = max(
            (p for p in numeric if p.op in (">", ">=")),
            key=lambda p: (p.value, p.op == ">"),
            default=None,
        )
        upper = min(
            (p for p in numeric if p.op in ("<", "<=")),
            key=lambda p: (p.value, p.op == "<="),
            default=None,
        )
        if (
            lower
            and upper
            and (
                lower.value > upper.value
                or (lower.value == upper.value and (lower.op == ">" or upper.op == "<"))
            )
        ):
            raise ValueError(f"Contradictory bounds on {field}")
        for p in numeric:
            if (p.op in ("<", "<=") and p != upper) or (
                p.op in (">", ">=") and p != lower
            ):
                omit.add(p.signature())
        equal = [p for p in group if p.op == "="]
        if len(equal) > 1 or (
            equal and any(p.op == "!=" and p.value == equal[0].value for p in group)
        ):
            raise ValueError(f"Contradictory equality on {field}")
        if equal and equal[0] in numeric:
            value = equal[0].value
            for p in numeric:
                if p.op == "=":
                    continue
                if not {
                    "<": value < p.value,
                    "<=": value <= p.value,
                    ">": value > p.value,
                    ">=": value >= p.value,
                    "!=": value != p.value,
                }[p.op]:
                    raise ValueError(f"Contradictory equality on {field}")
                omit.add(p.signature())
    return [p for k, p in unique.items() if k not in omit]
