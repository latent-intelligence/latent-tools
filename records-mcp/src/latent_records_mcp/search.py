# Verbatim copy of kb-store at f2a376f, below this header:
#   src/kb_store/search.py
# Do not edit; sync from the store. tests/test_verbatim.py compares it.

"""Search one target: by vector, by full text, or both fused by rank.

**One ranking per target and space.** Distances from two tables — two spaces, or text
against images in one CLIP space — are not on one scale, so nothing here merges them.
Hybrid search fuses a vector ranking and a full-text ranking over the *same* rows by
reciprocal rank (RRF), which uses positions only, never scores.

Everything a search needs comes from `store.json`: which spaces cover a target, the
recipe to embed the query with, and the tables to read. A store built elsewhere is
searched the same way as one built here.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np

from .backends.base import (
    And,
    Backend,
    Compare,
    Contains,
    ContainsAll,
    Eq,
    Filter,
    In,
    Not,
    Or,
    Present,
)
from .embedders.base import ImageEmbedder, TextEmbedder, load_embedder
from .embedders.windowed import embed_windowed
from .errors import StoreError
from .schema import TARGETS, presence_tables

Mode = Literal["vector", "fts", "hybrid"]
MODES: tuple[str, ...] = ("vector", "fts", "hybrid")

RRF_K = 60

HYBRID_DEPTH = 4


@dataclass(frozen=True)
class Hit:
    """One result, with the provenance to cite it."""

    id: str
    target: str
    space: str | None
    mode: str
    score: float
    score_kind: str
    record_id: str
    title: str | None
    text: str
    page_start: int | None = None
    page_end: int | None = None
    chapter: str | None = None
    section: tuple[str, ...] = ()
    media_path: str | None = None
    refs: tuple[str, ...] = ()
    referenced_by: tuple[str, ...] = ()
    vector_rank: int | None = None
    fts_rank: int | None = None
    citation: dict[str, Any] | None = None
    """For a record read from a core store: the citation that resolves to its source,
    the core store as its deployment named it, and the section a chunk came from."""

    @property
    def page_scope(self) -> str:
        """``chapter`` when the pages are the chunk's chapter range, else ``exact``."""
        return "chapter" if self.target == "chunks" else "exact"


PRESENCE_IDS = 50


@dataclass(frozen=True)
class Presence:
    """Where a phrase occurs, exactly. ``total == 0`` means it does not."""

    phrase: str
    total: int
    by_record: dict[str, int] = field(default_factory=dict)
    ids: tuple[str, ...] = ()
    truncated: bool = False


QUOTES = "\"'\u2018\u2019\u201c\u201d`"

DASHES = "\\-\u2010-\u2015\u2212"

GAP = rf"(?:[ \t{DASHES}]++\n?+[ \t{DASHES}]*+|\n[ \t{DASHES}]*+)"


def exact_text(text: str) -> str:
    """Text as an exact check reads it: NFKC (ligatures, widths, composed accents),
    soft hyphens removed."""
    return unicodedata.normalize("NFKC", text).replace("\u00ad", "")


def phrase_pattern(phrase: str) -> re.Pattern[str]:
    """The phrase's words in order, whole, any case, joined by spaces, dashes or one
    line break. A word ending in a digit does not match inside a longer number."""
    split = re.split(rf"[\s{DASHES}]+", exact_text(phrase))
    words = [w.strip(QUOTES) for w in split if w.strip(QUOTES)]
    if not words:
        raise StoreError("give a phrase to look for")
    body = GAP.join(re.escape(w) for w in words)
    return re.compile(rf"(?<!\w)(?<!\d\.){body}(?!\w)(?!\.\d)", re.IGNORECASE)


def _confirmed(rows: Any, pattern: re.Pattern[str]) -> list[tuple[str, str]]:
    return [
        (r["record_id"], r["id"])
        for r in rows.to_pylist()
        if pattern.search(exact_text(r["text"] or ""))
    ]


