"""Unit tests for native MySQL connector helpers.

These tests cover the pure helpers in ``wren.connector.mysql`` — limit
sanitisation, SQL composition, decimal type derivation — without requiring
a live MySQL server.
"""

from __future__ import annotations

import ssl
import sys

import pyarrow as pa
import pytest
import sqlglot
from sqlglot.errors import ParseError, TokenError

import wren.connector.mysql as mysql_connector
from wren.connector.base import coerce_limit
from wren.connector.mysql import (
    _apply_limit,
    _arrow_decimal_from_mysql_field,
    _build_mysql_column,
    _build_mysql_connect_kwargs,
    _mysql_blob_codes,
    _mysql_decimal_codes,
    _mysql_decimal_type_for_values,
    _mysql_field_type_map,
    _mysql_string_codes,
    _mysql_unsigned_variant_map,
)
from wren.model.error import ErrorCode, WrenError

pytestmark = pytest.mark.unit


class _FakeConnUrl:
    def __init__(self, url: str) -> None:
        self._url = url

    def get_secret_value(self) -> str:
        return self._url


class _FakeConnInfoFromUrl:
    def __init__(self, url: str, kwargs: dict[str, str] | None = None) -> None:
        self.connection_url = _FakeConnUrl(url)
        self.kwargs = kwargs


class _FakeCursor:
    def __init__(self, description: list[tuple], rows: list[tuple]) -> None:
        self.description = description
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows


# ── coerce_limit (shared base helper; mysql private removed) ─────────────


def test_coerce_limit_none_passthrough() -> None:
    assert coerce_limit(None) is None


def test_coerce_limit_accepts_int() -> None:
    assert coerce_limit(10) == 10


def test_coerce_limit_accepts_numeric_string() -> None:
    # ``int()`` accepts numeric strings — keep that contract.
    assert coerce_limit("25") == 25


def test_coerce_limit_rejects_injection_string() -> None:
    """A crafted limit value must not survive ``int()`` coercion."""
    with pytest.raises(ValueError):
        coerce_limit("1; DROP TABLE foo")


def test_coerce_limit_rejects_negative() -> None:
    with pytest.raises(ValueError):
        coerce_limit(-1)


def test_coerce_limit_rejects_fractional_decimal_and_fraction() -> None:
    from decimal import Decimal
    from fractions import Fraction

    with pytest.raises(ValueError, match="integral"):
        coerce_limit(Decimal("1.5"))
    with pytest.raises(ValueError, match="integral"):
        coerce_limit(Fraction(3, 2))
    with pytest.raises(ValueError):
        coerce_limit(Decimal("-0.5"))


# ── _apply_limit ──────────────────────────────────────────────────────────


def test_apply_limit_appends_clause() -> None:
    out = _apply_limit("SELECT a FROM t", 5)
    assert out.endswith("LIMIT 5")
    assert "SELECT a FROM t" in out


def test_apply_limit_strips_trailing_semicolon() -> None:
    out = _apply_limit("SELECT a FROM t;", 3)
    assert "; " not in out
    assert out.endswith("LIMIT 3")
    assert ";" not in out.split("LIMIT")[0]


def test_apply_limit_zero() -> None:
    out = _apply_limit("SELECT a FROM t", 0)
    assert out.endswith("LIMIT 0")


def test_apply_limit_wraps_query_with_own_limit() -> None:
    out = _apply_limit("SELECT a FROM t LIMIT 5", 1001, "mysql")
    assert out == "SELECT * FROM (\nSELECT a FROM t LIMIT 5\n) AS _sub LIMIT 1001"


def test_apply_limit_appends_when_no_own_limit() -> None:
    out = _apply_limit("SELECT a FROM t ORDER BY a", 1001, "mysql")
    assert out == "SELECT a FROM t ORDER BY a\nLIMIT 1001"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            "SELECT a FROM t LIMIT 5;",
            "SELECT * FROM (\nSELECT a FROM t LIMIT 5\n) AS _sub LIMIT 10",
        ),
        ("SELECT a FROM t;", "SELECT a FROM t\nLIMIT 10"),
    ],
)
def test_apply_limit_trailing_semicolon(sql: str, expected: str) -> None:
    assert _apply_limit(sql, 10, "mysql") == expected


