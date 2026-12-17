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
