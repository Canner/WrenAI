"""LanceDB-backed memory store for schema items and query history."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa

from wren.memory.embeddings import (
    _DEFAULT_DIM,
    _DEFAULT_MODEL,
    get_embedding_function,
    resolve_embedding_backend,
    warm_up,
)
from wren.memory.schema_indexer import (
    SCHEMA_DESCRIBE_THRESHOLD,
    describe_schema,
    extract_schema_items,
    manifest_hash,
)

_WREN_MEMORY_DIR = Path.home() / ".wren" / "memory"

_SCHEMA_TABLE = "schema_items"
_QUERY_TABLE = "query_history"
# Keep recent snapshots available to readers opened before a replacement.
# A later re-index removes expired versions; long-lived readers must reopen.
_SCHEMA_VERSION_RETENTION = timedelta(minutes=5)

# Stored in PyArrow schema metadata on the LanceDB table so incremental
# re-indexing knows which embedding model produced the stored vectors without
# a separate sidecar file.
_SCHEMA_MODEL_META_KEY = b"wren_embedding_model"
_SEED_MODEL_META_KEY = b"wren_seed_embedding_model"
_MARKDOWN_MODEL_META_KEY = b"wren_markdown_embedding_model"

_SCHEMA_EXACT_COLS = [
    "item_type",
    "model_name",
    "item_name",
    "text",
    "data_type",
    "expression",
    "is_calculated",
]
_SCHEMA_META_COLS = [*_SCHEMA_EXACT_COLS, "mdl_hash"]

_QUERY_META_COLS = ["nl_query", "sql_query", "datasource", "tags"]

# Extra token appended (space-separated, after the `source:` token) to a
# query_history row's tags when it is written by sync_markdown_queries's own
# upsert. `source:user` is not proof a row is markdown-backed: `wren memory
# load` defaults every pair to it, and so does a pre-`source:legacy` import
# of an already-consumed queries.yml, both with no knowledge/sql/*.md file
# behind them (see sync_markdown_queries). Scoping the forget step to rows
# carrying this marker, instead of inferring provenance from `source`, means
# the sync only ever deletes rows it wrote itself.
_MARKDOWN_SYNC_TAG = "origin:markdown-sync"


def _esc(value: str) -> str:
    """Escape single quotes for LanceDB where-clause literals."""
    return value.replace("'", "''")


def _tag_source(tags: str | None) -> str | None:
    """Extract the explicit ``source:`` value from a tags string, else ``None``.

    ``None`` means the row carries no ``source:`` token at all, which is what
    ``store_query`` writes for a `wren memory store` / MCP ``store_query`` pair,
    whose ``tags`` hold the caller's own free-form labels (``"revenue,finance"``)
    or nothing. Those rows must not be swept up by a ``--source user`` filter,
    least of all by ``forget``, so this stays distinct from the ``"user"``
    *display* default applied in ``cli._parse_source``.
    """
    for part in (tags or "").split():
        if part.startswith("source:"):
            return part[len("source:") :]
    return None


def _has_tag(tags: str | None, tag: str) -> bool:
    """Whether *tag* is one of the whitespace-separated tokens in *tags*."""
    return tag in (tags or "").split()


def _schema_items_arrow_schema(dim: int = _DEFAULT_DIM) -> pa.Schema:
    return pa.schema(
        [
            pa.field("text", pa.utf8()),
            pa.field("vector", pa.list_(pa.float32(), dim)),
            pa.field("item_type", pa.utf8()),
            pa.field("model_name", pa.utf8()),
            pa.field("item_name", pa.utf8()),
            pa.field("data_type", pa.utf8()),
            pa.field("expression", pa.utf8()),
            pa.field("is_calculated", pa.bool_()),
            pa.field("mdl_hash", pa.utf8()),
            pa.field("indexed_at", pa.timestamp("us", tz="UTC")),
        ]
    )


def _query_history_arrow_schema(dim: int = _DEFAULT_DIM) -> pa.Schema:
    return pa.schema(
        [
            pa.field("text", pa.utf8()),
            pa.field("vector", pa.list_(pa.float32(), dim)),
            pa.field("nl_query", pa.utf8()),
            pa.field("sql_query", pa.utf8()),
            pa.field("datasource", pa.utf8()),
            pa.field("created_at", pa.timestamp("us", tz="UTC")),
            pa.field("tags", pa.utf8()),
        ]
    )


def _table_names(db) -> list[str]:
    """Get table names, compatible with lancedb >=0.30 (ListTablesResponse)."""
    result = db.list_tables()
    if isinstance(result, list):
        return result
    return result.tables


def _table_metadata_value(table, key: bytes) -> str | None:
    """Read a UTF-8 metadata value from a LanceDB table's Arrow schema."""
    metadata = table.schema.metadata or {}
    raw = metadata.get(key)
    if raw is None:
        return None
    return raw.decode("utf-8")


def _with_schema_metadata(schema: pa.Schema, updates: dict[bytes, bytes]) -> pa.Schema:
    """Return *schema* with *updates* merged into its existing metadata."""
    merged = dict(schema.metadata or {})
    merged.update(updates)
    return schema.with_metadata(merged)


def _vectors_to_arrow(vectors: list, dim: int) -> pa.Array:
    """Convert embedding vectors (lists or 1D numpy arrays) into FixedSizeList."""
    return pa.array(vectors, type=pa.list_(pa.float32(), dim))


def _concat_and_take(
    existing_col: pa.ChunkedArray,
    new_arr: pa.Array | None,
    indices: list[int],
) -> pa.Array:
    """Select rows from *existing_col* (plus optional *new_arr* suffix) by index."""
    idx_arr = pa.array(indices, type=pa.int32())
    if new_arr is not None:
        combined = pa.chunked_array([*existing_col.chunks, new_arr]).combine_chunks()
        return combined.take(idx_arr)
    return existing_col.take(idx_arr).combine_chunks()