def contains(
    backend: Backend,
    phrase: str,
    *,
    tables: Sequence[str] | None = None,
    record_id: str | None = None,
    where: Filter | None = None,
) -> Presence:
    """Rows whose text holds the phrase. The full-text index proposes candidates,
    stemmed and folded; only rows whose text matches the phrase exactly count. The
    index reads raw text, so it can miss a spelling that normalises to the phrase
    (a ligature, a soft hyphen): absence is therefore confirmed by a scan before it
    is reported."""
    pattern = phrase_pattern(phrase)
    known = presence_tables()
    tables = known if tables is None else tables
    unknown = sorted(set(tables) - set(known))
    if unknown:
        raise StoreError(f"{unknown} are not among {list(known)}")
    names = [n for n in tables if n in set(backend.table_names())]
    where = _scope(backend, record_id, where)
    matched = [
        hit
        for name in names
        for hit in _confirmed(
            backend.phrase_search(name, phrase, column="text", where=where), pattern
        )
    ]
    if not matched:
        matched = [
            hit
            for name in names
            if backend.fts_current(name, "text")
            for hit in _confirmed(
                backend.read(name, columns=["id", "record_id", "text"], where=where),
                pattern,
            )
        ]
    by_record: dict[str, int] = {}
    for rid, _ in matched:
        by_record[rid] = by_record.get(rid, 0) + 1
    ids = sorted(i for _, i in matched)
    return Presence(
        phrase=phrase,
        total=len(matched),
        by_record=dict(sorted(by_record.items())),
        ids=tuple(ids[:PRESENCE_IDS]),
        truncated=len(ids) > PRESENCE_IDS,
    )


def choose_space(spaces: dict[str, Any], target: str, space: str | None) -> str:
    covered = covering(spaces, target)
    if space is not None:
        if space not in covered:
            raise StoreError(
                f"space {space!r} has no vectors for {target}; "
                f"spaces that do: {covered or 'none'}"
            )
        return space
    if len(covered) == 1:
        return covered[0]
    if not covered:
        raise StoreError(
            f"no space has vectors for {target}; search it with mode `fts`"
        )
    raise StoreError(f"several spaces cover {target}: {covered}; name one with `space`")


def embed_query(entry: dict[str, Any], query: str | bytes) -> np.ndarray:
    """A query vector made the way the space made its rows."""
    embedder = load_embedder(entry)
    if isinstance(query, bytes):
        if "image" not in entry.get("query_modalities", []) or not isinstance(
            embedder, ImageEmbedder
        ):
            raise StoreError("this space cannot embed an image query")
        return np.asarray(embedder.embed_images([query])[0])
    if not isinstance(embedder, TextEmbedder):
        raise StoreError("this space cannot embed a text query")
    window = entry.get("window")
    if window:
        vectors, _, _ = embed_windowed(
            embedder,
            [query],
            tokens=int(window["tokens"]),
            stride=int(window["stride"]),
            query=True,
        )
        return np.asarray(vectors[0])
    return np.asarray(embedder.embed_texts([query], query=True)[0])


COMPARISONS = {"$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<="}
OPERATORS = ("$eq", "$ne", *COMPARISONS, "$in", "$nin", "$all", "$exists")
ORDERED = ("integer", "number", "date")


def parse_where(
    where: Mapping[str, Any] | None, fields: Mapping[str, Any]
) -> Filter | None:
    """A filter on a store's fields, written as JSON: ``{"year": {"$gte": 2015},
    "type": "manual"}``. Each key is a field, or ``$and`` / ``$or`` (a list of
    filters) or ``$not`` (one); a field takes a value, or an object of operators
    (``$eq $ne $gt $gte $lt $lte $in $nin $all $exists``); keys are all required. A
    list field matches a value it holds: ``$in`` any of them, ``$all`` every one.
    ``$ne``, ``$nin`` and ``$not`` keep a row with no value.

    Raises:
        StoreError: a field the store does not declare, an operator its kind does
            not take, or a value not of its kind.
    """
    if where is None:
        return None
    return _where(where, fields)


