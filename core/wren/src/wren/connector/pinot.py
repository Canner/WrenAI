"""Apache Pinot connector over the broker's HTTP SQL endpoint.

Queries are posted to the broker's ``/query/sql`` endpoint with ``httpx``.
They run on Pinot's multi-stage engine by default, which supports joins,
subqueries and window functions and, unlike the single-stage engine, does not
add ``LIMIT 10`` to a query without a limit.

Every query also sets ``enableNullHandling=true``, so ``IS NULL`` and
``COUNT(col)`` follow SQL semantics for columns whose segments record nulls
(``nullHandlingEnabled`` in the table config, or column-based null handling in
the schema). Pinot stores a default value in place of a null when a column does
not record nulls, and no query option can recover it.

The response names each column's Pinot type (``INT``, ``LONG``, ``TIMESTAMP``,
``STRING_ARRAY`` ...), which is mapped to an Arrow type here.
"""

from __future__ import annotations

import datetime as dt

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
_UNAVAILABLE_CODES = frozenset({210, 211, 230, 235, 305, 410, 420, 425, 427, 510})

# Longer than Pinot's default query timeout (10 seconds), so that a slow query
# fails with Pinot's own timeout error rather than on the client first.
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
    if pa.types.is_list(arrow_type):
        return [_cell(v, arrow_type.value_type) for v in value]
    if pa.types.is_timestamp(arrow_type) and isinstance(value, str):
        # Pinot writes TIMESTAMP as "2014-01-01 00:00:00.0".
        return dt.datetime.fromisoformat(value)
    if pa.types.is_string(arrow_type) and not isinstance(value, str):
        return str(value)
    return value


def _build_arrow_table(result_table: dict) -> pa.Table:
    data_schema = result_table.get("dataSchema") or {}
    names = data_schema.get("columnNames") or []
    types = data_schema.get("columnDataTypes") or []
    rows = result_table.get("rows") or []
    columns = []
    fields = []
    for index, name in enumerate(names):
        arrow_type = _arrow_type(types[index] if index < len(types) else None)
        raw = [row[index] for row in rows]
        try:
            columns.append(
                pa.array([_cell(v, arrow_type) for v in raw], type=arrow_type)
            )
        except (pa.ArrowInvalid, pa.ArrowTypeError, ValueError):
            logger.warning(
                f"Pinot column {name!r} did not fit {arrow_type}; using string"
            )
            arrow_type = pa.string()
            columns.append(pa.array([None if v is None else str(v) for v in raw]))
        fields.append(pa.field(name, arrow_type))
    return pa.Table.from_arrays(columns, schema=pa.schema(fields))


def _import_httpx():
    try:
        import httpx  # noqa: PLC0415
    except ImportError as e:
        raise ImportError(
            "httpx is required for the Pinot connector. "
            "Install with: pip install 'wrenai[pinot]'"
        ) from e
    return httpx


def _query_options(connection_info) -> dict[str, str]:
    options = {
        "useMultistageEngine": str(connection_info.use_multistage_engine).lower(),
        "enableNullHandling": "true",
    }
    # Pinot matches option names case-insensitively, so a user option replaces
    # a default of the same name in any case, and is sent under that name.
    canonical = {key.lower(): key for key in options}
    for key, value in (connection_info.query_options or {}).items():
        name = canonical.get(key.lower())
        if name is None:
            canonical[key.lower()] = name = key
        options[name] = value
    # Send the engine choice as a plain true/false, so the broker and the limit
    # path read the same value (Pinot treats anything but "true", in any case,
    # as false, so " true" would select the single-stage engine).
    engine = options["useMultistageEngine"].strip().lower() == "true"
    options["useMultistageEngine"] = str(engine).lower()
    return options


def _uses_multistage_engine(options: dict[str, str]) -> bool:
    """The engine the broker will use, after any ``query_options`` override."""
    return options["useMultistageEngine"] == "true"


