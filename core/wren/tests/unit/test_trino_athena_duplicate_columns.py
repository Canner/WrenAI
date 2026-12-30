"""Result columns that share a name must keep their own values."""

import pytest

from wren.connector.athena import _build_athena_arrow_table
from wren.connector.trino import _build_trino_arrow_table

pytestmark = pytest.mark.unit


class _Cursor:
    def __init__(self, description, rows):
        self.description = description
        self._rows = rows

    def fetchall(self):
        return self._rows


@pytest.mark.parametrize("build", [_build_trino_arrow_table, _build_athena_arrow_table])
@pytest.mark.parametrize(
    ("types", "rows", "expected"),
    [
        (("integer", "integer"), [(1, 2), (3, 4)], [[1, 3], [2, 4]]),
        (("integer", "varchar"), [(1, "x"), (3, "y")], [[1, 3], ["x", "y"]]),
        (("integer", "integer"), [], [[], []]),
    ],
    ids=["same-type", "different-types", "no-rows"],
)
def test_duplicate_column_names_keep_their_own_values(build, types, rows, expected):
    cursor = _Cursor([("id", type_name) for type_name in types], rows)

    table = build(cursor)

    assert table.column_names == ["id", "id"]
    assert [column.to_pylist() for column in table.columns] == expected
