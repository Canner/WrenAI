"""Small, operator-reviewed ontology for Wren's PostgreSQL MCP mode."""

from __future__ import annotations

import base64
import json
import unicodedata
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp

from wren._json_values import normalize_value
from wren.engine import WrenEngine

MAX_ALIASES = 10000

# Derive public instructions from the restricted catalog contract. Never
# promote arbitrary project notes or conversation text to system instructions.
REFUSAL_MESSAGE = (
    "No approved data source in this catalog supports the requested metric."
)
REPORTING_POLICY = (
    "Only use approved metrics and their documented scope. Resolve ambiguous names "
    "with the user. If no metric covers the request, do not query a substitute or "
    "give a number. Explicitly tell the user in their language: " + REFUSAL_MESSAGE
)


def _unsupported(metric: str | None = None) -> dict:
    result = {
        "status": "unsupported",
        "reason": "NO_APPROVED_DATA_SOURCE",
        "message": REFUSAL_MESSAGE,
    }
    if metric is not None:
        result["metric"] = metric
    return result


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Entity(_Spec):
    description: str
    lookup: str


class Metric(_Spec):
    description: str
    unit: str
    entity: str
    sql: str


class DatasetScope(_Spec):
    """Reviewed source metadata. Only expose a complete, verified domain."""

    column: str = Field(min_length=1)
    values: set[str] = Field(min_length=1, max_length=100)
    population: str = Field(min_length=1, max_length=500)
    source: str = Field(min_length=1, max_length=500)


class Catalog(_Spec):
    dataset_scope: dict[str, DatasetScope] = Field(default_factory=dict)
    approved_models: set[str]
    entities: dict[str, Entity] = Field(min_length=1)
    metrics: dict[str, Metric] = Field(min_length=1)


def _normalize(name: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", name.casefold()) if c.isalnum()
    )


def _score(term: str, alias: str) -> float:
    if term == alias:
        return 1.0
    if len(term) >= 2 and term in alias:
        return 0.95
    if min(len(term), len(alias)) < 5:
        return 0.0
    return min(0.94, SequenceMatcher(None, term, alias, autojunk=False).ratio())


def _identifier_key(value: str) -> str:
    # Normalize width and case without discarding significant punctuation or zeros.
    return unicodedata.normalize("NFKC", value).strip().casefold()


def resolve_candidates(name: str, rows, *, typed: bool = False) -> dict:
    term = _normalize(name)
    if not term or len(term) > 200:
        raise ValueError("Unknown entity or invalid name")
    identifier = _identifier_key(name)
    numbered = typed and any(ch.isdecimal() for ch in identifier)

    def similarity(value: str, exact_only: bool) -> float:
        if typed and (numbered or exact_only or any(ch.isdecimal() for ch in value)):
            return float(identifier == _identifier_key(value))
        return _score(term, _normalize(value))

    candidates = {}
    for row in rows:
        key = row["entity_id"]
        if type(key) not in (int, str) or not row["label"]:
            continue
        score = max(
            similarity(str(row["label"]), row.get("label_identifier", False)),
            similarity(str(row["alias_name"]), row.get("identifier", False))
            if row["alias_name"] is not None
            else 0.0,
        )
        if score >= 0.85 and score > candidates.get(key, {}).get("score", 0):
            candidates[key] = {"id": key, "label": row["label"], "score": score}
    matches = sorted(candidates.values(), key=lambda x: (-x["score"], x["label"]))
    exact = [m for m in matches if m["score"] == 1.0]
    matches = exact or matches
    status = (
        "not_found" if not matches else "ambiguous" if len(matches) > 1 else "resolved"
    )
    return {"status": status, "candidates": matches[:10]}


def _template(sql: str, allowed: set[str], params: set[str]) -> exp.Select:
    statements = sqlglot.parse(sql, read="postgres")
    tree = statements[0]
    if (
        len(statements) != 1
        or not isinstance(tree, exp.Select)
        or tree.find(exp.DML, exp.DDL, exp.Into)
    ):
        raise ValueError("Expected a single SELECT")
    tables = list(tree.find_all(exp.Table))
    if not tables or any(t.db or t.catalog or t.name not in allowed for t in tables):
        raise ValueError("Use only approved MDL models")
    if {p.name for p in tree.find_all(exp.Placeholder)} != params:
        raise ValueError(f"Expected parameters {sorted(params)}")
    return tree


def _fact_model(tree):
    source = tree.args.get("from_")
    return source.this.name if source and isinstance(source.this, exp.Table) else None


