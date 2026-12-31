"""Native PyMySQL connector for MySQL, Doris and StarRocks.

Replaces the previous ibis-based implementation. Uses the ``PyMySQL`` driver
directly and builds PyArrow tables from cursor descriptions so no ibis
backend is required. ``mysqlclient`` can be selected instead with the
``driver`` connection field or a ``mysql+mysqldb://`` URL.

Doris and StarRocks speak the MySQL wire protocol and reuse the same query
path; they only differ in how the connection is opened.
"""

from __future__ import annotations

import configparser
import json
import ssl
import sys
from collections.abc import Mapping
from contextlib import closing
from decimal import Decimal as PyDecimal
from decimal import InvalidOperation
from functools import cache
from importlib import import_module
from pathlib import Path

import pyarrow as pa
import sqlglot
from loguru import logger
from sqlglot.errors import ParseError, TokenError

from wren.connector.base import (
    ConnectorABC,
    coerce_limit,
    strip_trailing_semicolon,
)
from wren.model.data_source import DataSource
from wren.model.error import ErrorCode, WrenError


def _has_outer_limit(sql: str, dialect: str | None) -> bool:
    """Whether ``sql`` parses and its outer statement has a LIMIT or OFFSET.

    SQL that sqlglot cannot parse or tokenize returns ``False``: it is left
    as it is, so MySQL-only syntax such as the ``{ OJ ... }`` join escape is
    never wrapped. So does SQL nested so deeply that sqlglot's recursive parser
    raises ``RecursionError``. (``pinot._has_own_limit`` is the opposite on
    purpose: it treats unparseable SQL as limited.)
    """
    try:
        statement = sqlglot.parse_one(sql, dialect=dialect)
    except (ParseError, TokenError, RecursionError):
        return False
    return any(statement.args.get(arg) is not None for arg in ("limit", "offset"))


def _apply_limit(sql: str, limit: int, dialect: str | None = None) -> str:
    """Apply ``LIMIT n`` to a user-supplied SQL string.

    Strips any trailing semicolon and whitespace first. A query that parses and
    whose outer SELECT already has ``LIMIT``/``OFFSET`` is wrapped as
    ``SELECT * FROM (...) AS _sub LIMIT n``, because a second ``LIMIT`` is a
    syntax error; any other query, including one sqlglot cannot parse, gets
    ``LIMIT n`` appended.
    ``limit`` MUST already be validated as a non-negative ``int`` by the caller
    — this helper does not re-validate to keep the call site explicit.

    Wrapping is only done when the query is known to have its own
    ``LIMIT``/``OFFSET``. Otherwise it is avoided because it fails with
    ``ER_DUP_FIELDNAME`` whenever the inner SELECT projects two columns with the
    same name (e.g. a join that selects ``a.id`` and ``b.id``). A query with its
    own ``LIMIT`` and such columns still hits that error, and so does one that
    sqlglot cannot parse and that has its own ``LIMIT`` (it gets a second
    ``LIMIT`` appended, as before).
    """
    sql = strip_trailing_semicolon(sql, dialect)
    if _has_outer_limit(sql, dialect):
        return f"SELECT * FROM (\n{sql}\n) AS _sub LIMIT {limit}"
    return f"{sql}\nLIMIT {limit}"


class MySqlConnector(ConnectorABC):
    """Native PyMySQL connector that bypasses ibis-project."""

    def __init__(self, connection_info):
        self._closed = False
        self.connection = _connect(
            _mysql_driver(connection_info), _build_mysql_connect_kwargs(connection_info)
        )
        # Append ANSI_QUOTES to the server-configured sql_mode so identifiers
        # quoted as "name" (the MDL convention) are accepted. CONCAT preserves
        # the server defaults (ONLY_FULL_GROUP_BY, STRICT_TRANS_TABLES, …) —
        # overwriting them would let queries silently behave differently than
        # in the user's own MySQL session.
        #
        # If this init query fails we MUST close the connection so it isn't
        # leaked; the cursor exception would otherwise leave a live socket
        # held by the (now half-constructed) connector.
        try:
            with closing(self.connection.cursor()) as cursor:
                cursor.execute("SET sql_mode=CONCAT(@@sql_mode, ',ANSI_QUOTES')")
        except Exception:
            try:
                self.connection.close()
            except Exception as close_err:
                logger.warning(
                    f"Error closing MySQL connection after init failure: {close_err}"
                )
            finally:
                self._closed = True
            raise

    def query(self, sql: str, limit: int | None = None) -> pa.Table:
        limit = coerce_limit(limit)
        if limit is not None:
            sql = _apply_limit(sql, limit, self.dialect)
        else:
            # Unlimited path: strip trailing terminators so client-pasted SQL
            # matches EXPLAIN / limit composition.
            sql = self._strip(sql)
        with closing(self.connection.cursor()) as cursor:
            cursor.execute(sql)
            return _build_mysql_arrow_table(cursor)

    def dry_run(self, sql: str) -> None:
        # ``EXPLAIN`` validates the SQL on the server (table lookup, column
        # resolution, syntax) without executing it. Prefixing instead of
        # subquery-wrapping side-steps ``ER_DUP_FIELDNAME`` for queries that
        # surface duplicate column names. We strip a trailing semicolon to
        # match the same compose-ability we use for ``query``'s LIMIT path.
        explain_sql = f"EXPLAIN {self._strip(sql)}"
        with closing(self.connection.cursor()) as cursor:
            cursor.execute(explain_sql)
            cursor.fetchall()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.connection.close()
        except Exception as e:
            logger.warning(f"Error closing MySQL connection: {e}")
        finally:
            self._closed = True