def test_apply_limit_appends_for_odbc_outer_join_escape() -> None:
    # MySQL's ``{ OJ ... }`` join escape is valid MySQL that sqlglot may not
    # parse. It must get ``LIMIT`` appended and never be wrapped: the wrapper
    # would expose both ``id`` columns (ER_DUP_FIELDNAME).
    sql = "SELECT a.id, b.id FROM { OJ t a LEFT OUTER JOIN t b ON a.id = b.id }"
    assert _apply_limit(sql, 10, "mysql") == f"{sql}\nLIMIT 10"


@pytest.mark.parametrize(
    "error", [ParseError("boom"), TokenError("boom"), RecursionError("boom")]
)
def test_apply_limit_appends_when_sql_cannot_be_parsed(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def _raise(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(sqlglot, "parse_one", _raise)
    sql = "SELECT a FROM t LIMIT 5"
    assert _apply_limit(sql, 10, "mysql") == f"{sql}\nLIMIT 10"


def test_apply_limit_appends_for_deeply_nested_parentheses() -> None:
    # sqlglot's recursive-descent parser can exceed Python's recursion limit on
    # deeply nested input. That must not fail the query before it reaches MySQL:
    # the SQL is left as it is and ``LIMIT`` is appended.
    depth = 60
    sql = f"SELECT {'(' * depth}1{')' * depth} AS a"
    assert _apply_limit(sql, 10, "mysql") == f"{sql}\nLIMIT 10"


# ── URL connection kwargs ─────────────────────────────────────────────────


@pytest.mark.parametrize("scheme", ["mysql", "mysql+pymysql", "mysql+mysqldb"])
def test_mysql_url_allows_raw_brackets_in_password(scheme: str) -> None:
    out = _build_mysql_connect_kwargs(
        _FakeConnInfoFromUrl(f"{scheme}://user:p[a]ss@db.example.com:3306/test")
    )

    assert out["host"] == "db.example.com"
    assert out["port"] == 3306
    assert out["user"] == "user"
    expected = "p[a]ss" if scheme == "mysql+mysqldb" else b"p[a]ss"
    assert out["password"] == expected
    assert out["database"] == "test"


def test_mysql_url_decodes_user_password_and_database() -> None:
    out = _build_mysql_connect_kwargs(
        _FakeConnInfoFromUrl(
            "mysql://us%40er:p%40ss%20word@db.example.com:3306/my%20db"
            "?charset=utf8mb4"
        )
    )

    assert out["user"] == "us@er"
    assert out["password"] == b"p@ss word"
    assert out["database"] == "my db"
    assert out["charset"] == "utf8mb4"


def test_mysql_url_preserves_literal_plus_in_userinfo() -> None:
    out = _build_mysql_connect_kwargs(
        _FakeConnInfoFromUrl("mysql://svc+etl:p+wd@db.example.com:3306/test")
    )

    assert out["user"] == "svc+etl"
    assert out["password"] == b"p+wd"


def test_mysql_url_preserves_ipv6_host_parsing() -> None:
    out = _build_mysql_connect_kwargs(
        _FakeConnInfoFromUrl("mysql://user:p[a]ss@[::1]:3306/test")
    )

    assert out["host"] == "::1"
    assert out["port"] == 3306
    assert out["password"] == b"p[a]ss"
    assert out["database"] == "test"


def test_mysql_url_kwargs_override_query_params() -> None:
    out = _build_mysql_connect_kwargs(
        _FakeConnInfoFromUrl(
            "mysql://user:pw@db.example.com:3306/test"
            "?charset=latin1&connect_timeout=10",
            kwargs={"charset": "utf8mb4"},
        )
    )

    assert out["charset"] == "utf8mb4"
    assert out["connect_timeout"] == 10


def test_mysql_url_invalid_scheme_raises() -> None:
    with pytest.raises(WrenError) as exc:
        _build_mysql_connect_kwargs(
            _FakeConnInfoFromUrl("postgres://user:pw@db.example.com:5432/test")
        )

    assert exc.value.error_code == ErrorCode.INVALID_CONNECTION_INFO


# ── _arrow_decimal_from_mysql_field ──────────────────────────────────────


def test_decimal_type_passthrough() -> None:
    # DECIMAL(12, 4) signed → PyMySQL description length = 12 + 1 (sign) + 1
    # (decimal point) = 14.
    t = _arrow_decimal_from_mysql_field(14, 4, is_unsigned=False)
    assert t == pa.decimal128(12, 4)


def test_decimal_type_unsigned_recovers_precision() -> None:
    # DECIMAL(12, 4) UNSIGNED → length = 12 + 0 (no sign) + 1 (point) = 13.
    t = _arrow_decimal_from_mysql_field(13, 4, is_unsigned=True)
    assert t.precision == 12
    assert t.scale == 4


def test_decimal_type_zero_scale() -> None:
    # DECIMAL(10, 0) signed → length = 10 + 1 (sign) + 0 (no point) = 11.
    t = _arrow_decimal_from_mysql_field(11, 0, is_unsigned=False)
    assert t.precision == 10
    assert t.scale == 0


def test_decimal_type_high_scale() -> None:
    """MySQL allows scale up to 30 — we must not clamp below that for
    precision >= 30."""
    # DECIMAL(38, 30) signed → length = 38 + 1 + 1 = 40.
    t = _arrow_decimal_from_mysql_field(40, 30, is_unsigned=False)
    assert t == pa.decimal128(38, 30)


def test_decimal_type_precision_39_starts_decimal256() -> None:
    # DECIMAL(39, 30) signed → length = 39 + 1 + 1 = 41.
    t = _arrow_decimal_from_mysql_field(41, 30, is_unsigned=False)
    assert t == pa.decimal256(39, 30)


def test_decimal_type_above_decimal128_uses_decimal256() -> None:
    # DECIMAL(65, 30) signed → length = 65 + 1 + 1 = 67.
    t = _arrow_decimal_from_mysql_field(67, 30, is_unsigned=False)
    assert t == pa.decimal256(65, 30)


def test_decimal_type_preserves_doris_decimal256_maximum() -> None:
    # Doris DECIMAL(76, 76) signed → length = 76 + 1 + 1 = 78.
    t = _arrow_decimal_from_mysql_field(78, 76, is_unsigned=False)
    value_decimal = "0." + "9" * 76

    assert t == pa.decimal256(76, 76)
    assert str(_build_mysql_column([value_decimal], t)[0].as_py()) == value_decimal


def test_decimal_type_none_uses_fallback() -> None:
    t = _arrow_decimal_from_mysql_field(None, None)
    assert t.precision == 38
    assert t.scale == 9


def test_decimal_type_scale_not_greater_than_precision() -> None:
    # Pathological case: length implies tiny precision but scale is huge.
    # Result must keep scale <= precision so PyArrow accepts the type.
    t = _arrow_decimal_from_mysql_field(7, 30, is_unsigned=False)
    assert t.scale <= t.precision


# ── value-aware DECIMAL conversion ────────────────────────────────


def test_decimal_column_widens_for_concrete_integer_digits() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("1" + "0" * 65)
    arrow_type = _mysql_decimal_type_for_values(66, 0, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal256(66, 0)
    assert column.to_pylist() == [value]


def test_decimal_column_widens_scale_without_losing_integer_capacity() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("12345678.1234")
    # Signed DECIMAL(10, 2): 10 digits + sign + decimal point.
    arrow_type = _mysql_decimal_type_for_values(12, 2, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal128(12, 4)
    assert column.to_pylist() == [value]


def test_decimal_column_reuses_decimal128_when_observed_value_fits() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("1.234567")
    # Signed DECIMAL(38, 4) has spare integer capacity that can be reassigned
    # to the observed scale without escalating to Decimal256.
    arrow_type = _mysql_decimal_type_for_values(40, 4, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal128(38, 6)
    assert column.to_pylist() == [value]


def test_decimal_column_rebalances_scale_to_stay_decimal128() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("12")
    # Signed DECIMAL(38, 37) reserves one integer digit. The observed value
    # needs two, so release one unused scale digit without using Decimal256.
    arrow_type = _mysql_decimal_type_for_values(40, 37, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal128(38, 36)
    assert column.to_pylist() == [value]


def test_decimal_column_rebalances_metadata_scale_for_observed_integer_digits() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("12")
    # Signed DECIMAL(76, 75) reserves one integer digit. The observed value
    # needs two, so retain the maximum scale that still fits Decimal256.
    arrow_type = _mysql_decimal_type_for_values(78, 75, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal256(76, 74)
    assert column.to_pylist() == [value]


def test_decimal_column_rebalances_integer_capacity_for_observed_scale() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("0.12")
    # Signed DECIMAL(76, 1) reserves 75 integer digits. The observed value
    # needs scale 2, so release unused integer capacity to preserve it exactly.
    arrow_type = _mysql_decimal_type_for_values(78, 1, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal256(76, 2)
    assert column.to_pylist() == [value]


def test_decimal_column_above_arrow_limit_uses_exact_strings() -> None:
    from decimal import Decimal  # noqa: PLC0415

    values = [Decimal("9" * 77), None, Decimal("9" * 80)]
    arrow_type = _mysql_decimal_type_for_values(66, 0, False, values)
    column = _build_mysql_column(values, arrow_type)

    assert arrow_type == pa.string()
    assert column.to_pylist() == [
        "9" * 77,
        None,
        "9" * 80,
    ]


@pytest.mark.parametrize(
    ("digits", "expected_type"),
    [(76, pa.decimal256(76, 0)), (77, pa.string())],
)
def test_negative_decimal_values_follow_arrow_precision_limit(
    digits: int,
    expected_type: pa.DataType,
) -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("-" + "9" * digits)
    arrow_type = _mysql_decimal_type_for_values(66, 0, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == expected_type
    assert column.to_pylist() == (
        [str(value)] if pa.types.is_string(arrow_type) else [value]
    )


def test_decimal_unparseable_value_uses_exact_strings() -> None:
    values = [b"1.5"]
    arrow_type = _mysql_decimal_type_for_values(4, 1, False, values)
    column = _build_mysql_column(values, arrow_type)

    assert arrow_type == pa.string()
    assert column.to_pylist() == ["1.5"]


def test_decimal_metadata_above_arrow_limit_with_fitting_value_stays_numeric() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal("9" * 65)
    # Signed precision 89 is not representable in Arrow Decimal256.
    arrow_type = _mysql_decimal_type_for_values(90, 0, False, [value])
    column = _build_mysql_column([value], arrow_type)

    assert arrow_type == pa.decimal256(76, 0)
    assert column.to_pylist() == [value]


@pytest.mark.parametrize("rows", [[], [(None,)]], ids=["empty", "all_null"])
def test_decimal_metadata_above_arrow_limit_without_values_stays_numeric(
    rows: list[tuple],
) -> None:
    values = [row[0] for row in rows]
    arrow_type = _mysql_decimal_type_for_values(90, 0, False, values)
    column = _build_mysql_column(values, arrow_type)

    assert arrow_type == pa.decimal256(76, 0)
    assert column.to_pylist() == values


def test_decimal_table_uses_metadata_type_before_scanning_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal  # noqa: PLC0415

    values_seen = []

    def get_arrow_type(
        type_code: int,
        flags: int = 0,
        precision: int | None = None,
        scale: int | None = None,
        values: list | None = None,
    ) -> pa.DataType:
        values_seen.append(values)
        return pa.decimal128(3, 2)

    monkeypatch.setattr(mysql_connector, "_mysql_field_arrow_type", get_arrow_type)
    cursor = _FakeCursor(
        [("amount", 0, None, None, 5, 2, True)],
        [(Decimal("1.23"),)],
    )

    table = mysql_connector._build_mysql_arrow_table(cursor)

    assert values_seen == [None]
    assert table.schema.field("amount").type == pa.decimal128(3, 2)
    assert table.column("amount").to_pylist() == [Decimal("1.23")]


@pytest.mark.parametrize(
    ("value", "display_length", "scale", "expected"),
    [
        pytest.param(None, 66, 0, "9" * 77, id="above-arrow-limit"),
        pytest.param(b"1.5", 4, 1, "1.5", id="unparseable"),
        pytest.param("NaN", 4, 1, "NaN", id="non-finite"),
    ],
)
def test_decimal_table_warns_when_falling_back_to_exact_strings(
    monkeypatch: pytest.MonkeyPatch,
    value,
    display_length: int,
    scale: int,
    expected: str,
) -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = Decimal(expected) if value is None else value
    warnings = []

    class _WarningRecorder:
        def warning(self, message: str, *args) -> None:
            warnings.append(message.format(*args))

    def get_arrow_type(
        type_code: int,
        flags: int = 0,
        precision: int | None = None,
        scale: int | None = None,
        values: list | None = None,
    ) -> pa.DataType:
        if values is not None:
            return _mysql_decimal_type_for_values(
                precision,
                scale,
                is_unsigned=False,
                values=values,
            )
        return mysql_connector._arrow_decimal_from_mysql_field(precision, scale)

    monkeypatch.setattr(mysql_connector, "logger", _WarningRecorder())
    monkeypatch.setattr(mysql_connector, "_mysql_field_arrow_type", get_arrow_type)
    cursor = _FakeCursor(
        [("product", 0, None, None, display_length, scale, True)],
        [(value,)],
    )

    table = mysql_connector._build_mysql_arrow_table(cursor)

    assert table.schema.field("product").type == pa.string()
    assert table.column("product").to_pylist() == [expected]
    assert len(warnings) == 1
    assert "product" in warnings[0]


# ── TIME → duration round-trip ────────────────────────────────────────────


def test_time_column_preserves_negative_and_over_24h() -> None:
    """MySQL ``TIME`` ranges ``-838:59:59`` to ``838:59:59`` and can be
    negative. The Arrow type must be ``duration("us")``, not ``time64("us")``
    (which only accepts 0-24h positive values), and the conversion must
    preserve the sign and magnitude of PyMySQL's ``datetime.timedelta``
    values.
    """
    import datetime  # noqa: PLC0415

    values = [
        datetime.timedelta(hours=-100),
        datetime.timedelta(0),
        datetime.timedelta(hours=838, minutes=59, seconds=59),
        -datetime.timedelta(hours=838, minutes=59, seconds=59),
        None,
    ]
    arr = _build_mysql_column(values, pa.duration("us"))
    assert pa.types.is_duration(arr.type)
    out = arr.to_pylist()
    assert out[0] == datetime.timedelta(hours=-100)
    assert out[1] == datetime.timedelta(0)
    assert out[2] == datetime.timedelta(hours=838, minutes=59, seconds=59)
    assert out[3] == -datetime.timedelta(hours=838, minutes=59, seconds=59)
    assert out[4] is None


# ── Thread-safe lazy init ────────────────────────────────────────────────


def test_lazy_init_thread_safe() -> None:
    """The cached FIELD_TYPE accessors must publish fully-populated results
    even when many threads hit them concurrently on a cold cache.

    The previous in-place dict/set mutation pattern could expose a partially
    populated map to a thread that raced the initializer. ``functools.cache``
    guarantees the initializer body runs to completion before the result is
    visible to any caller.
    """
    pytest.importorskip("pymysql")
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    accessors = (
        _mysql_field_type_map,
        _mysql_unsigned_variant_map,
        _mysql_blob_codes,
        _mysql_string_codes,
        _mysql_decimal_codes,
    )
    for fn in accessors:
        fn.cache_clear()

    # Capture the expected fully-populated reference values once, single-
    # threaded, so the assertions below have a definitive ground truth.
    expected = {fn: fn() for fn in accessors}
    for fn in accessors:
        fn.cache_clear()

    def hit_all() -> tuple:
        return tuple(fn() for fn in accessors)

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(lambda _: hit_all(), range(64)))

    for row in results:
        for fn, got in zip(accessors, row, strict=True):
            # Every thread sees the same fully-populated object.
            assert got == expected[fn]
            # Sanity: the field-type map is non-empty (PyMySQL constants exist).
            if fn is _mysql_field_type_map:
                assert len(got) > 0


def test_create_connector_routes_starrocks_to_doris_connector(monkeypatch) -> None:
    pytest.importorskip("pymysql")
    from unittest.mock import MagicMock  # noqa: PLC0415

    import pymysql  # noqa: PLC0415

    from wren.model.data_source import DataSource  # noqa: PLC0415

    connection = MagicMock()
    monkeypatch.setattr(pymysql, "connect", lambda **kwargs: connection)
    info = DataSource.starrocks.get_connection_info(
        {"host": "sr", "port": "9030", "database": "olymp", "user": "u"}
    )

    connector = mysql_connector.create_connector(DataSource.starrocks, info)

    assert isinstance(connector, mysql_connector.DorisConnector)
    # MySqlConnector would run ``SET sql_mode=...ANSI_QUOTES`` on connect.
    connection.cursor.assert_not_called()


def test_starrocks_connection_info_shares_doris_fields() -> None:
    from wren.model.data_source import DataSource  # noqa: PLC0415

    info = DataSource.starrocks.get_connection_info(
        {"host": "sr", "port": "9030", "database": "olymp", "user": "u"}
    )
    kwargs = mysql_connector._build_doris_connect_kwargs(info)
    assert kwargs["host"] == "sr"
    assert kwargs["port"] == 9030
    assert kwargs["database"] == "olymp"
    assert kwargs["autocommit"] is True


# ── Driver selection ──────────────────────────────────────────────────────


@pytest.mark.parametrize("source", ["mysql", "doris", "starrocks"])
@pytest.mark.parametrize(
    ("fields", "expected"), [({}, "pymysql"), ({"driver": "mysqlclient"}, "mysqlclient")]
)
def test_driver_field_selects_the_driver(source: str, fields: dict, expected) -> None:
    from wren.model.data_source import DataSource  # noqa: PLC0415

    info = DataSource(source).get_connection_info(
        {"host": "h", "port": "1", "database": "d", "user": "u", **fields}
    )

    assert mysql_connector._mysql_driver(info) == expected


@pytest.mark.parametrize(
    ("scheme", "expected"),
    [
        ("mysql", "pymysql"),
        ("mysql+pymysql", "pymysql"),
        ("mysql+mysqldb", "mysqlclient"),
    ],
)
def test_url_scheme_selects_the_driver(scheme: str, expected: str) -> None:
    info = _FakeConnInfoFromUrl(f"{scheme}://user:pw@db.example.com/test")

    assert mysql_connector._mysql_driver(info) == expected


def test_unknown_driver_is_rejected() -> None:
    with pytest.raises(WrenError, match="Unknown MySQL driver 'mysqldb'") as exc:
        _typed_kwargs(driver="mysqldb")

    assert exc.value.error_code == ErrorCode.INVALID_CONNECTION_INFO


@pytest.mark.parametrize(
    ("driver", "module", "extra"),
    [("pymysql", "pymysql", "mysql"), ("mysqlclient", "MySQLdb", "mysqlclient")],
)
def test_missing_driver_names_the_extra(
    monkeypatch, driver: str, module: str, extra: str
) -> None:
    monkeypatch.setitem(sys.modules, module, None)

    with pytest.raises(WrenError, match=rf"wrenai\[{extra}\]") as exc:
        mysql_connector._connect(driver, {})

    assert exc.value.error_code == ErrorCode.NOT_IMPLEMENTED


def test_mysqlclient_options_are_passed_through() -> None:
    out = _typed_kwargs(
        driver="mysqlclient",
        password="pw",
        sslMode="VERIFY_CA",
        sslCA="/ca.pem",
        kwargs={"compress": "1", "ssl_mode": "VERIFY_IDENTITY"},
    )

    assert out["password"] == "pw"
    assert out["ssl"] == {"ca": "/ca.pem"}
    assert out["ssl_mode"] == "VERIFY_IDENTITY"
    assert out["compress"] == "1"


# ── TLS options ───────────────────────────────────────────────────────────


def _url_kwargs(query: str = "", kwargs: dict[str, str] | None = None) -> dict:
    return _build_mysql_connect_kwargs(
        _FakeConnInfoFromUrl(f"mysql://user:pw@db.example.com:3306/test{query}", kwargs)
    )


def _typed_kwargs(**fields) -> dict:
    from wren.model import MySqlConnectionInfo  # noqa: PLC0415

    info = MySqlConnectionInfo(
        host="db.example.com", port="3306", database="test", user="u", **fields
    )
    return _build_mysql_connect_kwargs(info)


@pytest.mark.parametrize(
    ("mode", "check_hostname", "verify_mode"),
    [
        ("REQUIRED", False, ssl.CERT_NONE),
        ("VERIFY_CA", False, ssl.CERT_REQUIRED),
        ("VERIFY_IDENTITY", True, ssl.CERT_REQUIRED),
    ],
)
def test_ssl_mode_builds_context(
    mode: str, check_hostname: bool, verify_mode: ssl.VerifyMode
) -> None:
    import certifi  # noqa: PLC0415

    out = _typed_kwargs(
        sslMode="VERIFY_CA", sslCA=certifi.where(), kwargs={"ssl_mode": mode}
    )

    assert out["ssl"].check_hostname is check_hostname
    assert out["ssl"].verify_mode == verify_mode
    assert "ssl_mode" not in out


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("DISABLED", {"ssl_disabled": True}), ("PREFERRED", {})],
)
def test_ssl_mode_without_context(mode: str, expected: dict) -> None:
    for out in (
        _url_kwargs(f"?ssl_mode={mode}"),
        _url_kwargs(kwargs={"ssl_mode": mode}),
        _typed_kwargs(sslMode="DISABLED", kwargs={"ssl_mode": mode}),
    ):
        assert {k: v for k, v in out.items() if k.startswith("ssl")} == expected


@pytest.mark.parametrize("mode", ["VERIFY_CA", "VERIFY_IDENTITY"])
def test_verifying_ssl_mode_without_ca_is_rejected(mode: str) -> None:
    with pytest.raises(WrenError) as exc:
        _url_kwargs(f"?ssl_mode={mode}")

    assert exc.value.error_code == ErrorCode.INVALID_CONNECTION_INFO


@pytest.mark.parametrize("mode", ["required", "VERIFY", "ENABLED"])
def test_unknown_ssl_mode_is_rejected(mode: str) -> None:
    for build in (
        lambda: _url_kwargs(f"?ssl_mode={mode}"),
        lambda: _url_kwargs(kwargs={"ssl_mode": mode}),
        lambda: _typed_kwargs(kwargs={"ssl_mode": mode}),
    ):
        with pytest.raises(WrenError, match="Unknown ssl_mode") as exc:
            build()
        assert exc.value.error_code == ErrorCode.INVALID_CONNECTION_INFO


@pytest.mark.parametrize(
    "option",
    ["ssl_disabled", "ssl_ca", "ssl_verify_cert", "ssl_verify_identity", "no_such"],
)
def test_driver_tls_and_unknown_options_are_rejected(option: str) -> None:
    """PyMySQL's own ``ssl_*`` options would replace the ``ssl_mode`` context."""
    with pytest.raises(WrenError, match=option) as exc:
        _url_kwargs(f"?ssl_mode=REQUIRED&{option}=false")

    assert exc.value.error_code == ErrorCode.INVALID_CONNECTION_INFO


def test_legacy_aliases_override_url_credentials() -> None:
    out = _url_kwargs("?passwd=%E5%AF%86&db=other")

    assert out["password"] == "密".encode()
    assert out["database"] == "other"
    assert "passwd" not in out
    assert "db" not in out


def test_integer_options_are_converted() -> None:
    out = _url_kwargs("?local_infile=0&read_timeout=5&connect_timeout=0")

    assert out["local_infile"] == 0
    assert out["read_timeout"] == 5
    assert "connect_timeout" not in out


def test_non_integer_option_is_rejected() -> None:
    with pytest.raises(WrenError, match="local_infile"):
        _url_kwargs("?local_infile=false")


def test_multi_statements_sets_client_flag() -> None:
    pytest.importorskip("pymysql")
    from pymysql.constants import CLIENT  # noqa: PLC0415

    assert "client_flag" not in _url_kwargs()
    assert _url_kwargs("?multi_statements=1")["client_flag"] == CLIENT.MULTI_STATEMENTS


def test_multi_statements_zero_stays_off() -> None:
    for out in (
        _url_kwargs("?multi_statements=0"),
        _url_kwargs(kwargs={"multi_statements": "0"}),
    ):
        assert "client_flag" not in out
        assert "multi_statements" not in out


def test_option_file_supplies_ssl_mode_and_ca(tmp_path) -> None:
    pytest.importorskip("pymysql")
    import certifi  # noqa: PLC0415

    cnf = tmp_path / "client.cnf"
    cnf.write_text(f"[client]\nssl-mode=verify_ca\nssl_ca='{certifi.where()}'\n")

    from_file = _url_kwargs(f"?read_default_file={cnf}")
    assert from_file["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert from_file["ssl"].check_hostname is False

    explicit = _url_kwargs(f"?read_default_file={cnf}&ssl_mode=VERIFY_IDENTITY")
    assert explicit["ssl"].check_hostname is True
    disabled = _url_kwargs(f"?read_default_file={cnf}&ssl_mode=DISABLED")
    assert disabled["ssl_disabled"] is True


def test_option_file_verification_applies_to_default_profile_mode(tmp_path) -> None:
    pytest.importorskip("pymysql")
    import certifi  # noqa: PLC0415

    cnf = tmp_path / "client.cnf"
    cnf.write_text(f"[client]\nssl-mode=VERIFY_IDENTITY\nssl-ca={certifi.where()}\n")
    file_option = {"read_default_file": str(cnf)}

    out = _typed_kwargs(kwargs=file_option)
    assert out["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert out["ssl"].check_hostname is True

    explicit = _typed_kwargs(kwargs={**file_option, "ssl_mode": "REQUIRED"})
    assert explicit["ssl"].verify_mode == ssl.CERT_NONE


@pytest.mark.parametrize("mode", ["", "ssl-mode=DISABLED\n", "ssl-mode=PREFERRED\n"])
def test_option_file_cannot_weaken_the_default_profile_mode(tmp_path, mode) -> None:
    pytest.importorskip("pymysql")
    cnf = tmp_path / "client.cnf"
    cnf.write_text(f"[client]\n{mode}")

    out = _typed_kwargs(kwargs={"read_default_file": str(cnf)})

    assert isinstance(out["ssl"], ssl.SSLContext)
    assert "ssl_disabled" not in out


def test_option_group_alone_reads_the_default_file(monkeypatch, tmp_path) -> None:
    pytest.importorskip("pymysql")
    import certifi  # noqa: PLC0415

    cnf = tmp_path / "my.cnf"
    cnf.write_text(f"[wren]\nssl-mode=VERIFY_IDENTITY\nssl-ca={certifi.where()}\n")
    monkeypatch.setattr(mysql_connector, "_DEFAULT_OPTION_FILE", str(cnf))

    out = _url_kwargs("?read_default_group=wren")

    assert out["ssl"].check_hostname is True


def test_option_file_supplies_the_client_key_password(tmp_path) -> None:
    pytest.importorskip("pymysql")
    cert, key = _write_encrypted_client_cert(tmp_path, b"secret-pw")
    cnf = tmp_path / "client.cnf"
    settings = f"[client]\nssl-mode=REQUIRED\nssl-cert={cert}\nssl-key={key}\n"

    cnf.write_text(settings + "ssl-password=secret-pw\n")
    assert isinstance(_url_kwargs(f"?read_default_file={cnf}")["ssl"], ssl.SSLContext)

    cnf.write_text(settings)
    with pytest.raises(WrenError, match="Invalid MySQL SSL settings"):
        _url_kwargs(f"?read_default_file={cnf}")


def _write_encrypted_client_cert(directory, password: bytes) -> tuple:
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    from cryptography import x509  # noqa: PLC0415
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415

    private_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "client")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(private_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    cert, key = directory / "client.pem", directory / "client.key"
    cert.write_bytes(certificate.public_bytes(pem))
    key.write_bytes(
        private_key.private_bytes(
            pem,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password),
        )
    )
    return cert, key


def test_option_file_without_ca_cannot_verify(tmp_path) -> None:
    pytest.importorskip("pymysql")
    cnf = tmp_path / "client.cnf"
    cnf.write_text("[client]\nssl-mode=VERIFY_CA\n")

    with pytest.raises(WrenError, match="SSL CA must be provided"):
        _url_kwargs(f"?read_default_file={cnf}")


@pytest.mark.parametrize("driver", ["pymysql", "mysqlclient"])
def test_profile_verify_identity_is_not_downgraded(driver: str) -> None:
    import certifi  # noqa: PLC0415

    out = _typed_kwargs(
        sslMode="verify_identity", sslCA=certifi.where(), driver=driver
    )

    if driver == "mysqlclient":
        assert out["ssl_mode"] == "VERIFY_IDENTITY"
        assert out["ssl"] == {"ca": certifi.where()}
    else:
        assert out["ssl"].check_hostname is True
        assert out["ssl"].verify_mode == ssl.CERT_REQUIRED

    with pytest.raises(WrenError, match="SSL CA must be provided"):
        _typed_kwargs(sslMode="VERIFY_IDENTITY", driver=driver)


def test_server_public_key_path_is_read(tmp_path) -> None:
    key = tmp_path / "public.pem"
    key.write_bytes(b"PEM")

    out = _url_kwargs(kwargs={"server_public_key_path": str(key)})

    assert out["server_public_key"] == b"PEM"
    assert "server_public_key_path" not in out


def test_zero_and_illegal_temporal_values_become_null() -> None:
    pytest.importorskip("pymysql")
    from pymysql.constants import FIELD_TYPE  # noqa: PLC0415

    conv = mysql_connector._mysql_conversions()

    assert conv[FIELD_TYPE.DATE]("0000-00-00") is None
    assert conv[FIELD_TYPE.DATETIME]("0000-00-00 00:00:00") is None
    assert conv[FIELD_TYPE.TIMESTAMP]("2024-00-10 00:00:00") is None
