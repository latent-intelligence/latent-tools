"""The Store, read-only: the reader's view of a `latent-records.store` v1 store.

Trimmed from kb-store's `store.py` (6207a16) to what a server needs: `Store.open`
on a stamped `store.json`, the spaces and fields it describes, status, search, contains,
field_summary and get.
Nothing here plans, writes or locks; that is the store package's.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from upath import UPath

from .backends.base import Backend, Eq
from .backends.lance import STAMP as TABLE_STAMP
from .backends.lance import LanceBackend
from .errors import FormatError, StoreError
from .formats import STORE
from .locations import location
from .schema import ITEM_TABLES, table_of
from .search import Hit, Mode, Presence, contains, parse_where, search
from .store_json import read_store_json

FIELD_VALUES = 50
"""How many of a field's values `field_summary` lists, most held first."""


def _plain(value: Any) -> Any:
    """A value as JSON writes it: a date as ``YYYY-MM-DD``."""
    return value.isoformat() if hasattr(value, "isoformat") else value


def as_store_path(
    uri: str | Path | UPath, storage_options: dict[str, str] | None = None
) -> UPath:
    """A store's root: a local path, or a URI opened with the same options as LanceDB,
    so `store.json` is read with the same credentials."""
    return location(uri, storage_options)


@dataclass(frozen=True)
class StoreStatus:
    title: str
    generated: str | None
    tables: dict[str, int] = field(default_factory=dict)
    spaces: dict[str, Any] = field(default_factory=dict)


def _check_table_stamps(backend: Backend, manifest: dict[str, Any]) -> None:
    """Every table a store lists carries this format's version, or it is refused."""
    names = [t["table"] for t in manifest["tables"].values()]
    names += [
        t["table"]
        for space in manifest["spaces"].values()
        for t in space["targets"].values()
    ]
    present = set(backend.table_names())
    for name in names:
        if name not in present:
            raise FormatError(f"store.json lists {name!r}, which is not in the store")
        stamp = (backend.schema(name).metadata or {}).get(TABLE_STAMP)
        if stamp != str(STORE.version).encode():
            raise FormatError(
                f"table {name!r} is stamped {stamp!r}; this package reads "
                f"{STORE.name} v{STORE.version}"
            )


class Store:
    def __init__(
        self, root: UPath, backend: Backend, *, store_id: str = "", title: str = ""
    ):
        self.root = root
        self.backend = backend
        self.store_id = store_id
        self.title = title
        self._spaces: dict[str, Any] | None = None
        self._fields: dict[str, Any] | None = None

    @classmethod
    def open(
        cls, uri: str | Path | UPath, *, storage_options: dict[str, str] | None = None
    ) -> Store:
        """A store someone built, read through its ``store.json`` alone."""
        root = as_store_path(uri, storage_options)
        manifest = read_store_json(root)
        backend = LanceBackend(str(root), storage_options)
        _check_table_stamps(backend, manifest)
        return cls(
            root,
            backend,
            store_id=str(manifest.get("store_id") or ""),
            title=str(manifest.get("title") or ""),
        )

    @property
    def spaces(self) -> dict[str, Any]:
        """The spaces `store.json` describes, read once."""
        if self._spaces is None:
            self._spaces = dict(read_store_json(self.root).get("spaces") or {})
        return self._spaces

    @property
    def fields(self) -> dict[str, Any]:
        """The fields `store.json` describes, by name: each one's kind and index,
        read once."""
        if self._fields is None:
            self._fields = dict(read_store_json(self.root).get("fields") or {})
        return self._fields

    def field_summary(self, *, limit: int = FIELD_VALUES) -> dict[str, Any]:
        """Each field the store declares: its kind and index, how many records hold
        no value, and either its values with how many records hold each (text,
        boolean and list fields, most held first, at most ``limit``) or its range
        (integer, number and date fields). Never writes."""
        fields = self.fields
        if not fields or "records" not in self.backend.table_names():
            return {name: dict(spec) for name, spec in fields.items()}
        rows = self.backend.read("records", columns=list(fields)).to_pylist()
        out: dict[str, Any] = {}
        for name, spec in fields.items():
            held = [r[name] for r in rows if r[name] is not None]
            entry: dict[str, Any] = {**spec, "missing": len(rows) - len(held)}
            if spec["kind"] in ("integer", "number", "date"):
                if held:
                    low, high = min(held), max(held)
                    entry |= {"min": _plain(low), "max": _plain(high)}
            else:
                counts: dict[str, int] = {}
                for value in held:
                    for one in value if isinstance(value, list) else [value]:
                        key = json.dumps(one) if isinstance(one, bool) else str(one)
                        counts[key] = counts.get(key, 0) + 1
                ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
                entry |= {
                    "values": dict(ranked[:limit]),
                    "truncated": len(ranked) > limit,
                }
            out[name] = entry
        return out

    def _counts(self) -> dict[str, int]:
        names = set(self.backend.table_names())
        return {n: self.backend.count(n) for n in ITEM_TABLES if n in names}

    def status(self) -> StoreStatus:
        """Row counts and space coverage. Never writes."""
        try:
            manifest = read_store_json(self.root)
        except FormatError:
            manifest = {}
        return StoreStatus(
            title=self.title,
            generated=manifest.get("generated"),
            tables=self._counts(),
            spaces=manifest.get("spaces") or {},
        )

    def search(
        self,
        query: str | bytes,
        *,
        target: str = "chunks",
        space: str | None = None,
        mode: Mode = "hybrid",
        limit: int = 10,
        record_id: str | None = None,
        expand_refs: bool = False,
        where: Mapping[str, Any] | None = None,
    ) -> list[Hit]:
        """One ranking for one target, of the rows ``where`` keeps: a filter on the
        store's fields (`search.parse_where`). See `search.py` for what is never
        merged."""
        return search(
            self.backend,
            self.spaces,
            query,
            target=target,
            space=space,
            mode=mode,
            limit=limit,
            record_id=record_id,
            expand_refs=expand_refs,
            where=None if where is None else parse_where(where, self.fields),
        )

    def contains(
        self,
        phrase: str,
        *,
        tables: Sequence[str] | None = None,
        record_id: str | None = None,
        where: Mapping[str, Any] | None = None,
    ) -> Presence:
        """Where the phrase occurs, exactly, in the rows ``where`` keeps; absence
        is an answer."""
        return contains(
            self.backend,
            phrase,
            tables=tables,
            record_id=record_id,
            where=None if where is None else parse_where(where, self.fields),
        )

    def get(self, item_id: str) -> dict[str, Any] | None:
        """One row by id: a record id, or a part's id (``<record>::<infix>::<key>``)."""
        name = table_of(item_id)
        if name is None:
            infixes = "|".join(t.infix for t in ITEM_TABLES.values() if t.infix)
            raise StoreError(
                f"{item_id!r} is not a record id or a part id "
                f"(<record>::<{infixes}>::<key>)"
            )
        key = ITEM_TABLES[name].key
        if name not in self.backend.table_names():
            return None
        rows = self.backend.read(name, where=Eq(key, item_id)).to_pylist()
        return rows[0] if rows else None