def _build_client_kwargs(connection_info) -> dict:
    scheme = "https" if connection_info.secure else "http"
    kwargs: dict = {
        "base_url": f"{scheme}://{connection_info.host}:{int(connection_info.port)}",
        "timeout": _DEFAULT_TIMEOUT_S,
        "headers": {"Content-Type": "application/json"},
    }
    if connection_info.user:
        password = connection_info.password
        kwargs["auth"] = (
            connection_info.user,
            password.get_secret_value() if password else "",
        )
    if connection_info.database and connection_info.database != "default":
        # Pinot 1.1+ selects a logical database with the ``database`` header.
        kwargs["headers"]["database"] = connection_info.database
    return kwargs


class PinotConnector(ConnectorABC):
    """Queries an Apache Pinot broker over HTTP."""

    def __init__(self, connection_info):
        httpx = _import_httpx()
        self._httpx = httpx
        options = _query_options(connection_info)
        self._multistage = _uses_multistage_engine(options)
        self._options = ";".join(f"{key}={value}" for key, value in options.items())
        self.connection = httpx.Client(**_build_client_kwargs(connection_info))
        self._closed = False

    def _error(self, code: int | None, message: str, sql: str, phase: ErrorPhase):
        if code in _TIMEOUT_CODES:
            return TimeoutError(message)
        error_code = (
            ErrorCode.GET_CONNECTION_ERROR
            if code in _UNAVAILABLE_CODES
            else ErrorCode.INVALID_SQL
        )
        return WrenError(error_code, message, phase=phase, metadata={DIALECT_SQL: sql})

    def _execute(self, sql: str, phase: ErrorPhase) -> pa.Table:
        httpx = self._httpx
        try:
            response = self.connection.post(
                "/query/sql", json={"sql": sql, "queryOptions": self._options}
            )
            response.raise_for_status()
            data = response.json()
        except httpx.TimeoutException as e:
            raise TimeoutError(str(e)) from e
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            raise WrenError(
                ErrorCode.GET_CONNECTION_ERROR,
                f"The Pinot broker returned HTTP {status}",
                phase=phase,
                metadata={DIALECT_SQL: sql},
            ) from e
        except (httpx.TransportError, ValueError) as e:
            raise WrenError(
                ErrorCode.GET_CONNECTION_ERROR,
                f"Could not reach the Pinot broker: {e}",
                phase=phase,
                metadata={DIALECT_SQL: sql},
            ) from e
        exceptions = data.get("exceptions") or []
        if exceptions:
            first = exceptions[0]
            raise self._error(
                first.get("errorCode"), first.get("message", str(first)), sql, phase
            )
        return _build_arrow_table(data.get("resultTable") or {})

    def query(self, sql: str, limit: int | None = None) -> pa.Table:
        limit = coerce_limit(limit)
        sql = self._strip(sql)
        if limit is None:
            return self._execute(sql, ErrorPhase.SQL_EXECUTION)
        # The SQL is already in Pinot's form, so it is edited as text: parsing
        # and regenerating it would translate its functions a second time.
        # Multiline so a trailing ``-- comment`` cannot swallow the limit.
        if self._multistage:
            sql = f"SELECT * FROM (\n{sql}\n) AS _sub LIMIT {limit}"
            return self._execute(sql, ErrorPhase.SQL_EXECUTION)
        # The single-stage engine has no subqueries. Append a limit when the
        # query has none; otherwise keep its own and cut the result to size.
        if not _has_limit(sql, self.dialect):
            sql = f"{sql}\nLIMIT {limit}"
        return self._execute(sql, ErrorPhase.SQL_EXECUTION).slice(0, limit)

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


def _has_limit(sql: str, dialect: str | None) -> bool:
    """Whether the outer query has its own LIMIT (the SQL is only read)."""
    import sqlglot  # noqa: PLC0415

    return sqlglot.parse_one(sql, dialect=dialect).args.get("limit") is not None


def create_connector(connection_info) -> PinotConnector:
    return PinotConnector(connection_info)
