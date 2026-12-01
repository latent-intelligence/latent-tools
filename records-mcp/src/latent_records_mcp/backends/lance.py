# Verbatim copy of kb-store at f2a376f, below this header:
#   src/kb_store/backends/lance.py
# Do not edit; sync from the store. tests/test_verbatim.py compares it.

"""The LanceDB backend. The only module that writes LanceDB SQL.

Filters arrive as the structures in `base.py` and become SQL here, through one literal
encoder, so a value can never become syntax. Column names are checked against the
table's schema before they reach a query.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any
from urllib.parse import urlparse

import lancedb
import numpy as np
import pyarrow as pa
from lancedb.index import FTS, Bitmap, BTree, IvfPq, LabelList
from lancedb.query import PhraseQuery

from ..errors import StoreError
from ..schema import FIELD_KEY, without_fields
from .base import (
    And,
    Compare,
    Contains,
    ContainsAll,
    Eq,
    Filter,
    In,
    Not,
    Or,
    Present,
    Scalar,
)

VECTOR_INDEX_MIN_ROWS = 50_000

COLUMN = re.compile(r"[a-z_][a-z0-9_]*")

REFINE_FACTOR = 10

STAMP = b"records.format_version"

#: A Windows drive, as a URI's host or a path's first segment: ``C:``.
DRIVE = re.compile(r"^[A-Za-z]:$")


COMPARE = (">", ">=", "<", "<=")


def _literal(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return repr(value)
    if isinstance(value, date):
        return f"date '{value.isoformat()}'"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise StoreError(f"cannot filter on {value!r}")


def _column(name: str, schema: pa.Schema) -> str:
    if not COLUMN.fullmatch(name) or name not in schema.names:
        raise StoreError(f"no column {name!r} to filter on")
    return name


EXACT_FTS = FTS(with_position=True, remove_stop_words=False, max_token_length=None)


def _fts_name(column: str) -> str:
    """An index built as ``EXACT_FTS`` carries this name, so any other full-text
    index is recognised: phrase checks scan instead, and the next run replaces it."""
    return f"{column}_fts_exact"


def to_sql(where: Filter, schema: pa.Schema) -> str:
    if isinstance(where, And | Or):
        if not where.filters:
            return "true" if isinstance(where, And) else "false"
        joined = f" {type(where).__name__.upper()} ".join(
            f"({to_sql(f, schema)})" for f in where.filters
        )
        return f"({joined})"
    if isinstance(where, Not):
        return f"(({to_sql(where.filter, schema)}) IS NOT TRUE)"
    column = _quoted(_column(where.column, schema))
    if isinstance(where, Eq):
        return f"{column} = {_literal(where.value)}"
    if isinstance(where, Compare):
        if where.op not in COMPARE:
            raise StoreError(f"unknown comparison {where.op!r}")
        return f"{column} {where.op} {_literal(where.value)}"
    if isinstance(where, Present):
        return f"{column} IS {'NOT ' if where.present else ''}NULL"
    if not where.values:
        return "true" if isinstance(where, ContainsAll) else "false"
    values = ", ".join(_literal(v) for v in where.values)
    if isinstance(where, In):
        return f"{column} IN ({values})"
    if isinstance(where, Contains):
        return f"array_has_any({column}, [{values}])"
    if isinstance(where, ContainsAll):
        return f"array_has_all({column}, [{values}])"
    raise StoreError(f"unknown filter {where!r}")


def _quoted(column: str) -> str:
    """A checked column name, quoted, so a field named like an SQL word still reads."""
    return f'"{column}"'


def _fields(schema: pa.Schema) -> dict[str, pa.Field]:
    return {f.name: f for f in schema if FIELD_KEY in (f.metadata or {})}


def _canonical(uri: str) -> str:
    """A ``file://`` URI with its drive where a URI keeps it: ``file:///C:/x``. fsspec
    writes a Windows path ``file://C:/x``, which reads as a host named ``C:``."""
    if uri.startswith("file://") and DRIVE.match(urlparse(uri).netloc):
        return "file:///" + uri.removeprefix("file://")
    return uri


def _on_disk(uri: str) -> str | None:
    """The local path a store's URI names, or None for an object store. A ``file://``
    path is read literally, as LanceDB and fsspec read it: ``%20`` is not a space."""
    if "://" not in uri:
        return uri
    if not uri.startswith("file://"):
        return None
    parsed = urlparse(_canonical(uri))
    if parsed.netloc:
        raise StoreError(f"{uri}: a file:// URI with a host is not a path on this host")
    path = parsed.path
    return path[1:] if os.name == "nt" and DRIVE.match(path[1:3]) else path