def _where(where: Any, fields: Mapping[str, Any]) -> Filter:
    if not isinstance(where, Mapping) or not where:
        raise StoreError("a filter is a non-empty object")
    parts: list[Filter] = []
    for key, value in where.items():
        if key in ("$and", "$or"):
            if not isinstance(value, list) or not value:
                raise StoreError(f"{key} takes a non-empty list of filters")
            inner = tuple(_where(v, fields) for v in value)
            parts.append(And(inner) if key == "$and" else Or(inner))
        elif key == "$not":
            parts.append(Not(_where(value, fields)))
        elif key in fields:
            parts.extend(_field(key, str(fields[key]["kind"]), value))
        else:
            declared = sorted(fields) or "none"
            raise StoreError(
                f"no field {key!r} to filter on; the store's fields: {declared}"
            )
    return parts[0] if len(parts) == 1 else And(tuple(parts))


def _field(name: str, kind: str, value: Any) -> list[Filter]:
    if not isinstance(value, Mapping):
        return [_equal(name, kind, value)]
    if not value:
        raise StoreError(f"field {name!r}: give a value or an operator")
    out: list[Filter] = []
    for op, operand in value.items():
        if op not in OPERATORS:
            raise StoreError(f"field {name!r}: {op!r} is not one of {list(OPERATORS)}")
        if op == "$eq":
            out.append(_equal(name, kind, operand))
        elif op == "$ne":
            out.append(Not(_equal(name, kind, operand)))
        elif op in COMPARISONS:
            if kind not in ORDERED:
                raise StoreError(f"field {name!r}: a {kind} field takes no {op}")
            out.append(Compare(name, COMPARISONS[op], _value(name, kind, operand)))
        elif op in ("$in", "$nin"):
            values = _values(name, kind, operand, op)
            found: Filter = (
                Contains(name, values) if kind == "list" else In(name, values)
            )
            out.append(found if op == "$in" else Not(found))
        elif op == "$all":
            if kind != "list":
                raise StoreError(f"field {name!r}: $all is for a list field")
            out.append(ContainsAll(name, _values(name, kind, operand, op)))
        else:
            if not isinstance(operand, bool):
                raise StoreError(f"field {name!r}: $exists takes true or false")
            out.append(Present(name, operand))
    return out


def _equal(name: str, kind: str, value: Any) -> Filter:
    if kind == "list":
        return Contains(name, (_value(name, kind, value),))
    return Eq(name, _value(name, kind, value))


def _values(name: str, kind: str, operand: Any, op: str) -> tuple[Any, ...]:
    if not isinstance(operand, list) or not operand:
        raise StoreError(f"field {name!r}: {op} takes a non-empty list")
    return tuple(_value(name, kind, v) for v in operand)


def _value(name: str, kind: str, value: Any) -> Any:
    """One value as its field's column holds it; a list field's values are strings."""
    if kind == "date" and isinstance(value, str):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            pass
    ok = {
        "text": isinstance(value, str),
        "list": isinstance(value, str),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, int | float) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "date": False,
    }.get(kind, False)
    if not ok:
        shape = {
            "text": "a string",
            "list": "a string",
            "integer": "a whole number",
            "number": "a number",
            "boolean": "true or false",
            "date": "a date written YYYY-MM-DD",
        }.get(kind, kind)
        raise StoreError(f"field {name!r}: {value!r} is not {shape}")
    return float(value) if kind == "number" else value


RECORD_FILTER_IDS = 1000
"""The most records a filter on fields is resolved to; a filter selecting more is
applied to the rows themselves."""


def _by_record(backend: Backend, where: Filter | None) -> Filter | None:
    """A filter on fields as the records it selects: a field is the same on every
    part of a record and indexed on the records table only, so it is resolved there
    and the parts narrowed by `record_id`. A filter selecting over half the records,
    or over `RECORD_FILTER_IDS`, is applied to the rows themselves, which hold every
    field too."""
    if where is None or "records" not in backend.table_names():
        return where
    ids = backend.read("records", columns=["record_id"], where=where)
    selected = ids["record_id"].to_pylist()
    if len(selected) > RECORD_FILTER_IDS or len(selected) * 2 > backend.count(
        "records"
    ):
        return where
    return In("record_id", tuple(sorted(selected)))