class DorisConnector(MySqlConnector):
    """Doris / StarRocks connector. Speaks MySQL protocol; routes through the
    Doris connection (also used for StarRocks, which shares the same wire
    protocol and ``ANSI_QUOTES`` limitation)."""

    def __init__(self, connection_info):
        # Skip MySqlConnector.__init__ — Doris does not accept the ANSI_QUOTES
        # init command.
        self._closed = False
        self.connection = _connect(
            _mysql_driver(connection_info), _build_doris_connect_kwargs(connection_info)
        )


_DRIVERS = ("pymysql", "mysqlclient")


def _mysql_driver(connection_info) -> str:
    """Return the selected driver: the URL scheme, or the ``driver`` field."""
    if hasattr(connection_info, "connection_url"):
        url = connection_info.connection_url.get_secret_value()
        is_mysqldb = url.partition("://")[0].lower() == "mysql+mysqldb"
        return "mysqlclient" if is_mysqldb else "pymysql"

    driver = getattr(connection_info, "driver", None) or "pymysql"
    if driver not in _DRIVERS:
        raise _invalid_option(
            f"Unknown MySQL driver {driver!r}; expected one of {', '.join(_DRIVERS)}"
        )
    return driver


def _import_driver(module: str, extra: str):
    try:
        return import_module(module)
    except ImportError as e:
        raise WrenError(
            ErrorCode.NOT_IMPLEMENTED,
            f"The MySQL driver requires additional dependencies: {e}. "
            f"Install with: pip install 'wrenai[{extra}]'",
        ) from e


def _connect(driver: str, kwargs: dict):
    if driver == "mysqlclient":
        return _import_driver("MySQLdb", "mysqlclient").connect(**kwargs)

    return _import_driver("pymysql", "mysql").connect(
        **kwargs, conv=_mysql_conversions(), cursorclass=_mysql_cursor_class()
    )


@cache
def _mysql_cursor_class() -> type:
    from pymysql.cursors import Cursor  # noqa: PLC0415

    class FlagsCursor(Cursor):
        """Exposes column flags, which the Arrow type mapping depends on for
        UNSIGNED and BINARY columns. PEP 249 ``description`` omits them."""

        @property
        def description_flags(self) -> tuple[int, ...] | None:
            if self.description is None:
                return None
            return tuple(field.flags for field in self._result.fields)

    return FlagsCursor


@cache
def _mysql_conversions() -> dict:
    """PyMySQL's converters, with unrepresentable temporal values as NULL.

    PyMySQL returns values such as ``0000-00-00`` as the raw string, which
    cannot be stored in an Arrow date or timestamp column.
    """
    from pymysql.constants import FIELD_TYPE as FT  # noqa: PLC0415
    from pymysql.converters import conversions  # noqa: PLC0415

    def null_if_unparsed(convert):
        def converter(value):
            result = convert(value)
            return None if isinstance(result, str) else result

        return converter

    result = dict(conversions)
    for code in (FT.DATE, FT.DATETIME, FT.TIMESTAMP, FT.TIME):
        result[code] = null_if_unparsed(result[code])
    return result


def create_connector(data_source: DataSource, connection_info) -> MySqlConnector:
    if data_source in (DataSource.doris, DataSource.starrocks):
        return DorisConnector(connection_info)
    return MySqlConnector(connection_info)


# ---------------------------------------------------------------------------
# Arrow conversion helpers
# ---------------------------------------------------------------------------

# MySQL ``DECIMAL(M, D)`` allows ``M`` up to 65 and ``D`` up to 30. Doris uses
# the same protocol and supports precision and scale up to 76 when Decimal256 is
# enabled. Use Arrow's full Decimal256 range so the shared conversion preserves
# both data sources.
_ARROW_DECIMAL128_MAX_PRECISION = 38
_ARROW_DECIMAL256_MAX_PRECISION = 76
# Fallback used when ``cursor.description`` does not carry precision/scale
# (e.g. for the legacy ``FIELD_TYPE.DECIMAL`` code or other cursor types).
_MYSQL_DECIMAL_FALLBACK_PRECISION = 38
_MYSQL_DECIMAL_FALLBACK_SCALE = 9


