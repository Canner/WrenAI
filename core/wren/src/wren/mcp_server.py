"""FastMCP server exposing WrenEngine query + context/knowledge tools.

Named ``mcp_server.py`` (not a ``mcp/`` package) so it never shadows the
top-level ``mcp`` SDK package on import. This module imports the SDK at
module scope — callers must only import it from inside a command body that
has already verified the ``mcp`` extra is installed (see ``serve_cli.py``).
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from loguru import logger
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from wren._json_values import normalize_value

DEFAULT_ROW_LIMIT = 1000
MAX_ROW_LIMIT = 10000


@dataclass
class ServeContext:
    """Shared state captured once at startup and used by every tool handler."""

    project: Path
    engine: Any  # wren.engine.WrenEngine
    allow_write: bool
    no_connect: bool
    ontology: Path | None = None


def _memory_path(ctx: ServeContext) -> str:
    """Return the project-local memory path derived solely from ctx.project."""
    return str(ctx.project / ".wren" / "memory")


def _table_to_result(table, *, truncated: bool) -> dict:
    """Serialize a pyarrow.Table into the MCP result shape."""
    columns = [f.name for f in table.schema]
    rows = [
        {col: normalize_value(val) for col, val in row.items()}
        for row in table.to_pylist()
    ]
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
    }


def _query_with_limit_probe(ctx: ServeContext, sql: str, limit: int | None) -> dict:
    """Run arbitrary SQL with a connector-applied N+1 truncation probe.

    The connector owns dialect-specific row limiting for opaque user SQL. The
    requested limit is capped at ``MAX_ROW_LIMIT`` before the probe is applied.
    """
    if limit is not None and limit < 0:
        raise ValueError(f"run_sql limit must be non-negative, got {limit}.")
    effective_limit = DEFAULT_ROW_LIMIT if limit is None else limit
    effective_limit = min(effective_limit, MAX_ROW_LIMIT)
    table = ctx.engine.query(sql, effective_limit + 1)
    truncated = table.num_rows > effective_limit
    if truncated:
        table = table.slice(0, effective_limit)
    return _table_to_result(table, truncated=truncated)


def _query_cube_with_limit_probe(
    ctx: ServeContext, build_sql: Callable[[int], str], limit: int | None
) -> dict:
    """Run cube SQL with an embedded N+1 truncation probe.

    The generated SQL carries the row cap, and the connector receives no
    additional limit. This preserves valid ``LIMIT``/``OFFSET`` ordering for
    append-style connectors and bounds connectors that materialize results
    before Python slicing.
    """
    effective_limit = DEFAULT_ROW_LIMIT if limit is None else limit
    effective_limit = min(effective_limit, MAX_ROW_LIMIT)
    sql = build_sql(effective_limit + 1)
    table = ctx.engine.query(sql, None)
    truncated = table.num_rows > effective_limit
    if truncated:
        table = table.slice(0, effective_limit)
    return _table_to_result(table, truncated=truncated)


def _register_query_tools(mcp: FastMCP, ctx: ServeContext) -> None:
    if not ctx.no_connect:

        @mcp.tool(
            annotations=ToolAnnotations(title="Run SQL", readOnlyHint=True),
        )
        def run_sql(sql: str, limit: int | None = None) -> dict:
            """Execute a SQL query through the Wren semantic layer and return rows.

            SQL is written against MDL model names, not raw database tables.
            Applies a default cap of 1000 rows when ``limit`` is not given, and
            a hard maximum of 10000 rows regardless of the requested limit.
            Negative limits are rejected.
            """
            return _query_with_limit_probe(ctx, sql, limit)

        @mcp.tool(
            annotations=ToolAnnotations(title="Dry Run SQL", readOnlyHint=True),
        )
        def dry_run(sql: str) -> dict:
            """Validate SQL against the connected data source without returning rows.

            Cheap way to check a query is valid before calling ``run_sql``.
            Raises on failure with the engine's error message.
            """
            ctx.engine.dry_run(sql)
            return {"ok": True}

        @mcp.tool(
            annotations=ToolAnnotations(title="Query Cube", readOnlyHint=True),
        )
        def query_cube(
            cube: str | None = None,
            measures: list[str] | None = None,
            dimensions: list[str] | None = None,
            time_dimension: str | None = None,
            filters: list[str] | None = None,
            order_by: list[str] | None = None,
            limit: int | None = None,
            offset: int | None = None,
            sql_only: bool = False,
        ) -> dict:
            """Run a structured cube (metric) query and return aggregated rows.

            Mirrors ``wren cube query``. ``time_dimension`` uses the CLI spec
            format ``name:granularity[:start,end]``; ``filters`` use
            ``dim:op[:value]`` (comma-separated values for ``in``/``not_in``);
            ``order_by`` uses ``member:direction`` where direction is ``asc``
            or ``desc`` and the member must be selected by the query. Pair it
            with ``limit`` to get a genuine top-N rather than an arbitrary one.
            Set ``sql_only=True`` to see the generated SQL without executing it.
            """
            from wren_core import cube_query_to_sql  # noqa: PLC0415

            from wren import context  # noqa: PLC0415
            from wren.cube_cli import _build_cube_query  # noqa: PLC0415

            if not cube or not measures:
                raise ValueError("query_cube requires 'cube' and at least one measure.")
            if limit is not None and limit < 0:
                raise ValueError(f"query_cube limit must be non-negative, got {limit}.")

            mdl_json = json.dumps(context.build_json(ctx.project))

            def build_sql(row_limit: int | None) -> str:
                """Build cube SQL with the caller-supplied row limit.

                SQL-only requests supply the user limit; execution supplies
                the probe limit.
                """
                cube_query = _build_cube_query(
                    cube,
                    ",".join(measures),
                    ",".join(dimensions or []),
                    time_dimension,
                    filters or [],
                    order_by or [],
                    row_limit,
                    offset,
                )
                return cube_query_to_sql(json.dumps(cube_query), mdl_json)

            if sql_only:
                return {"sql": build_sql(limit)}

            return _query_cube_with_limit_probe(ctx, build_sql, limit)

    @mcp.tool(
        annotations=ToolAnnotations(title="Dry Plan SQL", readOnlyHint=True),
    )
    def dry_plan(sql: str) -> str:
        """Expand SQL through the MDL semantic layer and return the target-dialect SQL.

        No database connection is used — this only shows what would run.
        """
        return ctx.engine.dry_plan(sql)


def _register_context_tools(mcp: FastMCP, ctx: ServeContext) -> None:
    @mcp.tool(
        annotations=ToolAnnotations(title="Get MDL", readOnlyHint=True),
    )
    def get_mdl() -> dict:
        """Return the full compiled MDL (models, relationships, cubes) as JSON."""
        from wren.context import build_json  # noqa: PLC0415

        return build_json(ctx.project)

    @mcp.tool(
        annotations=ToolAnnotations(title="List Models", readOnlyHint=True),
    )
    def list_models() -> dict:
        """List the semantic models available to query, with column counts.

        Returns ``{"models": [...]}``.
        """
        from wren.context import load_models  # noqa: PLC0415

        models = load_models(ctx.project)
        result = []
        for model in models:
            description = model.get("description")
            if description is None:
                description = (model.get("properties") or {}).get("description")
            result.append(
                {
                    "name": model.get("name"),
                    "description": description,
                    "column_count": len(model.get("columns", []) or []),
                }
            )
        return {"models": result}

    @mcp.tool(
        annotations=ToolAnnotations(title="Describe Model", readOnlyHint=True),
    )
    def describe_model(name: str) -> dict:
        """Describe a model's columns, primary key, ref SQL, and relationships."""
        from wren.context import load_models, load_relationships  # noqa: PLC0415

        models = load_models(ctx.project)
        model = next((m for m in models if m.get("name") == name), None)
        if model is None:
            raise ValueError(f"Model '{name}' not found.")

        columns = [
            {
                "name": col.get("name"),
                "type": col.get("type"),
                "description": col.get("description")
                or (col.get("properties") or {}).get("description"),
            }
            for col in model.get("columns", []) or []
        ]

        relationships = [
            rel
            for rel in load_relationships(ctx.project)
            if name in (rel.get("models") or [])
        ]

        return {
            "name": model.get("name"),
            "columns": columns,
            "primary_key": model.get("primary_key"),
            "ref_sql": model.get("ref_sql"),
            "relationships": relationships,
        }

    @mcp.tool(
        annotations=ToolAnnotations(title="Get Data Source", readOnlyHint=True),
    )
    def get_data_source() -> dict:
        """Return the project's configured data source (SQL dialect)."""
        from wren.context import load_project_config  # noqa: PLC0415

        return {"data_source": load_project_config(ctx.project).get("data_source")}

    @mcp.tool(
        annotations=ToolAnnotations(title="List Cubes", readOnlyHint=True),
    )
    def list_cubes() -> dict:
        """List cubes defined in the project with their measures/dimensions.

        Returns ``{"cubes": [...]}``.
        """
        from wren.context import load_cubes  # noqa: PLC0415

        cubes = load_cubes(ctx.project)
        result = []
        for cube in cubes:
            result.append(
                {
                    "name": cube.get("name"),
                    "base_object": cube.get("base_object"),
                    "measures": [
                        m.get("name")
                        for m in cube.get("measures", []) or []
                        if isinstance(m, dict) and isinstance(m.get("name"), str)
                    ],
                    "dimensions": [
                        d.get("name")
                        for d in cube.get("dimensions", []) or []
                        if isinstance(d, dict) and isinstance(d.get("name"), str)
                    ],
                    "time_dimensions": [
                        td.get("name")
                        for td in cube.get("time_dimensions", []) or []
                        if isinstance(td, dict) and isinstance(td.get("name"), str)
                    ],
                }
            )
        return {"cubes": result}

    @mcp.tool(
        annotations=ToolAnnotations(title="Describe Cube", readOnlyHint=True),
    )
    def describe_cube(name: str) -> dict:
        """Return the full definition of a cube (measures, dimensions, etc)."""
        from wren.context import load_cubes  # noqa: PLC0415

        cubes = load_cubes(ctx.project)
        cube = next((c for c in cubes if c.get("name") == name), None)
        if cube is None:
            raise ValueError(f"Cube '{name}' not found.")
        return cube

    @mcp.tool(
        annotations=ToolAnnotations(title="List Functions", readOnlyHint=True),
    )
    def list_functions() -> dict:
        """List SQL functions available for the project's data source.

        No database connection is required — functions are registered per
        data source at session-context construction time. Returns
        ``{"functions": [...]}``.
        """
        from wren.mdl import get_session_context  # noqa: PLC0415

        session = get_session_context(
            ctx.engine.manifest_str,
            ctx.engine.function_path,
            None,
            ctx.engine.data_source.name,
        )
        return {"functions": [f.to_dict() for f in session.get_available_functions()]}