OPTIMIZE_WORKERS = 4
"""How many tables `optimize_pending` compacts at once."""


class LanceBackend:
    def __init__(self, uri: str, storage_options: dict[str, str] | None = None):
        self.uri = _canonical(uri)
        self._storage_options = storage_options
        self._connection: Any = None
        self._tables: dict[str, Any] = {}
        self._pending: set[str] = set()

    @property
    def _db(self) -> Any:
        """Connected on first use: connecting creates a local directory, and a plan
        must write nothing."""
        if self._connection is None:
            self._connection = lancedb.connect(
                self.uri, storage_options=self._storage_options
            )
        return self._connection

    def _absent(self) -> bool:
        """A store on this host's disk that is not there yet, where connecting would
        make its directory. An object store has no directory to make."""
        path = _on_disk(self.uri)
        return path is not None and not os.path.isdir(path)

    def _table(self, name: str) -> Any:
        if name not in self._tables:
            if name not in self.table_names():
                raise StoreError(f"no table {name!r} in {self.uri}")
            self._tables[name] = self._db.open_table(name)
        return self._tables[name]

    def table_names(self) -> list[str]:
        if self._absent():
            return []
        names: list[str] = []
        token: str | None = None
        while True:
            page = self._db.list_tables(page_token=token)
            names.extend(page.tables)
            token = page.page_token
            if not token:
                return sorted(names)

    def ensure_table(self, name: str, schema: pa.Schema) -> None:
        if name in self.table_names():
            existing = self._table(name).schema
            if (existing.metadata or {}).get(STAMP) != (schema.metadata or {}).get(
                STAMP
            ):
                raise StoreError(
                    f"table {name!r} is stamped "
                    f"{(existing.metadata or {}).get(STAMP)!r}; this package writes "
                    f"{(schema.metadata or {}).get(STAMP)!r}"
                )
            if (
                not without_fields(existing)
                .remove_metadata()
                .equals(without_fields(schema).remove_metadata())
            ):
                raise StoreError(
                    f"table {name!r} has columns {existing.names}, expected "
                    f"{schema.names}; the store was written by another version"
                )
            self._fit_fields(name, _fields(existing), _fields(schema))
            return
        self._tables[name] = self._db.create_table(name, schema=schema)

    def _fit_fields(
        self, name: str, have: dict[str, pa.Field], want: dict[str, pa.Field]
    ) -> None:
        """Drop the field columns no longer declared, or declared anew, with their
        indexes; then add the ones missing, empty."""
        table = self._table(name)
        stale = [
            n for n, f in have.items() if n not in want or not f.equals(want[n], True)
        ]
        if stale:
            for index in table.list_indices():
                if index.columns and index.columns[0] in stale:
                    table.drop_index(index.name)
            table.drop_columns(stale)
        missing = [f for n, f in want.items() if n not in have or n in stale]
        if missing:
            table.add_columns(pa.schema(missing))

    def schema(self, name: str) -> pa.Schema:
        return self._table(name).schema

    def upsert(
        self, name: str, rows: pa.Table, *, key: str, scope: Filter | None = None
    ) -> None:
        table = self._table(name)
        if rows.num_rows == 0:
            if scope is not None:
                table.delete(to_sql(scope, table.schema))
            return
        merge = (
            table.merge_insert(key)
            .when_matched_update_all()
            .when_not_matched_insert_all()
        )
        if scope is not None:
            merge = merge.when_not_matched_by_source_delete(to_sql(scope, table.schema))
        merge.execute(rows.cast(table.schema))

    def append(self, name: str, rows: pa.Table) -> None:
        table = self._table(name)
        if rows.num_rows:
            table.add(rows.cast(table.schema))

    def delete(self, name: str, where: Filter) -> None:
        table = self._table(name)
        sql = to_sql(where, table.schema)
        if not table.count_rows(sql):
            return
        table.delete(sql)
        self._pending.add(name)

    def read(
        self,
        name: str,
        *,
        columns: Sequence[str] | None = None,
        where: Filter | None = None,
    ) -> pa.Table:
        table = self._table(name)
        query = table.search()
        if where is not None:
            query = query.where(to_sql(where, table.schema))
        if columns is not None:
            query = query.select([_column(c, table.schema) for c in columns])
        result: pa.Table = query.limit(None).to_arrow()
        return result

    def vector_search(
        self, name: str, vector: np.ndarray, *, limit: int, where: Filter | None = None
    ) -> pa.Table:
        table = self._table(name)
        query = (
            table.search(vector.astype(np.float32))
            .distance_type("cosine")
            .refine_factor(REFINE_FACTOR)
        )
        if where is not None:
            query = query.where(to_sql(where, table.schema))
        result: pa.Table = query.limit(limit).to_arrow()
        return result

    @staticmethod
    def _require_fts(name: str, table: Any, column: str) -> None:
        if not any(
            i.index_type == "FTS" and i.columns == [column]
            for i in table.list_indices()
        ):
            raise StoreError(f"{name}.{column} has no full-text index")

    def text_search(
        self,
        name: str,
        query: str,
        *,
        column: str,
        limit: int,
        where: Filter | None = None,
    ) -> pa.Table:
        table = self._table(name)
        column = _column(column, table.schema)
        if table.count_rows() == 0:
            return pa.table(
                {
                    **{f.name: pa.array([], f.type) for f in table.schema},
                    "_score": pa.array([], pa.float32()),
                }
            )
        self._require_fts(name, table, column)
        search = table.search(query, query_type="fts", fts_columns=column)
        if where is not None:
            search = search.where(to_sql(where, table.schema))
        result: pa.Table = search.limit(limit).to_arrow()
        return result

    def phrase_search(
        self, name: str, phrase: str, *, column: str, where: Filter | None = None
    ) -> pa.Table:
        table = self._table(name)
        column = _column(column, table.schema)
        rows = table.count_rows()
        if rows == 0 or not phrase.split():
            return table.schema.empty_table()
        if self.fts_current(name, column):
            search = table.search(
                PhraseQuery(phrase, column, slop=0, document_granularity=None)
            )
        else:
            search = table.search()
        if where is not None:
            search = search.where(to_sql(where, table.schema))
        result: pa.Table = search.limit(rows).to_arrow()
        return result

    def fts_current(self, name: str, column: str) -> bool:
        return any(
            i.index_type == "FTS" and i.name == _fts_name(column)
            for i in self._table(name).list_indices()
        )

    def ensure_indexes(
        self,
        name: str,
        *,
        btree: Sequence[str] = (),
        bitmap: Sequence[str] = (),
        label_list: Sequence[str] = (),
        fts: str | None = None,
        vector: str | None = None,
        only: bool = False,
    ) -> None:
        table = self._table(name)
        rows = table.count_rows()
        if rows == 0:
            return
        indices = table.list_indices()
        if fts:
            for old in indices:
                stale = old.index_type == "FTS" and old.name != _fts_name(fts)
                if stale and old.columns == [fts]:
                    table.drop_index(old.name)
            indices = table.list_indices()
        if only:
            declared = {*btree, *bitmap, *label_list, *([fts] if fts else []), vector}
            undeclared = [
                i for i in indices if i.columns and i.columns[0] not in declared
            ]
            for old in undeclared:
                table.drop_index(old.name)
            if undeclared:
                indices = table.list_indices()
        have = {i.columns[0] for i in indices}
        wanted: list[tuple[str, Any]] = [
            *((c, BTree()) for c in btree),
            *((c, Bitmap()) for c in bitmap),
            *((c, LabelList()) for c in label_list),
        ]
        if fts:
            wanted.append((fts, EXACT_FTS))
        if vector and rows >= VECTOR_INDEX_MIN_ROWS:
            wanted.append((vector, IvfPq(distance_type="cosine")))
        for column, config in wanted:
            if column not in have:
                table.create_index(
                    _column(column, table.schema),
                    config=config,
                    name=_fts_name(column) if isinstance(config, FTS) else None,
                )
        self._pending.add(name)

    def optimize_pending(self) -> None:
        held = set(self.table_names())
        names = sorted(n for n in self._pending if n in held)
        self._pending.clear()
        tables = [self._table(n) for n in names]
        if not tables:
            return
        with ThreadPoolExecutor(max_workers=min(len(tables), OPTIMIZE_WORKERS)) as pool:
            futures = [pool.submit(t.optimize) for t in tables]
        failed = [
            (name, e)
            for name, f in zip(names, futures, strict=True)
            if (e := f.exception()) is not None
        ]
        if failed:
            told = "; ".join(f"{n} ({type(e).__name__}: {e})" for n, e in failed)
            raise StoreError(f"compacting and indexing failed for {told}") from failed[
                0
            ][1]

    def count(self, name: str, where: Filter | None = None) -> int:
        table = self._table(name)
        if where is None:
            return int(table.count_rows())
        return int(table.count_rows(to_sql(where, table.schema)))

    def version(self, name: str) -> int:
        return int(self._table(name).version)

    def refresh(self) -> None:
        self._tables.clear()
        self._pending.clear()

    def drop_table(self, name: str) -> None:
        self._tables.pop(name, None)
        if name in self.table_names():
            self._db.drop_table(name)