@cache
def _mysql_field_type_map() -> dict[int, pa.DataType]:
    """Build the FIELD_TYPE → Arrow map once per process.

    Returns a fully-populated local dict, then ``functools.cache`` publishes
    the reference atomically. Concurrent callers either see the fully-built
    dict or wait on the cache's GIL-protected slot — they never observe a
    partially-populated map.
    """
    from pymysql.constants import FIELD_TYPE as FT  # noqa: PLC0415

    base_map: dict[str, pa.DataType] = {
        "TINY": pa.int8(),
        "SHORT": pa.int16(),
        "LONG": pa.int32(),
        "INT24": pa.int32(),
        "LONGLONG": pa.int64(),
        "FLOAT": pa.float32(),
        "DOUBLE": pa.float64(),
        # ``DECIMAL`` / ``NEWDECIMAL`` are placeholders — the actual precision
        # and scale are read from ``cursor.description`` per-column.
        "DECIMAL": pa.decimal128(
            _MYSQL_DECIMAL_FALLBACK_PRECISION, _MYSQL_DECIMAL_FALLBACK_SCALE
        ),
        "NEWDECIMAL": pa.decimal128(
            _MYSQL_DECIMAL_FALLBACK_PRECISION, _MYSQL_DECIMAL_FALLBACK_SCALE
        ),
        "STRING": pa.string(),
        "VAR_STRING": pa.string(),
        "VARCHAR": pa.string(),
        "ENUM": pa.string(),
        "SET": pa.string(),
        "TINY_BLOB": pa.binary(),
        "MEDIUM_BLOB": pa.binary(),
        "LONG_BLOB": pa.binary(),
        "BLOB": pa.binary(),
        "JSON": pa.string(),
        "DATE": pa.date32(),
        "NEWDATE": pa.date32(),
        # MySQL ``TIME`` ranges ``-838:59:59`` to ``838:59:59`` and can be
        # negative — semantics PyArrow ``time64("us")`` cannot represent
        # (it only accepts 0–24h positive values). ``duration("us")`` is the
        # smallest Arrow type that captures the full MySQL range without loss.
        "TIME": pa.duration("us"),
        "DATETIME": pa.timestamp("us"),
        "TIMESTAMP": pa.timestamp("us"),
        "YEAR": pa.int16(),
        "BIT": pa.binary(),
        "GEOMETRY": pa.string(),
        "NULL": pa.null(),
    }
    result: dict[int, pa.DataType] = {}
    for name, arrow_type in base_map.items():
        code = getattr(FT, name, None)
        if code is not None:
            result[code] = arrow_type
    return result


@cache
def _mysql_unsigned_variant_map() -> dict[int, pa.DataType]:
    """Build the FIELD_TYPE → unsigned-Arrow map once per process."""
    from pymysql.constants import FIELD_TYPE as FT  # noqa: PLC0415

    result: dict[int, pa.DataType] = {}
    for name, arrow_type in (
        ("TINY", pa.uint8()),
        ("SHORT", pa.uint16()),
        ("LONG", pa.uint32()),
        ("INT24", pa.uint32()),
        ("LONGLONG", pa.uint64()),
    ):
        code = getattr(FT, name, None)
        if code is not None:
            result[code] = arrow_type
    return result


@cache
def _mysql_blob_codes() -> frozenset[int]:
    """Build the set of BLOB-family FIELD_TYPE codes once per process."""
    from pymysql.constants import FIELD_TYPE as FT  # noqa: PLC0415

    return frozenset(
        code
        for code in (
            getattr(FT, n, None)
            for n in ("BLOB", "TINY_BLOB", "MEDIUM_BLOB", "LONG_BLOB")
        )
        if code is not None
    )


@cache
def _mysql_string_codes() -> frozenset[int]:
    """Build the set of STRING-family FIELD_TYPE codes once per process."""
    from pymysql.constants import FIELD_TYPE as FT  # noqa: PLC0415

    return frozenset(
        code
        for code in (getattr(FT, n, None) for n in ("STRING", "VAR_STRING", "VARCHAR"))
        if code is not None
    )


@cache
def _mysql_decimal_codes() -> frozenset[int]:
    """Build the set of DECIMAL-family FIELD_TYPE codes once per process."""
    from pymysql.constants import FIELD_TYPE as FT  # noqa: PLC0415

    return frozenset(
        code
        for code in (getattr(FT, n, None) for n in ("DECIMAL", "NEWDECIMAL"))
        if code is not None
    )


def _arrow_decimal_from_mysql_field(
    display_length: int | None,
    scale: int | None,
    is_unsigned: bool = False,
) -> pa.DataType:
    """Derive an Arrow decimal type from a PyMySQL cursor description entry.

    PyMySQL populates ``description[4]`` (PEP 249 ``precision``) with the
    ``MYSQL_FIELD.length`` — i.e. the *display length*, which includes one
    byte for the decimal point (when ``D > 0``) and one byte for the sign
    when the column is signed. The declared ``DECIMAL(M, D)`` precision ``M``
    is recovered as::

        M = length - (0 if unsigned else 1) - (1 if D > 0 else 0)

    MySQL allows precision up to 65 and scale up to 30. Doris uses the same
    protocol and supports precision and scale up to 76 when Decimal256 is
    enabled. Arrow ``decimal128`` covers precision up to 38, while
    ``decimal256`` covers both data sources' wider decimals. The previous
    hard-coded ``decimal128(38, 9)`` would silently lose digits when ``D > 9``.
    """
    precision, scale = _mysql_decimal_precision_scale(
        display_length, scale, is_unsigned
    )
    precision = min(precision, _ARROW_DECIMAL256_MAX_PRECISION)
    scale = min(scale, precision)
    return _arrow_decimal_type(precision, scale)