def _register_knowledge_tools(mcp: FastMCP, ctx: ServeContext) -> None:
    @mcp.tool(
        annotations=ToolAnnotations(title="Get Instructions", readOnlyHint=True),
    )
    def get_instructions() -> dict:
        """Return business rules and instructions from knowledge/rules/*.md."""
        from wren.context import load_rules  # noqa: PLC0415

        content, used_legacy = load_rules(ctx.project)
        return {"instructions": content or "", "used_legacy": used_legacy}

    @mcp.tool(
        annotations=ToolAnnotations(title="Recall Queries", readOnlyHint=True),
    )
    def recall_queries(question: str, limit: int = 3) -> dict:
        """Recall confirmed NL->SQL examples similar to the given question.

        Works with the ``memory`` extra (semantic search) or falls back to a
        dependency-free token-overlap search over knowledge/sql/*.md. Returns
        ``{"matches": [...]}``.
        """
        from wren.memory.index_backend import get_index  # noqa: PLC0415

        mem_path = _memory_path(ctx)

        idx = get_index(ctx.project, mem_path)
        return {"matches": idx.search(question, limit=limit)}

    @mcp.tool(
        annotations=ToolAnnotations(title="Get Context", readOnlyHint=True),
    )
    def get_context(
        question: str,
        limit: int = 5,
        item_type: str | None = None,
        model_name: str | None = None,
    ) -> dict:
        """Semantic retrieval of the schema fragments relevant to a question.

        The schema-axis twin of ``recall_queries``: instead of NL->SQL
        exemplars, this returns models/columns/cubes ranked by relevance.
        Uses embedding search when the ``memory`` extra is installed and the
        schema has been indexed (``wren memory index``); otherwise falls back
        to the full plain-text schema description (same content as
        ``describe_schema``).
        """
        from wren.context import build_json  # noqa: PLC0415
        from wren.memory import schema_indexer  # noqa: PLC0415

        manifest = build_json(ctx.project)
        try:
            from wren.memory.store import MemoryStore  # noqa: PLC0415

            store = MemoryStore(path=_memory_path(ctx))
            return store.get_context(
                manifest,
                question,
                limit=limit,
                item_type=item_type,
                model_name=model_name,
            )
        except ImportError:
            # Only the missing `memory` extra falls back to full-text; real
            # index/embedding errors from an installed store surface as-is.
            return {
                "strategy": "full",
                "schema": schema_indexer.describe_schema(manifest),
                "note": (
                    "Install wrenai[memory] and run `wren memory index` for "
                    "embedding-based schema search on large schemas."
                ),
            }

    @mcp.tool(
        annotations=ToolAnnotations(title="Describe Schema", readOnlyHint=True),
    )
    def describe_schema() -> dict:
        """Return the full MDL schema as a structured plain-text description.

        The human-readable counterpart to ``get_mdl`` (JSON) — suitable for
        pasting directly into an LLM prompt. No optional dependencies
        required.
        """
        from wren.context import build_json  # noqa: PLC0415
        from wren.memory import schema_indexer  # noqa: PLC0415

        return {"schema": schema_indexer.describe_schema(build_json(ctx.project))}

    @mcp.tool(
        annotations=ToolAnnotations(title="List Stored Queries", readOnlyHint=True),
    )
    def list_stored_queries(
        source: str | None = None, limit: int | None = None
    ) -> dict:
        """Enumerate stored NL->SQL pairs from knowledge/sql/.

        Unlike ``recall_queries`` (semantic top-k for a question), this lists
        every stored pair, optionally filtered by ``source`` tag (e.g.
        "user", "seed"). Returns ``{"queries": [...]}``.
        """
        try:
            from wren.memory.store import MemoryStore  # noqa: PLC0415

            store = MemoryStore(path=_memory_path(ctx))
            rows, _total = store.list_queries(
                source=source,
                limit=limit if limit is not None else MAX_ROW_LIMIT,
            )
            return {"queries": [normalize_value(row) for row in rows]}
        except Exception:
            from wren.memory.markdown import load_query_pairs  # noqa: PLC0415

            pairs = load_query_pairs(ctx.project)
            if source:
                pairs = [p for p in pairs if p.get("source", "user") == source]
            pairs = pairs[: limit if limit is not None else MAX_ROW_LIMIT]
            queries = [
                {
                    "nl_query": p["nl"],
                    "sql_query": p["sql"],
                    "datasource": p.get("datasource", ""),
                    "tags": p.get("tags", ""),
                    "source": p.get("source", "user"),
                    "path": p.get("path"),
                }
                for p in pairs
            ]
            return {"queries": queries}

    @mcp.tool(
        annotations=ToolAnnotations(title="List Knowledge", readOnlyHint=True),
    )
    def list_knowledge() -> dict:
        """List knowledge files readable via the wren://knowledge/{path} resource.

        Walks knowledge/ recursively (knowledge.yml, rules/*.md, sql/*.md) and
        reports whether AGENTS.md exists at the project root.
        """
        knowledge_dir = ctx.project / "knowledge"
        files: list[str] = []
        if knowledge_dir.is_dir():
            # Only list what the wren://knowledge/{name} and
            # wren://knowledge/{subdir}/{name} templates can serve: top-level
            # files and one directory level down. Deeper files aren't readable.
            candidates = [*knowledge_dir.glob("*"), *knowledge_dir.glob("*/*")]
            files = sorted(
                str(p.relative_to(knowledge_dir)) for p in candidates if p.is_file()
            )
        return {
            "files": files,
            "agents": (ctx.project / "AGENTS.md").exists(),
        }


