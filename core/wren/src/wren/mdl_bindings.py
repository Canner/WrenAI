"""Name resolution and bounded scalar cube queries using embedded MDL metadata."""

from __future__ import annotations

from typing import Annotated

import sqlglot
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class Entity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Identifier
    source: Identifier
    id: Identifier
    label: Identifier
    aliases: list[Identifier] = Field(default_factory=list)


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
        missing = {entity.id, entity.label, *entity.aliases} - sources.get(
            entity.source, set()
        )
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