def _mysql_decimal_precision_scale(
    display_length: int | None,
    scale: int | None,
    is_unsigned: bool,
) -> tuple[int, int]:
    """Return raw MySQL decimal precision and scale without Arrow clamping."""
    if display_length is None or display_length <= 0:
        precision = _MYSQL_DECIMAL_FALLBACK_PRECISION
    else:
        derived_scale = scale if scale is not None and scale >= 0 else 0
        sign_overhead = 0 if is_unsigned else 1
        point_overhead = 1 if derived_scale > 0 else 0
        precision = int(display_length) - sign_overhead - point_overhead
        if precision <= 0:
            precision = _MYSQL_DECIMAL_FALLBACK_PRECISION
    if scale is None or scale < 0:
        scale = _MYSQL_DECIMAL_FALLBACK_SCALE
    precision = int(precision)
    scale = min(int(scale), precision)
    return precision, scale


def _arrow_decimal_type(precision: int, scale: int) -> pa.DataType:
    if precision <= _ARROW_DECIMAL128_MAX_PRECISION:
        return pa.decimal128(precision, scale)
    return pa.decimal256(precision, scale)


def _mysql_decimal_value_shape(value) -> tuple[int, int] | None:
    """Return integer digits and scale needed to preserve one decimal value."""
    try:
        value = value if isinstance(value, PyDecimal) else PyDecimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not value.is_finite():
        return None
    _, digits, exponent = value.as_tuple()
    if exponent >= 0:
        return len(digits) + exponent, 0
    value_scale = -exponent
    return max(len(digits) - value_scale, 0), value_scale


def _mysql_decimal_type_for_values(
    display_length: int | None,
    scale: int | None,
    is_unsigned: bool,
    values: list,
) -> pa.DataType:
    """Choose an exact Arrow type for one result set's concrete values.

    The returned type may differ between result sets when expression metadata
    understates the fetched values. Values beyond Arrow Decimal256, invalid
    values, and non-finite values use exact strings instead of losing data.
    """
    precision, scale = _mysql_decimal_precision_scale(
        display_length, scale, is_unsigned
    )
    shapes = [
        _mysql_decimal_value_shape(value) for value in values if value is not None
    ]
    if not shapes:
        precision = min(precision, _ARROW_DECIMAL256_MAX_PRECISION)
        scale = min(scale, precision)
        return _arrow_decimal_type(precision, scale)
    if any(shape is None for shape in shapes):
        return pa.string()

    integer_digits = max(shape[0] for shape in shapes if shape is not None)
    value_scale = max(shape[1] for shape in shapes if shape is not None)
    if integer_digits + value_scale > _ARROW_DECIMAL256_MAX_PRECISION:
        return pa.string()

    # Release unused metadata scale before crossing the Decimal128 boundary.
    if (
        precision <= _ARROW_DECIMAL128_MAX_PRECISION
        and integer_digits + value_scale <= _ARROW_DECIMAL128_MAX_PRECISION
    ):
        target_scale = max(
            value_scale,
            min(scale, _ARROW_DECIMAL128_MAX_PRECISION - integer_digits),
        )
        target_precision = max(precision, integer_digits + target_scale)
        return pa.decimal128(target_precision, target_scale)

    # Apply the same rebalancing at the Decimal256 boundary.
    target_scale = max(
        value_scale,
        min(scale, _ARROW_DECIMAL256_MAX_PRECISION - integer_digits),
    )
    target_precision = max(
        min(precision, _ARROW_DECIMAL256_MAX_PRECISION),
        integer_digits + target_scale,
    )
    return _arrow_decimal_type(target_precision, target_scale)