def _register_write_tools(mcp: FastMCP, ctx: ServeContext) -> None:
    @mcp.tool(
        annotations=ToolAnnotations(title="Store Query", readOnlyHint=False),
    )
    def store_query(
        nl_query: str,
        sql_query: str,
        datasource: str | None = None,
        tags: str | None = None,
    ) -> dict:
        """Persist a confirmed NL->SQL pair to knowledge/sql/ for future recall.

        Always writes the markdown source of truth. Also indexes into LanceDB
        when the ``memory`` extra is installed (best-effort).
        """
        from wren.memory.markdown import write_query_markdown  # noqa: PLC0415

        tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
        md_path = write_query_markdown(
            ctx.project, nl_query, sql_query, datasource=datasource, tags=tag_list
        )

        try:
            from wren.memory.store import MemoryStore  # noqa: PLC0415

            MemoryStore(path=_memory_path(ctx)).store_query(
                nl_query, sql_query, datasource=datasource, tags=tags
            )
        except Exception as e:
            logger.warning(f"LanceDB indexing failed for stored query (non-fatal): {e}")

        return {"path": str(md_path)}


def _register_resources(mcp: FastMCP, ctx: ServeContext) -> None:
    @mcp.resource("wren://mdl", mime_type="application/json")
    def mdl_resource() -> str:
        """The compiled MDL (models, relationships, cubes) as JSON."""
        from wren.context import build_json  # noqa: PLC0415

        return json.dumps(build_json(ctx.project))

    @mcp.resource("wren://instructions", mime_type="text/markdown")
    def instructions_resource() -> str:
        """Business rules and instructions from knowledge/rules/*.md."""
        from wren.context import load_rules  # noqa: PLC0415

        content, _used_legacy = load_rules(ctx.project)
        return content or ""

    @mcp.resource("wren://project", mime_type="application/json")
    def project_resource() -> str:
        """Summary of wren_project.yml (name, catalog, schema, data source)."""
        from wren.context import (  # noqa: PLC0415
            get_knowledge_schema_version,
            get_schema_version,
            load_project_config,
        )

        config = load_project_config(ctx.project)
        return json.dumps(
            {
                "name": config.get("name"),
                "catalog": config.get("catalog"),
                "schema": config.get("schema"),
                "data_source": config.get("data_source"),
                "schema_version": get_schema_version(ctx.project),
                "knowledge_schema_version": get_knowledge_schema_version(ctx.project),
            }
        )

    @mcp.resource("wren://agents", mime_type="text/markdown")
    def agents_resource() -> str:
        """The project's AGENTS.md, if present."""
        agents_path = ctx.project / "AGENTS.md"
        if not agents_path.exists():
            return ""
        try:
            return agents_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            raise ValueError("AGENTS.md is not valid UTF-8 text.") from e

    def _read_knowledge_file(rel_path: str) -> str:
        """Read ``<project>/knowledge/<rel_path>``, rejecting escapes.

        Shared by both knowledge resource templates below.
        """
        knowledge_dir = (ctx.project / "knowledge").resolve()
        target = (ctx.project / "knowledge" / rel_path).resolve()
        if not target.is_relative_to(knowledge_dir) or not target.is_file():
            raise ValueError(f"Invalid knowledge path: '{rel_path}'.")
        try:
            return target.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            raise ValueError(
                f"Knowledge file is not valid UTF-8 text: '{rel_path}'."
            ) from e

    # The installed MCP SDK matches each `{param}` against a single path
    # segment (`[^/]+`), so one `{path}` placeholder cannot span a slash
    # (e.g. "rules/general.md"). knowledge/ is only ever one level deep in
    # practice (knowledge.yml at the root; rules/*.md, sql/*.md, ... one
    # directory down), so two templates cover the real layout.
    @mcp.resource("wren://knowledge/{name}")
    def knowledge_root_resource(name: str) -> str:
        """Read a top-level file directly under knowledge/ (e.g. knowledge.yml).

        Rejects any name that escapes the project's knowledge/ directory.
        """
        return _read_knowledge_file(name)

    @mcp.resource("wren://knowledge/{subdir}/{name}")
    def knowledge_nested_resource(subdir: str, name: str) -> str:
        """Read a file under a knowledge/ subdirectory (rules/*.md, sql/*.md, ...).

        Rejects any path that escapes the project's knowledge/ directory.
        """
        return _read_knowledge_file(f"{subdir}/{name}")


