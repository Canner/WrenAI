"""Native Apache Pinot connector built on ``pinotdb``, Pinot's DB-API client.

Queries go to a Pinot broker's SQL endpoint. They run on Pinot's multi-stage
engine by default, which supports joins, subqueries and window functions and
does not apply the single-stage engine's implicit ``LIMIT 10``.

``pinotdb`` reports each result column's Pinot type in ``cursor.schema``
(``INT``, ``LONG``, ``TIMESTAMP``, ``STRING_ARRAY`` ...), which is mapped to an
Arrow type here.
"""

from __future__ import annotations

import contextlib
import re

import pyarrow as pa
from loguru import logger

from wren.connector.base import ConnectorABC, coerce_limit
from wren.model.error import DIALECT_SQL, ErrorCode, ErrorPhase, WrenError

_PINOT_TYPE_TO_ARROW: dict[str, pa.DataType] = {
    "INT": pa.int32(),
    "LONG": pa.int64(),
    "FLOAT": pa.float32(),
    "DOUBLE": pa.float64(),
    "BOOLEAN": pa.bool_(),
    "TIMESTAMP": pa.timestamp("ms"),
    "STRING": pa.string(),
    "JSON": pa.string(),
    # Pinot returns BYTES as a hex string.
    "BYTES": pa.string(),
    # BIG_DECIMAL has arbitrary precision, beyond what decimal128 can hold, so
    # it is returned as text rather than rounded.
    "BIG_DECIMAL": pa.string(),
}

# Pinot error codes that mean the query ran out of time, and those that mean
# the cluster could not serve it (servers or segments unavailable), as opposed
# to the SQL being wrong.
_TIMEOUT_CODES = frozenset({240, 250, 400})
_UNAVAILABLE_CODES = frozenset({210, 211, 305, 420, 425, 427, 510})
_ERROR_CODE_RE = re.compile(r"'errorCode':\s*(\d+)")

# pinotdb's own default (10 seconds) is shorter than Pinot's default query
# timeout, so a slow but valid query would fail on the client first.
_DEFAULT_TIMEOUT_S = 60.0


def _arrow_type(pinot_type: str | None) -> pa.DataType:
    if not pinot_type:
        return pa.string()
    pinot_type = pinot_type.upper()
    if pinot_type.endswith("_ARRAY"):
        return pa.list_(_arrow_type(pinot_type.removesuffix("_ARRAY")))
    return _PINOT_TYPE_TO_ARROW.get(pinot_type, pa.string())


def _cell(value, arrow_type: pa.DataType):
    if value is None:
        return None
    if pa.types.is_string(arrow_type) and not isinstance(value, str):
        return str(value)
    if (
        pa.types.is_string(arrow_type)
        and len(value) >= 2
        and value[0] == value[-1] == '"'
    ):
        # BIG_DECIMAL values arrive JSON-quoted.
        return value[1:-1]
    return value


def _build_arrow_table(cursor) -> pa.Table:
    rows = cursor.fetchall()
    names = [column[0] for column in cursor.description or []]
    schema = {field["name"]: field["type"] for field in (cursor.schema or [])}
    columns = []
    fields = []
    for index, name in enumerate(names):
        arrow_type = _arrow_type(schema.get(name))
        values = [_cell(row[index], arrow_type) for row in rows]
        try:
            columns.append(pa.array(values, type=arrow_type))
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            logger.warning(
                f"Pinot column {name!r} did not fit {arrow_type}; using string"
            )
            arrow_type = pa.string()
            columns.append(pa.array([None if v is None else str(v) for v in values]))
        fields.append(pa.field(name, arrow_type))
    return pa.Table.from_arrays(columns, schema=pa.schema(fields))


def _error_code(error: Exception) -> int | None:
    match = _ERROR_CODE_RE.search(str(error))
    return int(match.group(1)) if match else None


def _import_pinotdb():
    try:
        import pinotdb  # noqa: PLC0415
        import pinotdb.exceptions  # noqa: PLC0415
    except ImportError as e:
        raise ImportError(
            "pinotdb is required for the Pinot connector. "
            "Install with: pip install 'wrenai[pinot]'"
        ) from e
    return pinotdb


