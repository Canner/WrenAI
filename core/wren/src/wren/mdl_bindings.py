"""Name resolution and bounded scalar cube queries using embedded MDL metadata."""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated

import sqlglot
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from wren._json_values import normalize_value
from wren.ontology import MAX_ALIASES, resolve_candidates

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class Entity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Identifier
    source: Identifier
    id: Identifier
    label: Identifier
    aliases: list[Identifier] = Field(default_factory=list)
    identifiers: list[Identifier] = Field(default_factory=list)


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Identifier
    cube: Identifier
    measure: Identifier
    entity: Identifier
    dimension: Identifier
    date: Identifier
    unit: Annotated[str, Field(min_length=1, max_length=64)]


def _index(items):
    result = {}
    for item in items:
        if item.name in result:
            raise ValueError(f"Duplicate MDL metadata name: {item.name}")
        result[item.name] = item
    return result


def validate_bindings(manifest: dict):
    entities = _index(
        TypeAdapter(list[Entity]).validate_python(manifest.get("entities", []))
    )
    bindings = _index(
        TypeAdapter(list[Binding]).validate_python(manifest.get("bindings", []))
    )
    sources = {
        m["name"]: {
            col["name"]
            for col in m["columns"]
            if not col.get("isHidden") and not col.get("relationship")
        }
        for m in manifest.get("models", [])
    }
    views = {v["name"]: v["statement"] for v in manifest.get("views", [])}
    for entity in entities.values():
        if entity.source in views:
            tree = sqlglot.parse_one(views[entity.source], read="postgres")
            sources[entity.source] = set(tree.named_selects)
        missing = {
            entity.id,
            entity.label,
            *entity.aliases,
            *entity.identifiers,
        } - sources.get(entity.source, set())
        if missing:
            raise ValueError(
                f"{entity.name}: missing explicit columns in {entity.source}: {sorted(missing)}"
            )
    cubes = {c["name"]: c for c in manifest.get("cubes", [])}
    for b in bindings.values():
        if b.entity not in entities or b.cube not in cubes:
            raise ValueError(f"{b.name}: unknown entity or cube")
        cube = cubes[b.cube]
        dims = {d["name"]: d for d in cube.get("dimensions", [])}
        if b.measure not in {m["name"] for m in cube.get("measures", [])}:
            raise ValueError(f"{b.name}: unknown measure")
        if b.date not in dims:
            periods = [
                td.get("expression")
                for td in cube.get("timeDimensions", [])
                if td["name"] == b.date and td.get("expression")
            ]
            matches = [
                d["name"]
                for d in dims.values()
                if d.get("type", "").upper() == "DATE"
                and periods == [d.get("expression")]
            ]
            if len(matches) != 1:
                raise ValueError(f"{b.name}: expected one matching DATE dimension")
            b.date = matches[0]
        if b.dimension not in dims or b.date not in dims or b.dimension == b.date:
            raise ValueError(f"{b.name}: invalid entity or date dimension")
        if dims[b.date].get("type", "").upper() != "DATE":
            raise ValueError(f"{b.name}: expected DATE dimension")
    return entities, bindings


class BoundMetrics:
    def __init__(self, engine, manifest: dict):
        self.engine = engine
        self.manifest = json.dumps(manifest)
        self.entities, self.bindings = validate_bindings(manifest)

    def _lookup_rows(self, entity: str):
        spec = self.entities[entity]
        fields = dict.fromkeys([spec.id, spec.label, *spec.aliases, *spec.identifiers])
        columns = ", ".join(f'"{key}"' for key in fields)
        rows = self.engine.query(
            f'SELECT DISTINCT {columns} FROM "{spec.source}"', limit=MAX_ALIASES + 1
        ).to_pylist()
        if len(rows) > MAX_ALIASES:
            raise ValueError("Lookup too large for in-memory matching")
        aliases = dict.fromkeys([*spec.aliases, *spec.identifiers])
        aliases.pop(spec.label, None)
        for row in rows:
            for field in aliases or [spec.label]:
                yield {
                    "entity_id": row[spec.id],
                    "identifier": field == spec.id or field in spec.identifiers,
                    "label_identifier": spec.label == spec.id
                    or spec.label in spec.identifiers,
                    "label": row[spec.label],
                    "alias_name": str(row[field]) if row[field] is not None else None,
                }

    def metric_instructions(self) -> str:
        catalog = ", ".join(
            f"{b.name} (entity={b.entity})" for b in self.bindings.values()
        )
        return (
            f"Supported metrics only: {catalog}. Before any lookup, check that the "
            "requested measure is supported. Refuse unsupported measures without "
            "calling tools. Never substitute another measure or treat a measure as a name. "
            "For metric questions call query_metric directly with the original name "
            "or code. The metric determines the entity type, even for unfamiliar codes."
        )

    def validate_metric(self, metric: str) -> dict | None:
        if metric not in self.bindings:
            return {
                "status": "unsupported",
                "reason": "NO_APPROVED_DATA_SOURCE",
                "available_metrics": sorted(self.bindings),
            }
        return None

    def resolve_entity(
        self, entity: str | None = None, name: str = "", *, metric: str | None = None
    ) -> dict:
        """For metric lookups pass metric and name. Use entity only for standalone directory searches."""
        if metric is not None:
            if refusal := self.validate_metric(metric):
                return refusal
            entity = self.bindings[metric].entity
        if entity not in self.entities:
            raise ValueError("Unknown entity")
        return resolve_candidates(name, self._lookup_rows(entity), typed=True)

    def query_metric(
        self, metric: str, start: str, end: str, entity_name: str | None = None
    ) -> dict:
        """Query a bound metric for [start, end) using the original name. Omit entity_name only for totals."""
        from wren_core import cube_query_to_sql  # noqa: PLC0415

        if refusal := self.validate_metric(metric):
            return refusal
        lo, hi = date.fromisoformat(start), date.fromisoformat(end)
        if lo >= hi:
            raise ValueError("Expected start before end")
        b = self.bindings[metric]
        filters = [
            {"dimension": b.date, "operator": op, "value": v.isoformat()}
            for op, v in (("gte", lo), ("lt", hi))
        ]
        resolved = {}
        if entity_name is not None:
            result = self.resolve_entity(name=entity_name, metric=metric)
            if result["status"] != "resolved":
                return result
            key = result["candidates"][0]["id"]
            filters.append({"dimension": b.dimension, "operator": "eq", "value": key})
            resolved[b.dimension] = key
        query = {"cube": b.cube, "measures": [b.measure], "filters": filters}
        sql = cube_query_to_sql(json.dumps(query), self.manifest)
        rows = self.engine.query(sql).to_pylist()
        if len(rows) != 1:
            raise ValueError("Expected a scalar cube result")
        value = normalize_value(rows[0][b.measure])
        return {
            "status": "ok" if value is not None else "no_data",
            "value": value,
            "unit": b.unit,
            "filters": resolved,
        }