def _mysql_field_arrow_type(
    type_code: int,
    flags: int = 0,
    precision: int | None = None,
    scale: int | None = None,
    values: list | None = None,
) -> pa.DataType:
    from pymysql.constants import FLAG  # noqa: PLC0415

    field_map = _mysql_field_type_map()
    unsigned_map = _mysql_unsigned_variant_map()
    blob_codes = _mysql_blob_codes()
    string_codes = _mysql_string_codes()
    decimal_codes = _mysql_decimal_codes()

    base = field_map.get(type_code, pa.string())

    if flags & FLAG.UNSIGNED and type_code in unsigned_map:
        return unsigned_map[type_code]

    # DECIMAL precision/scale come from ``cursor.description`` (PEP 249 fields
    # ``precision`` / ``scale``). MySQL ``DECIMAL(M, D)`` allows scale up to 30
    # — the previous hard-coded ``decimal128(38, 9)`` would lose digits when
    # ``D > 9``.
    if type_code in decimal_codes:
        if values is not None:
            return _mysql_decimal_type_for_values(
                precision,
                scale,
                is_unsigned=bool(flags & FLAG.UNSIGNED),
                values=values,
            )
        return _arrow_decimal_from_mysql_field(
            precision, scale, is_unsigned=bool(flags & FLAG.UNSIGNED)
        )

    # MySQL packs both TEXT and BLOB into FIELD_TYPE.*BLOB; BINARY flag is the
    # discriminator. Without BINARY they are TEXT (string); with BINARY they
    # are real BLOB (bytes — keep base type).
    if type_code in blob_codes and not (flags & FLAG.BINARY):
        return pa.string()

    # STRING / VAR_STRING with BINARY flag is BINARY/VARBINARY (bytes).
    if type_code in string_codes and (flags & FLAG.BINARY):
        return pa.binary()

    return base


def _build_mysql_result_column(
    name: str,
    type_code: int,
    flags: int,
    precision: int | None,
    scale: int | None,
    values: list,
    arrow_type: pa.DataType,
) -> tuple[pa.Array, pa.DataType]:
    """Build one result column, scanning decimal values only after failure."""
    if not values:
        return pa.array([], type=arrow_type), arrow_type
    if not pa.types.is_decimal(arrow_type):
        return _build_mysql_column(values, arrow_type), arrow_type

    try:
        return _build_mysql_column(values, arrow_type), arrow_type
    except (InvalidOperation, pa.ArrowInvalid):
        arrow_type = _mysql_field_arrow_type(
            type_code,
            flags,
            precision=precision,
            scale=scale,
            values=values,
        )
        if pa.types.is_string(arrow_type):
            logger.warning(
                "MySQL decimal column {!r} cannot be safely converted to an "
                "Arrow decimal; returning exact strings for this result set",
                name,
            )
        return _build_mysql_column(values, arrow_type), arrow_type


def _build_mysql_arrow_table(cursor) -> pa.Table:
    """Convert a PyMySQL cursor result to a PyArrow table.

    Decimal columns optimistically use their metadata type. If concrete values
    do not fit, their type is derived from that result set and may fall back to
    exact strings; that fallback emits a warning naming the affected column.
    """
    if cursor.description is None:
        return pa.table({})

    # ``cursor.description_flags`` is a tuple of int flag bitmasks provided by
    # the connector's cursor class. Other cursors may not provide it; in that
    # case we fall back to zero flags (BLOB → string, ignore UNSIGNED).
    flags_attr = getattr(cursor, "description_flags", None)
    if flags_attr is not None:
        flag_list = list(flags_attr)
    else:
        flag_list = [0] * len(cursor.description)
    flag_list = (flag_list + [0] * len(cursor.description))[: len(cursor.description)]

    rows = cursor.fetchall()
    columns = [[row[i] for row in rows] for i in range(len(cursor.description))]
    fields = []
    arrays = []
    for i, col in enumerate(cursor.description):
        # PEP 249 ``description`` tuple:
        #   (name, type_code, display_size, internal_size, precision, scale, null_ok)
        # PyMySQL populates ``precision``/``scale`` for ``NEWDECIMAL`` columns,
        # which lets us reflect the actual ``DECIMAL(M, D)`` instead of using
        # a hard-coded ``decimal128(38, 9)``.
        precision = col[4] if len(col) > 4 else None
        scale = col[5] if len(col) > 5 else None
        flags = flag_list[i] or 0
        arrow_type = _mysql_field_arrow_type(
            col[1],
            flags,
            precision=precision,
            scale=scale,
        )
        array, arrow_type = _build_mysql_result_column(
            col[0], col[1], flags, precision, scale, columns[i], arrow_type
        )
        fields.append(pa.field(col[0], arrow_type, nullable=True))
        arrays.append(array)
    schema = pa.schema(fields)

    # ``pa.table(dict(...), schema=...)`` silently drops a column when two
    # fields share the same name (the dict collapses the duplicate). Use
    # ``pa.Table.from_arrays`` so a query like
    # ``SELECT a.id, b.id FROM t a JOIN t b`` round-trips both ``id``
    # columns instead of returning a one-column table.
    return pa.Table.from_arrays(arrays, schema=schema)


