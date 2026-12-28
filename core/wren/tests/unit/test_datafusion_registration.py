"""Exercise file discovery against the native DataFusion runtime."""

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from wren.connector.datafusion import DataFusionConnector
from wren.model import DataFusionConnectionInfo


@pytest.mark.unit
@pytest.mark.parametrize("fmt", ["csv", "parquet"])
def test_dotted_filename_is_one_table(tmp_path, fmt):
    path = tmp_path / f"sales.daily.{fmt}"
    if fmt == "csv":
        path.write_text("amount\n42\n", encoding="utf-8")
    else:
        pq.write_table(pa.table({"amount": [42]}), path)
    connector = DataFusionConnector(
        DataFusionConnectionInfo(source=str(tmp_path), format=fmt)
    )
    try:
        assert connector.query('SELECT amount FROM "sales.daily"').to_pylist() == [
            {"amount": 42}
        ]
    finally:
        connector.close()
