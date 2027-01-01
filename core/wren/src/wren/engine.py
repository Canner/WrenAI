"""WrenEngine — SQL transform + execute against a data source.

Example usage:

    from wren.engine import WrenEngine
    from wren.model.data_source import DataSource

    engine = WrenEngine(
        manifest_str="<base64-encoded MDL JSON>",
        data_source=DataSource.postgres,
        connection_info={"host": "localhost", "port": 5432, ...},
    )

    # Plan only (no DB required)
    planned_sql = engine.dry_plan("SELECT * FROM orders")

    # Execute against the data source
    arrow_table = engine.query("SELECT * FROM orders", limit=100)
"""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from typing import Any

import pyarrow as pa
from sqlglot import exp, parse_one

from wren.config import WrenConfig
from wren.connector.base import strip_trailing_semicolon
from wren.connector.factory import get_connector
from wren.mdl import get_manifest_extractor, get_session_context, to_json_base64
from wren.mdl.cte_rewriter import CTERewriter, get_sqlglot_dialect, mask_ref_sql
from wren.model.data_source import DataSource
from wren.model.error import (
    DIALECT_SQL,
    DatabaseTimeoutError,
    ErrorCode,
    ErrorPhase,
    WrenError,
)
from wren.policy import (
    resolve_model_name,
    validate_planned_sql,
    validate_sql_policy,
)
from wren.read_only import validate_read_only_query


