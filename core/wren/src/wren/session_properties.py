"""The ``--session-property`` option shared by the query commands and the server."""

from __future__ import annotations

import re
from typing import Annotated, Optional

import typer

SessionPropertyOpt = Annotated[
    Optional[list[str]],
    typer.Option(
        "--session-property",
        metavar="NAME=VALUE",
        help=(
            "Repeatable. Value for the row- and column-level access rules in the "
            "MDL, as a SQL literal: \"session_region='EMEA'\" or session_level=3."
        ),
    ),
]

_SCALAR = r"(?:'(?:[^']|'')*'|\d+(?:\.\d+)?|true|false)"
# Only row-level rules take a list, and the engine refuses a negative number there.
_LITERAL = re.compile(
    rf"-?\d+(?:\.\d+)?|{_SCALAR}|(?:array\s*)?\[\s*{_SCALAR}(?:\s*,\s*{_SCALAR})*\s*\]",
    re.IGNORECASE | re.ASCII,
)


def parse_session_properties(entries: list[str] | None) -> dict[str, str]:
    """Parse repeated ``NAME=VALUE`` entries.

    A rule whose optional property is absent or empty is skipped, and a column
    rule compares the value as written, so a malformed entry could show more data
    than intended. Refuse it here instead of passing it on.
    """
    properties: dict[str, str] = {}
    for entry in entries or []:
        name, separator, value = entry.partition("=")
        # The engine looks names up in lower case.
        name, value = name.strip().lower(), value.strip()
        if not separator or not name:
            raise typer.BadParameter(
                f"Expected --session-property NAME=VALUE, got {entry!r}."
            )
        if name in properties:
            raise typer.BadParameter(f"Session property '{name}' is given twice.")
        if not _LITERAL.fullmatch(value):
            raise typer.BadParameter(
                f"Session property '{name}' needs a SQL literal: quoted text, a "
                "number, true, false or a list of these (no negative numbers in a "
                "list). Text keeps its single "
                f"quotes: --session-property \"{name}='EMEA'\""
            )
        properties[name] = value
    return properties


def engine_kwargs(properties: dict[str, str]) -> dict:
    """Arguments a ``WrenEngine`` call needs for the access rules to apply."""
    return {"properties": properties} if properties else {}


def rule_property_names(manifest: dict) -> set[str]:
    """Lower-case names of the session properties the manifest's access rules use."""
    rules = []
    for model in manifest.get("models") or []:
        rules += model.get("rowLevelAccessControls") or []
        for column in model.get("columns") or []:
            rules.append(column.get("columnLevelAccessControl") or {})
    return {
        prop["name"].lower()
        for rule in rules
        for prop in rule.get("requiredProperties") or []
    }