def _build_mysql_column(values: list, arrow_type: pa.DataType) -> pa.Array:
    """Convert PyMySQL values into a PyArrow array of the given Arrow type."""
    if pa.types.is_string(arrow_type):
        processed = []
        for v in values:
            if v is None:
                processed.append(None)
            elif isinstance(v, bytes):
                processed.append(v.decode("utf-8", errors="replace"))
            elif isinstance(v, dict | list | tuple):
                processed.append(json.dumps(v, default=str))
            elif isinstance(v, str):
                processed.append(v)
            else:
                processed.append(str(v))
        return pa.array(processed, type=pa.string(), from_pandas=True)

    if pa.types.is_binary(arrow_type):
        processed = [bytes(v) if isinstance(v, memoryview) else v for v in values]
        return pa.array(processed, type=arrow_type, from_pandas=True)

    if pa.types.is_decimal(arrow_type):
        processed = [
            None
            if v is None
            else (v if isinstance(v, PyDecimal) else PyDecimal(str(v)))
            for v in values
        ]
        return pa.array(processed, type=arrow_type, from_pandas=False)

    if pa.types.is_timestamp(arrow_type):
        return pa.array(values, type=arrow_type, from_pandas=True)

    if pa.types.is_duration(arrow_type):
        # PyMySQL returns TIME columns as ``datetime.timedelta``. PyArrow's
        # ``duration("us")`` accepts ``timedelta`` directly, but we convert to
        # signed microseconds explicitly so negative values (MySQL TIME may go
        # down to ``-838:59:59``) and values beyond 24h survive without loss.
        # ``timedelta.total_seconds() * 1e6`` would lose precision; we instead
        # combine ``days``, ``seconds`` and ``microseconds`` — all of which are
        # signed on negative ``timedelta`` values.
        import datetime  # noqa: PLC0415

        processed = [
            None
            if v is None
            else (
                v.days * 86_400_000_000 + v.seconds * 1_000_000 + v.microseconds
                if isinstance(v, datetime.timedelta)
                else v
            )
            for v in values
        ]
        return pa.array(processed, type=arrow_type, from_pandas=True)

    if pa.types.is_null(arrow_type):
        return pa.array([None] * len(values), type=pa.null())

    return pa.array(values, type=arrow_type, from_pandas=True)


# ---------------------------------------------------------------------------
# Connect kwargs helpers
# ---------------------------------------------------------------------------


def _parse_mysql_connection_url(url: str):
    """Parse a MySQL URL after escaping raw brackets in userinfo only.

    ``urllib.parse.urlparse`` treats ``[`` / ``]`` anywhere in the netloc as
    IPv6 host delimiters. That is correct for hosts like ``mysql://[::1]/db``
    but it breaks on raw credentials such as ``mysql://user:p[a]ss@host/db``.
    Sanitise only the userinfo segment so valid IPv6 hosts still parse.
    """
    from urllib.parse import urlparse  # noqa: PLC0415

    scheme_idx = url.find("://")
    if scheme_idx == -1:
        return urlparse(url)

    prefix = url[: scheme_idx + 3]
    rest = url[scheme_idx + 3 :]

    authority_end = len(rest)
    for separator in "/?#":
        idx = rest.find(separator)
        if idx != -1:
            authority_end = min(authority_end, idx)

    authority = rest[:authority_end]
    if "@" not in authority:
        return urlparse(url)

    userinfo, hostinfo = authority.rsplit("@", 1)
    sanitized_userinfo = userinfo.replace("[", "%5B").replace("]", "%5D")
    sanitized_url = f"{prefix}{sanitized_userinfo}@{hostinfo}{rest[authority_end:]}"
    return urlparse(sanitized_url)


def _build_mysql_connect_kwargs(connection_info) -> dict:
    """Translate ``MySqlConnectionInfo`` / ``ConnectionUrl`` into driver kwargs."""
    from urllib.parse import parse_qsl, unquote  # noqa: PLC0415

    if hasattr(connection_info, "connection_url"):
        url = connection_info.connection_url.get_secret_value()
        parsed = _parse_mysql_connection_url(url)
        if parsed.scheme not in {"mysql", "mysql+pymysql", "mysql+mysqldb"}:
            raise WrenError(
                ErrorCode.INVALID_CONNECTION_INFO,
                "MySQL connection URL must use mysql:// scheme",
            )

        kwargs = dict(parse_qsl(parsed.query))
        if connection_info.kwargs:
            kwargs.update(connection_info.kwargs)

        host = parsed.hostname or "127.0.0.1"
        if host == "localhost":
            host = "127.0.0.1"

        out: dict = {
            "host": host,
            "port": int(parsed.port) if parsed.port else 3306,
            "user": unquote(parsed.username) if parsed.username else None,
            "password": unquote(parsed.password) if parsed.password else "",
            "database": unquote(parsed.path.lstrip("/")) if parsed.path else None,
            "charset": "utf8mb4",
            "use_unicode": True,
            "autocommit": True,
        }
        return _to_driver_kwargs(_mysql_driver(connection_info), out, kwargs)

    info = connection_info
    kwargs = dict(info.kwargs) if info.kwargs else {}

    # Connect to "localhost" over TCP on IPv4; mysqlclient would use a unix socket.
    host = info.host
    if host == "localhost":
        host = "127.0.0.1"

    out = {
        "host": host,
        "port": int(info.port),
        "user": info.user,
        "password": (info.password.get_secret_value() if info.password else ""),
        "database": info.database,
        "charset": "utf8mb4",
        "use_unicode": True,
        "autocommit": True,
    }
    ssl_fields = _mysql_ssl_kwargs(info)
    if ssl_fields is not None:
        out["ssl"] = ssl_fields
        out["ssl_mode"] = info.ssl_mode.upper() if "ca" in ssl_fields else "REQUIRED"
    return _to_driver_kwargs(_mysql_driver(connection_info), out, kwargs)


