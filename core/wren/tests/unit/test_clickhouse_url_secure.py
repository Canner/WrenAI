"""Regression test: ClickHouse URL ``secure`` truthy spellings must not be
silently downgraded to ``secure=False``."""

import pytest

from wren.connector.clickhouse import _build_clickhouse_client_kwargs
from wren.model import ConnectionUrl
from wren.model.data_source import DataSource
from wren.model.error import ErrorCode, WrenError


def _info(url: str):
    return DataSource.clickhouse.get_connection_info({"connectionUrl": url})


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "ON", " on "])
def test_truthy_secure_spellings_enable_tls(value):
    info = _info(f"clickhouse://user:pw@localhost:8443/db?secure={value}")
    assert info.secure is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off"])
def test_falsy_secure_spellings_disable_tls(value):
    info = _info(f"clickhouse://user:pw@localhost:8443/db?secure={value}")
    assert info.secure is False


@pytest.mark.parametrize("value", ["enabled", "ture", "maybe"])
def test_unrecognised_secure_spelling_is_rejected(value):
    with pytest.raises(WrenError):
        _info(f"clickhouse://user:pw@localhost:8443/db?secure={value}")


def test_empty_secure_on_https_scheme_keeps_tls():
    info = _info("clickhouse+https://user:pw@localhost:8443/db?secure=")
    assert info.secure is True


def _secure_on_both_paths(url: str) -> tuple[bool, bool]:
    """``secure`` as the client gets it via ``DataSource`` and via ``ConnectionUrl``."""
    infos = (_info(url), ConnectionUrl(connection_url=url))
    return tuple(
        _build_clickhouse_client_kwargs(info).get("secure", False) for info in infos
    )


@pytest.mark.parametrize("scheme", ["clickhouse", "clickhouse+https"])
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("secure=on", True),
        ("secure=y", True),
        ("secure=n", False),
        ("secure=off", False),
        # Blank or absent: the scheme decides.
        ("secure=", None),
        ("", None),
        # A blank repeat does not undo the value before it.
        ("secure=on&secure=", True),
    ],
)
def test_both_url_paths_agree(scheme, query, expected):
    if expected is None:
        expected = scheme == "clickhouse+https"
    url = f"{scheme}://user:pw@localhost:8443/db?{query}"
    assert _secure_on_both_paths(url) == (expected, expected)


@pytest.mark.parametrize("scheme", ["clickhouse", "clickhouse+https"])
@pytest.mark.parametrize("value", ["enabled", "ture", "%20"])
def test_both_url_paths_reject_unknown_value_alike(scheme, value):
    url = f"{scheme}://user:pw@localhost:8443/db?secure={value}"
    with pytest.raises(WrenError) as from_data_source:
        _info(url)
    with pytest.raises(WrenError) as from_connector:
        _build_clickhouse_client_kwargs(ConnectionUrl(connection_url=url))
    assert from_data_source.value.error_code == ErrorCode.INVALID_CONNECTION_INFO
    assert from_connector.value.error_code == ErrorCode.INVALID_CONNECTION_INFO
    assert str(from_connector.value) == str(from_data_source.value)
