# CLAUDE.md — wren package

Python SDK and CLI for Wren Engine. Wraps `wren-core-py` (PyO3 bindings) + native-driver connectors into a single installable package with YAML-based MDL project management, named connection profiles, and optional semantic memory.

## Build & Development

```bash
cd wren
just install          # uv sync — prebuilt wren-core-py wheel from PyPI (no Rust build)
just install-all      # with all optional extras (including memory)
just install-extra <extra>   # e.g. just install-extra postgres
just install-memory   # install memory extra (lancedb + sentence-transformers)
just install-local    # engine dev: uv sync + build local wheel + overlay (needs Rust)
just use-local-core   # rebuild + re-overlay local wheel after a Rust change
just dev              # run `wren` CLI
just test             # pytest tests/
just test-memory      # memory-specific tests
just lint             # ruff format --check + ruff check
just format           # ruff auto-fix (also aliased as `just fmt`)
just build            # uv build (produces wheel)
```

`install`, `install-all`, `install-extra`, and `install-memory` use the locked prebuilt engine wheel and do not require Rust. Dev tools come from uv's default `dev` dependency group. Local engine testing is opt-in via `install-local`/`use-local-core`. Run recipes use `uv run --no-sync` so they don't revert an overlaid local wheel.

Uses `uv` (not Poetry). `pyproject.toml` uses `hatchling` as build backend.

## CLI Command Groups

- `wren query` / `wren dry-plan` / `wren dry-run` — Core query operations. `dry-plan` expands SQL through the MDL with no DB; `dry-run` parses and validates against the data source. MDL validation is `wren context validate` — there is no top-level `wren validate`
- `wren context init|import|validate|build|show|export|instructions|set-profile|upgrade` — YAML MDL project management. `import dbt|ossie` and `export ossie` move a project in and out of external formats; `--from-ossie` on init/validate/build/show reads an Apache Ossie (formerly OSI) file — `--from-osi` is a deprecated, warning alias, and `export-ossie` is a hidden deprecated alias of `export ossie`
- `wren profile add|list|import|rm|switch|debug` — Named connection profiles. `rm` removes a profile, `switch` activates one; there is no `show`, `remove`, or `activate`
- `wren docs connection-info` — Generate connection field docs
- `wren utils parse-type|parse-types|translate-type|translate-types` — SQL type normalization and dialect translation
- `wren memory index|describe|fetch|store|recall|list|forget|dump|load|status|check|reset|watch|export` — Semantic memory. The group is always registered (`store` writes `knowledge/sql/*.md` without the `memory` extra); the lancedb-backed commands print an install hint when `wren[memory]` is missing
- `wren serve mcp` — Serve query/schema/knowledge tools as an MCP server (in-process engine, when `wrenai[mcp]` installed)
- `wren cloud auth add|list|remove` — Store/remove the credential git authenticates to a Wren Cloud project with (touches no directory)
- `wren cloud create|link|unlink` — Bind a local directory to a Wren Cloud project's git remote. The binding *is* the git remote; after binding, plain `git push`/`git pull` are the commands
- `wren cube list|describe|query` — Structured measure/dimension queries over cubes
- `wren genbi build|deploy|list|open|register|remove|verify` — Build and deploy GenBI apps from this project's context layer
- `wren skills get|list` — Serve Wren agent skill guides
- `wren ask` — Wrap a prompt into a processed prompt for an agent
- `wren version` — Print the wrenai version

## Key Design Points