def _workflow_text(ctx: ServeContext, question: str | None = None) -> str:
    """Build the `wren_workflow` prompt body, reflecting the registered tool set.

    The run_sql/dry_run/query_cube steps only apply when `ctx.no_connect` is
    False; the store_query step only applies when `ctx.allow_write` is True.
    Steps are numbered sequentially after gating so the list stays 1..N with
    no gaps regardless of which flags are set.
    """
    intro = f'The user asked: "{question}"\n\n' if question else ""
    steps = [
        "Read the `wren://mdl` resource and use `list_models` / "
        "`describe_model` to understand the schema; for schema, read "
        "`wren://mdl` or use `get_context` / `describe_schema`; browse "
        "project knowledge via `list_knowledge` + the "
        "`wren://knowledge/{path}` resource.",
        "Call `get_instructions` for business rules that affect how to "
        "interpret the data.",
        "Call `recall_queries` for proven NL->SQL exemplars similar to "
        "the question, or `list_stored_queries` to browse all of them.",
    ]
    if ctx.no_connect:
        steps.append(
            "Write SQL in the project's dialect and expand it with "
            "`dry_plan` to inspect the target-dialect SQL (no database "
            "connection is available in this mode)."
        )
    else:
        steps.append(
            "Write SQL in the project's dialect, validate it with "
            "`dry_run`, then execute it with `run_sql`."
        )
        steps.append(
            "For named metrics, prefer `query_cube` over hand-written aggregate SQL."
        )
    if ctx.allow_write:
        steps.append(
            "Once the answer is confirmed correct, optionally call "
            "`store_query` to persist the NL->SQL pair for future recall."
        )
    numbered = "\n".join(f"{i}. {step}" for i, step in enumerate(steps, start=1))
    return f"{intro}Follow this workflow to answer a data question:\n{numbered}"


