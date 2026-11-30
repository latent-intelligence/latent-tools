# Verbatim copy of kb-store at f2a376f, below this header:
#   src/kb_store/schema.py
# Do not edit; sync from the store. tests/test_verbatim.py compares it.

"""The Arrow schemas of the store's tables — part of the published format.

Every table carries the format stamp in its schema metadata, so a Lance table copied
out of its store still says what it is. Required columns are listed in
`docs/contracts/store.md`; adding an optional column is not a breaking change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

import pyarrow as pa

from .formats import STORE

TIMESTAMP = pa.timestamp("us", tz="UTC")
BBOX = pa.list_(pa.float32(), 4)


def _stamp(extra: dict[str, str] | None = None) -> dict[bytes, bytes]:
    meta = {
        "records.format": STORE.name,
        "records.format_version": str(STORE.version),
        **(extra or {}),
    }
    return {k.encode(): v.encode() for k, v in meta.items()}


RECORDS = pa.schema(
    [
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("input", pa.string(), nullable=False),
        pa.field("title", pa.string()),
        pa.field("source_sha256", pa.string(), nullable=False),
        pa.field("pages", pa.int32()),
        pa.field(
            "chapters",
            pa.list_(
                pa.struct(
                    [
                        pa.field("file", pa.string()),
                        pa.field("page_start", pa.int32()),
                        pa.field("page_end", pa.int32()),
                    ]
                )
            ),
        ),
        pa.field("outline_json", pa.large_string()),
        pa.field("extraction_json", pa.large_string()),
        pa.field("ingest_digest", pa.string(), nullable=False),
        pa.field("ingested_at", TIMESTAMP, nullable=False),
    ],
    metadata=_stamp(),
)

CHUNKS = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("seq", pa.int32(), nullable=False),
        pa.field("chapter", pa.string(), nullable=False),
        pa.field("section", pa.list_(pa.string())),
        pa.field("text", pa.large_string(), nullable=False),
        pa.field("tokens", pa.int32()),
        pa.field("char_start", pa.int32()),
        pa.field("char_end", pa.int32()),
        pa.field("page_start", pa.int32()),
        pa.field("page_end", pa.int32()),
        pa.field("refs", pa.list_(pa.string())),
        pa.field("content_sha256", pa.string(), nullable=False),
    ],
    metadata=_stamp(),
)

FIGURES = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("key", pa.string(), nullable=False),
        pa.field("page", pa.int32()),
        pa.field("bbox", BBOX),
        pa.field("number", pa.string()),
        pa.field("caption", pa.string()),
        pa.field("caption_kind", pa.string()),
        pa.field("text", pa.large_string(), nullable=False),
        pa.field("media_path", pa.string()),
        pa.field("media_sha256", pa.string()),
        pa.field("media_bytes", pa.int64()),
        pa.field("content_sha256", pa.string(), nullable=False),
    ],
    metadata=_stamp(),
)

TABLES = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("key", pa.string(), nullable=False),
        pa.field("page", pa.int32()),
        pa.field("bbox", BBOX),
        pa.field("number", pa.string()),
        pa.field("caption", pa.string()),
        pa.field("caption_kind", pa.string()),
        pa.field("markdown", pa.large_string()),
        pa.field("grid_json", pa.large_string()),
        pa.field("ruled_agrees", pa.bool_()),
        pa.field("text", pa.large_string(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
    ],
    metadata=_stamp(),
)


SETTINGS = pa.schema(
    [
        pa.field("key", pa.string(), nullable=False),
        pa.field("value", pa.large_string(), nullable=False),
    ],
    metadata=_stamp(),
)
"""The store's own settings: the row keyed ``store`` is what it was built with, and
``built_from`` what each record of a core input was read from."""


EQUATIONS = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("key", pa.string(), nullable=False),
        pa.field("page", pa.int32()),
        pa.field("bbox", BBOX),
        pa.field("latex", pa.large_string(), nullable=False),
        pa.field("display", pa.bool_()),
        pa.field("text", pa.large_string(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
    ],
    metadata=_stamp(),
)


@dataclass(frozen=True)
class ItemTable:
    """An item table: its schema, key, and the indexes a run keeps on it."""

    name: str
    schema: pa.Schema
    key: str
    infix: str | None = None
    """The word between a record id and a part's key in a part id: ``chunk``."""
    bitmap: tuple[str, ...] = ()
    label_list: tuple[str, ...] = ()
    fts: str | None = None
    media: str | None = None
    provenance: tuple[str, ...] = ()


ITEM_TABLES: dict[str, ItemTable] = {
    t.name: t
    for t in (
        ItemTable("records", RECORDS, "record_id"),
        ItemTable(
            "chunks",
            CHUNKS,
            "id",
            infix="chunk",
            bitmap=("record_id",),
            fts="text",
            provenance=("record_id", "chapter", "section", "page_start", "page_end"),
        ),
        ItemTable(
            "figures",
            FIGURES,
            "id",
            infix="figure",
            bitmap=("record_id",),
            fts="text",
            media="media_path",
            provenance=("record_id", "key", "page", "bbox"),
        ),
        ItemTable(
            "tables",
            TABLES,
            "id",
            infix="table",
            bitmap=("record_id",),
            fts="text",
            provenance=("record_id", "key", "page", "bbox"),
        ),
        ItemTable(
            "equations",
            EQUATIONS,
            "id",
            infix="equation",
            bitmap=("record_id",),
            fts="text",
            provenance=("record_id", "key", "page", "bbox"),
        ),
    )
}


