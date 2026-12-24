"""Tests for the `show_html` tool added on top of `wren serve mcp`."""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pyarrow as pa
import pytest
from wren.mcp_server import ServeContext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import wren_apps  # noqa: E402


def _server(tmp_path, table=None, *, no_connect=False):
    engine = Mock()
    engine.query.side_effect = lambda sql, limit: table.slice(0, limit)
    ctx = ServeContext(
        project=tmp_path, engine=engine, allow_write=False, no_connect=no_connect
    )
    return wren_apps.build_server(ctx)


def _show(tmp_path, table, **kwargs):
    args = {"sql": "SELECT 1", "html": "<p></p>", **kwargs}
    return asyncio.run(_server(tmp_path, table).call_tool("show_html", args))


@pytest.mark.parametrize(("limit", "truncated"), [(2, True), (3, False)])
def test_reports_truncation(tmp_path, limit, truncated):
    result = _show(tmp_path, pa.table({"id": [1, 2, 3]}), limit=limit)

    assert len(result.structuredContent["rows"]) == limit
    assert result.structuredContent["truncated"] is truncated
    assert ("Truncated" in result.content[0].text) is truncated


def test_values_are_json_native(tmp_path):
    table = pa.table(
        {
            "total": pa.array([Decimal("499500")], pa.decimal128(38, 0)),
            "amounts": [[Decimal("1.50")]],
            "ratio": [float("nan")],
        }
    )

    result = _show(tmp_path, table)

    row = result.structuredContent["rows"][0]
    assert row == {"total": 499500, "amounts": [1.5], "ratio": None}
    assert isinstance(row["total"], int)


@pytest.mark.parametrize("no_connect", [False, True])
def test_registered_only_when_connected(tmp_path, no_connect):
    tools = asyncio.run(_server(tmp_path, no_connect=no_connect).list_tools())
    show_html = [tool for tool in tools if tool.name == "show_html"]

    assert bool(show_html) is not no_connect
    assert all(tool.annotations.readOnlyHint for tool in show_html)
