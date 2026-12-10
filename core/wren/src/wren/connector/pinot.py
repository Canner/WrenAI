"""Apache Pinot connector over the broker's HTTP SQL endpoint.

Queries are posted to the broker's ``/query/sql`` endpoint with ``httpx``.
They always run on Pinot's multi-stage engine. Wren sends model queries as
``WITH ... SELECT``, and the single-stage engine has no CTEs or subqueries; it
also adds ``LIMIT 10`` to a query without a limit, which cuts a result short
with no error.

Every query also sets ``enableNullHandling=true``, so ``IS NULL`` and
``COUNT(col)`` follow SQL semantics for columns whose segments record nulls
(``nullHandlingEnabled`` in the table config, or column-based null handling in
the schema). Pinot stores a default value in place of a null when a column does
not record nulls, and no query option can recover it.

The response names each column's Pinot type (``INT``, ``LONG``, ``TIMESTAMP``,
``STRING_ARRAY`` ...), which is mapped to an Arrow type here. ``BIG_DECIMAL``
has no fixed precision or scale, so a decimal column becomes ``decimal128(38, s)``
with ``s`` the largest scale among its values, and text only when a value needs
more than 38 digits.
"""

from __future__ import annotations

import datetime as dt
import decimal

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
    # A placeholder: _decimal_column picks the scale from the values.
    "BIG_DECIMAL": pa.decimal128(38, 0),
}

_DECIMAL_PRECISION = 38
# Normalizing under the default context would round to 28 digits.
_EXACT = decimal.Context(prec=decimal.MAX_PREC)

# Pinot error codes that mean the query ran out of time, and those that mean
# the cluster could not serve it (servers or segments unavailable), as opposed
# to the SQL being wrong.
_TIMEOUT_CODES = frozenset({240, 250, 400})
_UNAVAILABLE_CODES = frozenset({210, 211, 230, 235, 305, 410, 420, 425, 427, 510})
# Refused by the broker rather than wrong: access denied (180) and too many
# requests (429).
_REFUSED_CODES = frozenset({180, 429})
# The codes that mean the SQL itself is wrong: parsing (150), a missing or
# disabled table (190, 191), validation (700), an unknown column (710) and
# planning (720). Other failures, such as resource limits (245), internal
# errors (450) or a cancelled query (503), are not fixed by rewriting the SQL.
_INVALID_SQL_CODES = frozenset({150, 190, 191, 700, 710, 720})

# How much of an HTTP error body goes into the error message.
_MAX_ERROR_BODY = 500

# Longer than Pinot's default query timeout (10 seconds), so that a slow query
# fails with Pinot's own timeout error rather than on the client first.
_DEFAULT_TIMEOUT_S = 60.0
# With a timeoutMs query option, the client waits this much longer than it.
_TIMEOUT_MARGIN_S = 10.0

# Flags in a broker response that mean the rows are incomplete. Pinot still
# answers HTTP 200 with no exception, so without these checks a GROUP BY that
# hit numGroupsLimit, or a join cut off by joinOverflowMode=BREAK, would come
# back as if it were the whole result.
_PARTIAL_RESULT_FLAGS = (
    "partialResult",
    "numGroupsLimitReached",
    "maxRowsInJoinReached",
    "maxRowsInWindowReached",
)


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


def _decimal_column(raw: list) -> pa.Array:
    """A BIG_DECIMAL column as decimal128 at the largest scale of its values.

    Values are normalized first, so trailing zeros (a cast literal comes back
    with hundreds of them) don't count toward the scale. Raises ValueError when
    a value is not a finite number or the column needs more than 38 digits.
    """
    values = []
    scale = 0
    integer_digits = 1
    for value in raw:
        if value is None:
            values.append(None)
            continue
        number = decimal.Decimal(str(value))
        if not number.is_finite():
            raise ValueError(f"not a finite decimal: {value!r}")
        number = number.normalize(_EXACT)
        _, digits, exponent = number.as_tuple()
        scale = max(scale, -exponent)
        integer_digits = max(integer_digits, len(digits) + exponent)
        values.append(number)
    if integer_digits + scale > _DECIMAL_PRECISION:
        raise ValueError("decimal needs more than 38 digits")
    return pa.array(values, type=pa.decimal128(_DECIMAL_PRECISION, scale))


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
            if pa.types.is_decimal(arrow_type):
                column = _decimal_column(raw)
                arrow_type = column.type
            else:
                column = pa.array([_cell(v, arrow_type) for v in raw], type=arrow_type)
            columns.append(column)
        except (
            pa.ArrowInvalid,
            pa.ArrowTypeError,
            ValueError,
            decimal.InvalidOperation,
        ):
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
    options = {"useMultistageEngine": "true", "enableNullHandling": "true"}
    # Pinot matches option names case-insensitively, so a user option replaces
    # a default of the same name in any case, and is sent under that name.
    canonical = {key.lower(): key for key in options}
    for key, value in (connection_info.query_options or {}).items():
        name = canonical.get(key.lower())
        if name is None:
            canonical[key.lower()] = name = key
        options[name] = value
    # Pinot treats anything but "true", in any case, as false, so " true" would
    # also select the single-stage engine.
    if options["useMultistageEngine"].strip().lower() != "true":
        raise WrenError(
            ErrorCode.INVALID_CONNECTION_INFO,
            "The Pinot connector runs on the multi-stage engine only; remove "
            "useMultistageEngine from query_options. Wren's model queries use "
            "CTEs, which the single-stage engine cannot run.",
        )
    options["useMultistageEngine"] = "true"
    return options