def _bind(tree, bindings):
    return tree.transform(
        lambda node: (
            exp.convert(bindings[node.name])
            if isinstance(node, exp.Placeholder)
            else node
        )
    )


class Ontology:
    """Load trusted definitions once. Validate IDs against reviewed lookups. Never accept caller SQL."""

    def __init__(self, engine: WrenEngine, path: Path):
        self.engine = engine
        self.catalog = Catalog.model_validate(
            yaml.safe_load(path.read_text(encoding="utf-8"))
        )
        manifest = json.loads(base64.b64decode(engine.manifest_str))
        self._column_types = {
            (m["name"], c["name"]): c.get("type", "").lower()
            for m in manifest["models"]
            for c in m.get("columns", [])
        }
        models = {m["name"] for m in manifest["models"] if m.get("tableReference")}
        allowed = self.catalog.approved_models
        if not allowed <= models:
            raise ValueError(f"Unknown or non-table models: {sorted(allowed - models)}")
        for model, scope in self.catalog.dataset_scope.items():
            if model not in allowed or not any(
                m["name"] == model
                and any(
                    c["name"] == scope.column
                    and not c.get("isCalculated")
                    and not c.get("relationship")
                    for c in m.get("columns", [])
                )
                for m in manifest["models"]
            ):
                raise ValueError(
                    f"Unknown or unapproved scope column {model}.{scope.column}"
                )
        self.lookups = {
            k: _template(e.lookup, allowed, set())
            for k, e in self.catalog.entities.items()
        }
        self.queries = {}
        for key, m in self.catalog.metrics.items():
            if m.entity not in self.lookups:
                raise ValueError(f"Unknown entity for {key}")
            self.queries[key] = _template(m.sql, allowed, {"start", "end", "entity"})

    def _entity_probe(self, entity):
        """Use a synthetic ID of the lookup key's type. Never fetch sample rows."""
        lookup = self.lookups[entity]
        key = next(
            (item for item in lookup.expressions if item.alias_or_name == "entity_id"),
            None,
        )
        if not isinstance(key, exp.Alias) or not isinstance(key.this, exp.Column):
            return None
        tables = [
            t.name
            for t in lookup.find_all(exp.Table)
            if not key.this.table or t.alias_or_name == key.this.table
        ]
        if len(tables) != 1:
            return None
        dtype = self._column_types.get((tables[0], key.this.name))
        if dtype in {"int", "integer", "bigint", "smallint", "int2", "int4", "int8"}:
            return 1
        if dtype in {"varchar", "text", "string", "char"}:
            return "probe"
        return None

    def validate_execution(self):
        """Check unfiltered and typed entity paths without returning rows."""
        for kind, templates in (("lookup", self.lookups), ("metric", self.queries)):
            for key, tree in templates.items():
                probes = [None]
                if kind == "metric":
                    probe = self._entity_probe(self.catalog.metrics[key].entity)
                    if probe is not None:
                        probes.append(probe)
                for entity in probes:
                    query = _bind(
                        tree,
                        {"start": "2000-01-01", "end": "2000-01-02", "entity": entity},
                    )
                    try:
                        self.engine.dry_run(query.sql(dialect="postgres"))
                    except Exception:
                        # Database errors can contain credentials, SQL or server details.
                        path = " with bound entity" if entity is not None else ""
                        raise ValueError(
                            f"PostgreSQL rejected {kind} {key} during dry run{path}. Check joins, types and aggregation"
                        ) from None

    def _verified_scopes(self):
        result = {}
        for model, scope in self.catalog.dataset_scope.items():
            limit = len(scope.values) + 1
            query = (
                exp.select(exp.column(scope.column, quoted=True).as_("scope_value"))
                .distinct()
                .from_(exp.Table(this=exp.to_identifier(model, quoted=True)))
                .limit(limit)
            )
            rows = self.engine.query(
                query.sql(dialect="postgres"), limit=limit
            ).to_pylist()
            if {row["scope_value"] for row in rows} == scope.values:
                result[model] = scope.model_dump(mode="json")
        return result

    def scope_instructions(self) -> str:
        """Supply the verified population at MCP initialization, before any tool call."""
        scopes = self._verified_scopes()
        grouped = {}
        for key, tree in self.queries.items():
            model = _fact_model(tree)
            if model in scopes:
                grouped.setdefault(model, []).append(key)
        if not grouped:
            return ""
        facts = [
            {
                "metrics": keys,
                "population": scopes[model]["population"],
                "column": scopes[model]["column"],
                "values": sorted(scopes[model]["values"]),
            }
            for model, keys in grouped.items()
        ]
        return (
            "Dataset scope at startup (metadata only). For a request matching the entire "
            "population, use query_metric without an extra population filter. Never infer "
            "support for a subset. Check list_concepts for current scope. "
            + json.dumps(facts, ensure_ascii=False)
        )

    def policy_instructions(self) -> str:
        """Expose only the reviewed catalog's allowlist and execution rules."""
        return (
            REPORTING_POLICY
            + " Approved sources (metadata only): "
            + json.dumps(sorted(self.catalog.approved_models), ensure_ascii=False)
        )

    def list_concepts(self, requested_metric: str | None = None) -> dict:
        """List supported metrics and verified populations. Optionally check an exact catalog key with requested_metric before execution. A matching population already covers the entire fact table. Query its total without an extra filter. Decline unsupported subsets."""
        # A free-text name may refer to an approved metric under another key.
        # Return the vocabulary without probing the database on a lookup miss.
        missing = requested_metric is not None and requested_metric not in self.queries
        scopes = {} if missing else self._verified_scopes()
        metrics = {}
        for key, spec in self.catalog.metrics.items():
            info = spec.model_dump(exclude={"sql"})
            model = _fact_model(self.queries[key])
            if model in scopes:
                info["dataset_scope"] = scopes[model]
            metrics[key] = info
        listing = {
            "entities": {k: v.description for k, v in self.catalog.entities.items()},
            "metrics": metrics,
            "policy": {
                "approved_models": sorted(self.catalog.approved_models),
                "instructions": REPORTING_POLICY,
                "unsupported_metric": _unsupported(),
            },
        }
        if missing:
            listing.update(
                status="unknown_metric_key",
                requested_metric=requested_metric,
                message=(
                    "Check the listed metric definitions for an equivalent before "
                    "using the unsupported_metric refusal."
                ),
            )
        return listing

    def _lookup_rows(self, entity):
        rows = self.engine.query(
            self.lookups[entity].sql(dialect="postgres"), limit=MAX_ALIASES + 1
        ).to_pylist()
        if len(rows) > MAX_ALIASES:
            raise ValueError("Lookup too large for in-memory matching")
        return rows

    def resolve_entity(self, entity: str, name: str) -> dict:
        """Look up a name across aliases. Pass the resolved candidate id to query_metric as entity_id. Ask the user when ambiguous."""
        if entity not in self.lookups:
            raise ValueError("Unknown entity or invalid name")
        return resolve_candidates(name, self._lookup_rows(entity))

    def query_metric(
        self,
        metric: str,
        start: date,
        end: date,
        entity_name: str | None = None,
        *,
        entity_id: str | int | None = None,
    ) -> dict:
        """Compute an approved metric for [start, end). Use entity_id for the exact id returned by resolve_entity, or entity_name for the original name, never both. Never guess ambiguous matches. Omit both for totals over the documented dataset scope."""
        if metric not in self.queries:
            return _unsupported(metric)
        if start >= end:
            raise ValueError("End must follow start")
        spec = self.catalog.metrics[metric]
        key = None
        if entity_id is not None:
            if entity_name is not None:
                raise ValueError("Supply either entity_name or entity_id")
            if type(entity_id) not in (str, int) or not str(entity_id).strip():
                raise ValueError("Invalid entity_id")
            if not any(
                type(row["entity_id"]) is type(entity_id)
                and row["entity_id"] == entity_id
                and row["label"]
                for row in self._lookup_rows(spec.entity)
            ):
                return {"status": "not_found", "candidates": []}
            key = entity_id
        elif entity_name is not None:
            resolution = self.resolve_entity(spec.entity, entity_name)
            if resolution["status"] != "resolved":
                return resolution
            key = resolution["candidates"][0]["id"]
        bindings = {"start": start.isoformat(), "end": end.isoformat(), "entity": key}
        tree = _bind(self.queries[metric], bindings)
        data = self.engine.query(tree.sql(dialect="postgres"), limit=2).to_pylist()
        if len(data) != 1 or set(data[0]) != {"value"}:
            raise ValueError("Metric must return one value column and one row")
        value = normalize_value(data[0]["value"])
        return {
            "status": "ok" if value is not None else "no_data",
            "metric": metric,
            "unit": spec.unit,
            "value": value,
            "entity_id": key,
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