def _register_prompts(mcp: FastMCP, ctx: ServeContext) -> None:
    @mcp.prompt()
    def wren_workflow(question: str | None = None) -> str:
        """SOP for answering a data question with the wren MCP tools."""
        return _workflow_text(ctx, question)


def _register_ontology_tools(mcp: FastMCP, runtime, instructions: str) -> None:
    from datetime import date  # noqa: PLC0415
    from typing import Literal  # noqa: PLC0415

    from pydantic import StrictInt  # noqa: PLC0415

    def resolve_entity(entity: str, name: str) -> dict:
        return runtime.resolve_entity(entity, name)

    def query_metric(
        metric: str,
        start: date,
        end: date,
        entity_name: str | None = None,
        entity_id: str | int | None = None,
    ) -> dict:
        return runtime.query_metric(
            metric, start, end, entity_name, entity_id=entity_id
        )

    # Bind the reviewed vocabulary per server, before FastMCP builds input schemas.
    resolve_entity.__annotations__["entity"] = Literal[tuple(runtime.catalog.entities)]
    query_metric.__annotations__.update(
        metric=Literal[tuple(runtime.catalog.metrics)],
        start=date,
        end=date,
        entity_id=str | StrictInt | None,
    )
    mcp.tool(
        description=f"{runtime.list_concepts.__doc__} {runtime.policy_instructions()}"
    )(runtime.list_concepts)
    mcp.tool(description=runtime.resolve_entity.__doc__)(resolve_entity)
    # Some clients only send tool definitions, omitting MCP initialization instructions.
    description = runtime.query_metric.__doc__ or ""
    mcp.tool(description=(description + " " + instructions).strip())(query_metric)