def _read_query_meta(
    arrow_table: pa.Table,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Extract metadata columns from a ``query_history`` Arrow projection."""
    return (
        arrow_table["nl_query"].to_pylist(),
        arrow_table["sql_query"].to_pylist(),
        arrow_table["datasource"].to_pylist(),
        arrow_table["tags"].to_pylist(),
    )


def _schema_items_to_arrow(
    items: list[dict],
    vector_col: pa.Array,
    indexed_at_col: pa.Array,
    schema: pa.Schema,
) -> pa.Table:
    """Assemble a ``schema_items`` Arrow table without copying vectors via Python."""
    return pa.table(
        {
            "text": [item["text"] for item in items],
            "vector": vector_col,
            "item_type": [item["item_type"] for item in items],
            "model_name": [item["model_name"] for item in items],
            "item_name": [item["item_name"] for item in items],
            "data_type": [item["data_type"] for item in items],
            "expression": [item["expression"] for item in items],
            "is_calculated": [item["is_calculated"] for item in items],
            "mdl_hash": [item["mdl_hash"] for item in items],
            "indexed_at": indexed_at_col,
        },
        schema=schema,
    )


def _query_records_to_arrow(records: list[dict], schema: pa.Schema) -> pa.Table:
    """Assemble a ``query_history`` Arrow table from prepared record dicts."""
    dim = schema.field("vector").type.list_size
    vector_col = _vectors_to_arrow([r["vector"] for r in records], dim)
    return pa.table(
        {
            "text": [r["text"] for r in records],
            "vector": vector_col,
            "nl_query": [r["nl_query"] for r in records],
            "sql_query": [r["sql_query"] for r in records],
            "datasource": [r["datasource"] for r in records],
            "created_at": pa.array(
                [r["created_at"] for r in records],
                type=pa.timestamp("us", tz="UTC"),
            ),
            "tags": [r["tags"] for r in records],
        },
        schema=schema,
    )


class MemoryStore:
    """Manage LanceDB tables for schema and query memory.

    Parameters
    ----------
    path:
        Directory for LanceDB storage.  Defaults to ``~/.wren/memory/``.
    model_name:
        Sentence-transformers model name.  ``None`` → default multilingual model.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        model_name: str | None = None,
    ):
        import lancedb  # noqa: PLC0415

        resolved = Path(path).expanduser() if path else _WREN_MEMORY_DIR
        resolved.mkdir(parents=True, exist_ok=True)
        self._path = resolved
        self._db = lancedb.connect(str(resolved))
        self._model_name = model_name or _DEFAULT_MODEL
        self._embed_fn_cached = None
        self._dim_cached = None
        self._init_lock = threading.Lock()
        # _resolve_dim() may initialize _embed_fn while holding _dim_lock.
        self._dim_lock = threading.Lock()
        self._last_index_stats: dict[str, int] = {
            "schema_embedded": 0,
            "schema_reused": 0,
            "seed_embedded": 0,
            "seed_reused": 0,
        }

    @property
    def last_index_stats(self) -> dict[str, int]:
        """Breakdown of embedded vs. reused items from the most recent index run."""
        return dict(self._last_index_stats)

    @property
    def _embed_fn(self):
        """Construct the shared embedding function on first use."""
        if self._embed_fn_cached is None:
            with self._init_lock:
                if self._embed_fn_cached is None:
                    self._embed_fn_cached = get_embedding_function(self._model_name)
        return self._embed_fn_cached

    @property
    def _dim(self) -> int:
        if self._dim_cached is None:
            with self._dim_lock:
                if self._dim_cached is None:
                    self._dim_cached = self._resolve_dim()
        return self._dim_cached

    def _table_vector_dim(self, name: str) -> int | None:
        """Return an existing table's fixed vector dimension."""
        if name not in _table_names(self._db):
            return None
        table = self._db.open_table(name)
        vector_field = table.schema.field("vector")
        if not isinstance(vector_field.type, pa.FixedSizeListType):
            raise ValueError(
                f"Table '{name}' vector column is not a fixed-size list "
                f"(got {vector_field.type!r}); cannot resolve dimension."
            )
        return vector_field.type.list_size

    def _resolve_dim(self) -> int:
        """Resolve dimension from existing tables or an embedding probe."""
        dims: dict[str, int] = {}
        for name in (_SCHEMA_TABLE, _QUERY_TABLE):
            dim = self._table_vector_dim(name)
            if dim is not None:
                dims[name] = dim

        if dims:
            unique_dims = set(dims.values())
            if len(unique_dims) > 1:
                raise ValueError(
                    f"Mixed-dimension memory store: {dims!r}. This happens "
                    "when WREN_EMBEDDING_MODEL was swapped for a "
                    "different-dim model against an existing store. Reset "
                    "the store or restore the original model to continue."
                )
            return next(iter(unique_dims))

        return warm_up(self._embed_fn)

    def _validate_and_set_dim(self, dim: int) -> None:
        """Validate a computed vector dimension before caching it."""
        with self._dim_lock:
            for name in (_SCHEMA_TABLE, _QUERY_TABLE):
                existing_dim = self._table_vector_dim(name)
                if existing_dim is not None and existing_dim != dim:
                    raise ValueError(
                        f"New vector dim {dim} does not match existing "
                        f"table '{name}' dim {existing_dim}. This happens "
                        "when WREN_EMBEDDING_MODEL was swapped for a "
                        "different-dim model against an existing store. "
                        "Reset the store or restore the original model to "
                        "continue."
                    )
            self._dim_cached = dim

    def _schema_table_schema(self) -> pa.Schema:
        return _schema_items_arrow_schema(dim=self._dim)

    def _query_table_schema(self) -> pa.Schema:
        return _query_history_arrow_schema(dim=self._dim)

    def _prune_old_versions(self, table, label: str) -> None:
        """Prune expired LanceDB versions on a best-effort basis after publish."""
        try:
            table.optimize(cleanup_older_than=_SCHEMA_VERSION_RETENTION)
        except Exception as exc:
            # Publication succeeded; cleanup must not fail indexing.
            logging.getLogger(__name__).warning(
                "%s published, but old-version cleanup failed: %s",
                label,
                exc,
            )

    # ── Schema indexing ───────────────────────────────────────────────────

    def _publish_schema_items(
        self,
        items: list[dict],
        vector_col: pa.Array,
        indexed_at_col: pa.Array,
        *,
        prune_old: bool,
    ) -> None:
        """Atomically publish a replacement ``schema_items`` snapshot."""
        schema_with_meta = _with_schema_metadata(
            self._schema_table_schema(),
            {_SCHEMA_MODEL_META_KEY: self._model_name.encode("utf-8")},
        )
        arrow_table = _schema_items_to_arrow(
            items, vector_col, indexed_at_col, schema_with_meta
        )
        # Keep the live index available until the replacement is committed.
        table = self._db.create_table(
            _SCHEMA_TABLE,
            arrow_table,
            schema=schema_with_meta,
            mode="overwrite",
        )
        if prune_old:
            self._prune_old_versions(table, "Schema index")

    def _index_schema_incremental(
        self, items: list[dict], existing_table
    ) -> tuple[int, int]:
        """Reuse unchanged vectors from *existing_table* and publish atomically.

        Caller must pin *existing_table* via ``checkout`` before checking model
        metadata so the metadata check and data read share one snapshot.

        Returns ``(embedded_count, reused_count)``.
        """
        meta_arrow = (
            existing_table.search().select(_SCHEMA_META_COLS).limit(None).to_arrow()
        )
        existing_full_keys = list(
            zip(*(meta_arrow[col].to_pylist() for col in _SCHEMA_META_COLS))
        )
        new_full_keys = [
            tuple(item[col] for col in _SCHEMA_META_COLS) for item in items
        ]
        if existing_full_keys == new_full_keys:
            return 0, len(items)

        existing_arrow = existing_table.to_arrow()
        existing_n = existing_arrow.num_rows
        existing_texts = existing_arrow["text"].to_pylist()
        existing_exact = zip(
            *(existing_arrow[col].to_pylist() for col in _SCHEMA_EXACT_COLS)
        )
        exact_idx: dict[tuple, int] = {}
        text_idx: dict[str, int] = {}
        for row_idx, (key, text) in enumerate(zip(existing_exact, existing_texts)):
            exact_idx.setdefault(key, row_idx)
            text_idx.setdefault(text, row_idx)

        vec_source_idx: list[int] = []
        ts_source_idx: list[int] = []
        to_embed: list[str] = []
        new_ts_values: list[datetime] = []

        for item in items:
            exact_key = tuple(item[col] for col in _SCHEMA_EXACT_COLS)
            if exact_key in exact_idx:
                old_i = exact_idx[exact_key]
                vec_source_idx.append(old_i)
                ts_source_idx.append(old_i)
            elif item["text"] in text_idx:
                old_i = text_idx[item["text"]]
                vec_source_idx.append(old_i)
                ts_source_idx.append(existing_n + len(new_ts_values))
                new_ts_values.append(item["indexed_at"])
            else:
                vec_source_idx.append(existing_n + len(to_embed))
                to_embed.append(item["text"])
                ts_source_idx.append(existing_n + len(new_ts_values))
                new_ts_values.append(item["indexed_at"])

        new_vec_arr = None
        if to_embed:
            new_vectors = self._embed_fn.compute_source_embeddings(to_embed)
            self._validate_and_set_dim(len(new_vectors[0]))
            new_vec_arr = _vectors_to_arrow(new_vectors, self._dim)
        vector_col = _concat_and_take(
            existing_arrow["vector"], new_vec_arr, vec_source_idx
        )

        new_ts_arr = (
            pa.array(new_ts_values, type=pa.timestamp("us", tz="UTC"))
            if new_ts_values
            else None
        )
        indexed_at_col = _concat_and_take(
            existing_arrow["indexed_at"], new_ts_arr, ts_source_idx
        )

        self._publish_schema_items(items, vector_col, indexed_at_col, prune_old=True)
        return len(to_embed), len(items) - len(to_embed)

    def index_schema(
        self,
        manifest: dict,
        *,
        replace: bool = True,
        seed_queries: bool = True,
        full: bool = False,
    ) -> dict:
        """Extract schema items from *manifest*, embed, and store.

        When *replace* is True and *full* is False, existing vectors produced by
        the same embedding model are reused for unchanged items so only new or
        modified items are embedded. Pass ``full=True`` to force re-embedding
        every item.

        If *seed_queries* is True, also generates canonical NL-SQL pairs
        and inserts them into query_history (tagged 'source:seed').
        Old seed entries are replaced; user-confirmed entries are preserved.

        Returns {"schema_items": int, "seed_queries": int}.
        """
        items = extract_schema_items(manifest)
        table_exists = _SCHEMA_TABLE in _table_names(self._db)
        schema_embedded = 0
        schema_reused = 0

        if not items:
            if replace and table_exists:
                self._db.drop_table(_SCHEMA_TABLE)
            schema_count = 0
        elif replace:
            existing_table = None
            stored_model = None
            if table_exists:
                existing_table = self._db.open_table(_SCHEMA_TABLE)
                existing_table.checkout(existing_table.version)
                stored_model = _table_metadata_value(
                    existing_table, _SCHEMA_MODEL_META_KEY
                )
            if (
                not full
                and existing_table is not None
                and stored_model == self._model_name
            ):
                schema_embedded, schema_reused = self._index_schema_incremental(
                    items, existing_table
                )
            else:
                texts = [item["text"] for item in items]
                vectors = self._embed_fn.compute_source_embeddings(texts)
                self._validate_and_set_dim(len(vectors[0]))

                vector_col = _vectors_to_arrow(vectors, self._dim)
                indexed_at_col = pa.array(
                    [item["indexed_at"] for item in items],
                    type=pa.timestamp("us", tz="UTC"),
                )
                self._publish_schema_items(
                    items, vector_col, indexed_at_col, prune_old=table_exists
                )
                schema_embedded = len(items)
            schema_count = len(items)
        else:
            texts = [item["text"] for item in items]
            vectors = self._embed_fn.compute_source_embeddings(texts)
            self._validate_and_set_dim(len(vectors[0]))

            for item, vec in zip(items, vectors):
                item["vector"] = vec

            if table_exists:
                tbl = self._db.open_table(_SCHEMA_TABLE)
                stored_model = _table_metadata_value(tbl, _SCHEMA_MODEL_META_KEY)
                if stored_model is not None and stored_model != self._model_name:
                    # Appending vectors from a different same-dim model mixes
                    # embedding spaces; clear the single-model marker so a
                    # future incremental replace rebuilds cleanly.
                    existing_arrow = tbl.to_arrow()
                    cleared_meta = {
                        k: v
                        for k, v in (existing_arrow.schema.metadata or {}).items()
                        if k != _SCHEMA_MODEL_META_KEY
                    }
                    cleared_schema = existing_arrow.schema.with_metadata(cleared_meta)
                    new_arrow = _schema_items_to_arrow(
                        items,
                        _vectors_to_arrow(vectors, self._dim),
                        pa.array(
                            [item["indexed_at"] for item in items],
                            type=pa.timestamp("us", tz="UTC"),
                        ),
                        cleared_schema,
                    )
                    merged = pa.concat_tables(
                        [
                            existing_arrow.replace_schema_metadata(cleared_meta),
                            new_arrow,
                        ]
                    )
                    updated = self._db.create_table(
                        _SCHEMA_TABLE,
                        merged,
                        schema=cleared_schema,
                        mode="overwrite",
                    )
                    self._prune_old_versions(updated, "Schema index")
                else:
                    tbl.add(items)
            else:
                schema_with_meta = _with_schema_metadata(
                    self._schema_table_schema(),
                    {_SCHEMA_MODEL_META_KEY: self._model_name.encode("utf-8")},
                )
                self._db.create_table(
                    _SCHEMA_TABLE,
                    items,
                    schema=schema_with_meta,
                )
            schema_embedded = len(items)
            schema_count = len(items)

        self._last_index_stats = {
            "schema_embedded": schema_embedded,
            "schema_reused": schema_reused,
            "seed_embedded": 0,
            "seed_reused": 0,
        }

        seed_count = 0
        if seed_queries:
            seed_count = self._upsert_seed_queries(manifest, full=full)

        return {"schema_items": schema_count, "seed_queries": seed_count}

    def _publish_query_history(
        self,
        existing_arrow: pa.Table | None,
        keep_indices: list[int],
        new_records: list[dict],
        *,
        meta_updates: dict[bytes, bytes],
    ) -> None:
        """Atomically publish a replacement ``query_history`` snapshot.

        Preserves existing readers until commit and prunes expired versions on
        a best-effort basis, mirroring ``schema_items`` replacement.
        """
        if not keep_indices and not new_records:
            if existing_arrow is not None:
                self._db.drop_table(_QUERY_TABLE)
            return

        base_schema = (
            existing_arrow.schema
            if existing_arrow is not None
            else self._query_table_schema()
        )
        target_schema = _with_schema_metadata(base_schema, meta_updates)

        parts: list[pa.Table] = []
        if existing_arrow is not None and keep_indices:
            parts.append(
                existing_arrow.take(
                    pa.array(keep_indices, type=pa.int32())
                ).replace_schema_metadata(target_schema.metadata)
            )
        if new_records:
            parts.append(_query_records_to_arrow(new_records, target_schema))

        merged = parts[0] if len(parts) == 1 else pa.concat_tables(parts)
        table = self._db.create_table(
            _QUERY_TABLE,
            merged,
            schema=target_schema,
            mode="overwrite",
        )
        if existing_arrow is not None:
            self._prune_old_versions(table, "Query index")

    def _upsert_seed_queries(self, manifest: dict, *, full: bool = False) -> int:
        """Incrementally sync seed queries and publish atomically."""
        from wren.memory.seed_queries import (  # noqa: PLC0415
            SEED_TAG,
            generate_seed_queries,
        )

        pairs = generate_seed_queries(manifest)
        table_exists = _QUERY_TABLE in _table_names(self._db)
        meta_update = {_SEED_MODEL_META_KEY: self._model_name.encode("utf-8")}

        if not table_exists:
            if not pairs:
                self._last_index_stats["seed_embedded"] = 0
                self._last_index_stats["seed_reused"] = 0
                return 0
            records = self._prepare_query_records(pairs, tags=SEED_TAG)
            self._publish_query_history(None, [], records, meta_updates=meta_update)
            self._last_index_stats["seed_embedded"] = len(pairs)
            self._last_index_stats["seed_reused"] = 0
            return len(pairs)

        existing_table = self._db.open_table(_QUERY_TABLE)
        existing_table.checkout(existing_table.version)
        stored_model = _table_metadata_value(existing_table, _SEED_MODEL_META_KEY)
        can_reuse = (not full) and (stored_model == self._model_name)

        meta_arrow = (
            existing_table.search().select(_QUERY_META_COLS).limit(None).to_arrow()
        )
        existing_nl, existing_sql, existing_ds, existing_tags = _read_query_meta(
            meta_arrow
        )

        seed_counts: dict[tuple[str, str, str], int] = {}
        seed_total_existing = 0
        for idx, tag in enumerate(existing_tags):
            if tag == SEED_TAG:
                seed_total_existing += 1
                key = (existing_nl[idx], existing_sql[idx], existing_ds[idx] or "")
                seed_counts[key] = seed_counts.get(key, 0) + 1

        if not pairs:
            if seed_total_existing == 0:
                self._last_index_stats["seed_embedded"] = 0
                self._last_index_stats["seed_reused"] = 0
                return 0
            latest_table = self._db.open_table(_QUERY_TABLE)
            latest_table.checkout(latest_table.version)
            latest_arrow = latest_table.to_arrow()
            _, _, _, latest_tags = _read_query_meta(latest_arrow)
            non_seed_indices = [
                i for i, tag in enumerate(latest_tags) if tag != SEED_TAG
            ]
            self._publish_query_history(
                latest_arrow, non_seed_indices, [], meta_updates=meta_update
            )
            self._last_index_stats["seed_embedded"] = 0
            self._last_index_stats["seed_reused"] = 0
            return 0

        reusable_counts: dict[tuple[str, str, str], int] = {}
        reusable_total = 0
        to_embed: list[dict] = []
        if can_reuse:
            remaining = dict(seed_counts)
            for pair in pairs:
                key = (pair["nl"], pair["sql"], pair.get("datasource") or "")
                if remaining.get(key, 0) > 0:
                    remaining[key] -= 1
                    reusable_counts[key] = reusable_counts.get(key, 0) + 1
                    reusable_total += 1
                else:
                    to_embed.append(pair)
        else:
            to_embed = list(pairs)

        if can_reuse and not to_embed and reusable_total == seed_total_existing:
            self._last_index_stats["seed_embedded"] = 0
            self._last_index_stats["seed_reused"] = reusable_total
            return len(pairs)

        # Embed before re-opening latest query_history so embedding failures
        # leave the table untouched and concurrent writes during embedding survive.
        new_records = self._prepare_query_records(to_embed, tags=SEED_TAG)

        latest_table = self._db.open_table(_QUERY_TABLE)
        latest_table.checkout(latest_table.version)
        latest_arrow = latest_table.to_arrow()
        lat_nl, lat_sql, lat_ds, lat_tags = _read_query_meta(latest_arrow)
        non_seed_indices: list[int] = []
        latest_seed_map: dict[tuple[str, str, str], list[int]] = {}
        for idx, tag in enumerate(lat_tags):
            if tag == SEED_TAG:
                key = (lat_nl[idx], lat_sql[idx], lat_ds[idx] or "")
                latest_seed_map.setdefault(key, []).append(idx)
            else:
                non_seed_indices.append(idx)

        reused_indices: list[int] = []
        if can_reuse:
            for pair in pairs:
                key = (pair["nl"], pair["sql"], pair.get("datasource") or "")
                if reusable_counts.get(key, 0) > 0 and latest_seed_map.get(key):
                    reused_indices.append(latest_seed_map[key].pop(0))
                    reusable_counts[key] -= 1
        # If a concurrent writer deleted a seed we planned to reuse, embed it now.
        missing_counts = {k: v for k, v in reusable_counts.items() if v > 0}
        if missing_counts:
            extra_to_embed: list[dict] = []
            for pair in pairs:
                key = (pair["nl"], pair["sql"], pair.get("datasource") or "")
                if missing_counts.get(key, 0) > 0:
                    missing_counts[key] -= 1
                    extra_to_embed.append(pair)
            new_records.extend(
                self._prepare_query_records(extra_to_embed, tags=SEED_TAG)
            )

        keep_indices = non_seed_indices + reused_indices
        self._publish_query_history(
            latest_arrow, keep_indices, new_records, meta_updates=meta_update
        )
        self._last_index_stats["seed_embedded"] = len(new_records)
        self._last_index_stats["seed_reused"] = len(reused_indices)
        return len(pairs)

    def schema_is_current(self, manifest: dict) -> bool:
        """Check whether the indexed schema matches *manifest*.

        Returns ``True`` only when every row in the schema table carries
        the current manifest hash (i.e. no stale rows from a previous
        manifest remain).
        """
        if _SCHEMA_TABLE not in _table_names(self._db):
            return False
        table = self._db.open_table(_SCHEMA_TABLE)
        if table.count_rows() == 0:
            return False
        current_hash = manifest_hash(manifest)
        df = table.to_pandas()
        return bool((df["mdl_hash"] == current_hash).all())

    # ── Plain-text / hybrid ────────────────────────────────────────────────

    @staticmethod
    def describe_schema(manifest: dict) -> str:
        """Return the full schema as structured plain text (no embedding)."""
        return describe_schema(manifest)

    def get_context(
        self,
        manifest: dict,
        query: str,
        *,
        limit: int = 5,
        item_type: str | None = None,
        model_name: str | None = None,
        threshold: int = SCHEMA_DESCRIBE_THRESHOLD,
    ) -> dict:
        """Return schema context using the best strategy for the schema size.

        For small schemas (plain-text description below *threshold* chars),
        returns the full text (``strategy="full"``).  For large schemas,
        uses embedding search with optional filters (``strategy="search"``).

        Returns a dict with keys ``strategy``, ``schema`` (full) or
        ``results`` (search).
        """
        text = describe_schema(manifest)
        if len(text) <= threshold:
            return {"strategy": "full", "schema": text}

        mdl_hash_val = manifest_hash(manifest)
        results = self._search_schema(
            query,
            limit=limit,
            item_type=item_type,
            model_name=model_name,
            mdl_hash=mdl_hash_val,
        )
        return {"strategy": "search", "results": results}

    def _search_schema(
        self,
        query: str,
        *,
        limit: int = 5,
        item_type: str | None = None,
        model_name: str | None = None,
        mdl_hash: str | None = None,
    ) -> list[dict]:
        """Embedding search over indexed schema items (internal)."""
        if _SCHEMA_TABLE not in _table_names(self._db):
            return []

        table = self._db.open_table(_SCHEMA_TABLE)
        q = table.search(
            self._embed_fn.compute_query_embeddings(query)[0],
        )

        where_parts: list[str] = []
        if mdl_hash:
            where_parts.append(f"mdl_hash = '{_esc(mdl_hash)}'")
        if item_type:
            where_parts.append(f"item_type = '{_esc(item_type)}'")
        if model_name:
            where_parts.append(f"model_name = '{_esc(model_name)}'")
        if where_parts:
            q = q.where(" AND ".join(where_parts))

        results = q.limit(limit).to_list()
        for r in results:
            r.pop("vector", None)
        return results

    # ── Query history ─────────────────────────────────────────────────────

    def store_query(
        self,
        nl_query: str,
        sql_query: str,
        *,
        datasource: str | None = None,
        tags: str | None = None,
    ) -> None:
        """Store a NL→SQL pair with embedding of the NL query."""
        now = datetime.now(timezone.utc)
        vectors = self._embed_fn.compute_source_embeddings([nl_query])
        self._validate_and_set_dim(len(vectors[0]))

        record = {
            "text": nl_query,
            "vector": vectors[0],
            "nl_query": nl_query,
            "sql_query": sql_query,
            "datasource": datasource or "",
            "created_at": now,
            "tags": tags or "",
        }

        if _QUERY_TABLE in _table_names(self._db):
            table = self._db.open_table(_QUERY_TABLE)
            table.add([record])
        else:
            self._db.create_table(
                _QUERY_TABLE,
                [record],
                schema=self._query_table_schema(),
            )

    def recall_queries(
        self,
        query: str,
        *,
        limit: int = 3,
        datasource: str | None = None,
    ) -> list[dict]:
        """Search past NL→SQL pairs by semantic similarity."""
        if _QUERY_TABLE not in _table_names(self._db):
            return []

        table = self._db.open_table(_QUERY_TABLE)
        q = table.search(
            self._embed_fn.compute_query_embeddings(query)[0],
        )

        if datasource:
            q = q.where(f"datasource = '{_esc(datasource)}'")

        results = q.limit(limit).to_list()
        for r in results:
            r.pop("vector", None)
        return results

    # ── Query listing & management ───────────────────────────────────────

    def list_queries(
        self,
        *,
        source: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """List query_history pairs.

        Returns (rows, total_count).  Rows include ``_row_id`` for use
        with :meth:`forget_queries_by_ids`.  The ``_row_id`` is the
        positional index in the *unfiltered* table so it can be passed
        directly to :meth:`forget_queries_by_ids`.
        """
        if _QUERY_TABLE not in _table_names(self._db):
            return [], 0

        table = self._db.open_table(_QUERY_TABLE)
        df = table.to_pandas()
        # Ensure a clean 0-based index matching the unfiltered table.
        df = df.reset_index(drop=True)
        if source:
            df = df[df["tags"].map(_tag_source) == source]
        total = len(df)
        df = df.sort_values("created_at", ascending=False)
        rows = df.iloc[offset : offset + limit]
        results = rows.drop(columns=["vector"], errors="ignore").to_dict("records")
        # Attach the *original* DataFrame index so forget_queries_by_ids
        # deletes the correct rows even when a source filter is applied.
        for idx, (orig_idx, _) in zip(range(len(results)), rows.iterrows()):
            results[idx]["_row_id"] = orig_idx
        return results, total

    def count_queries_by_source(self, source: str) -> int:
        """Return the number of query_history rows matching *source* tag."""
        if _QUERY_TABLE not in _table_names(self._db):
            return 0
        table = self._db.open_table(_QUERY_TABLE)
        df = table.to_pandas()
        return int((df["tags"].map(_tag_source) == source).sum())

    def forget_queries_by_ids(self, row_ids: list[int]) -> int:
        """Delete rows at the given positional indices.  Returns deleted count."""
        if _QUERY_TABLE not in _table_names(self._db):
            return 0
        table = self._db.open_table(_QUERY_TABLE)
        existing_schema = table.schema
        df = table.to_pandas()
        to_delete = sorted({i for i in row_ids if 0 <= i < len(df)})
        if not to_delete:
            return 0
        keep = df.drop(index=to_delete).reset_index(drop=True)
        if len(keep) == 0:
            self._db.drop_table(_QUERY_TABLE)
            return len(to_delete)
        # Build the replacement before asking LanceDB to overwrite the table.
        keep_arrow = pa.Table.from_pandas(keep, schema=existing_schema)
        self._db.create_table(
            _QUERY_TABLE,
            keep_arrow,
            schema=existing_schema,
            mode="overwrite",
        )
        return len(to_delete)

    def forget_queries_by_source(self, source: str) -> int:
        """Delete all query_history rows matching *source* tag.  Returns deleted count.

        Goes through :meth:`forget_queries_by_ids` (parsing each row's
        ``source:`` token via :func:`_tag_source`) rather than an equality
        match on the raw ``tags`` string, so a row carrying an extra token
        after its ``source:`` tag (e.g. ``_MARKDOWN_SYNC_TAG``) still matches
        on its actual source, exactly as an untagged row would.
        """
        if _QUERY_TABLE not in _table_names(self._db):
            return 0
        table = self._db.open_table(_QUERY_TABLE)
        df = table.to_pandas().reset_index(drop=True)
        ids = [i for i, t in enumerate(df["tags"]) if _tag_source(t) == source]
        return self.forget_queries_by_ids(ids) if ids else 0

    # ── Dump / Load ──────────────────────────────────────────────────────

    def dump_queries(
        self,
        *,
        source: str | None = None,
    ) -> list[dict]:
        """Export all query_history pairs (without vector column)."""
        if _QUERY_TABLE not in _table_names(self._db):
            return []
        table = self._db.open_table(_QUERY_TABLE)
        df = table.to_pandas()
        if source:
            df = df[df["tags"].map(_tag_source) == source]
        df = df.sort_values("created_at", ascending=True)
        return df.drop(columns=["vector"], errors="ignore").to_dict("records")

    def _existing_pairs_index(
        self,
    ) -> tuple[set[tuple[str, str]], dict[str, list[int]]]:
        """Build lookup indexes from existing query_history.

        Returns
        -------
        (exact_set, nl_to_rowids)
            *exact_set*: ``{(nl_query, sql_query)}`` for skip dedup.
            *nl_to_rowids*: ``{nl_query: [positional_indices]}`` for upsert.
        """
        if _QUERY_TABLE not in _table_names(self._db):
            return set(), {}
        table = self._db.open_table(_QUERY_TABLE)
        df = table.to_pandas()
        exact_set: set[tuple[str, str]] = set(zip(df["nl_query"], df["sql_query"]))
        # Collect *all* row ids per nl_query so upsert removes every duplicate.
        nl_to_rowids: dict[str, list[int]] = {}
        for idx, nl in zip(df.index, df["nl_query"]):
            nl_to_rowids.setdefault(nl, []).append(idx)
        return exact_set, nl_to_rowids

    def _prepare_query_records(
        self,
        pairs: list[dict],
        *,
        tags: str | None = None,
        extra_tag: str | None = None,
    ) -> list[dict]:
        """Prepare a complete query batch without changing its table.

        *extra_tag*, when given, is appended as an additional space-separated
        token after the row's usual ``source:`` tag (computed or explicit) so
        a later scan can recognize the row without touching what ``source:``
        it carries. See ``_MARKDOWN_SYNC_TAG``.
        """
        if not pairs:
            return []
        texts = [p["nl"] for p in pairs]
        vectors = self._embed_fn.compute_source_embeddings(texts)
        self._validate_and_set_dim(len(vectors[0]))
        now = datetime.now(timezone.utc)
        records = []
        for p, vec in zip(pairs, vectors):
            record_tags = (
                tags if tags is not None else f"source:{p.get('source', 'user')}"
            )
            if extra_tag:
                record_tags = f"{record_tags} {extra_tag}"
            records.append(
                {
                    "text": p["nl"],
                    "vector": vec,
                    "nl_query": p["nl"],
                    "sql_query": p["sql"],
                    "datasource": p.get("datasource") or "",
                    "created_at": now,
                    "tags": record_tags,
                }
            )
        return records

    def _write_query_records(self, records: list[dict]) -> None:
        """Batch-insert precomputed query_history records built by
        :meth:`_prepare_query_records`."""
        if not records:
            return
        if _QUERY_TABLE in _table_names(self._db):
            table = self._db.open_table(_QUERY_TABLE)
            table.add(records)
        else:
            self._db.create_table(
                _QUERY_TABLE,
                records,
                schema=self._query_table_schema(),
            )

    def load_queries(
        self,
        pairs: list[dict],
        *,
        overwrite: bool = False,
        upsert: bool = False,
    ) -> dict[str, int]:
        """Batch-import parsed YAML pairs into query_history.

        Returns ``{"loaded": N, "skipped": M, "updated": U}``.
        """
        if overwrite:
            sources = {p.get("source", "user") for p in pairs}
            records = self._prepare_query_records(pairs)
            for src in sources:
                self.forget_queries_by_source(src)
            self._write_query_records(records)
            return {"loaded": len(records), "skipped": 0, "updated": 0}

        exact_set, nl_to_rowids = self._existing_pairs_index()

        if upsert:
            # Deduplicate input by nl_query (last occurrence wins).
            seen_nl: dict[str, dict] = {}
            for p in pairs:
                seen_nl[p["nl"]] = p
            deduped = list(seen_nl.values())

            records = self._prepare_query_records(deduped)

            # Batch: collect IDs to delete, then delete once, then insert all.
            ids_to_delete = []
            updated = 0
            for p in deduped:
                if p["nl"] in nl_to_rowids:
                    ids_to_delete.extend(nl_to_rowids[p["nl"]])
                    updated += 1
            if ids_to_delete:
                self.forget_queries_by_ids(ids_to_delete)
            self._write_query_records(records)
            loaded = len(deduped) - updated
            return {"loaded": loaded, "skipped": 0, "updated": updated}

        # Default (skip duplicates)
        loaded, skipped = 0, 0
        for p in pairs:
            nl, sql = p["nl"], p["sql"]
            if (nl, sql) in exact_set:
                skipped += 1
                continue
            loaded += 1
            exact_set.add((nl, sql))  # prevent duplicates within input
            tags = f"source:{p.get('source', 'user')}"
            self.store_query(
                nl_query=nl,
                sql_query=sql,
                datasource=p.get("datasource"),
                tags=tags,
            )

        return {"loaded": loaded, "skipped": skipped, "updated": 0}

    def sync_markdown_queries(
        self, pairs: list[dict], *, full: bool = False
    ) -> dict[str, int]:
        """Upsert *pairs* and forget any indexed pair absent from them.

        *pairs* must be the complete current ``knowledge/sql/*.md`` set (the
        source of truth). Unchanged pairs already embedded by the same model
        are skipped without re-embedding unless ``full=True``. Updates and
        deletions are published in a single atomic overwrite so concurrent
        ``recall_queries`` readers never see an empty or partial table.

        The forget step is scoped to rows this method itself previously wrote
        (tagged ``_MARKDOWN_SYNC_TAG``), never to rows merely matching some
        inferred "non-markdown" exclusion list: ``source:user`` is also what
        ``wren memory load`` gives a pair with no ``source`` of its own, and
        what a pre-upgrade ``queries.yml`` import already carried before
        ``source:legacy`` existed, so neither is safe to treat as
        markdown-backed. A row from either of those paths is never forgotten
        here, only a row this sync wrote on a prior run and no longer sees in
        *pairs*.

        One consequence of tracking provenance instead of inferring it: a
        markdown row that already existed in the index under the old,
        untagged scheme is not eligible to be forgotten until the upsert
        below has re-written it at least once (which happens on this very
        call, for every pair still present). The transition fails toward
        keeping a row an extra run rather than losing one it shouldn't.

        Returns ``{"loaded": N, "skipped": M, "updated": U, "forgotten": F}``.
        """
        # Deduplicate input by nl_query (last occurrence wins).
        seen_nl: dict[str, dict] = {}
        for p in pairs:
            seen_nl[p["nl"]] = p
        deduped = list(seen_nl.values())
        current_nls = set(seen_nl)
        meta_update = {_MARKDOWN_MODEL_META_KEY: self._model_name.encode("utf-8")}

        table_exists = _QUERY_TABLE in _table_names(self._db)
        if not table_exists:
            if not deduped:
                return {"loaded": 0, "skipped": 0, "updated": 0, "forgotten": 0}
            new_records = self._prepare_query_records(
                deduped, extra_tag=_MARKDOWN_SYNC_TAG
            )
            self._publish_query_history(None, [], new_records, meta_updates=meta_update)
            return {
                "loaded": len(deduped),
                "skipped": 0,
                "updated": 0,
                "forgotten": 0,
            }

        existing_table = self._db.open_table(_QUERY_TABLE)
        existing_table.checkout(existing_table.version)
        stored_model = _table_metadata_value(existing_table, _MARKDOWN_MODEL_META_KEY)
        can_reuse = (not full) and (stored_model == self._model_name)

        meta_arrow = (
            existing_table.search().select(_QUERY_META_COLS).limit(None).to_arrow()
        )
        existing_nl, existing_sql, existing_ds, existing_tags = _read_query_meta(
            meta_arrow
        )
        n_existing = len(existing_nl)

        nl_to_indices: dict[str, list[int]] = {}
        for idx, nl in enumerate(existing_nl):
            nl_to_indices.setdefault(nl, []).append(idx)

        to_embed: list[dict] = []
        loaded = 0
        skipped = 0
        updated = 0

        for p in deduped:
            expected_ds = p.get("datasource") or ""
            expected_tags = f"source:{p.get('source', 'user')} {_MARKDOWN_SYNC_TAG}"
            matches = nl_to_indices.get(p["nl"], [])
            if can_reuse and len(matches) == 1:
                idx = matches[0]
                if (
                    existing_sql[idx],
                    existing_ds[idx] or "",
                    existing_tags[idx] or "",
                ) == (p["sql"], expected_ds, expected_tags):
                    skipped += 1
                    continue
            if matches:
                updated += 1
            else:
                loaded += 1
            to_embed.append(p)

        has_stale = any(
            _has_tag(existing_tags[idx], _MARKDOWN_SYNC_TAG)
            and existing_nl[idx] not in current_nls
            for idx in range(n_existing)
        )

        if not to_embed and not has_stale:
            return {
                "loaded": 0,
                "skipped": skipped,
                "updated": 0,
                "forgotten": 0,
            }

        # Embed before re-opening latest query_history so embedding failures
        # leave the table untouched and concurrent writes during embedding survive.
        new_records = self._prepare_query_records(
            to_embed, extra_tag=_MARKDOWN_SYNC_TAG
        )
        embedded_nls = {p["nl"] for p in to_embed}

        latest_table = self._db.open_table(_QUERY_TABLE)
        latest_table.checkout(latest_table.version)
        latest_arrow = latest_table.to_arrow()
        lat_nl, _, _, lat_tags = _read_query_meta(latest_arrow)

        keep_indices: list[int] = []
        forgotten = 0
        for idx, (nl, tag) in enumerate(zip(lat_nl, lat_tags)):
            if nl in embedded_nls:
                continue
            if _has_tag(tag, _MARKDOWN_SYNC_TAG) and nl not in current_nls:
                forgotten += 1
                continue
            keep_indices.append(idx)

        self._publish_query_history(
            latest_arrow, keep_indices, new_records, meta_updates=meta_update
        )
        return {
            "loaded": loaded,
            "skipped": skipped,
            "updated": updated,
            "forgotten": forgotten,
        }

    # ── Housekeeping ──────────────────────────────────────────────────────

    def status(self) -> dict:
        """Return index statistics, including which embedding backend is live.

        Reported from ``resolve_embedding_backend()`` rather than from a
        constructed model, so asking for status never loads one. It is the
        same resolution the store itself would use on its next embed.
        """
        info: dict = {
            "path": str(self._path),
            "embedding_backend": resolve_embedding_backend(),
            "model": self._model_name,
            "tables": {},
        }
        for name in _table_names(self._db):
            table = self._db.open_table(name)
            info["tables"][name] = table.count_rows()
        return info

    def reset(self) -> None:
        """Drop Wren memory tables."""
        for name in (_SCHEMA_TABLE, _QUERY_TABLE):
            if name in _table_names(self._db):
                self._db.drop_table(name)