def _build_doris_connect_kwargs(connection_info) -> dict:
    """Translate ``DorisConnectionInfo`` / ``StarRocksConnectionInfo`` /
    ``ConnectionUrl`` into driver kwargs."""
    if hasattr(connection_info, "connection_url"):
        return _build_mysql_connect_kwargs(connection_info)

    info = connection_info
    kwargs = dict(info.kwargs) if info.kwargs else {}
    host = info.host
    if host == "localhost":
        host = "127.0.0.1"
    out = {
        "host": host,
        "port": int(info.port),
        "user": info.user,
        "password": (info.password.get_secret_value() if info.password else ""),
        "database": info.database,
        "charset": "utf8mb4",
        "use_unicode": True,
        "autocommit": True,
    }
    return _to_driver_kwargs(_mysql_driver(connection_info), out, kwargs)


def _mysql_ssl_kwargs(info) -> dict | None:
    """Collect the TLS settings from ``MySqlConnectionInfo`` SSL fields."""
    ssl_mode = info.ssl_mode if hasattr(info, "ssl_mode") and info.ssl_mode else None
    ssl_mode = ssl_mode.lower() if ssl_mode else None
    if not ssl_mode or ssl_mode == "disabled":
        return None
    if ssl_mode in ("verify_ca", "verify_identity"):
        if not info.ssl_ca:
            raise WrenError(
                ErrorCode.INVALID_CONNECTION_INFO,
                "SSL CA must be provided when SSL mode is "
                f"{ssl_mode.replace('_', ' ').upper()}",
            )
        return {"ca": info.ssl_ca.get_secret_value()}
    # 'enabled' / any other non-disabled mode: require SSL without CA verification.
    return {}


# The file PyMySQL reads when only ``read_default_group`` is given.
_DEFAULT_OPTION_FILE = "c:\\my.ini" if sys.platform.startswith("win") else "/etc/my.cnf"

_SSL_MODES = ("DISABLED", "PREFERRED", "REQUIRED", "VERIFY_CA", "VERIFY_IDENTITY")

# Options handed to PyMySQL under their own name. PyMySQL's ``ssl_*`` options
# are deliberately absent: they would replace the TLS settings built from
# ``ssl_mode``.
_DRIVER_OPTIONS = frozenset(
    {
        "autocommit",
        "binary_prefix",
        "charset",
        "client_flag",
        "collation",
        "connect_timeout",
        "database",
        "host",
        "init_command",
        "local_infile",
        "password",
        "port",
        "read_default_file",
        "read_default_group",
        "read_timeout",
        "sql_mode",
        "unix_socket",
        "use_unicode",
        "user",
        "write_timeout",
    }
)
_TIMEOUT_OPTIONS = ("connect_timeout", "read_timeout", "write_timeout")
_INTEGER_OPTIONS = (
    "port",
    "client_flag",
    "local_infile",
    "multi_statements",
    *_TIMEOUT_OPTIONS,
)


def _invalid_option(message: str) -> WrenError:
    return WrenError(ErrorCode.INVALID_CONNECTION_INFO, message)


def _to_driver_kwargs(driver: str, options: dict, user_options: dict) -> dict:
    """Merge user options over ``options`` for the selected driver."""
    if driver == "mysqlclient":
        # The options already use the names of the MySQL client library.
        return {**options, **user_options}
    return _to_pymysql_kwargs(options, user_options)


def _to_pymysql_kwargs(options: dict, user_options: dict) -> dict:
    """Merge user options over ``options`` and translate them for PyMySQL.

    URL query options and profile ``kwargs`` use the option names of the
    MySQL client library (``ssl_mode``, ``passwd``, ``db``, ...), several of
    which PyMySQL rejects or interprets differently.
    """
    out = {**options, **user_options}
    for alias, name in (("passwd", "password"), ("db", "database")):
        if alias in out:
            out[name] = out.pop(alias)

    ssl_options = _driver_ssl_options(out, explicit_mode="ssl_mode" in user_options)

    if "auth_plugin" in out:
        del out["auth_plugin"]
        logger.warning("Ignoring 'auth_plugin': it is negotiated with the server")
    if "compress" in out:
        del out["compress"]
        logger.warning("Ignoring 'compress': protocol compression is not supported")
    public_key_path = out.pop("server_public_key_path", None)

    unsupported = sorted(set(out) - _DRIVER_OPTIONS - {"multi_statements"})
    if unsupported:
        raise _invalid_option(
            f"Unsupported MySQL connection option(s): {', '.join(unsupported)}"
        )

    # URL query options and ``kwargs`` values are strings. PyMySQL would read
    # ``local_infile="0"`` as true and reject string timeouts.
    for name in _INTEGER_OPTIONS:
        if name in out:
            try:
                out[name] = int(out[name])
            except (TypeError, ValueError) as e:
                raise _invalid_option(f"'{name}' must be an integer") from e
    # 0 asks for the driver default; PyMySQL only accepts positive timeouts.
    for name in _TIMEOUT_OPTIONS:
        if out.get(name) == 0:
            del out[name]

    if out.pop("multi_statements", 0):
        client = _import_driver("pymysql.constants.CLIENT", "mysql")
        out["client_flag"] = out.get("client_flag", 0) | client.MULTI_STATEMENTS
    if public_key_path:
        try:
            out["server_public_key"] = Path(public_key_path).read_bytes()
        except OSError as e:
            raise _invalid_option(f"Cannot read server public key: {e}") from e
    # PyMySQL encodes a ``str`` password as latin-1; the server expects UTF-8.
    if isinstance(out.get("password"), str):
        out["password"] = out["password"].encode("utf-8")

    out.update(ssl_options)
    return out