def _register_bound_metrics(mcp: FastMCP, ctx: ServeContext) -> None:
    """Use the engine snapshot so a later project edit cannot change the bindings."""
    encoded = getattr(ctx.engine, "manifest_str", None)
    if ctx.no_connect or not isinstance(encoded, str):
        return
    manifest = json.loads(base64.b64decode(encoded))
    if not manifest.get("entities"):
        return
    from wren.mdl_bindings import BoundMetrics  # noqa: PLC0415

    runtime = BoundMetrics(ctx.engine, manifest)
    instructions = runtime.metric_instructions() if runtime.bindings else ""

    def resolve_entity(
        name: str, metric: str | None = None, entity: str | None = None
    ) -> dict:
        return runtime.resolve_entity(entity, name, metric=metric)

    mcp.tool(
        description=f"{runtime.resolve_entity.__doc__} Entities: {', '.join(runtime.entities)}. "
        f"Ask for clarification on ambiguous matches. {instructions}"
    )(resolve_entity)
    if runtime.bindings:
        mcp.tool(description=f"{runtime.query_metric.__doc__} {instructions}")(
            runtime.query_metric
        )


def build_server(ctx: ServeContext) -> FastMCP:
    """Build and register all tools on a FastMCP server instance."""
    if ctx.ontology is not None:
        from wren.ontology import Ontology  # noqa: PLC0415

        if ctx.no_connect or ctx.allow_write:
            raise ValueError("Ontology mode requires a connection and disables writes")
        if ctx.engine.data_source.value != "postgres":
            raise ValueError("Ontology mode currently requires PostgreSQL")
        runtime = Ontology(ctx.engine, ctx.ontology)
        runtime.validate_execution()
        instructions = (
            f"{runtime.policy_instructions()} {runtime.scope_instructions()}".strip()
        )
        mcp = FastMCP("wren", instructions=instructions)
        _register_ontology_tools(mcp, runtime, instructions)
        return mcp

    mcp = FastMCP("wren")
    _register_query_tools(mcp, ctx)
    _register_bound_metrics(mcp, ctx)
    _register_context_tools(mcp, ctx)
    _register_knowledge_tools(mcp, ctx)
    if ctx.allow_write:
        _register_write_tools(mcp, ctx)
    _register_resources(mcp, ctx)
    _register_prompts(mcp, ctx)

    return mcp


def run_server(
    ctx: ServeContext,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8080,
) -> None:
    """Build the FastMCP server and run it on the given transport."""
    mcp = build_server(ctx)

    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "http":
        mcp.settings.host = host
        mcp.settings.port = port
        logger.info(f"Serving wren MCP over streamable-http at {host}:{port}")
        mcp.run(transport="streamable-http")
    else:
        raise ValueError(f"Unsupported transport '{transport}'.")