@dataclass(frozen=True)
class Target:
    """What a space can embed: one column of one table, in one modality."""

    name: str
    modality: Literal["text", "image"]
    table: str
    column: str
    hash_column: str
    artifact: str
    """The input artifact the target's rows come from."""


TARGETS: dict[str, Target] = {
    t.name: t
    for t in (
        Target("chunks", "text", "chunks", "text", "content_sha256", "text"),
        Target("tables", "text", "tables", "text", "content_sha256", "tables"),
        Target(
            "figure_captions", "text", "figures", "text", "content_sha256", "figures"
        ),
        Target(
            "figure_images", "image", "figures", "media_path", "media_sha256", "figures"
        ),
        Target("equations", "text", "equations", "text", "content_sha256", "equations"),
    )
}


def table_of(item_id: str) -> str | None:
    """The table an id names: ``records`` for a record id, a part's table for a part
    id (``<record>::<infix>::<key>``), None for anything else."""
    pieces = item_id.split("::")
    if len(pieces) == 1:
        return "records"
    if len(pieces) == 3:
        for name, table in ITEM_TABLES.items():
            if table.infix == pieces[1]:
                return name
    return None


def part_tables() -> tuple[str, ...]:
    """Every table of a record's parts: all but ``records``, in declared order."""
    return tuple(n for n, t in ITEM_TABLES.items() if t.infix)


def presence_tables() -> tuple[str, ...]:
    """The part tables an exact-phrase search reads: those with full text."""
    return tuple(n for n in part_tables() if ITEM_TABLES[n].fts)


def vector_schema(dims: int, meta: dict[str, str]) -> pa.Schema:
    """One (target, space) vector table. ``meta`` carries the space's recipe."""
    return pa.schema(
        [
            pa.field("id", pa.string(), nullable=False),
            pa.field("record_id", pa.string(), nullable=False),
            pa.field("vector", pa.list_(pa.float32(), dims), nullable=False),
            pa.field("content_sha256", pa.string(), nullable=False),
            pa.field("windows", pa.int16(), nullable=False),
            pa.field("truncated", pa.bool_(), nullable=False),
        ],
        metadata=_stamp(meta),
    )


# -- metadata fields ------------------------------------------------------------------

FIELD_KEY = b"records.field"
"""A field column's Arrow metadata: ``<kind>:<index>``. It marks the column as a
declared field, so it can be added or dropped without touching the rest."""

FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class FieldKind:
    """What one kind of field holds, and the scalar index that serves it best."""

    arrow: pa.DataType
    index: str
    indexes: tuple[str, ...]
    """The indexes a field of this kind may take."""


FIELD_KINDS: dict[str, FieldKind] = {
    "text": FieldKind(pa.string(), "bitmap", ("bitmap", "btree", "none")),
    "integer": FieldKind(pa.int64(), "btree", ("btree", "bitmap", "none")),
    "number": FieldKind(pa.float64(), "btree", ("btree", "none")),
    "boolean": FieldKind(pa.bool_(), "bitmap", ("bitmap", "none")),
    "date": FieldKind(pa.date32(), "btree", ("btree", "none")),
    "list": FieldKind(pa.list_(pa.string()), "label_list", ("label_list", "none")),
}


@dataclass(frozen=True)
class Field:
    """A metadata field a store declares: a column on every item and vector table."""

    name: str
    kind: str
    index: str

    def arrow(self) -> pa.Field:
        tag = f"{self.kind}:{self.index}".encode()
        return pa.field(
            self.name, FIELD_KINDS[self.kind].arrow, metadata={FIELD_KEY: tag}
        )


def reserved_names() -> frozenset[str]:
    """Column names a field may not take: every column the store writes itself."""
    names = {n for t in ITEM_TABLES.values() for n in t.schema.names}
    names |= set(vector_schema(1, {}).names)
    return frozenset(names | {"_distance", "_score", "_relevance_score", "_rowid"})


def with_fields(schema: pa.Schema, fields: tuple[Field, ...]) -> pa.Schema:
    """A table's schema with the store's field columns after its own."""
    return pa.schema([*schema, *(f.arrow() for f in fields)], metadata=schema.metadata)


def without_fields(schema: pa.Schema) -> pa.Schema:
    """A table's schema without its field columns: what its kind fixes."""
    own = [f for f in schema if FIELD_KEY not in (f.metadata or {})]
    return pa.schema(own, metadata=schema.metadata)


def fields_of(schema: pa.Schema) -> dict[str, Field]:
    """The field columns a table holds, by name, read from their metadata."""
    out: dict[str, Field] = {}
    for column in schema:
        tag = (column.metadata or {}).get(FIELD_KEY)
        if tag is None:
            continue
        kind, _, index = tag.decode().partition(":")
        out[column.name] = Field(column.name, kind, index)
    return out