def _client_timeout(options: dict[str, str]) -> float:
    """Seconds the client waits: past timeoutMs when it is set, so that Pinot's
    own timeout error arrives first."""
    raw = next(
        (value for key, value in options.items() if key.lower() == "timeoutms"), None
    )
    try:
        timeout_ms = float(raw) if raw is not None else None
    except ValueError:
        # Pinot rejects the option itself, with a clearer message.
        timeout_ms = None
    if timeout_ms is None or not timeout_ms > 0:
        return _DEFAULT_TIMEOUT_S
    return timeout_ms / 1000 + _TIMEOUT_MARGIN_S


def _build_client_kwargs(connection_info) -> dict:
    scheme = "https" if connection_info.secure else "http"
    kwargs: dict = {
        "base_url": f"{scheme}://{connection_info.host}:{int(connection_info.port)}",
        "timeout": _client_timeout(_query_options(connection_info)),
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
        self._options = ";".join(f"{key}={value}" for key, value in options.items())
        self.connection = httpx.Client(**_build_client_kwargs(connection_info))
        self._closed = False

    def _error(self, code: int | None, message: str, sql: str, phase: ErrorPhase):
        if code in _TIMEOUT_CODES:
            return TimeoutError(message)
        if code in _INVALID_SQL_CODES:
            error_code = ErrorCode.INVALID_SQL
        elif code in _UNAVAILABLE_CODES or code in _REFUSED_CODES:
            error_code = ErrorCode.GET_CONNECTION_ERROR
        else:
            error_code = ErrorCode.GENERIC_EXTERNAL_ERROR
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
            # Pinot puts the reason (an auth failure, a missing database) in
            # the body.
            body = e.response.text.strip()
            if len(body) > _MAX_ERROR_BODY:
                body = body[:_MAX_ERROR_BODY] + "..."
            message = f"The Pinot broker returned HTTP {status}"
            raise WrenError(
                ErrorCode.GET_CONNECTION_ERROR,
                f"{message}: {body}" if body else message,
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
        reached = [flag for flag in _PARTIAL_RESULT_FLAGS if data.get(flag) is True]
        if reached:
            raise WrenError(
                ErrorCode.GENERIC_EXTERNAL_ERROR,
                "Pinot returned a partial result ("
                + ", ".join(reached)
                + "), so the rows would be incomplete. Raise the limit it hit "
                "(for example the numGroupsLimit, maxRowsInJoin or "
                "maxRowsInWindow query option) or narrow the query.",
                phase=phase,
                metadata={DIALECT_SQL: sql},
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
        if _has_own_limit(sql, self.dialect):
            # The inner LIMIT keeps the subquery's ORDER BY.
            sql = f"SELECT * FROM (\n{sql}\n) AS _sub LIMIT {limit}"
        else:
            # Not wrapped: Pinot drops an ORDER BY inside a subquery that has
            # no LIMIT of its own, so the wrapper would return any rows.
            sql = f"{sql}\nLIMIT {limit}"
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


def _has_own_limit(sql: str, dialect: str | None) -> bool:
    """Whether the outer query has its own LIMIT or OFFSET (the SQL is only read).

    A query that cannot be parsed counts as having one, so it is wrapped
    rather than given a trailing LIMIT that could make it invalid.
    """
    import sqlglot  # noqa: PLC0415
    from sqlglot.errors import ParseError  # noqa: PLC0415

    try:
        statement = sqlglot.parse_one(sql, dialect=dialect)
    except ParseError:
        return True
    return any(statement.args.get(arg) is not None for arg in ("limit", "offset"))


def create_connector(connection_info) -> PinotConnector:
    return PinotConnector(connection_info)