def _scope(
    backend: Backend, record_id: str | None, where: Filter | None = None
) -> Filter | None:
    """One record's rows, or the rows a filter on fields selects, or both; a single
    record's are found by its `record_id` alone, so its filter needs no records."""
    if not record_id:
        where = _by_record(backend, where)
    scoped = Eq("record_id", record_id) if record_id else None
    if scoped and where:
        return And((scoped, where))
    return scoped or where


def _vector(
    backend: Backend,
    entry: dict[str, Any],
    target: str,
    query: str | bytes,
    limit: int,
    where: Filter | None,
) -> list[tuple[str, float]]:
    table = entry["targets"][target]["table"]
    vector = embed_query(entry, query)

    def fetch(depth: int) -> list[tuple[str, float]]:
        rows = backend.vector_search(
            table, vector, limit=depth, where=where
        ).to_pylist()
        return [(r["id"], 1.0 - float(r["_distance"])) for r in rows]

    return _ranked(fetch, limit)


def _fts(
    backend: Backend, source: str, query: str, limit: int, where: Filter | None
) -> list[tuple[str, float]]:
    """Full-text ranking of one table; none from a table the store was built
    without, as `contains` reads it (a store older than its part kind)."""
    if source not in backend.table_names():
        return []

    def fetch(depth: int) -> list[tuple[str, float]]:
        rows = backend.text_search(
            source, query, column="text", limit=depth, where=where
        ).to_pylist()
        return [(r["id"], float(r["_score"])) for r in rows]

    return _ranked(fetch, limit)


def _ranked(
    fetch: Callable[[int], list[tuple[str, float]]], limit: int
) -> list[tuple[str, float]]:
    """Best first, ties by id. The backend orders and cuts tied rows as it likes, so
    rows are fetched past `limit` until the tie at the cut is whole: one extra row as
    a rule, the whole tied group when many rows tie there (repeated boilerplate)."""
    depth = limit
    while True:
        rows = sorted(fetch(depth + 1), key=lambda kv: (-kv[1], kv[0]))
        if len(rows) <= depth or rows[depth][1] != rows[limit - 1][1]:
            return rows[:limit]
        depth *= 2


def _rrf(*rankings: list[tuple[str, float]]) -> list[tuple[str, float]]:
    fused: dict[str, float] = {}
    for ranking in rankings:
        for rank, (item, _) in enumerate(ranking, 1):
            fused[item] = fused.get(item, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))


def search(
    backend: Backend,
    spaces: dict[str, Any],
    query: str | bytes,
    *,
    target: str = "chunks",
    space: str | None = None,
    mode: Mode = "hybrid",
    limit: int = 10,
    record_id: str | None = None,
    expand_refs: bool = False,
    where: Filter | None = None,
) -> list[Hit]:
    """One ranking of one target. ``where`` (from :func:`parse_where`) and
    ``record_id`` narrow both rankings to the same rows before they are ranked."""
    if target not in TARGETS:
        raise StoreError(f"target {target!r} is not one of {sorted(TARGETS)}")
    if mode not in MODES:
        raise StoreError(f"mode {mode!r} is not one of {list(MODES)}")
    if limit < 1:
        raise StoreError("limit must be at least 1")
    image_target = TARGETS[target].modality == "image"
    if mode != "vector" and (image_target or isinstance(query, bytes)):
        raise StoreError(
            f"{mode} search needs text on both sides; use mode `vector` for images"
        )
    source = TARGETS[target].table
    scope = _scope(backend, record_id, where)

    chosen: str | None = None
    vector: list[tuple[str, float]] = []
    lexical: list[tuple[str, float]] = []
    if mode == "fts":
        if space is not None:
            raise StoreError("full-text search uses no space; drop `space`")
        ranking = lexical = _fts(backend, source, str(query), limit, scope)
        kind = "bm25"
    else:
        chosen = choose_space(spaces, target, space)
        entry = spaces[chosen]
        depth = limit * HYBRID_DEPTH if mode == "hybrid" else limit
        ranking = vector = _vector(backend, entry, target, query, depth, scope)
        kind = "cosine_similarity"
        if mode == "hybrid":
            lexical = _fts(backend, source, str(query), depth, scope)
            ranking = _rrf(vector, lexical)
            kind = "rrf"
    ranks = (_positions(vector), _positions(lexical))
    hits = _hits(
        backend, ranking, source, target, chosen, mode, kind, expand_refs, ranks
    )
    return hits[:limit]


