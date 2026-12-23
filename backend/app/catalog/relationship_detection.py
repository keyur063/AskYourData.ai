"""
Name + type-based relationship detection (P2.2.1).

Deterministic, rule-based detection of candidate relationships between
catalog tables within a single workspace using column name similarity and
datatype compatibility.

Important scope & semantic boundaries:
  - Name and datatype similarity alone CANNOT prove foreign-key constraints,
    referential integrity, or cardinality (1:1 vs 1:N vs N:M). Detected rows
    are persisted as unconfirmed candidates (`confirmed = False`) with
    `detection_method = 'name_similarity'` for later value-overlap
    confirmation (P2.2.2) and user review (P2.2.3).
  - Conservative precision-first design: prefers avoiding false positives
    over aggressive fuzzy matching. Generic columns such as `id`, `name`,
    `date`, `status`, and `description` never produce standalone matches.
  - All database reads and writes use `rls_client(jwt)` so PostgreSQL RLS
    policies (`ws_isolation_catalog_tables`, `ws_isolation_catalog_columns`,
    `ws_isolation_relationships`) remain enforced end-to-end.

Matching rules & confidence calculation
---------------------------------------
Only columns that are recognizable identifier/key columns are eligible.
Non-key attribute columns (e.g. `name`, `date`, `status`, `description`,
`amount`, `region`, `category`, `product`, `order_date`) are ignored.

Column names are normalized for comparison (camelCase/PascalCase split,
lowercased, non-alphanumerics collapsed to `_`) without modifying stored
column names. Stored `source_column` and `target_column` values always
preserve the exact original `catalog_columns.name`.

Base confidence tiers (for distinct tables in the same workspace):
  1. Verbatim exact match on a meaningful identifier column
     (e.g. `Orders.customer_id` <-> `Customers.customer_id`,
     `Orders.sku` <-> `Products.sku`)                         -> 0.950
  2. Normalized exact match on a meaningful identifier column
     (case, separator, or camelCase difference, e.g.
     `Orders.CustomerID` <-> `Customers.customer_id`,
     `Orders.customer-id` <-> `Customers.Customer ID`)        -> 0.920
  3. Canonical entity + same key suffix variation
     (unambiguous abbreviation expansion such as `cust` -> `customer`
     or `dept` -> `department`, singular/plural entity normalization,
     `id_<entity>` prefix form, `fk_`/`pk_` prefix stripping, or
     synonymous suffix `num`/`no`/`number`, `uuid`/`guid`)    -> 0.860
  4. Table-qualified FK-to-PK match
     (`<entity>_<suffix>` in table A matching bare `<suffix>` in table B
     whose table/sheet entity matches `<entity>`, e.g.
     `Orders.customer_id` <-> `Customers.id`,
     `Orders.product_sku` <-> `Products.sku`).
     Suppressed when table B already has a direct matching column
     (e.g. `Customers.customer_id`).                          -> 0.850
     (0.820 when abbreviation expansion was required, e.g.
     `Employees.dept_id` <-> `Departments.id`)
  5. Same canonical entity with different compatible key suffixes
     (e.g. `Orders.customer_id` <-> `Customers.customer_key`,
     `Orders.customer_code` <-> `Customers.customer_id`).
     Suppressed when the target table already has a direct
     same-suffix match for that column.                       -> 0.780

Datatype compatibility adjustments (added to base confidence):
  - Exact compatible key type (`integer`/`integer`, `text`/`text`,
    `uuid`/`uuid`)                                            ->  0.000
  - `uuid` <-> `text` (UUIDs inferred as `text` in CSV/Excel) -> -0.030
  - `float` <-> `float` (both may be nullable int keys)       -> -0.050
  - `integer` <-> `float` (pandas upcasts nullable ints)      -> -0.080
  - All other pairs (e.g. `integer` vs `text`, `float` vs `text`,
    `boolean` vs anything, `datetime`/`date`/`duration` vs
    anything, unknown types)                                  -> REJECTED

Final confidence:
  `round(max(0.0, min(1.0, base_confidence + type_adjustment)), 3)`
  rounded to 3 decimal places to match PostgreSQL `numeric(4, 3)` and
  `check (confidence >= 0 and confidence <= 1)`.

Limitations:
  - Does not inspect row values (deferred to P2.2.2).
  - Does not match arbitrary domain synonyms beyond the small curated
    abbreviation map (e.g. `client_id` vs `customer_id` will not match).
  - Does not infer relationships from non-identifier columns (e.g. matching
    `email` or `region` columns across tables).
  - Does not infer composite multi-column keys.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Sequence

from app.core.logging import get_logger
from app.core.supabase_client import rls_client

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DETECTION_METHOD_NAME_SIMILARITY = "name_similarity"
MIN_CONFIDENCE = 0.65

# Generic non-key columns that must NEVER produce relationships.
GENERIC_NON_KEY_NAMES: frozenset[str] = frozenset({
    "name",
    "date",
    "status",
    "description",
    "desc",
    "title",
    "label",
    "type",
    "category",
    "region",
    "country",
    "state",
    "city",
    "address",
    "email",
    "phone",
    "note",
    "notes",
    "comment",
    "comments",
    "remark",
    "remarks",
    "value",
    "amount",
    "price",
    "cost",
    "total",
    "quantity",
    "qty",
    "count",
    "rate",
    "percent",
    "percentage",
    "score",
    "rank",
    "active",
    "is_active",
    "enabled",
    "flag",
    "created_at",
    "updated_at",
    "deleted_at",
    "timestamp",
    "time",
    "year",
    "month",
    "day",
    "version",
    "index",
})

# Bare generic key names: cannot match each other standalone (e.g. `A.id` <-> `B.id`
# is rejected), and can only match a qualified `<entity>_<suffix>` column when
# the bare column's table/sheet name matches `<entity>` (Rule 4).
BARE_GENERIC_KEY_NAMES: frozenset[str] = frozenset({
    "id",
    "key",
    "pk",
    "fk",
    "code",
    "num",
    "no",
    "number",
    "ref",
    "uuid",
    "guid",
})

# Recognizable key suffixes when attached to a meaningful entity prefix.
KEY_SUFFIXES: frozenset[str] = frozenset({
    "id",
    "key",
    "code",
    "num",
    "no",
    "number",
    "ref",
    "uuid",
    "guid",
    "sku",
})

# Standalone natural domain identifier names that are unambiguous keys even
# without a separate entity prefix (e.g. `sku` in two tables).
NATURAL_DOMAIN_KEYS: frozenset[str] = frozenset({
    "sku",
    "isbn",
    "upc",
    "ean",
    "vin",
    "iban",
    "asin",
})

# Technical/generic entity prefixes that do not represent a real business entity
# (e.g. `row_id` in two unrelated tables should not link them).
GENERIC_ENTITY_PREFIXES: frozenset[str] = frozenset({
    "row",
    "record",
    "temp",
    "tmp",
    "auto",
    "seq",
    "unique",
    "primary",
    "internal",
    "external",
    "sys",
    "system",
    "col",
    "column",
    "generic",
    "default",
    "test",
})

# Canonical suffix equivalences (same semantic suffix).
_CANONICAL_SUFFIX_MAP: dict[str, str] = {
    "id": "id",
    "key": "key",
    "code": "code",
    "num": "number",
    "no": "number",
    "number": "number",
    "ref": "ref",
    "uuid": "uuid",
    "guid": "uuid",
    "sku": "sku",
}

# Small, curated map of unambiguous business entity abbreviations.
_ABBREVIATION_MAP: dict[str, str] = {
    "acct": "account",
    "cat": "category",
    "cust": "customer",
    "dept": "department",
    "emp": "employee",
    "inv": "invoice",
    "loc": "location",
    "mgr": "manager",
    "ord": "order",
    "org": "organization",
    "prod": "product",
    "proj": "project",
    "supp": "supplier",
    "txn": "transaction",
    "usr": "user",
    "vend": "vendor",
}

# Irregular / tricky plural -> singular overrides.
_IRREGULAR_SINGULARS: dict[str, str] = {
    "addresses": "address",
    "batches": "batch",
    "boxes": "box",
    "branches": "branch",
    "businesses": "business",
    "categories": "category",
    "children": "child",
    "classes": "class",
    "companies": "company",
    "countries": "country",
    "currencies": "currency",
    "entities": "entity",
    "entries": "entry",
    "facilities": "facility",
    "indices": "index",
    "inventories": "inventory",
    "men": "man",
    "opportunities": "opportunity",
    "people": "person",
    "policies": "policy",
    "properties": "property",
    "statuses": "status",
    "subsidiaries": "subsidiary",
    "taxes": "tax",
    "territories": "territory",
    "women": "woman",
}

# Datatype family mapping (aligned with app.ingestion.schema_inference and SQL/DuckDB).
_TYPE_FAMILY_MAP: dict[str, str] = {
    # Integer family
    "integer": "integer",
    "int": "integer",
    "int8": "integer",
    "int16": "integer",
    "int32": "integer",
    "int64": "integer",
    "uint8": "integer",
    "uint16": "integer",
    "uint32": "integer",
    "uint64": "integer",
    "bigint": "integer",
    "smallint": "integer",
    "tinyint": "integer",
    "serial": "integer",
    "bigserial": "integer",
    # Float / decimal family
    "float": "float",
    "float16": "float",
    "float32": "float",
    "float64": "float",
    "double": "float",
    "double precision": "float",
    "real": "float",
    "numeric": "float",
    "decimal": "float",
    # Text / string family
    "text": "text",
    "string": "text",
    "str": "text",
    "varchar": "text",
    "char": "text",
    "character varying": "text",
    "object": "text",
    "category": "text",
    # UUID family
    "uuid": "uuid",
    "guid": "uuid",
}

# Compatible type-family pairs -> confidence adjustment (0.0 or small penalty).
# Booleans, datetimes, dates, durations, and unrecognized types are excluded.
_COMPATIBLE_TYPE_ADJUSTMENTS: dict[tuple[str, str], float] = {
    ("integer", "integer"): 0.0,
    ("text", "text"): 0.0,
    ("uuid", "uuid"): 0.0,
    ("uuid", "text"): -0.03,
    ("text", "uuid"): -0.03,
    ("float", "float"): -0.05,
    ("integer", "float"): -0.08,
    ("float", "integer"): -0.08,
}

# Base confidence scores by matching rule.
_SCORE_VERBATIM_EXACT = 0.95
_SCORE_NORMALIZED_EXACT = 0.92
_SCORE_CANONICAL_VARIATION = 0.86
_SCORE_TABLE_QUALIFIED_PK = 0.85
_SCORE_TABLE_QUALIFIED_PK_ABBREV = 0.82
_SCORE_COMPATIBLE_SUFFIX = 0.78


# ---------------------------------------------------------------------------
# Exceptions & data models
# ---------------------------------------------------------------------------

class RelationshipDetectionError(RuntimeError):
    """Raised when relationship detection or persistence fails."""


@dataclass(frozen=True)
class ColumnMetadata:
    """Catalog column metadata used for relationship detection."""

    name: str
    data_type: str
    nullable: bool = True


@dataclass(frozen=True)
class TableMetadata:
    """Catalog table + columns metadata scoped to a single workspace."""

    id: str
    workspace_id: str
    name: str
    columns: tuple[ColumnMetadata, ...]
    source_sheet: str | None = None


@dataclass(frozen=True)
class RelationshipCandidate:
    """A candidate relationship detected between two distinct tables."""

    workspace_id: str
    source_table_id: str
    source_column: str
    target_table_id: str
    target_column: str
    confidence: float
    detection_method: str = DETECTION_METHOD_NAME_SIMILARITY
    rule: str = ""


@dataclass(frozen=True)
class DetectionSummary:
    """Summary returned by `detect_and_persist_relationships`."""

    workspace_id: str
    detected: tuple[RelationshipCandidate, ...]
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    skipped_protected: int = 0
    skipped_unchanged: int = 0


@dataclass(frozen=True)
class _ParsedKeyColumn:
    raw_name: str
    normalized: str
    entity: str | None
    canonical_entity: str | None
    suffix: str
    canonical_suffix: str
    is_bare_generic_key: bool
    is_natural_key: bool
    used_abbreviation: bool


# ---------------------------------------------------------------------------
# Normalization & datatype compatibility helpers
# ---------------------------------------------------------------------------

def normalize_identifier(name: str) -> str:
    """Normalize a column or table identifier for comparison only.

    Splits camelCase/PascalCase boundaries, lowercases, and collapses
    non-alphanumeric characters to single underscores. Never used to mutate
    persisted column names.
    """
    s = name.strip()
    if not s:
        return ""
    # Split acronyms followed by TitleCase (e.g. "SKUCode" -> "SKU_Code")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    # Split lower/digit followed by Upper (e.g. "customerId" -> "customer_Id")
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    return s.strip("_")


def _singularize_token(token: str) -> str:
    """Conservatively singularize a single lowercase word token."""
    if not token:
        return token
    if token in _IRREGULAR_SINGULARS:
        return _IRREGULAR_SINGULARS[token]
    if len(token) <= 3:
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith(("sses", "ches", "shes", "xes", "zes")) and len(token) > 4:
        return token[:-2]
    if token.endswith(("ss", "us", "is", "os")):
        return token
    if token.endswith("s"):
        return token[:-1]
    return token


def _canonicalize_tokens(tokens: Sequence[str]) -> tuple[str, bool]:
    """Singularize and expand unambiguous abbreviations across entity tokens.

    Returns `(canonical_entity, used_abbreviation)`.
    """
    out: list[str] = []
    used_abbrev = False
    for raw_tok in tokens:
        tok = _singularize_token(raw_tok)
        if tok in _ABBREVIATION_MAP:
            out.append(_ABBREVIATION_MAP[tok])
            used_abbrev = True
        else:
            out.append(tok)
    return "_".join(out), used_abbrev


def _parse_key_column(col_name: str) -> _ParsedKeyColumn | None:
    """Parse a column name into key metadata, or return None if non-key."""
    norm = normalize_identifier(col_name)
    if not norm or norm in GENERIC_NON_KEY_NAMES:
        return None

    if norm in BARE_GENERIC_KEY_NAMES:
        return _ParsedKeyColumn(
            raw_name=col_name,
            normalized=norm,
            entity=None,
            canonical_entity=None,
            suffix=norm,
            canonical_suffix=_CANONICAL_SUFFIX_MAP.get(norm, norm),
            is_bare_generic_key=True,
            is_natural_key=False,
            used_abbreviation=False,
        )

    if norm in NATURAL_DOMAIN_KEYS:
        return _ParsedKeyColumn(
            raw_name=col_name,
            normalized=norm,
            entity=norm,
            canonical_entity=norm,
            suffix=norm,
            canonical_suffix=_CANONICAL_SUFFIX_MAP.get(norm, norm),
            is_bare_generic_key=False,
            is_natural_key=True,
            used_abbreviation=False,
        )

    tokens = [t for t in norm.split("_") if t]
    if len(tokens) < 2:
        return None

    # Handle explicit fk_/pk_ prefix (e.g. `fk_customer_id`, `fk_customer`).
    had_fk_pk_prefix = False
    if tokens[0] in ("fk", "pk") and len(tokens) >= 2:
        had_fk_pk_prefix = True
        tokens = tokens[1:]

    entity_tokens: list[str]
    suffix: str

    if len(tokens) >= 2 and tokens[-1] in KEY_SUFFIXES:
        entity_tokens = tokens[:-1]
        suffix = tokens[-1]
    elif len(tokens) >= 2 and tokens[0] == "id":
        entity_tokens = tokens[1:]
        suffix = "id"
    elif had_fk_pk_prefix and len(tokens) >= 1 and "_".join(tokens) not in GENERIC_NON_KEY_NAMES:
        entity_tokens = tokens
        suffix = "id"
    else:
        return None

    entity = "_".join(entity_tokens)
    if (
        not entity
        or entity.isdigit()
        or len(entity) < 2
        or entity in GENERIC_ENTITY_PREFIXES
        or entity in GENERIC_NON_KEY_NAMES
        or entity in BARE_GENERIC_KEY_NAMES
    ):
        return None

    canonical_entity, used_abbrev = _canonicalize_tokens(entity_tokens)
    if not canonical_entity or canonical_entity in GENERIC_ENTITY_PREFIXES:
        return None

    return _ParsedKeyColumn(
        raw_name=col_name,
        normalized=norm,
        entity=entity,
        canonical_entity=canonical_entity,
        suffix=suffix,
        canonical_suffix=_CANONICAL_SUFFIX_MAP.get(suffix, suffix),
        is_bare_generic_key=False,
        is_natural_key=False,
        used_abbreviation=used_abbrev,
    )


def _table_entity_names(table: TableMetadata) -> frozenset[str]:
    """Return canonical entity names representing a table.

    Uses `source_sheet` (when present for Excel sheets) and the full logical
    `table.name`. Avoids splitting arbitrary multi-word table names like
    `order_items` into partial tokens so `item_id` does not falsely match
    `order_items.id`.
    """
    candidates: set[str] = set()
    for raw_label in (table.source_sheet, table.name):
        if not raw_label:
            continue
        norm = normalize_identifier(raw_label)
        if not norm:
            continue
        tokens = [t for t in norm.split("_") if t]
        if not tokens:
            continue
        canonical, _ = _canonicalize_tokens(tokens)
        if canonical and canonical not in GENERIC_ENTITY_PREFIXES:
            candidates.add(canonical)
    return frozenset(candidates)


def normalize_type_family(data_type: str | None) -> str | None:
    """Map a catalog `data_type` string to a joinable type family or None."""
    if not data_type:
        return None
    cleaned = data_type.strip().lower()
    # Strip parameterized SQL lengths such as "varchar(255)" or "numeric(10,2)".
    cleaned = re.sub(r"\(.*\)$", "", cleaned).strip()
    return _TYPE_FAMILY_MAP.get(cleaned)


def type_compatibility_adjustment(type_a: str | None, type_b: str | None) -> float | None:
    """Return confidence adjustment if types are compatible, else None.

    Returns `None` when either datatype is non-joinable (e.g. boolean,
    datetime, duration, unknown) or when the two type families are
    incompatible (e.g. integer vs text).
    """
    fam_a = normalize_type_family(type_a)
    fam_b = normalize_type_family(type_b)
    if fam_a is None or fam_b is None:
        return None
    return _COMPATIBLE_TYPE_ADJUSTMENTS.get((fam_a, fam_b))


def are_types_compatible(type_a: str | None, type_b: str | None) -> bool:
    """Return True iff two catalog datatypes are compatible for key matching."""
    return type_compatibility_adjustment(type_a, type_b) is not None


# ---------------------------------------------------------------------------
# Pure relationship detection
# ---------------------------------------------------------------------------

def _clamp_confidence(score: float) -> float:
    return round(max(0.0, min(1.0, score)), 3)


def _table_has_direct_key(
    parsed_cols: Sequence[tuple[ColumnMetadata, _ParsedKeyColumn]],
    canonical_entity: str,
    canonical_suffix: str,
) -> bool:
    """Check whether a table already contains a direct key for (entity, suffix)."""
    for _, parsed in parsed_cols:
        if (
            not parsed.is_bare_generic_key
            and parsed.canonical_entity == canonical_entity
            and parsed.canonical_suffix == canonical_suffix
        ):
            return True
    return False


def _score_column_pair(
    table_a: TableMetadata,
    col_a: ColumnMetadata,
    parsed_a: _ParsedKeyColumn,
    entities_a: frozenset[str],
    parsed_cols_a: Sequence[tuple[ColumnMetadata, _ParsedKeyColumn]],
    table_b: TableMetadata,
    col_b: ColumnMetadata,
    parsed_b: _ParsedKeyColumn,
    entities_b: frozenset[str],
    parsed_cols_b: Sequence[tuple[ColumnMetadata, _ParsedKeyColumn]],
) -> tuple[float, str] | None:
    """Score a single cross-table column pair, or return None if no match."""
    # Guard: bare generic keys (e.g. `A.id` <-> `B.id`) never match each other.
    if parsed_a.is_bare_generic_key and parsed_b.is_bare_generic_key:
        return None

    type_adj = type_compatibility_adjustment(col_a.data_type, col_b.data_type)
    if type_adj is None:
        return None

    base_score: float | None = None
    rule: str = ""

    # Rules 1-3 & 5: neither column is a bare generic key.
    if not parsed_a.is_bare_generic_key and not parsed_b.is_bare_generic_key:
        if parsed_a.raw_name == parsed_b.raw_name:
            base_score = _SCORE_VERBATIM_EXACT
            rule = "verbatim_exact_key"
        elif parsed_a.normalized == parsed_b.normalized:
            base_score = _SCORE_NORMALIZED_EXACT
            rule = "normalized_exact_key"
        elif (
            parsed_a.canonical_entity == parsed_b.canonical_entity
            and parsed_a.canonical_suffix == parsed_b.canonical_suffix
        ):
            base_score = _SCORE_CANONICAL_VARIATION
            rule = "canonical_key_variation"
        elif (
            parsed_a.is_natural_key
            and not parsed_b.is_natural_key
            and parsed_b.canonical_suffix == parsed_a.canonical_suffix
            and parsed_b.canonical_entity in entities_a
            and not _table_has_direct_key(
                parsed_cols_a, parsed_b.canonical_entity, parsed_b.canonical_suffix
            )
        ):
            # e.g. `Products.sku` <-> `Orders.product_sku`
            base_score = (
                _SCORE_TABLE_QUALIFIED_PK_ABBREV
                if parsed_b.used_abbreviation
                else _SCORE_TABLE_QUALIFIED_PK
            )
            rule = "table_qualified_natural_key"
        elif (
            parsed_b.is_natural_key
            and not parsed_a.is_natural_key
            and parsed_a.canonical_suffix == parsed_b.canonical_suffix
            and parsed_a.canonical_entity in entities_b
            and not _table_has_direct_key(
                parsed_cols_b, parsed_a.canonical_entity, parsed_a.canonical_suffix
            )
        ):
            # e.g. `Orders.product_sku` <-> `Products.sku`
            base_score = (
                _SCORE_TABLE_QUALIFIED_PK_ABBREV
                if parsed_a.used_abbreviation
                else _SCORE_TABLE_QUALIFIED_PK
            )
            rule = "table_qualified_natural_key"
        elif (
            parsed_a.canonical_entity == parsed_b.canonical_entity
            and parsed_a.canonical_suffix != parsed_b.canonical_suffix
            and not _table_has_direct_key(
                parsed_cols_b, parsed_a.canonical_entity, parsed_a.canonical_suffix
            )
            and not _table_has_direct_key(
                parsed_cols_a, parsed_b.canonical_entity, parsed_b.canonical_suffix
            )
        ):
            # e.g. `Orders.customer_id` <-> `Customers.customer_key`
            base_score = _SCORE_COMPATIBLE_SUFFIX
            rule = "compatible_key_suffix"

    # Rule 4: one side is a qualified key (`customer_id`), other is bare key (`Customers.id`).
    elif not parsed_a.is_bare_generic_key and parsed_b.is_bare_generic_key:
        if (
            parsed_a.canonical_entity is not None
            and parsed_a.canonical_entity in entities_b
            and parsed_a.canonical_suffix == parsed_b.canonical_suffix
            and not _table_has_direct_key(
                parsed_cols_b, parsed_a.canonical_entity, parsed_a.canonical_suffix
            )
        ):
            base_score = (
                _SCORE_TABLE_QUALIFIED_PK_ABBREV
                if parsed_a.used_abbreviation
                else _SCORE_TABLE_QUALIFIED_PK
            )
            rule = "table_qualified_pk"
    elif parsed_a.is_bare_generic_key and not parsed_b.is_bare_generic_key:
        if (
            parsed_b.canonical_entity is not None
            and parsed_b.canonical_entity in entities_a
            and parsed_b.canonical_suffix == parsed_a.canonical_suffix
            and not _table_has_direct_key(
                parsed_cols_a, parsed_b.canonical_entity, parsed_b.canonical_suffix
            )
        ):
            base_score = (
                _SCORE_TABLE_QUALIFIED_PK_ABBREV
                if parsed_b.used_abbreviation
                else _SCORE_TABLE_QUALIFIED_PK
            )
            rule = "table_qualified_pk"

    if base_score is None:
        return None

    confidence = _clamp_confidence(base_score + type_adj)
    if confidence < MIN_CONFIDENCE:
        return None
    return confidence, rule


def _canonical_direction(
    table_a: TableMetadata,
    col_a: ColumnMetadata,
    parsed_a: _ParsedKeyColumn,
    entities_a: frozenset[str],
    table_b: TableMetadata,
    col_b: ColumnMetadata,
    parsed_b: _ParsedKeyColumn,
    entities_b: frozenset[str],
) -> tuple[str, str, str, str]:
    """Deterministically choose `(source_table_id, source_col, target_table_id, target_col)`.

    When one side's table entity matches the shared key entity and the other
    does not (e.g. `Orders.customer_id` -> `Customers.customer_id` or
    `Orders.customer_id` -> `Customers.id`), place the referencing table as
    `source` and the entity-named table as `target`. Otherwise tie-break
    lexicographically by `(table_id, column_name)` so direction is invariant to
    input ordering and mirrors can never be generated.
    """
    if parsed_a.is_bare_generic_key and not parsed_b.is_bare_generic_key:
        return (table_b.id, col_b.name, table_a.id, col_a.name)
    if parsed_b.is_bare_generic_key and not parsed_a.is_bare_generic_key:
        return (table_a.id, col_a.name, table_b.id, col_b.name)

    if parsed_a.is_natural_key and not parsed_b.is_natural_key:
        return (table_b.id, col_b.name, table_a.id, col_a.name)
    if parsed_b.is_natural_key and not parsed_a.is_natural_key:
        return (table_a.id, col_a.name, table_b.id, col_b.name)

    shared_entity = parsed_a.canonical_entity or parsed_b.canonical_entity
    a_is_entity_table = shared_entity is not None and shared_entity in entities_a
    b_is_entity_table = shared_entity is not None and shared_entity in entities_b

    if b_is_entity_table and not a_is_entity_table:
        return (table_a.id, col_a.name, table_b.id, col_b.name)
    if a_is_entity_table and not b_is_entity_table:
        return (table_b.id, col_b.name, table_a.id, col_a.name)

    if (table_a.id, col_a.name) <= (table_b.id, col_b.name):
        return (table_a.id, col_a.name, table_b.id, col_b.name)
    return (table_b.id, col_b.name, table_a.id, col_a.name)


def _unordered_pair_key(
    source_table_id: str,
    source_column: str,
    target_table_id: str,
    target_column: str,
) -> frozenset[tuple[str, str]]:
    """Order-independent endpoint key to detect both duplicates and mirrors."""
    return frozenset({
        (str(source_table_id), source_column),
        (str(target_table_id), target_column),
    })


def detect_relationships(
    tables: Sequence[TableMetadata],
    *,
    workspace_id: str | None = None,
    new_table_ids: Iterable[str] | None = None,
) -> list[RelationshipCandidate]:
    """Detect candidate relationships across tables using name + type rules.

    Pure, deterministic function — performs no I/O.

    Args:
        tables: Catalog tables with their columns.
        workspace_id: When provided, only tables belonging to this workspace
            are considered. Tables from different workspaces are never
            compared even when `workspace_id` is None.
        new_table_ids: Optional set/iterable of newly ingested table IDs.
            When provided, only table pairs where at least one table is in
            `new_table_ids` are evaluated (avoiding redundant re-scans of
            unchanged existing pairs).

    Returns:
        Deterministically sorted list of unique, non-mirrored
        `RelationshipCandidate` instances.
    """
    # Deduplicate tables by id and apply optional workspace filter.
    unique_tables_by_id: dict[str, TableMetadata] = {}
    for tbl in tables:
        if workspace_id is not None and str(tbl.workspace_id) != str(workspace_id):
            continue
        unique_tables_by_id.setdefault(str(tbl.id), tbl)

    sorted_tables = sorted(unique_tables_by_id.values(), key=lambda t: str(t.id))
    if len(sorted_tables) < 2:
        return []

    target_ids: frozenset[str] | None = (
        frozenset(str(tid) for tid in new_table_ids)
        if new_table_ids is not None
        else None
    )

    # Pre-parse eligible key columns and table entities once per table.
    parsed_by_table: dict[str, list[tuple[ColumnMetadata, _ParsedKeyColumn]]] = {}
    entities_by_table: dict[str, frozenset[str]] = {}
    for tbl in sorted_tables:
        parsed_cols: list[tuple[ColumnMetadata, _ParsedKeyColumn]] = []
        for col in sorted(tbl.columns, key=lambda c: c.name):
            parsed = _parse_key_column(col.name)
            if parsed is not None:
                parsed_cols.append((col, parsed))
        parsed_by_table[tbl.id] = parsed_cols
        entities_by_table[tbl.id] = _table_entity_names(tbl)

    candidates: list[RelationshipCandidate] = []
    seen_pairs: set[frozenset[tuple[str, str]]] = set()

    for i in range(len(sorted_tables)):
        table_a = sorted_tables[i]
        parsed_a_list = parsed_by_table[table_a.id]
        if not parsed_a_list:
            continue
        entities_a = entities_by_table[table_a.id]

        for j in range(i + 1, len(sorted_tables)):
            table_b = sorted_tables[j]

            # Defense-in-depth: never compare across workspaces or self-tables.
            if str(table_a.workspace_id) != str(table_b.workspace_id):
                continue
            if str(table_a.id) == str(table_b.id):
                continue

            if target_ids is not None:
                if str(table_a.id) not in target_ids and str(table_b.id) not in target_ids:
                    continue

            parsed_b_list = parsed_by_table[table_b.id]
            if not parsed_b_list:
                continue
            entities_b = entities_by_table[table_b.id]

            for col_a, parsed_a in parsed_a_list:
                for col_b, parsed_b in parsed_b_list:
                    scored = _score_column_pair(
                        table_a, col_a, parsed_a, entities_a, parsed_a_list,
                        table_b, col_b, parsed_b, entities_b, parsed_b_list,
                    )
                    if scored is None:
                        continue

                    confidence, rule = scored
                    src_tid, src_col, tgt_tid, tgt_col = _canonical_direction(
                        table_a, col_a, parsed_a, entities_a,
                        table_b, col_b, parsed_b, entities_b,
                    )
                    pair_key = _unordered_pair_key(src_tid, src_col, tgt_tid, tgt_col)
                    if pair_key in seen_pairs:
                        continue
                    seen_pairs.add(pair_key)

                    candidates.append(
                        RelationshipCandidate(
                            workspace_id=str(table_a.workspace_id),
                            source_table_id=str(src_tid),
                            source_column=src_col,
                            target_table_id=str(tgt_tid),
                            target_column=tgt_col,
                            confidence=confidence,
                            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
                            rule=rule,
                        )
                    )

    candidates.sort(
        key=lambda c: (
            -c.confidence,
            c.source_table_id,
            c.source_column,
            c.target_table_id,
            c.target_column,
        )
    )
    return candidates


# ---------------------------------------------------------------------------
# Authenticated Supabase catalog loading & relationship persistence (RLS)
# ---------------------------------------------------------------------------

def load_workspace_catalog(workspace_id: str, jwt: str) -> list[TableMetadata]:
    """Load all catalog tables and columns for a workspace via `rls_client`.

    Preserves PostgreSQL RLS isolation and enforces workspace_id matching in
    application code as defense-in-depth.

    Raises:
        RelationshipDetectionError: on any database read failure.
    """
    ws_id = str(workspace_id)
    try:
        client = rls_client(jwt)
        tables_resp = (
            client
            .table("catalog_tables")
            .select("id, workspace_id, file_id, name, source_sheet")
            .eq("workspace_id", ws_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to load catalog_tables for ws=%s: %s", ws_id, exc)
        raise RelationshipDetectionError(
            f"Failed to load catalog tables for workspace {ws_id}: {exc}"
        ) from exc

    table_rows = [
        row for row in (tables_resp.data or [])
        if str(row.get("workspace_id")) == ws_id
    ]
    if len(table_rows) < 2:
        return [
            TableMetadata(
                id=str(row["id"]),
                workspace_id=ws_id,
                name=str(row["name"]),
                columns=(),
                source_sheet=row.get("source_sheet"),
            )
            for row in table_rows
        ]

    try:
        cols_resp = (
            client
            .table("catalog_columns")
            .select("id, workspace_id, table_id, name, data_type, nullable")
            .eq("workspace_id", ws_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to load catalog_columns for ws=%s: %s", ws_id, exc)
        raise RelationshipDetectionError(
            f"Failed to load catalog columns for workspace {ws_id}: {exc}"
        ) from exc

    cols_by_table: dict[str, list[ColumnMetadata]] = {}
    for col in cols_resp.data or []:
        if str(col.get("workspace_id")) != ws_id:
            continue
        tid = str(col["table_id"])
        cols_by_table.setdefault(tid, []).append(
            ColumnMetadata(
                name=str(col["name"]),
                data_type=str(col["data_type"]),
                nullable=bool(col.get("nullable", True)),
            )
        )

    return [
        TableMetadata(
            id=str(row["id"]),
            workspace_id=ws_id,
            name=str(row["name"]),
            columns=tuple(cols_by_table.get(str(row["id"]), [])),
            source_sheet=row.get("source_sheet"),
        )
        for row in table_rows
    ]


def persist_relationships(
    workspace_id: str,
    candidates: Sequence[RelationshipCandidate],
    jwt: str,
    *,
    authorized_table_ids: frozenset[str] | None = None,
) -> DetectionSummary:
    """Idempotently persist candidate relationships via `rls_client`.

    Guarantees:
      - All queries/writes run under `rls_client(jwt)` (never service-role).
      - Both `source_table_id` and `target_table_id` must belong to
        `workspace_id` and be distinct (no self-table or cross-workspace rows).
      - Duplicate and mirrored pairs are prevented via unordered endpoint keys.
      - Existing rows with `confirmed = True` or a different
        `detection_method` (e.g. `'manual'` or `'value_overlap'`) are never
        overwritten or mirrored.
      - Repeated detection with unchanged confidence performs zero writes.

    Raises:
        RelationshipDetectionError: on validation or database persistence error.
    """
    ws_id = str(workspace_id)
    if not candidates:
        return DetectionSummary(workspace_id=ws_id, detected=())

    # Validate every candidate before touching the database.
    for cand in candidates:
        if str(cand.workspace_id) != ws_id:
            raise RelationshipDetectionError(
                f"Candidate workspace mismatch: expected {ws_id}, got {cand.workspace_id}"
            )
        if str(cand.source_table_id) == str(cand.target_table_id):
            raise RelationshipDetectionError(
                f"Self-table relationship rejected for table {cand.source_table_id}"
            )
        if authorized_table_ids is not None:
            if (
                str(cand.source_table_id) not in authorized_table_ids
                or str(cand.target_table_id) not in authorized_table_ids
            ):
                raise RelationshipDetectionError(
                    "Refusing to persist relationship referencing a table outside "
                    f"workspace {ws_id}."
                )
        if not (0.0 <= cand.confidence <= 1.0):
            raise RelationshipDetectionError(
                f"Confidence out of [0, 1] bounds: {cand.confidence}"
            )

    try:
        client = rls_client(jwt)
        existing_resp = (
            client
            .table("relationships")
            .select(
                "id, workspace_id, source_table_id, source_column, "
                "target_table_id, target_column, confidence, detection_method, confirmed"
            )
            .eq("workspace_id", ws_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to read existing relationships for ws=%s: %s", ws_id, exc)
        raise RelationshipDetectionError(
            f"Failed to read existing relationships for workspace {ws_id}: {exc}"
        ) from exc

    existing_by_pair: dict[frozenset[tuple[str, str]], dict] = {}
    for row in existing_resp.data or []:
        if str(row.get("workspace_id")) != ws_id:
            continue
        key = _unordered_pair_key(
            str(row["source_table_id"]),
            str(row["source_column"]),
            str(row["target_table_id"]),
            str(row["target_column"]),
        )
        existing_by_pair[key] = row

    rows_to_insert: list[dict] = []
    rows_to_update: list[tuple[str, float]] = []
    seen_in_batch: set[frozenset[tuple[str, str]]] = set()
    skipped_protected = 0
    skipped_unchanged = 0

    for cand in candidates:
        pair_key = _unordered_pair_key(
            cand.source_table_id,
            cand.source_column,
            cand.target_table_id,
            cand.target_column,
        )
        if pair_key in seen_in_batch:
            skipped_unchanged += 1
            continue
        seen_in_batch.add(pair_key)

        existing = existing_by_pair.get(pair_key)
        if existing is not None:
            is_confirmed = bool(existing.get("confirmed", False))
            method = str(existing.get("detection_method", ""))
            if is_confirmed or method != DETECTION_METHOD_NAME_SIMILARITY:
                skipped_protected += 1
                continue

            existing_conf = float(existing.get("confidence", -1.0))
            if abs(existing_conf - cand.confidence) < 1e-6:
                skipped_unchanged += 1
                continue

            rows_to_update.append((str(existing["id"]), cand.confidence))
            continue

        rows_to_insert.append({
            "workspace_id": ws_id,
            "source_table_id": str(cand.source_table_id),
            "source_column": cand.source_column,
            "target_table_id": str(cand.target_table_id),
            "target_column": cand.target_column,
            "confidence": cand.confidence,
            "detection_method": DETECTION_METHOD_NAME_SIMILARITY,
            "confirmed": False,
        })

    if rows_to_insert:
        try:
            client.table("relationships").insert(rows_to_insert).execute()
            logger.info(
                "Inserted %d name_similarity relationship(s) for ws=%s",
                len(rows_to_insert), ws_id,
            )
        except Exception as exc:
            logger.error(
                "Failed to insert %d relationship(s) for ws=%s: %s",
                len(rows_to_insert), ws_id, exc,
            )
            raise RelationshipDetectionError(
                f"Failed to persist detected relationships for workspace {ws_id}: {exc}"
            ) from exc

    for rel_id, new_confidence in rows_to_update:
        try:
            (
                client
                .table("relationships")
                .update({"confidence": new_confidence})
                .eq("id", rel_id)
                .eq("workspace_id", ws_id)
                .execute()
            )
        except Exception as exc:
            logger.error(
                "Failed to update relationship id=%s ws=%s: %s",
                rel_id, ws_id, exc,
            )
            raise RelationshipDetectionError(
                f"Failed to update relationship {rel_id} for workspace {ws_id}: {exc}"
            ) from exc

    if rows_to_update:
        logger.info(
            "Updated %d name_similarity relationship(s) for ws=%s",
            len(rows_to_update), ws_id,
        )

    return DetectionSummary(
        workspace_id=ws_id,
        detected=tuple(candidates),
        inserted=len(rows_to_insert),
        updated=len(rows_to_update),
        skipped=skipped_protected + skipped_unchanged,
        skipped_protected=skipped_protected,
        skipped_unchanged=skipped_unchanged,
    )


def detect_and_persist_relationships(
    workspace_id: str,
    jwt: str,
    *,
    new_table_ids: Iterable[str] | None = None,
) -> DetectionSummary:
    """End-to-end workspace relationship detection and persistence (RLS-enforced).

    Loads catalog tables/columns for `workspace_id` using `rls_client(jwt)`,
    runs deterministic name+type detection, and idempotently persists candidate
    relationships into the `relationships` table.

    Never swallows errors: any catalog read or persistence error raises
    `RelationshipDetectionError`.
    """
    ws_id = str(workspace_id)
    tables = load_workspace_catalog(ws_id, jwt)
    if len(tables) < 2:
        logger.info(
            "Workspace ws=%s has %d catalog table(s); skipping relationship detection.",
            ws_id, len(tables),
        )
        return DetectionSummary(workspace_id=ws_id, detected=())

    authorized_ids = frozenset(t.id for t in tables)
    candidates = detect_relationships(
        tables,
        workspace_id=ws_id,
        new_table_ids=new_table_ids,
    )
    return persist_relationships(
        ws_id,
        candidates,
        jwt,
        authorized_table_ids=authorized_ids,
    )
