from __future__ import annotations

import io
from pathlib import Path

import pyarrow as pa
import pyarrow.ipc as ipc
from loguru import logger

from wren.connector.base import ConnectorABC, coerce_limit
from wren.model import DataFusionConnectionInfo
from wren.model.error import ErrorCode, WrenError


class DataFusionConnector(ConnectorABC):
    """DataFusion-native connector for local file analysis.

    Uses wren-core-py's LocalRuntime mode to execute SQL directly
    via DataFusion, without unparsing to SQL or routing through
    ibis-server.
    """

    def __init__(self, connection_info: DataFusionConnectionInfo):
        from wren_core import SessionContext  # noqa: PLC0415

        self.ctx = SessionContext()
        self.source = Path(connection_info.source).resolve()
        self.format = connection_info.format
        self._register_tables()

    def query(self, sql: str, limit: int | None = None) -> pa.Table:
        limit = coerce_limit(limit)
        stripped = self._strip(sql)
        if limit is not None:
            # Multiline wrap so a trailing line comment in the inner SQL is
            # terminated by the newline instead of swallowing the closing paren.
            sql = f"SELECT * FROM (\n{stripped}\n) AS _q LIMIT {limit}"
        else:
            sql = stripped
        ipc_bytes = self.ctx.query(sql)
        reader = ipc.open_stream(io.BytesIO(bytes(ipc_bytes)))
        return reader.read_all()

    def dry_run(self, sql: str) -> None:
        # Trailing semicolons break DataFusion's dry-run path the same way they
        # break the LIMIT subquery wrap (``SELECT 1;`` is a multi-statement batch
        # the planner rejects). Strip only the terminating run so ';' inside
        # string literals stays intact — same helper already used by ``query``.
        self.ctx.dry_run(self._strip(sql))

    def close(self) -> None:
        pass

    _SUPPORTED_FORMATS = {"parquet", "csv"}

    def _register_tables(self) -> None:
        """Auto-discover and register files from source directory."""
        if self.format not in self._SUPPORTED_FORMATS:
            raise WrenError(
                ErrorCode.GENERIC_USER_ERROR,
                f"Unsupported format '{self.format}'. "
                f"Supported: {', '.join(sorted(self._SUPPORTED_FORMATS))}",
            )
        if not self.source.is_dir():
            raise WrenError(
                ErrorCode.GENERIC_USER_ERROR,
                f"Source directory not found: {self.source}",
            )

        glob_pattern = f"*.{self.format}"
        registered = []
        for file_path in sorted(self.source.glob(glob_pattern)):
            table_name = file_path.stem
            # DataFusion parses dotted names as schema.table. Quote the
            # entire stem as one identifier, preserving ordinary name folding.
            identifier = table_name
            if "." in table_name:
                identifier = '"' + table_name.replace('"', '""') + '"'
            try:
                if self.format == "parquet":
                    self.ctx.register_parquet(identifier, str(file_path))
                else:
                    self.ctx.register_csv(identifier, str(file_path))
                registered.append(table_name)
            except Exception as e:
                raise WrenError(
                    ErrorCode.GENERIC_USER_ERROR,
                    f"Failed to register {file_path.name}: {e!s}",
                ) from e

        if not registered:
            raise WrenError(
                ErrorCode.GENERIC_USER_ERROR,
                f"No .{self.format} files found in {self.source}",
            )

        logger.info(
            f"Registered {len(registered)} tables from {self.source}: {registered}"
        )


def create_connector(connection_info) -> DataFusionConnector:
    return DataFusionConnector(connection_info)