def _positions(ranking: list[tuple[str, float]]) -> dict[str, int]:
    return {item: rank for rank, (item, _) in enumerate(ranking, 1)}


def _hits(
    backend: Backend,
    ranking: Sequence[tuple[str, float]],
    source: str,
    target: str,
    space: str | None,
    mode: str,
    kind: str,
    expand_refs: bool,
    ranks: tuple[dict[str, int], dict[str, int]],
) -> list[Hit]:
    if not ranking:
        return []
    ids = tuple(i for i, _ in ranking)
    rows = {r["id"]: r for r in backend.read(source, where=In("id", ids)).to_pylist()}
    record_ids = tuple(sorted({r["record_id"] for r in rows.values()}))
    records = {
        r["record_id"]: r
        for r in backend.read(
            "records",
            columns=["record_id", "title", "source_sha256", "extraction_json"],
            where=In("record_id", record_ids),
        ).to_pylist()
    }
    titles = {rid: r["title"] for rid, r in records.items()}
    cited: dict[str, list[str]] = {}
    if expand_refs and source != "chunks":
        cites = And((In("record_id", record_ids), Contains("refs", ids)))
        for chunk in backend.read(
            "chunks", columns=["id", "refs"], where=cites
        ).to_pylist():
            for ref in chunk["refs"] or []:
                cited.setdefault(ref, []).append(chunk["id"])

    hits = []
    for item, score in ranking:
        row = rows.get(item)
        if row is None:
            continue
        page = row.get("page")
        hits.append(
            Hit(
                id=item,
                target=target,
                space=space,
                mode=mode,
                score=score,
                score_kind=kind,
                record_id=row["record_id"],
                title=titles.get(row["record_id"]),
                text=row["text"],
                page_start=row.get("page_start", page),
                page_end=row.get("page_end", page),
                chapter=row.get("chapter"),
                section=tuple(row.get("section") or ()),
                media_path=row.get("media_path"),
                refs=tuple(row.get("refs") or ()) if expand_refs else (),
                referenced_by=tuple(sorted(cited.get(item, ()))),
                vector_rank=ranks[0].get(item),
                fts_rank=ranks[1].get(item),
                citation=_citation(records.get(row["record_id"]), row, source),
            )
        )
    return hits


def _citation(
    record: dict[str, Any] | None, row: dict[str, Any], source: str
) -> dict[str, Any] | None:
    """A core citation for a part of a record read from a core store; None otherwise.
    A chunk names the section it was cut from; any part names its pages."""
    if record is None:
        return None
    try:
        account = json.loads(record.get("extraction_json") or "{}")
    except ValueError:
        return None
    if not isinstance(account, dict) or account.get("format") != "contracts.core":
        return None
    first = row.get("page_start", row.get("page"))
    last = row.get("page_end", row.get("page"))
    citation: dict[str, Any] = {
        "store": account.get("store"),
        "doc_id": record["record_id"],
        "sha256": record["source_sha256"],
    }
    if source == "chunks":
        citation["section"] = row.get("chapter")
    if first is not None:
        citation["locator"] = {"pages": [first, last if last is not None else first]}
    return citation


def covering(spaces: Mapping[str, Any], target: str) -> list[str]:
    """The spaces with vectors for a target, by name."""
    return sorted(n for n, s in spaces.items() if target in (s.get("targets") or {}))