def _driver_ssl_options(options: dict, explicit_mode: bool) -> dict:
    """Pop ``ssl`` / ``ssl_mode`` from ``options`` and return PyMySQL's TLS kwargs.

    An empty result means PREFERRED, PyMySQL's default: use TLS when the server
    offers it. Any stronger mode passes an ``SSLContext``, with which PyMySQL
    fails rather than falling back to plaintext.
    """
    mode = options.pop("ssl_mode", None)
    material: Mapping = {}
    if "ssl" in options:
        value = options.pop("ssl")
        if isinstance(value, Mapping):
            material = value
            if mode is None and material:
                mode = "REQUIRED"
        elif isinstance(value, str):
            logger.warning("Ignoring string 'ssl' option; use 'ssl_mode' instead")
        elif mode is None:
            mode = "REQUIRED" if value else "DISABLED"

    file_options = _option_file_ssl(options)
    file_mode = file_options.get("mode", "").upper() or None
    # A profile's default ``sslMode`` arrives here as REQUIRED. It must not turn
    # off the certificate checks the option file asks for.
    verified_by_file = file_mode in ("VERIFY_CA", "VERIFY_IDENTITY")
    if mode is None or (mode == "REQUIRED" and verified_by_file and not explicit_mode):
        mode = file_mode
    if mode is not None and mode not in _SSL_MODES:
        raise _invalid_option(
            f"Unknown ssl_mode {mode!r}; expected one of {', '.join(_SSL_MODES)}"
        )

    if mode == "DISABLED":
        return {"ssl_disabled": True}
    if mode in (None, "PREFERRED"):
        # A client certificate cannot be expressed without requiring TLS.
        if not (material.get("cert") or material.get("key")):
            return {}
        mode = "REQUIRED"
    return {"ssl": _mysql_ssl_context(mode, {**file_options, **material})}


def _option_file_ssl(options: dict) -> dict[str, str]:
    """Return the ``ssl-*`` settings of the option file PyMySQL is told to read.

    PyMySQL ignores ``ssl-mode``, and skips the other settings when it is given
    an ``SSLContext``.
    """
    path, group = options.get("read_default_file"), options.get("read_default_group")
    if not (path or group):
        return {}
    path, group = path or _DEFAULT_OPTION_FILE, group or "client"
    parser = _import_driver("pymysql.optionfile", "mysql").Parser()
    try:
        parser.read(Path(path).expanduser())
        return {
            name: parser.get(group, f"ssl-{name}")
            for name in ("mode", "ca", "capath", "cert", "key", "password", "cipher")
            if parser.has_option(group, f"ssl-{name}")
        }
    except (configparser.Error, TypeError, UnicodeDecodeError) as e:
        raise _invalid_option(f"Invalid MySQL option file {path}: {e}") from e


def _mysql_ssl_context(mode: str, material: Mapping) -> ssl.SSLContext:
    """Build the TLS context for REQUIRED, VERIFY_CA or VERIFY_IDENTITY."""
    ca, capath = material.get("ca"), material.get("capath")
    if mode != "REQUIRED" and not (ca or capath):
        raise _invalid_option(f"SSL CA must be provided when SSL mode is {mode}")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = mode == "VERIFY_IDENTITY"
    # MySQL's auto-generated certificates fail the strict X.509 checks that
    # Python 3.13 enables by default.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    cert, key = material.get("cert"), material.get("key")
    try:
        if mode == "REQUIRED":
            context.verify_mode = ssl.CERT_NONE
        else:
            context.load_verify_locations(cafile=ca, capath=capath)
        if cert or key:
            # Without a password, OpenSSL would prompt for one on the terminal.
            password = material.get("password", "")
            context.load_cert_chain(cert or key, key or cert, password=password)
        if material.get("cipher"):
            context.set_ciphers(material["cipher"])
    except (OSError, ssl.SSLError) as e:
        raise _invalid_option(f"Invalid MySQL SSL settings: {e}") from e
    return context