- **WrenEngine** is the main entry point. It accepts a base64-encoded MDL JSON string, a `DataSource`, and a connection dict.
- **Query flow**: `_plan()` → wren-core `SessionContext.transform_sql()` → `_transpile()` via sqlglot → connector `.query()`.
- **Manifest extraction**: `_plan()` tries to extract a minimal sub-manifest scoped to the query's referenced tables before calling wren-core — this reduces planning overhead. Falls back to the full manifest on error.
- **`get_session_context` is `@lru_cache(maxsize=32)`-decorated** — same `(manifest_str, function_path, properties, data_source)` tuple reuses the same SessionContext; least-recently-used entries are evicted past 32. Never mutate session state: eviction makes the next call for the same tuple rebuild a fresh SessionContext, so any mutation silently disappears at an unpredictable point.
- **Write dialect mapping**: `canner` → `trino`; file sources (`local_file`, `s3_file`, `minio_file`, `gcs_file`) → `duckdb`. All others use `data_source.name` directly.
- **WrenEngine is a context manager** (`__enter__` / `__exit__` call `close()`).
- **Profile-based workflow**: When no explicit `--connection-*` flags are given, the CLI auto-discovers the active profile from `~/.wren/profiles.yml`. Profiles store datasource type + connection fields.
- **YAML MDL project**: `wren context build` compiles YAML model/view/relationship files from a project directory into `target/mdl.json`. `_require_mdl()` auto-discovers this target file.
- **Config system**: `~/.wren/config.json` with `strict_mode` (reject queries referencing non-MDL tables) and `denied_functions` (block specific SQL functions).
- **Field registry** (`model/field_registry.py`): Single source of truth for per-datasource connection fields, derived from Pydantic models. Used by CLI interactive prompts, MCP web UI forms, and documentation generation.
- **Validation boundaries — validate once, at the edge.** The MDL manifest's schema is enforced in exactly one place: `wren-core`'s serde deserialization, reached via `ManifestExtractor` and `SessionContext`. A manifest with a non-object entry in `models`/`views`, a missing `name`, or a non-string `name` is rejected there. **Downstream of a successful deserialization the schema holds**, so per-callsite `isinstance` guards over `manifest["models"]` / `["views"]` / `["columns"]` on those paths are dead code and are not accepted. **Upstream of it the opposite applies**: code that dereferences a structure before `wren-core` ever sees it is at a genuine input boundary and should validate and report rather than crash. `context.convert_mdl_to_project` is the clearest case — `wren context init --from-mdl` hands it a user-supplied JSON file verbatim. Hand-edited project YAML and external API responses are the same shape. Say which side of that line your change sits on.

## Connectors

`connector/factory.py` dispatches on `DataSource` to return the right connector. Each connector wraps a native driver/client and returns Arrow tables, exposing `.query(sql, limit)` and `.dry_run(sql)`. Base class in `connector/base.py` (`ConnectorABC`, plus the shared `coerce_limit` helper). There is **no `connector/ibis.py`**, and no module under `connector/` imports `ibis` — `ibis-framework` is not a dependency of this package. Most data sources have their own module; the exceptions are `doris` and `starrocks`, which share `mysql.py` as `DorisConnector(MySqlConnector)` (MySQL-compatible protocol), and the file sources `local_file`, `s3_file`, `minio_file` and `gcs_file`, which share `duckdb.py`.

- **Dedicated modules**: `postgres.py`, `mysql.py`, `mssql.py`, `bigquery.py`, `duckdb.py`, `oracle.py`, `redshift.py`, `spark.py`, `databricks.py`, `trino.py`, `clickhouse.py`, `snowflake.py`, `athena.py`, `pinot.py`, `datafusion.py`, `canner.py`
- **canner** dispatches to its own `canner.py` (Postgres wire protocol over `psycopg`). The `canner: postgres` entry in `factory._INSTALL_EXTRA` is only the pip extra to suggest when an import fails — it is not a dispatch target

## Memory Module (Optional)

`wren/src/wren/memory/` — LanceDB-backed semantic memory for schema and query retrieval. Install via `wren[memory]`.

- **`WrenMemory`** — Main API: `index_manifest()`, `get_context()`, `store_query()`, `recall_queries()`, `describe_schema()`, `schema_is_current()`, `status()`, `reset()`
- Uses sentence-transformers for embedding MDL schema items and NL↔SQL query pairs
- **Seed queries** (`seed_queries.py`): On index, generates canonical NL-SQL pairs from the MDL manifest to bootstrap the query history
- CLI: `wren memory index|describe|fetch|store|recall|list|forget|dump|load|status|check|reset|watch|export` subcommands (always registered; see CLI Command Groups above)
- Backing store: LanceDB (local or remote via opendal)

## Optional Extras

Install per data-source extras: `postgres`, `mysql`, `bigquery`, `snowflake`, `clickhouse`, `trino`, `mssql`, `databricks`, `redshift`, `spark`, `athena`, `oracle`, `memory`, `all`.

On macOS, `mysql` extra needs:
```bash
PKG_CONFIG_PATH="$(brew --prefix mysql-client)/lib/pkgconfig" just install-extra mysql
```

## Dependency on wren-core-py

By default the engine binding comes prebuilt from PyPI (pinned in `uv.lock`), so
ordinary `just install` needs no Rust toolchain. To test against local Rust
changes, `just use-local-core` builds the wheel from `../wren-core-py/` and
overlays it into `.venv` (via `uv pip install --reinstall --no-index
--find-links`). The run recipes use `uv run --no-sync` so a subsequent `uv run`
won't revert that overlay to the locked PyPI version.
