"""
Safety validator — rejects unsafe SQL and enforces join workspace/catalog isolation.

Implemented in ticket L4.2 (Session 4); extended in P2.3.3 with workspace-scoped
join and catalog validation.

NON-NEGOTIABLE (per Lean-MVP-Scope.md §3 & P2.3.3):
  - ``validate_sql_safety(sql)`` must run before every SQL string is handed to
    DuckDB. Never skip or comment it out.
  - ``validate_join_safety(ir, workspace_id=..., authorized_tables=...)`` must
    verify every participating table belongs to the authenticated workspace and
    all join/query columns exist in the authorized catalog BEFORE privileged
    Storage access or DuckDB execution.

Rejected SQL keywords (case-insensitive, even inside comments or strings):
  DROP, DELETE, UPDATE, INSERT, ALTER, TRUNCATE, CREATE, REPLACE, MERGE,
  GRANT, REVOKE, EXECUTE, EXEC, COPY, ATTACH, DETACH, PRAGMA, VACUUM

Only SELECT and WITH are permitted as statement openers.

SQL defence layers (all four must pass):
  1. Input is a non-empty string.
  2. Whitelist: first keyword must be SELECT or WITH.
  3. Blocklist: no write/DDL keyword appears anywhere (word-boundary match,
     so column names like ``updated_at`` don't false-positive, but ``UPDATE``
     inside comments or string literals still triggers rejection — this is
     intentionally conservative).
  4. Multi-statement rejection: semicolons are not allowed (prevents
     ``SELECT 1; DROP TABLE x``).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

from app.core.config import settings


class SQLSafetyError(Exception):
    """Raised when a SQL string contains write or DDL keywords."""


class JoinSafetyError(SQLSafetyError):
    """Raised when an IR violates workspace isolation, table authorization, or join catalog checks."""

    def __init__(self, message: str, *, reason_code: str = "join_safety_violation") -> None:
        super().__init__(message)
        self.reason_code = reason_code


# ---------------------------------------------------------------------------
# Blocklist — every keyword that could mutate data or schema.
# Matched as whole words (\b) so "updated_at" doesn't trigger "UPDATE".
# ---------------------------------------------------------------------------
_BLOCKED_KEYWORDS: frozenset[str] = frozenset({
    "DROP", "DELETE", "UPDATE", "INSERT", "ALTER", "TRUNCATE",
    "CREATE", "REPLACE", "MERGE", "GRANT", "REVOKE",
    "EXECUTE", "EXEC", "COPY", "ATTACH", "DETACH", "PRAGMA", "VACUUM",
})

# Pre-compiled pattern: match any blocked keyword as a whole word.
# re.IGNORECASE handles mixed-case evasion attempts.
_BLOCKED_RE = re.compile(
    r"\b(" + "|".join(re.escape(kw) for kw in sorted(_BLOCKED_KEYWORDS)) + r")\b",
    re.IGNORECASE,
)

# Whitelist: only these keywords may open a statement.
_ALLOWED_OPENERS: frozenset[str] = frozenset({"SELECT", "WITH"})

# Pre-compiled pattern: extract the first SQL keyword (skipping whitespace
# and leading comments).  We intentionally do NOT strip comments before
# blocklist scanning — we only strip them here to find the opener.
_FIRST_KEYWORD_RE = re.compile(
    r"(?:\s|--[^\n]*\n|/\*.*?\*/)*"  # skip leading whitespace / comments
    r"([A-Za-z_]+)",                  # capture first keyword
    re.DOTALL,
)

# Join column datatype families for explicit type-compatibility validation.
_JOIN_TYPE_FAMILY_MAP: dict[str, str] = {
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
    "float": "float",
    "float16": "float",
    "float32": "float",
    "float64": "float",
    "double": "float",
    "double precision": "float",
    "real": "float",
    "numeric": "float",
    "decimal": "float",
    "text": "text",
    "string": "text",
    "str": "text",
    "varchar": "text",
    "char": "text",
    "character varying": "text",
    "object": "text",
    "category": "text",
    "uuid": "uuid",
    "guid": "uuid",
    "date": "date",
    "datetime": "date",
    "datetime64": "date",
    "timestamp": "date",
    "timestamptz": "date",
    "boolean": "boolean",
    "bool": "boolean",
}

_COMPATIBLE_JOIN_TYPE_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("integer", "integer"),
    ("float", "float"),
    ("integer", "float"),
    ("float", "integer"),
    ("text", "text"),
    ("uuid", "uuid"),
    ("uuid", "text"),
    ("text", "uuid"),
    ("date", "date"),
    ("boolean", "boolean"),
})

_SUPPORTED_JOIN_TYPES: frozenset[str] = frozenset({"inner", "left"})


# ---------------------------------------------------------------------------
# Public API — SQL read-only safety validation (L4.2)
# ---------------------------------------------------------------------------

def validate_sql_safety(sql: str) -> None:
    """Validate that a SQL string is read-only and safe to execute.

    Raises:
        SQLSafetyError: if the SQL is empty, starts with a non-SELECT/WITH
            keyword, contains any blocked write/DDL keyword, or contains
            a semicolon (multi-statement).
    """
    # -- Layer 1: type/empty guard -----------------------------------------
    if not isinstance(sql, str) or not sql.strip():
        raise SQLSafetyError("SQL must be a non-empty string.")

    # -- Layer 2: whitelist first keyword ----------------------------------
    m = _FIRST_KEYWORD_RE.match(sql)
    if not m:
        raise SQLSafetyError(
            "Could not determine the opening keyword of the SQL statement."
        )
    opener = m.group(1).upper()
    if opener not in _ALLOWED_OPENERS:
        raise SQLSafetyError(
            f"SQL must start with SELECT or WITH, got '{opener}'."
        )

    # -- Layer 3: blocklist scan -------------------------------------------
    match = _BLOCKED_RE.search(sql)
    if match:
        raise SQLSafetyError(
            f"SQL contains blocked write/DDL keyword: '{match.group(0).upper()}'."
        )

    # -- Layer 4: multi-statement rejection --------------------------------
    if ";" in sql:
        raise SQLSafetyError(
            "SQL must be a single statement — semicolons are not allowed."
        )


# ---------------------------------------------------------------------------
# Public API — Join & workspace isolation safety validation (P2.3.3)
# ---------------------------------------------------------------------------

def _normalize_ws_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped.lower()


def _normalize_join_type_family(data_type: object) -> str | None:
    if not isinstance(data_type, str) or not data_type.strip():
        return None
    cleaned = re.sub(r"\(.*\)$", "", data_type.strip().lower()).strip()
    return _JOIN_TYPE_FAMILY_MAP.get(cleaned)


def _are_join_types_compatible(type_a: object, type_b: object) -> bool:
    """Return True if two catalog column types can be safely joined.

    When both types are missing/None (e.g., untyped test metadata), returns True.
    When either type is recognized and incompatible with the other, returns False.
    """
    if type_a is None and type_b is None:
        return True
    fam_a = _normalize_join_type_family(type_a)
    fam_b = _normalize_join_type_family(type_b)
    if fam_a is None or fam_b is None:
        return False
    return (fam_a, fam_b) in _COMPATIBLE_JOIN_TYPE_PAIRS


def _extract_table_columns(
    table_record: Mapping[str, Any],
    expected_ws_norm: str,
) -> dict[str, str | None]:
    """Extract ``{column_name: data_type}`` from an authorized table record.

    Ignores any column metadata whose own ``workspace_id`` does not match
    ``expected_ws_norm``.
    """
    cols_map: dict[str, str | None] = {}
    raw_cols = table_record.get("columns") or []
    for col in raw_cols:
        if isinstance(col, Mapping):
            col_ws = col.get("workspace_id")
            if col_ws is not None and _normalize_ws_id(col_ws) != expected_ws_norm:
                continue
            col_name = col.get("name")
            col_type = col.get("data_type")
        else:
            col_name = getattr(col, "name", None)
            col_type = getattr(col, "data_type", None)

        if isinstance(col_name, str) and col_name:
            cols_map[col_name] = str(col_type) if col_type is not None else None
    return cols_map


def validate_join_safety(
    ir: Mapping[str, Any],
    *,
    workspace_id: str,
    authorized_tables: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]],
    strict_columns: bool = True,
    max_joins: int | None = None,
) -> list[str]:
    """Verify workspace isolation and authorized catalog compliance for a Query IR.

    MUST run BEFORE privileged Storage retrieval or DuckDB execution.

    Enforces:
      1. ``source`` and every joined table (``left`` and ``right``) exist in
         ``authorized_tables`` AND belong strictly to ``workspace_id``.
      2. No cross-workspace table references (directly in ``source``/``joins``
         or indirectly via qualified column names).
      3. Valid join graph (supported ``join_type``, connected to ``source``,
         no self-joins, no duplicate joined tables).
      4. Every join column exists in its authorized catalog table and has a
         compatible datatype.
      5. All column references in ``metrics``, ``dimensions``, ``group_by``,
         ``filters``, and ``order_by`` target participating authorized tables
         and valid columns (allowing metric aliases in ``order_by`` and
         rejecting ambiguous unqualified columns across joined tables).

    Args:
        ir: Validated structured IR dict.
        workspace_id: Authenticated workspace UUID/identifier.
        authorized_tables: Workspace catalog table records (each with
            ``workspace_id``, ``name``, and ``columns``). Any record belonging
            to a different workspace is treated as unauthorized/foreign.
        strict_columns: When True (always enforced when ``joins`` is non-empty),
            rejects any column name missing from the authorized catalog. When
            False on a single-table query, still rejects foreign/unauthorized
            tables and foreign table qualifiers while allowing downstream SQL
            repair for single-table column typos.

    Returns:
        Ordered list of participating authorized table names.

    Raises:
        JoinSafetyError: on any workspace isolation or catalog violation.
    """
    ws_norm = _normalize_ws_id(workspace_id)
    if ws_norm is None:
        raise JoinSafetyError(
            "Invalid or missing workspace identifier.",
            reason_code="invalid_workspace",
        )

    if not isinstance(ir, Mapping):
        raise JoinSafetyError(
            "IR must be a mapping.",
            reason_code="invalid_ir",
        )

    # --- 1. Index catalog tables strictly by verified workspace_id --------
    table_records: list[Mapping[str, Any]]
    if isinstance(authorized_tables, Mapping):
        table_records = list(authorized_tables.values())
    else:
        table_records = list(authorized_tables)

    same_ws_tables: dict[str, Mapping[str, Any]] = {}
    same_ws_table_ids: dict[str, str | None] = {}
    ambiguous_table_names: set[str] = set()
    foreign_ws_table_names: set[str] = set()

    for rec in table_records:
        if not isinstance(rec, Mapping):
            continue
        rec_name = rec.get("name")
        if not isinstance(rec_name, str) or not rec_name.strip():
            continue
        rec_ws = _normalize_ws_id(rec.get("workspace_id"))
        if rec_ws != ws_norm:
            foreign_ws_table_names.add(rec_name)
            continue

        rec_id = str(rec["id"]) if rec.get("id") is not None else None
        if rec_name in same_ws_tables:
            prev_id = same_ws_table_ids.get(rec_name)
            if prev_id is None or rec_id is None or prev_id != rec_id:
                ambiguous_table_names.add(rec_name)
        else:
            same_ws_tables[rec_name] = rec
            same_ws_table_ids[rec_name] = rec_id

    cols_by_table: dict[str, dict[str, str | None]] = {
        name: _extract_table_columns(rec, ws_norm)
        for name, rec in same_ws_tables.items()
    }

    def _require_authorized_table(tbl_name: object, *, role: str) -> str:
        if not isinstance(tbl_name, str) or not tbl_name.strip():
            raise JoinSafetyError(
                f"Invalid or empty {role} table name.",
                reason_code="invalid_join_structure",
            )
        if tbl_name in same_ws_tables:
            if tbl_name in ambiguous_table_names:
                raise JoinSafetyError(
                    f"Table '{tbl_name}' is ambiguous within this workspace.",
                    reason_code="ambiguous_table_name",
                )
            return tbl_name
        if tbl_name in foreign_ws_table_names:
            raise JoinSafetyError(
                "Cross-workspace table access is forbidden: all participating "
                "tables must belong to the authenticated workspace.",
                reason_code="cross_workspace_table",
            )
        raise JoinSafetyError(
            f"Unauthorized or unknown {role} table '{tbl_name}' in this workspace.",
            reason_code="unauthorized_table",
        )

    # --- 2. Verify primary source table belongs to workspace --------------
    source = _require_authorized_table(ir.get("source"), role="source")
    participating_tables: list[str] = [source]
    participating_set: set[str] = {source}

    # --- 3. Verify every join belongs to workspace & matches catalog ------
    joins = ir.get("joins") or []
    if not isinstance(joins, list):
        raise JoinSafetyError(
            "IR 'joins' must be a list.",
            reason_code="invalid_join_structure",
        )
    join_limit = settings.max_query_joins if max_joins is None else max_joins
    if len(joins) > join_limit:
        raise JoinSafetyError(
            f"Query contains {len(joins)} joins, which exceeds the maximum "
            f"allowed limit of {join_limit} joins.",
            reason_code="too_many_joins",
        )
    has_joins = len(joins) > 0

    for idx, join in enumerate(joins):
        if not isinstance(join, Mapping):
            raise JoinSafetyError(
                f"Join[{idx}] must be an object.",
                reason_code="invalid_join_structure",
            )

        join_type = join.get("join_type")
        if join_type not in _SUPPORTED_JOIN_TYPES:
            raise JoinSafetyError(
                f"Join[{idx}] has unsupported join_type {join_type!r}.",
                reason_code="invalid_join_structure",
            )

        left = _require_authorized_table(join.get("left"), role=f"join[{idx}].left")
        right = _require_authorized_table(join.get("right"), role=f"join[{idx}].right")

        if left == right:
            raise JoinSafetyError(
                f"Join[{idx}] cannot self-join table '{left}'.",
                reason_code="invalid_join_structure",
            )
        if left not in participating_set:
            raise JoinSafetyError(
                f"Join[{idx}] left table '{left}' is not connected to source '{source}'.",
                reason_code="invalid_join_structure",
            )
        if right in participating_set:
            raise JoinSafetyError(
                f"Join[{idx}] right table '{right}' is already joined.",
                reason_code="invalid_join_structure",
            )

        left_col = join.get("left_column")
        right_col = join.get("right_column")
        if not isinstance(left_col, str) or not left_col.strip():
            raise JoinSafetyError(
                f"Join[{idx}] has invalid or empty left_column.",
                reason_code="invalid_column",
            )
        if not isinstance(right_col, str) or not right_col.strip():
            raise JoinSafetyError(
                f"Join[{idx}] has invalid or empty right_column.",
                reason_code="invalid_column",
            )

        left_cols = cols_by_table[left]
        right_cols = cols_by_table[right]
        if left_col not in left_cols:
            raise JoinSafetyError(
                f"Join[{idx}] column '{left_col}' does not exist in authorized table '{left}'.",
                reason_code="invalid_column",
            )
        if right_col not in right_cols:
            raise JoinSafetyError(
                f"Join[{idx}] column '{right_col}' does not exist in authorized table '{right}'.",
                reason_code="invalid_column",
            )

        if not _are_join_types_compatible(left_cols[left_col], right_cols[right_col]):
            raise JoinSafetyError(
                f"Join[{idx}] columns '{left}.{left_col}' ({left_cols[left_col]}) and "
                f"'{right}.{right_col}' ({right_cols[right_col]}) have incompatible data types.",
                reason_code="incompatible_join_types",
            )

        participating_set.add(right)
        participating_tables.append(right)

    # --- 4. Verify all column references across query clauses -------------
    enforce_column_existence = strict_columns or has_joins

    metrics = ir.get("metrics") or []
    metric_aliases: set[str] = {
        m["alias"]
        for m in metrics
        if isinstance(m, Mapping)
        and isinstance(m.get("alias"), str)
        and m["alias"].strip()
    }

    def _validate_column_ref(
        ref: object,
        *,
        clause: str,
        allow_metric_alias: bool = False,
    ) -> None:
        if not isinstance(ref, str) or not ref.strip():
            raise JoinSafetyError(
                f"Invalid or empty column reference in {clause}.",
                reason_code="invalid_column",
            )

        if allow_metric_alias and ref in metric_aliases:
            return

        if "." in ref:
            table_part, col_part = ref.split(".", 1)
            if table_part in participating_set:
                if col_part in cols_by_table[table_part]:
                    return
                if enforce_column_existence:
                    raise JoinSafetyError(
                        f"Column '{col_part}' in {clause} does not exist in "
                        f"authorized table '{table_part}'.",
                        reason_code="invalid_column",
                    )
                return

            # Check if the dotted string is a literal column name (e.g. "v1.2")
            # in a participating table before treating prefix as a table qualifier.
            literal_matches = [t for t in participating_tables if ref in cols_by_table[t]]
            if len(literal_matches) == 1:
                return
            if len(literal_matches) > 1:
                raise JoinSafetyError(
                    f"Column '{ref}' in {clause} is ambiguous across participating "
                    f"tables ({', '.join(literal_matches)}).",
                    reason_code="ambiguous_column",
                )

            if table_part in foreign_ws_table_names:
                raise JoinSafetyError(
                    f"Column reference in {clause} targets a table outside "
                    "the authenticated workspace.",
                    reason_code="cross_workspace_table",
                )
            raise JoinSafetyError(
                f"Column reference '{ref}' in {clause} targets unauthorized or "
                f"unjoined table '{table_part}'.",
                reason_code="unauthorized_table",
            )

        matching_tables = [t for t in participating_tables if ref in cols_by_table[t]]
        if len(matching_tables) == 1:
            return
        if len(matching_tables) > 1:
            raise JoinSafetyError(
                f"Column '{ref}' in {clause} is ambiguous across participating "
                f"tables ({', '.join(matching_tables)}); qualify as 'table.column'.",
                reason_code="ambiguous_column",
            )
        if enforce_column_existence:
            raise JoinSafetyError(
                f"Column '{ref}' in {clause} does not exist in any participating "
                "authorized table.",
                reason_code="invalid_column",
            )

    for idx, metric in enumerate(metrics):
        if isinstance(metric, Mapping):
            _validate_column_ref(metric.get("column"), clause=f"metrics[{idx}]")

    for idx, dim in enumerate(ir.get("dimensions") or []):
        _validate_column_ref(dim, clause=f"dimensions[{idx}]")

    for idx, grp in enumerate(ir.get("group_by") or []):
        _validate_column_ref(grp, clause=f"group_by[{idx}]")

    for idx, flt in enumerate(ir.get("filters") or []):
        if isinstance(flt, Mapping):
            _validate_column_ref(flt.get("column"), clause=f"filters[{idx}]")

    for idx, order in enumerate(ir.get("order_by") or []):
        if isinstance(order, Mapping):
            _validate_column_ref(
                order.get("column"),
                clause=f"order_by[{idx}]",
                allow_metric_alias=True,
            )

    return participating_tables

