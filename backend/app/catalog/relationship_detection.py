"""
Deterministic relationship detection (P2.2.1 name + type, P2.2.2 value overlap).

Rule-based detection of candidate relationships between catalog tables within
a single workspace using column name similarity, datatype compatibility, and
value-overlap confirmation/refutation (strict Option B backlog scope).

Important scope & semantic boundaries:
  - Name/type similarity and value overlap are heuristic signals; they CANNOT
    prove foreign-key constraints, referential integrity, uniqueness,
    cardinality (1:1 vs 1:N vs N:M), or join execution safety.
  - `detect_relationships` remains a pure metadata-only detector (`confirmed = False`,
    `detection_method = 'name_similarity'`).
  - `detect_and_persist_relationships` evaluates ONLY candidates emitted by
    `detect_relationships` against actual column values (no independent
    cross-name discovery), boosting high-overlap candidates, down-weighting or
    excluding low/near-zero overlap candidates when reliable complete target
    evidence is available, and preserving `name_similarity` whenever value
    evidence is inconclusive or leaves confidence unchanged.
  - Conservative precision-first design: generic columns such as `id`, `name`,
    `date`, `status`, and `description` never produce standalone matches.
  - All database reads run under `rls_client(jwt)` so PostgreSQL RLS policies
    (`ws_isolation_files`, `ws_isolation_catalog_tables`,
    `ws_isolation_catalog_columns`, `ws_isolation_relationships`) enforce
    workspace isolation on read paths. After explicit RLS-backed workspace
    and catalog table authorization, validated relationship writes run via
    `service_client()` (SH-4 removes direct authenticated writes on
    backend-managed metadata tables).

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
import io
import re
from typing import Iterable, Mapping, Sequence
import zipfile

import openpyxl
import pandas as pd

from app.catalog.value_overlap import (
    ColumnValueProfile,
    DETECTION_METHOD_NAME_SIMILARITY,
    DETECTION_METHOD_VALUE_OVERLAP,
    EvaluationStatus,
    MAX_COMPLETE_COLUMN_ROWS,
    MAX_DISTINCT_VALUES_COMPLETE,
    MAX_SOURCE_SAMPLE_ROWS,
    MIN_CONFIDENCE,
    NormalizationMode,
    evaluate_candidate_profiles,
    profile_series,
    select_normalization_mode,
    series_has_native_uuid_objects,
)
from app.core.config import settings
from app.core.logging import get_logger
from app.core.supabase_client import rls_client, service_client
from app.ingestion.excel_parser import _sheet_to_dataframe
from app.ingestion.excel_safety import (
    ExcelLimits,
    ExcelValidationError,
    open_validated_workbook,
    validate_excel_bytes,
)
from app.ingestion.parser import (
    CSVValidationError,
    decode_csv_bytes,
    validate_csv_header_columns,
)
from app.ingestion.storage import (
    StoragePathValidationError,
    fetch_file,
    validate_canonical_uuid,
    validate_workspace_storage_path,
)

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Workload & historical file loading bounds for P2.2.2 value-overlap checks.
# Note on memory bounds:
#   - Pre-download/pre-parse bounds (`MAX_HISTORICAL_FILES_PER_RUN`,
#     `settings.max_file_size_mb`, `MAX_TOTAL_HISTORICAL_BYTES`) cap raw file
#     I/O and compressed file size before parsing.
#   - For historical CSVs, `usecols` + `nrows = MAX_COMPLETE_COLUMN_ROWS + 1`
#     also bounds parsed DataFrame allocation.
#   - For historical `.xlsx` files, a lightweight `zipfile` central-directory
#     preflight enforces `MAX_EXCEL_UNCOMPRESSED_BYTES` (50 MB) and
#     `MAX_EXCEL_ZIP_ENTRIES` (500) BEFORE `openpyxl.load_workbook`, plus
#     `MAX_EXCEL_WORKSHEET_CELLS` prior to DataFrame row materialization.
#     Within those caps, `openpyxl`'s Python object model still expands XML in
#     memory until `wb.close()`; post-parse row sampling does NOT bound XML
#     loading memory.
MAX_CANDIDATES_EVALUATED = 200
MAX_HISTORICAL_FILES_PER_RUN = 20
MAX_TOTAL_HISTORICAL_BYTES = 25 * 1024 * 1024  # 25 MB cumulative raw bytes
MAX_EXCEL_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB cumulative ZIP XML cap
MAX_EXCEL_ZIP_ENTRIES = 500
MAX_EXCEL_WORKSHEET_CELLS = 2_000_000

_AUTOMATED_DETECTION_METHODS: tuple[str, str] = (
    DETECTION_METHOD_NAME_SIMILARITY,
    DETECTION_METHOD_VALUE_OVERLAP,
)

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
    file_id: str | None = None
    row_count: int | None = None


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
    deleted: int = 0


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
# Pure value-overlap refinement of P2.2.1 candidates (P2.2.2 — Option B)
# ---------------------------------------------------------------------------

def _semantic_referenced_side(
    cand: RelationshipCandidate,
    source_table: TableMetadata,
    target_table: TableMetadata,
) -> str | None:
    """Identify whether schema/entity naming designates `'target'` or `'source'` as PK.

    Returns `None` when naming does not establish FK/PK roles (e.g., peer
    tables `Invoices.customer_id <-> Orders.customer_id` whose canonical
    direction came only from lexicographical table-ID tie-breaking).
    """
    parsed_src = _parse_key_column(cand.source_column)
    parsed_tgt = _parse_key_column(cand.target_column)
    if parsed_src is None or parsed_tgt is None:
        return None

    if parsed_tgt.is_bare_generic_key and not parsed_src.is_bare_generic_key:
        return "target"
    if parsed_src.is_bare_generic_key and not parsed_tgt.is_bare_generic_key:
        return "source"

    if parsed_tgt.is_natural_key and not parsed_src.is_natural_key:
        return "target"
    if parsed_src.is_natural_key and not parsed_tgt.is_natural_key:
        return "source"

    shared_entity = parsed_src.canonical_entity or parsed_tgt.canonical_entity
    if shared_entity is None:
        return None

    src_entities = _table_entity_names(source_table)
    tgt_entities = _table_entity_names(target_table)
    src_is_entity = shared_entity in src_entities
    tgt_is_entity = shared_entity in tgt_entities

    if tgt_is_entity and not src_is_entity:
        return "target"
    if src_is_entity and not tgt_is_entity:
        return "source"
    return None


def refine_candidates_with_value_overlap(
    tables: Sequence[TableMetadata],
    candidates: Sequence[RelationshipCandidate],
    table_dataframes: Mapping[str, pd.DataFrame],
    *,
    known_truncated_tables: frozenset[str] = frozenset(),
    max_candidates_evaluated: int = MAX_CANDIDATES_EVALUATED,
    max_complete_rows: int = MAX_COMPLETE_COLUMN_ROWS,
    max_distinct_complete: int = MAX_DISTINCT_VALUES_COMPLETE,
    max_source_sample_rows: int = MAX_SOURCE_SAMPLE_ROWS,
) -> tuple[list[RelationshipCandidate], frozenset[frozenset[tuple[str, str]]]]:
    """Refine P2.2.1 candidates using actual column values (pure, no I/O).

    Evaluates ONLY candidates already emitted by `detect_relationships`.
    Never discovers cross-name candidates outside `candidates`.

    Returns:
        `(refined_candidates, refuted_pair_keys)` where `refuted_pair_keys`
        contains unordered endpoint keys ONLY for candidates explicitly
        refuted by reliable value evidence (never for missing DataFrames,
        resource caps, or inconclusive samples).
    """
    if not candidates:
        return [], frozenset()

    tables_by_id: dict[str, TableMetadata] = {str(t.id): t for t in tables}
    cols_by_table_and_name: dict[tuple[str, str], ColumnMetadata] = {}
    for tbl in tables:
        tid = str(tbl.id)
        for col in tbl.columns:
            cols_by_table_and_name[(tid, col.name)] = col

    profile_cache: dict[tuple[str, str, NormalizationMode], ColumnValueProfile] = {}

    def _get_profile(
        tid: str,
        col_name: str,
        mode: NormalizationMode,
    ) -> ColumnValueProfile | None:
        cache_key = (tid, col_name, mode)
        cached = profile_cache.get(cache_key)
        if cached is not None:
            return cached
        df = table_dataframes.get(tid)
        if df is None or col_name not in df.columns:
            return None
        series = df[col_name]
        # Defensive check against duplicate column headers returning a DataFrame.
        if not isinstance(series, pd.Series):
            return None
        prof = profile_series(
            series,
            mode,
            known_row_overflow=(tid in known_truncated_tables),
            max_complete_rows=max_complete_rows,
            max_distinct_complete=max_distinct_complete,
            max_source_sample_rows=max_source_sample_rows,
        )
        profile_cache[cache_key] = prof
        return prof

    refined: list[RelationshipCandidate] = []
    refuted_pairs: set[frozenset[tuple[str, str]]] = set()

    for idx, cand in enumerate(candidates):
        if idx >= max_candidates_evaluated:
            # Workload limit reached -> inconclusive; preserve original candidate.
            refined.append(cand)
            continue

        src_tid = str(cand.source_table_id)
        tgt_tid = str(cand.target_table_id)
        src_tbl = tables_by_id.get(src_tid)
        tgt_tbl = tables_by_id.get(tgt_tid)
        src_col_meta = cols_by_table_and_name.get((src_tid, cand.source_column))
        tgt_col_meta = cols_by_table_and_name.get((tgt_tid, cand.target_column))

        if (
            src_tbl is None
            or tgt_tbl is None
            or src_col_meta is None
            or tgt_col_meta is None
        ):
            refined.append(cand)
            continue

        src_df = table_dataframes.get(src_tid)
        tgt_df = table_dataframes.get(tgt_tid)
        if (
            src_df is None
            or tgt_df is None
            or cand.source_column not in src_df.columns
            or cand.target_column not in tgt_df.columns
        ):
            refined.append(cand)
            continue

        src_series = src_df[cand.source_column]
        tgt_series = tgt_df[cand.target_column]
        if not isinstance(src_series, pd.Series) or not isinstance(tgt_series, pd.Series):
            refined.append(cand)
            continue

        fam_src = normalize_type_family(src_col_meta.data_type)
        fam_tgt = normalize_type_family(tgt_col_meta.data_type)
        has_native_uuid = (
            ("uuid" in (fam_src, fam_tgt))
            and (
                series_has_native_uuid_objects(src_series)
                or series_has_native_uuid_objects(tgt_series)
            )
        )
        mode = select_normalization_mode(
            fam_src,
            fam_tgt,
            has_native_uuid=has_native_uuid,
        )
        if mode is None:
            refined.append(cand)
            continue

        profile_src = _get_profile(src_tid, cand.source_column, mode)
        profile_tgt = _get_profile(tgt_tid, cand.target_column, mode)
        if profile_src is None or profile_tgt is None:
            refined.append(cand)
            continue

        semantic_side = _semantic_referenced_side(cand, src_tbl, tgt_tbl)
        evaluation = evaluate_candidate_profiles(
            cand.confidence,
            profile_src,
            profile_tgt,
            semantic_referenced_side=semantic_side,
        )

        if evaluation.status is EvaluationStatus.REFUTED:
            refuted_pairs.add(
                _unordered_pair_key(
                    cand.source_table_id,
                    cand.source_column,
                    cand.target_table_id,
                    cand.target_column,
                )
            )
            continue

        if (
            evaluation.status
            in (EvaluationStatus.CONFIRMED_BOOSTED, EvaluationStatus.DOWNWEIGHTED_KEPT)
            and evaluation.confidence is not None
            and evaluation.detection_method is not None
        ):
            refined.append(
                RelationshipCandidate(
                    workspace_id=cand.workspace_id,
                    source_table_id=cand.source_table_id,
                    source_column=cand.source_column,
                    target_table_id=cand.target_table_id,
                    target_column=cand.target_column,
                    confidence=evaluation.confidence,
                    detection_method=evaluation.detection_method,
                    rule=cand.rule,
                )
            )
            continue

        # CONFIRMED_UNCHANGED or INCONCLUSIVE -> preserve original confidence & method.
        refined.append(cand)

    refined.sort(
        key=lambda c: (
            -c.confidence,
            c.source_table_id,
            c.source_column,
            c.target_table_id,
            c.target_column,
        )
    )
    return refined, frozenset(refuted_pairs)


# ---------------------------------------------------------------------------
# Authenticated Supabase catalog/file loading & relationship persistence (RLS)
# ---------------------------------------------------------------------------

def _validate_workspace_storage_path(
    workspace_id: str,
    storage_path: str | None,
    *,
    expected_content_hash: str | None,
    expected_filename: str | None,
) -> str:
    """Verify `storage_path` matches `{workspace_id}/{content_hash}/{filename}`.

    Delegates to the centralized `app.ingestion.storage.validate_workspace_storage_path`
    policy and translates `StoragePathValidationError` into
    `RelationshipDetectionError` before `fetch_file` is invoked.
    """
    ws_id = str(workspace_id)
    try:
        return validate_workspace_storage_path(
            ws_id,
            storage_path,
            expected_content_hash=expected_content_hash,
            expected_filename=expected_filename,
        )
    except StoragePathValidationError as exc:
        raise RelationshipDetectionError(
            f"Invalid or unauthorized storage metadata for workspace {ws_id} ({exc.reason_code})."
        ) from exc


def _preflight_excel_zip(
    raw_bytes: bytes,
    *,
    max_uncompressed_bytes: int = MAX_EXCEL_UNCOMPRESSED_BYTES,
    max_entries: int = MAX_EXCEL_ZIP_ENTRIES,
    max_cells: int = MAX_EXCEL_WORKSHEET_CELLS,
) -> tuple[bool, str | None]:
    """Validate `.xlsx` archive & worksheet XML using shared bounded Excel safety.

    Checks ZIP entry count, declared AND actual stream-decompressed bytes,
    worksheet dimensions, actual cell counts, and merged-cell expansion BEFORE
    `openpyxl.load_workbook` materializes any cell objects.
    """
    base_limits = ExcelLimits.from_settings()
    limits = ExcelLimits(
        max_zip_entries=max_entries,
        max_uncompressed_bytes=max_uncompressed_bytes,
        max_sheets=base_limits.max_sheets,
        max_rows=base_limits.max_rows,
        max_columns=base_limits.max_columns,
        max_cells=max_cells,
        max_merged_ranges=base_limits.max_merged_ranges,
        max_merged_cells=base_limits.max_merged_cells,
    )
    try:
        validate_excel_bytes(raw_bytes, limits=limits)
    except ExcelValidationError as exc:
        return False, exc.reason_code
    except Exception:
        return False, "zip_preflight_failed"
    return True, None


def _parse_bounded_csv_columns(
    raw_bytes: bytes,
    needed_columns: set[str],
    *,
    max_complete_rows: int,
) -> tuple[pd.DataFrame | None, bool]:
    """Parse only `needed_columns` from CSV bytes up to `max_complete_rows + 1` rows.

    Enforces `settings.max_csv_columns` BEFORE invoking `pd.read_csv`.
    Returns `(dataframe, was_row_truncated)`. Returns `(None, False)` on
    format mismatch, width limit violation, or missing columns without raising
    raw cell values.
    """
    try:
        text = decode_csv_bytes(raw_bytes)
        raw_headers = validate_csv_header_columns(text)
    except CSVValidationError:
        return None, False

    selected_indices: list[int] = []
    seen_stripped: set[str] = set()
    for col_idx, stripped in enumerate(raw_headers):
        if stripped in needed_columns and stripped not in seen_stripped:
            selected_indices.append(col_idx)
            seen_stripped.add(stripped)

    if not selected_indices:
        return None, False

    df = pd.read_csv(
        io.StringIO(text),
        usecols=selected_indices,
        nrows=max_complete_rows + 1,
    )
    df.columns = [str(c).strip() for c in df.columns]

    if len(df) > max_complete_rows:
        return df.iloc[:max_complete_rows].copy(), True
    return df, False


def _load_candidate_table_dataframes(
    workspace_id: str,
    jwt: str,
    tables: Sequence[TableMetadata],
    candidates: Sequence[RelationshipCandidate],
    *,
    preloaded_dataframes: Mapping[str, pd.DataFrame] | None = None,
    max_candidates_evaluated: int = MAX_CANDIDATES_EVALUATED,
    max_historical_files: int = MAX_HISTORICAL_FILES_PER_RUN,
    max_single_file_bytes: int | None = None,
    max_total_bytes: int = MAX_TOTAL_HISTORICAL_BYTES,
    max_complete_rows: int = MAX_COMPLETE_COLUMN_ROWS,
    max_excel_uncompressed_bytes: int = MAX_EXCEL_UNCOMPRESSED_BYTES,
    max_excel_zip_entries: int = MAX_EXCEL_ZIP_ENTRIES,
    max_excel_cells: int = MAX_EXCEL_WORKSHEET_CELLS,
) -> tuple[dict[str, pd.DataFrame], frozenset[str]]:
    """Load DataFrames needed to evaluate P2.2.1 candidates within resource limits.

    Guarantees:
      - Reuses `preloaded_dataframes` only for authorized tables in `workspace_id`.
      - Queries `files` via `rls_client(jwt)` and validates both `workspace_id`
        and `{workspace_id}/{content_hash}/{filename}` storage path convention
        before calling `fetch_file`.
      - Downloads each historical `file_id` at most once and opens each `.xlsx`
        workbook at most once, reading exact `catalog_tables.source_sheet` names.
      - Never logs raw cell values or sensitive parser exception text.
      - Missing historical files, unavailable storage blobs, parser errors, or
        exceeded resource caps leave affected tables unloaded (`inconclusive`),
        whereas authorization/path violations or database query failures raise
        `RelationshipDetectionError`.
    """
    ws_id = str(workspace_id)
    evaluated = candidates[:max_candidates_evaluated]
    if not evaluated:
        return {}, frozenset()

    authorized_tables: dict[str, TableMetadata] = {
        str(t.id): t for t in tables if str(t.workspace_id) == ws_id
    }

    needed_cols_by_table: dict[str, set[str]] = {}
    for cand in evaluated:
        src_tid = str(cand.source_table_id)
        tgt_tid = str(cand.target_table_id)
        if src_tid in authorized_tables:
            needed_cols_by_table.setdefault(src_tid, set()).add(cand.source_column)
        if tgt_tid in authorized_tables:
            needed_cols_by_table.setdefault(tgt_tid, set()).add(cand.target_column)

    loaded_dfs: dict[str, pd.DataFrame] = {}
    truncated_tables: set[str] = set()

    if preloaded_dataframes:
        for tid, df in preloaded_dataframes.items():
            tid_str = str(tid)
            if tid_str in authorized_tables and tid_str in needed_cols_by_table and isinstance(df, pd.DataFrame):
                loaded_dfs[tid_str] = df

    tables_to_fetch = [
        authorized_tables[tid]
        for tid in sorted(needed_cols_by_table.keys())
        if tid not in loaded_dfs
    ]
    if not tables_to_fetch:
        return loaded_dfs, frozenset(truncated_tables)

    tables_by_file: dict[str, list[TableMetadata]] = {}
    for tbl in tables_to_fetch:
        if tbl.file_id:
            tables_by_file.setdefault(str(tbl.file_id), []).append(tbl)

    if not tables_by_file:
        return loaded_dfs, frozenset(truncated_tables)

    try:
        files_resp = (
            rls_client(jwt)
            .table("files")
            .select("id, workspace_id, filename, content_hash, storage_path, size_bytes, state")
            .eq("workspace_id", ws_id)
            .execute()
        )
    except Exception as exc:
        logger.error(
            "Failed to load files metadata for ws=%s err_type=%s",
            ws_id, type(exc).__name__,
        )
        raise RelationshipDetectionError(
            f"Failed to load files metadata for workspace {ws_id}."
        ) from exc

    needed_file_ids = set(tables_by_file.keys())
    files_by_id: dict[str, dict] = {}
    for row in files_resp.data or []:
        raw_fid = row.get("id")
        fid = str(raw_fid) if raw_fid is not None else ""
        if fid not in needed_file_ids:
            continue
        try:
            validate_canonical_uuid(
                raw_fid if isinstance(raw_fid, str) else None,
                field="file_id",
            )
        except StoragePathValidationError as exc:
            raise RelationshipDetectionError(
                f"Invalid file identifier metadata for workspace {ws_id}."
            ) from exc
        if str(row.get("workspace_id")) != ws_id:
            raise RelationshipDetectionError(
                f"Cross-workspace file record rejected for workspace {ws_id}."
            )
        _validate_workspace_storage_path(
            ws_id,
            row.get("storage_path"),
            expected_content_hash=row.get("content_hash"),
            expected_filename=row.get("filename"),
        )
        files_by_id[fid] = row

    single_file_cap = (
        max_single_file_bytes
        if max_single_file_bytes is not None
        else settings.max_file_size_mb * 1024 * 1024
    )
    files_downloaded = 0
    total_bytes_loaded = 0

    for fid in sorted(tables_by_file.keys()):
        file_row = files_by_id.get(fid)
        if file_row is None:
            logger.info(
                "No files record available for file=%s ws=%s; leaving candidate overlap inconclusive.",
                fid, ws_id,
            )
            continue

        file_state = file_row.get("state")
        if str(file_state) != "READY":
            logger.warning(
                "Skipping non-READY or missing-state file=%s ws=%s state=%s during overlap evaluation.",
                fid, ws_id, file_state,
            )
            continue

        if files_downloaded >= max_historical_files:
            logger.warning(
                "Historical file count cap (%d) reached for ws=%s; remaining candidates stay inconclusive.",
                max_historical_files, ws_id,
            )
            break

        declared_size = file_row.get("size_bytes")
        if declared_size is not None:
            try:
                declared_int = int(declared_size)
            except (TypeError, ValueError):
                declared_int = -1
            if declared_int > single_file_cap:
                logger.warning(
                    "Skipping oversized historical file=%s ws=%s size_bytes=%d cap=%d.",
                    fid, ws_id, declared_int, single_file_cap,
                )
                continue
            if declared_int > 0 and (total_bytes_loaded + declared_int) > max_total_bytes:
                logger.warning(
                    "Skipping historical file=%s ws=%s due to cumulative byte cap (%d).",
                    fid, ws_id, max_total_bytes,
                )
                continue

        storage_path = str(file_row["storage_path"])
        try:
            raw_bytes = fetch_file(
                workspace_id=ws_id,
                file_id=fid,
                storage_path=storage_path,
                expected_content_hash=str(file_row["content_hash"]),
                expected_filename=str(file_row["filename"]),
            )
        except StoragePathValidationError as exc:
            raise RelationshipDetectionError(
                f"Unauthorized file retrieval metadata rejected for workspace {ws_id} ({exc.reason_code})."
            ) from exc
        except Exception as exc:
            logger.warning(
                "Could not fetch historical file=%s ws=%s err_type=%s; preserving inconclusive status.",
                fid, ws_id, type(exc).__name__,
            )
            continue

        actual_size = len(raw_bytes)
        if (
            actual_size == 0
            or actual_size > single_file_cap
            or (total_bytes_loaded + actual_size) > max_total_bytes
        ):
            logger.warning(
                "Skipping downloaded historical file=%s ws=%s bytes=%d due to byte bounds.",
                fid, ws_id, actual_size,
            )
            continue

        files_downloaded += 1
        total_bytes_loaded += actual_size

        file_tables = tables_by_file[fid]
        csv_tables = [t for t in file_tables if t.source_sheet is None]
        excel_tables = [t for t in file_tables if t.source_sheet is not None]

        # 1. CSV tables (`source_sheet is None`)
        if csv_tables:
            union_csv_cols: set[str] = set()
            for tbl in csv_tables:
                union_csv_cols.update(needed_cols_by_table.get(str(tbl.id), set()))
            try:
                df_csv, was_truncated = _parse_bounded_csv_columns(
                    raw_bytes,
                    union_csv_cols,
                    max_complete_rows=max_complete_rows,
                )
            except Exception as exc:
                logger.warning(
                    "CSV parse failed during overlap check file=%s ws=%s err_type=%s.",
                    fid, ws_id, type(exc).__name__,
                )
                df_csv, was_truncated = None, False

            if df_csv is not None:
                for tbl in csv_tables:
                    tid = str(tbl.id)
                    loaded_dfs[tid] = df_csv
                    if was_truncated:
                        truncated_tables.add(tid)

        # 2. Excel tables (`source_sheet` holds exact original worksheet name)
        if excel_tables:
            base_limits = ExcelLimits.from_settings()
            excel_limits = ExcelLimits(
                max_zip_entries=max_excel_zip_entries,
                max_uncompressed_bytes=max_excel_uncompressed_bytes,
                max_sheets=base_limits.max_sheets,
                max_rows=base_limits.max_rows,
                max_columns=base_limits.max_columns,
                max_cells=max_excel_cells,
                max_merged_ranges=base_limits.max_merged_ranges,
                max_merged_cells=base_limits.max_merged_cells,
            )
            try:
                with open_validated_workbook(
                    raw_bytes,
                    limits=excel_limits,
                    loader=openpyxl.load_workbook,
                ) as wb:
                    parsed_sheets: dict[str, pd.DataFrame | None] = {}
                    for tbl in excel_tables:
                        tid = str(tbl.id)
                        sheet_name = tbl.source_sheet
                        if not sheet_name or sheet_name not in wb.sheetnames:
                            logger.warning(
                                "Exact source_sheet missing in workbook file=%s table=%s ws=%s.",
                                fid, tid, ws_id,
                            )
                            continue
                        if tbl.row_count is not None and int(tbl.row_count) > max_complete_rows:
                            logger.warning(
                                "Skipping Excel table=%s ws=%s exceeding max_complete_rows (%d).",
                                tid, ws_id, max_complete_rows,
                            )
                            continue

                        if sheet_name not in parsed_sheets:
                            ws = wb[sheet_name]
                            if ws.sheet_state != "visible":
                                parsed_sheets[sheet_name] = None
                            else:
                                try:
                                    parsed_sheets[sheet_name] = _sheet_to_dataframe(
                                        ws, sheet_name, limits=excel_limits
                                    )
                                except ExcelValidationError as exc:
                                    logger.warning(
                                        "Excel sheet validation skipped file=%s table=%s ws=%s reason=%s.",
                                        fid, tid, ws_id, exc.reason_code,
                                    )
                                    parsed_sheets[sheet_name] = None
                                except Exception as exc:
                                    logger.warning(
                                        "Excel sheet parse failed file=%s table=%s ws=%s err_type=%s.",
                                        fid, tid, ws_id, type(exc).__name__,
                                    )
                                    parsed_sheets[sheet_name] = None

                        sheet_df = parsed_sheets.get(sheet_name)
                        if sheet_df is None:
                            continue
                        if len(sheet_df) > max_complete_rows:
                            truncated_tables.add(tid)
                            keep_cols = [
                                c for c in sheet_df.columns
                                if c in needed_cols_by_table.get(tid, set())
                            ]
                            loaded_dfs[tid] = sheet_df.iloc[:max_complete_rows][keep_cols].copy()
                        else:
                            keep_cols = [
                                c for c in sheet_df.columns
                                if c in needed_cols_by_table.get(tid, set())
                            ]
                            loaded_dfs[tid] = sheet_df[keep_cols].copy()
            except ExcelValidationError as exc:
                logger.warning(
                    "Excel validation skipped file=%s ws=%s reason=%s; candidates stay inconclusive.",
                    fid, ws_id, exc.reason_code,
                )
            except Exception as exc:
                logger.warning(
                    "Excel open failed during overlap check file=%s ws=%s err_type=%s.",
                    fid, ws_id, type(exc).__name__,
                )

    return loaded_dfs, frozenset(truncated_tables)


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
            .select("id, workspace_id, file_id, name, row_count, source_sheet")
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
                file_id=str(row["file_id"]) if row.get("file_id") is not None else None,
                row_count=int(row["row_count"]) if row.get("row_count") is not None else None,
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
            file_id=str(row["file_id"]) if row.get("file_id") is not None else None,
            row_count=int(row["row_count"]) if row.get("row_count") is not None else None,
        )
        for row in table_rows
    ]


def persist_relationships(
    workspace_id: str,
    candidates: Sequence[RelationshipCandidate],
    jwt: str,
    *,
    authorized_table_ids: frozenset[str] | None = None,
    refuted_pairs: Iterable[frozenset[tuple[str, str]]] | None = None,
) -> DetectionSummary:
    """Idempotently persist candidate relationships after RLS authorization.

    Guarantees (SH-4):
      - Workspace and catalog table ownership are ALWAYS verified via
        `rls_client(jwt)` before any privileged write. Caller-provided
        `workspace_id` or `authorized_table_ids` are never trusted without
        RLS-backed catalog verification (if `authorized_table_ids` is passed,
        it can only narrow—never widen—the RLS-verified table set).
      - Existing relationships are read via `rls_client(jwt)` (`FOR SELECT`).
      - Only validated mutations (INSERT / UPDATE / DELETE) execute via
        `service_client()`. If zero mutations are required, `service_client()`
        is not called.
      - Both `source_table_id` and `target_table_id` must belong to
        `workspace_id` and be distinct (no self-table or cross-workspace rows).
      - Duplicate and mirrored pairs are prevented via unordered endpoint keys.
      - Existing rows with `confirmed = True` or non-automated
        `detection_method` (e.g. `'manual'`) are never overwritten, mirrored,
        or deleted.
      - Existing `'value_overlap'` rows are never overwritten by weaker/
        inconclusive `'name_similarity'` candidates; eligible unconfirmed
        `'name_similarity'` rows are upgraded in place when `'value_overlap'`
        changes confidence.
      - Stale unconfirmed automated rows are deleted ONLY when explicitly
        present in `refuted_pairs` (reliable value refutation).
      - Every `UPDATE` and `DELETE` includes database-side filters on `id`,
        `workspace_id`, `confirmed = False`, and eligible automated
        `detection_method` values to guard against concurrent confirmations.
      - Repeated detection with unchanged state performs zero writes.

    Raises:
        RelationshipDetectionError: on validation, authorization, or database
            persistence error.
    """
    ws_id = str(workspace_id).strip() if workspace_id is not None else ""
    if not ws_id:
        raise RelationshipDetectionError("Workspace identifier is required.")

    refuted_set: frozenset[frozenset[tuple[str, str]]] = (
        frozenset(refuted_pairs) if refuted_pairs is not None else frozenset()
    )
    if not candidates and not refuted_set:
        return DetectionSummary(workspace_id=ws_id, detected=())

    # Validate candidate & refuted-pair structural invariants before any DB I/O.
    referenced_table_ids: set[str] = set()
    for cand in candidates:
        if str(cand.workspace_id) != ws_id:
            raise RelationshipDetectionError(
                f"Candidate workspace mismatch: expected {ws_id}, got {cand.workspace_id}"
            )
        src_tid = str(cand.source_table_id)
        tgt_tid = str(cand.target_table_id)
        if src_tid == tgt_tid:
            raise RelationshipDetectionError(
                f"Self-table relationship rejected for table {src_tid}"
            )
        if authorized_table_ids is not None:
            if src_tid not in authorized_table_ids or tgt_tid not in authorized_table_ids:
                raise RelationshipDetectionError(
                    "Refusing to persist relationship referencing a table outside "
                    f"workspace {ws_id}."
                )
        if not (0.0 <= cand.confidence <= 1.0):
            raise RelationshipDetectionError(
                f"Confidence out of [0, 1] bounds: {cand.confidence}"
            )
        if cand.detection_method not in _AUTOMATED_DETECTION_METHODS:
            raise RelationshipDetectionError(
                f"Unsupported automated detection_method: {cand.detection_method}"
            )
        referenced_table_ids.add(src_tid)
        referenced_table_ids.add(tgt_tid)

    for pair_key in refuted_set:
        endpoints = list(pair_key)
        if len(endpoints) != 2:
            raise RelationshipDetectionError("Invalid refuted relationship pair key.")
        (tid_a, _col_a), (tid_b, _col_b) = endpoints[0], endpoints[1]
        tid_a_str, tid_b_str = str(tid_a), str(tid_b)
        if tid_a_str == tid_b_str:
            raise RelationshipDetectionError(
                f"Self-table relationship rejected in refuted_pairs for table {tid_a_str}"
            )
        if authorized_table_ids is not None:
            if tid_a_str not in authorized_table_ids or tid_b_str not in authorized_table_ids:
                raise RelationshipDetectionError(
                    "Refusing to delete relationship referencing a table outside "
                    f"workspace {ws_id}."
                )
        referenced_table_ids.add(tid_a_str)
        referenced_table_ids.add(tid_b_str)

    # Explicit RLS-backed workspace and catalog table authorization MUST succeed
    # before invoking service_client() for any mutation. Because catalog_tables
    # is protected by ws_isolation_catalog_tables (`is_workspace_member(workspace_id)`),
    # only tables belonging to a workspace the caller is actually a member of
    # are returned here.
    try:
        read_client = rls_client(jwt)
        auth_tables_resp = (
            read_client
            .table("catalog_tables")
            .select("id, workspace_id")
            .eq("workspace_id", ws_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to authorize workspace catalog tables for ws=%s: %s", ws_id, exc)
        raise RelationshipDetectionError(
            f"Failed to authorize catalog tables for workspace {ws_id}: {exc}"
        ) from exc

    rls_authorized_table_ids: frozenset[str] = frozenset(
        str(row["id"])
        for row in (auth_tables_resp.data or [])
        if isinstance(row, dict)
        and row.get("id") is not None
        and str(row.get("workspace_id")) == ws_id
    )
    effective_authorized_ids = (
        rls_authorized_table_ids & frozenset(str(tid) for tid in authorized_table_ids)
        if authorized_table_ids is not None
        else rls_authorized_table_ids
    )

    unauthorized_refs = referenced_table_ids - effective_authorized_ids
    if unauthorized_refs:
        logger.warning(
            "Rejected relationship persistence for ws=%s: unauthorized table reference(s) count=%d",
            ws_id, len(unauthorized_refs),
        )
        raise RelationshipDetectionError(
            "Refusing to persist relationship referencing an unauthorized table "
            f"outside workspace {ws_id}."
        )

    try:
        existing_resp = (
            read_client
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
    # (rel_id, new_confidence, new_detection_method)
    rows_to_update: list[tuple[str, float, str]] = []
    rows_to_delete: list[str] = []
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
            existing_method = str(existing.get("detection_method", ""))

            # Never overwrite confirmed or manual/non-automated rows.
            if is_confirmed or existing_method not in _AUTOMATED_DETECTION_METHODS:
                skipped_protected += 1
                continue

            # Never overwrite stronger existing value_overlap evidence with
            # inconclusive or unchanged name_similarity evidence.
            if (
                cand.detection_method == DETECTION_METHOD_NAME_SIMILARITY
                and existing_method == DETECTION_METHOD_VALUE_OVERLAP
            ):
                skipped_protected += 1
                continue

            existing_conf = float(existing.get("confidence", -1.0))
            if (
                existing_method == cand.detection_method
                and abs(existing_conf - cand.confidence) < 1e-6
            ):
                skipped_unchanged += 1
                continue

            rows_to_update.append(
                (str(existing["id"]), cand.confidence, cand.detection_method)
            )
            continue

        rows_to_insert.append({
            "workspace_id": ws_id,
            "source_table_id": str(cand.source_table_id),
            "source_column": cand.source_column,
            "target_table_id": str(cand.target_table_id),
            "target_column": cand.target_column,
            "confidence": cand.confidence,
            "detection_method": cand.detection_method,
            "confirmed": False,
        })

    # Queue deletion ONLY for stale unconfirmed automated rows explicitly refuted.
    for pair_key in sorted(
        refuted_set,
        key=lambda pk: tuple(sorted(pk)),
    ):
        if pair_key in seen_in_batch:
            continue
        existing = existing_by_pair.get(pair_key)
        if existing is None:
            continue
        is_confirmed = bool(existing.get("confirmed", False))
        existing_method = str(existing.get("detection_method", ""))
        if is_confirmed or existing_method not in _AUTOMATED_DETECTION_METHODS:
            skipped_protected += 1
            continue
        rows_to_delete.append(str(existing["id"]))

    if not rows_to_insert and not rows_to_update and not rows_to_delete:
        return DetectionSummary(
            workspace_id=ws_id,
            detected=tuple(candidates),
            inserted=0,
            updated=0,
            skipped=skipped_protected + skipped_unchanged,
            skipped_protected=skipped_protected,
            skipped_unchanged=skipped_unchanged,
            deleted=0,
        )

    # All workspace/catalog authorization checks passed above; perform
    # backend-managed metadata mutations via service_client() (SH-4).
    write_client = service_client()

    actual_inserted = 0
    if rows_to_insert:
        try:
            ins_resp = write_client.table("relationships").insert(rows_to_insert).execute()
            actual_inserted = (
                len(ins_resp.data) if isinstance(ins_resp.data, list) else len(rows_to_insert)
            )
            logger.info(
                "Inserted %d relationship(s) for ws=%s",
                actual_inserted, ws_id,
            )
        except Exception as exc:
            logger.error(
                "Failed to insert %d relationship(s) for ws=%s: %s",
                len(rows_to_insert), ws_id, exc,
            )
            raise RelationshipDetectionError(
                f"Failed to persist detected relationships for workspace {ws_id}: {exc}"
            ) from exc

    actual_updated = 0
    for rel_id, new_confidence, new_method in rows_to_update:
        try:
            query = (
                write_client
                .table("relationships")
                .update({
                    "confidence": new_confidence,
                    "detection_method": new_method,
                })
                .eq("id", rel_id)
                .eq("workspace_id", ws_id)
                .eq("confirmed", False)
            )
            if new_method == DETECTION_METHOD_VALUE_OVERLAP:
                query = query.in_("detection_method", list(_AUTOMATED_DETECTION_METHODS))
            else:
                query = query.eq("detection_method", DETECTION_METHOD_NAME_SIMILARITY)
            upd_resp = query.execute()
            if upd_resp.data:
                actual_updated += 1
            else:
                # Protected by DB-side filter against concurrent confirmation/manual edit.
                skipped_protected += 1
        except Exception as exc:
            logger.error(
                "Failed to update relationship id=%s ws=%s: %s",
                rel_id, ws_id, exc,
            )
            raise RelationshipDetectionError(
                f"Failed to update relationship {rel_id} for workspace {ws_id}: {exc}"
            ) from exc

    if actual_updated:
        logger.info(
            "Updated %d relationship(s) for ws=%s",
            actual_updated, ws_id,
        )

    actual_deleted = 0
    for rel_id in rows_to_delete:
        try:
            del_resp = (
                write_client
                .table("relationships")
                .delete()
                .eq("id", rel_id)
                .eq("workspace_id", ws_id)
                .eq("confirmed", False)
                .in_("detection_method", list(_AUTOMATED_DETECTION_METHODS))
                .execute()
            )
            if del_resp.data:
                actual_deleted += 1
            else:
                skipped_protected += 1
        except Exception as exc:
            logger.error(
                "Failed to delete refuted relationship id=%s ws=%s: %s",
                rel_id, ws_id, exc,
            )
            raise RelationshipDetectionError(
                f"Failed to delete refuted relationship {rel_id} for workspace {ws_id}: {exc}"
            ) from exc

    if actual_deleted:
        logger.info(
            "Deleted %d refuted unconfirmed relationship(s) for ws=%s",
            actual_deleted, ws_id,
        )

    return DetectionSummary(
        workspace_id=ws_id,
        detected=tuple(candidates),
        inserted=actual_inserted,
        updated=actual_updated,
        skipped=skipped_protected + skipped_unchanged,
        skipped_protected=skipped_protected,
        skipped_unchanged=skipped_unchanged,
        deleted=actual_deleted,
    )


def detect_and_persist_relationships(
    workspace_id: str,
    jwt: str,
    *,
    new_table_ids: Iterable[str] | None = None,
    preloaded_dataframes: Mapping[str, pd.DataFrame] | None = None,
) -> DetectionSummary:
    """End-to-end workspace relationship detection and persistence (RLS-enforced).

    Loads catalog tables/columns for `workspace_id` using `rls_client(jwt)`,
    runs deterministic P2.2.1 name+type detection, refines only those candidates
    with P2.2.2 value-overlap verification (reusing `preloaded_dataframes` and
    bounded RLS-verified historical files), and idempotently persists results.

    Never swallows catalog, authorization, or persistence errors: any such
    failure raises `RelationshipDetectionError`.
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
    name_candidates = detect_relationships(
        tables,
        workspace_id=ws_id,
        new_table_ids=new_table_ids,
    )
    if not name_candidates:
        return DetectionSummary(workspace_id=ws_id, detected=())

    table_dfs, truncated_tables = _load_candidate_table_dataframes(
        ws_id,
        jwt,
        tables,
        name_candidates,
        preloaded_dataframes=preloaded_dataframes,
    )
    refined_candidates, refuted_pairs = refine_candidates_with_value_overlap(
        tables,
        name_candidates,
        table_dfs,
        known_truncated_tables=truncated_tables,
    )
    return persist_relationships(
        ws_id,
        refined_candidates,
        jwt,
        authorized_table_ids=authorized_ids,
        refuted_pairs=refuted_pairs,
    )