class WrenEngine:
    """Thin facade over wren-core MDL processing and connector execution.

    Parameters
    ----------
    manifest_str:
        Base64-encoded MDL JSON string (as produced by ``wren_core.to_json_base64``).
    data_source:
        Target data source enum value.
    connection_info:
        Dict of connection parameters OR a typed ConnectionInfo object.
    function_path:
        Optional path to a CSV file of custom function definitions.
        Passed through to wren-core SessionContext.
    """

    def __init__(
        self,
        manifest_str: str,
        data_source: DataSource | str,
        connection_info: dict[str, Any] | object,
        function_path: str | None = None,
        *,
        fallback: bool = True,
        config: WrenConfig | None = None,
    ):
        if isinstance(data_source, str):
            data_source = DataSource(data_source)

        self.manifest_str = manifest_str
        self.data_source = data_source
        self.function_path = function_path
        self._fallback = fallback
        self._config = config or WrenConfig()

        # Build typed ConnectionInfo if a raw dict was given.
        # An empty dict is allowed for transpile-only usage (no DB connection).
        if isinstance(connection_info, dict) and connection_info:
            self.connection_info = data_source.get_connection_info(connection_info)
        else:
            self.connection_info = connection_info

        self._connector = None

    # ------------------------------------------------------------------
    # SQL transformation (no DB access)
    # ------------------------------------------------------------------

    def dry_plan(self, sql: str, properties: dict | None = None) -> str:
        """Plan SQL through MDL and return the expanded SQL in the target dialect.

        Transformation flow::

            User SQL (target dialect, e.g. Postgres)
              → sqlglot parse (target dialect)
              → qualify_tables + normalize_identifiers + qualify_columns
              → identify referenced models and columns
              → per-model: wren-core transform_sql → Wren dialect SQL
              → per-model: sqlglot parse (Wren dialect) → inject as CTE
              → sqlglot generate (target dialect)
              → output SQL with model CTEs in target dialect
        """
        dialect = get_sqlglot_dialect(self.data_source)
        return self._plan(strip_trailing_semicolon(sql, dialect), properties)

    # ------------------------------------------------------------------
    # SQL execution
    # ------------------------------------------------------------------

    def query(
        self,
        sql: str,
        limit: int | None = None,
        properties: dict | None = None,
        *,
        read_only: bool = False,
    ) -> pa.Table:
        """Transpile and execute SQL, return results as an Arrow table."""
        # sqlglot parses a comment after the terminating ``;`` as a second,
        # empty statement, which the single-statement checks below reject.
        sql = strip_trailing_semicolon(sql, get_sqlglot_dialect(self.data_source))
        if read_only:
            validate_read_only_query(sql, get_sqlglot_dialect(self.data_source))
            statement = parse_one(sql, dialect=get_sqlglot_dialect(self.data_source))
            if any(w.args.get("recursive") for w in statement.find_all(exp.With)):
                raise WrenError(
                    ErrorCode.INVALID_SQL,
                    "Recursive queries are not supported by the read-only "
                    "analytical query policy.",
                    phase=ErrorPhase.SQL_POLICY_CHECK,
                )
            # A qualified name never resolves to a model or a CTE: the planner
            # passes it through to the connector as a physical table.
            if any(t.db or t.catalog for t in statement.find_all(exp.Table)):
                raise WrenError(
                    ErrorCode.MODEL_NOT_FOUND,
                    "Query only unqualified bound models.",
                    phase=ErrorPhase.SQL_POLICY_CHECK,
                )
            manifest = json.loads(base64.b64decode(self.manifest_str))
            names = {
                m["name"] for key in ("models", "views") for m in manifest.get(key, [])
            }
            validate_sql_policy(
                statement,
                names,
                replace(
                    self._config, strict_mode=True, allowed_source_functions=frozenset()
                ),
                get_sqlglot_dialect(self.data_source),
            )
        dialect_sql = self.dry_plan(sql, properties)
        connector = self._get_connector()
        try:
            return connector.query(dialect_sql, limit)
        except WrenError:
            raise
        except TimeoutError as e:
            raise DatabaseTimeoutError(str(e)) from e
        except Exception as e:
            raise WrenError(
                ErrorCode.GENERIC_USER_ERROR,
                str(e),
                phase=ErrorPhase.SQL_EXECUTION,
                metadata={DIALECT_SQL: dialect_sql},
            ) from e

    def dry_run(self, sql: str, properties: dict | None = None) -> None:
        """Transpile and dry-run SQL without returning results."""
        dialect_sql = self.dry_plan(sql, properties)
        connector = self._get_connector()
        try:
            connector.dry_run(dialect_sql)
        except WrenError:
            raise
        except TimeoutError as e:
            raise DatabaseTimeoutError(str(e)) from e
        except Exception as e:
            raise WrenError(
                ErrorCode.GENERIC_USER_ERROR,
                str(e),
                phase=ErrorPhase.SQL_DRY_RUN,
                metadata={DIALECT_SQL: dialect_sql},
            ) from e

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        if self._connector is not None:
            self._connector.close()
            self._connector = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _plan(self, sql: str, properties: dict | None) -> str:
        processed = None
        if properties:
            processed = frozenset(properties.items())

        # Hoisted out of the try below so it is still in scope for the planned-SQL
        # check at the end, which runs whether or not manifest scoping succeeded.
        dialect = get_sqlglot_dialect(self.data_source)

        try:
            # Extract minimal manifest scoped to tables referenced in the SQL.
            # Use sqlglot (not DataFusion parser) since input is target dialect.
            ast = parse_one(sql, dialect=dialect)

            manifest_json = json.loads(base64.b64decode(self.manifest_str))
            model_names = {m["name"] for m in manifest_json.get("models", [])}
            view_names = {v["name"] for v in manifest_json.get("views", [])}
            # Views are MDL-defined objects too. Strict mode gates access to
            # objects *outside* the manifest, so a view reference is allowed;
            # ``extract_by`` scopes the view (and the models it joins) in.
            queryable_names = model_names | view_names

            # Policy validation before execution. Always called: the read-only
            # statement check inside it is not gated on strict mode, which
            # governs which tables may be named rather than what may be done to
            # them.
            validate_sql_policy(ast, queryable_names, self._config, dialect)

            # Resolve table refs to canonical manifest names so that
            # ``extract_by`` (case-sensitive in Rust) finds them under SQL's
            # case-sensitivity rules: quoted identifiers match exactly,
            # unquoted fall back to a case-insensitive scan.
            tables: list[str] = []
            for t in ast.find_all(exp.Table):
                if not t.name:
                    continue
                quoted = (
                    bool(t.this.quoted) if isinstance(t.this, exp.Identifier) else False
                )
                resolved = resolve_model_name(t.name, quoted, queryable_names)
                tables.append(resolved if resolved is not None else t.name)

            extractor = get_manifest_extractor(self.manifest_str)
            manifest = extractor.extract_by(tables)
            effective_manifest = to_json_base64(manifest)
        except WrenError:
            raise
        except Exception as e:
            if (
                self._config.strict_mode
                or self._config.denied_functions
                or self._config.deny_data_readers
            ):
                raise WrenError(
                    ErrorCode.INVALID_SQL,
                    str(e),
                    phase=ErrorPhase.SQL_PLANNING,
                    metadata={DIALECT_SQL: sql},
                ) from e
            effective_manifest = self.manifest_str

        try:
            session = get_session_context(
                mask_ref_sql(effective_manifest),
                self.function_path,
                processed,
                self.data_source.name,
            )
            rewriter = CTERewriter(
                effective_manifest,
                session,
                self.data_source,
                fallback=self._fallback,
            )
            dialect_sql = rewriter.rewrite(sql)
            # Planning inlines MDL view statements and model ``ref_sql``, so the
            # output can carry a mutating statement the input never did.
            validate_planned_sql(dialect_sql, dialect)
            return dialect_sql
        except WrenError:
            raise
        except Exception as e:
            raise WrenError(
                ErrorCode.INVALID_SQL,
                str(e),
                phase=ErrorPhase.SQL_PLANNING,
                metadata={DIALECT_SQL: sql},
            ) from e

    def _get_connector(self):
        if self._connector is None:
            self._connector = get_connector(self.data_source, self.connection_info)
        return self._connector