def _build_connect_kwargs(connection_info) -> dict:
    kwargs: dict = {
        "host": connection_info.host,
        "port": int(connection_info.port),
        "path": "/query/sql",
        "scheme": "https" if connection_info.secure else "http",
        "use_multistage_engine": connection_info.use_multistage_engine,
        "timeout": _DEFAULT_TIMEOUT_S,
    }
    if connection_info.user:
        kwargs["username"] = connection_info.user
    if connection_info.password:
        kwargs["password"] = connection_info.password.get_secret_value()
    if connection_info.database and connection_info.database != "default":
        # Pinot 1.1+ selects a logical database with the ``database`` header.
        kwargs["extra_request_headers"] = f"database={connection_info.database}"
    kwargs.update(connection_info.kwargs or {})
    return kwargs


class PinotConnector(ConnectorABC):
    """Queries an Apache Pinot broker through pinotdb."""

    def __init__(self, connection_info):
        pinotdb = _import_pinotdb()
        self._errors = (pinotdb.exceptions.Error,)
        self._multistage = connection_info.use_multistage_engine
        self.connection = pinotdb.connect(**_build_connect_kwargs(connection_info))
        self._closed = False

    def _raise(self, error: Exception, sql: str, phase: ErrorPhase):
        code = _error_code(error)
        if code in _TIMEOUT_CODES:
            raise TimeoutError(str(error)) from error
        error_code = (
            ErrorCode.GET_CONNECTION_ERROR
            if code in _UNAVAILABLE_CODES
            else ErrorCode.INVALID_SQL
        )
        raise WrenError(
            error_code, str(error), phase=phase, metadata={DIALECT_SQL: sql}
        ) from error

    def _execute(self, sql: str, phase: ErrorPhase):
        import httpx  # noqa: PLC0415 - installed with pinotdb

        try:
            with contextlib.closing(self.connection.cursor()) as cursor:
                cursor.execute(sql)
                return _build_arrow_table(cursor)
        except httpx.TimeoutException as e:
            raise TimeoutError(str(e)) from e
        except httpx.TransportError as e:
            raise WrenError(
                ErrorCode.GET_CONNECTION_ERROR,
                f"Could not reach the Pinot broker: {e}",
                phase=phase,
                metadata={DIALECT_SQL: sql},
            ) from e
        except self._errors as e:
            self._raise(e, sql, phase)

    def query(self, sql: str, limit: int | None = None) -> pa.Table:
        limit = coerce_limit(limit)
        sql = self._strip(sql)
        if limit is not None:
            # Multiline wrap so a trailing ``-- comment`` cannot swallow the
            # closing ``) AS _sub LIMIT n``. Subqueries need the multi-stage
            # engine; the single-stage engine gets the limit appended instead.
            if self._multistage:
                sql = f"SELECT * FROM (\n{sql}\n) AS _sub LIMIT {limit}"
            else:
                sql = _with_limit(sql, limit, self.dialect)
        return self._execute(sql, ErrorPhase.SQL_EXECUTION)

    def dry_run(self, sql: str) -> None:
        # EXPLAIN validates and plans the query without reading any data.
        self._execute(f"EXPLAIN PLAN FOR {self._strip(sql)}", ErrorPhase.SQL_DRY_RUN)

    def close(self) -> None:
        if self._closed or self.connection is None:
            return
        try:
            self.connection.close()
        except Exception as e:
            logger.warning(f"Error closing Pinot connection: {e}")
        finally:
            self._closed = True
            self.connection = None


def _with_limit(sql: str, limit: int, dialect: str | None) -> str:
    """Cap an outer query at ``limit`` rows without wrapping it in a subquery."""
    import sqlglot  # noqa: PLC0415
    from sqlglot import exp  # noqa: PLC0415

    statement = sqlglot.parse_one(sql, dialect=dialect)
    existing = statement.args.get("limit")
    if isinstance(existing, exp.Limit) and existing.expression.is_int:
        limit = min(limit, int(existing.expression.name))
    return statement.limit(limit).sql(dialect=dialect)


def create_connector(connection_info) -> PinotConnector:
    return PinotConnector(connection_info)
