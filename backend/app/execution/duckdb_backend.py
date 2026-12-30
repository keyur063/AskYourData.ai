"""
DuckDB execution backend — compiles validated IR to SQL, executes it.

Implemented in ticket L4.3 (Session 4).
P2.1.2 extension: handles .xlsx source files via openpyxl (same pipeline
as ingestion) so the correct sheet and header-detection logic is used.
P2.3.2 extension: compiles structured INNER and LEFT joins with qualified
column references, relationship-confidence sanity checks, and multi-table
in-memory DuckDB execution while preserving single-table execution.

Flow (must follow this order every call):
  1. safety_validator.validate_sql_safety(sql)  ← NEVER skip
  2. Load data into pandas DataFrame(s) (CSV or xlsx sheet)
  3. complexity caps check (rows scanned, timeout) ← L4.4
  4. duckdb.execute(sql) against in-memory DataFrame view(s)
  5. Return results as {"columns": [...], "rows": [...]}
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import io
import math
import re
import threading
from typing import Any

import duckdb
import pandas as pd

from app.core.config import settings
from app.execution.safety_validator import validate_sql_safety
from app.ingestion.excel_safety import ExcelValidationError, open_validated_workbook
from app.ingestion.parser import (
    CSVValidationError,
    decode_csv_bytes,
    validate_csv_header_columns,
)


# ---------------------------------------------------------------------------
# Constants & Exceptions
# ---------------------------------------------------------------------------

MIN_JOIN_RELATIONSHIP_CONFIDENCE = 0.5
_JOIN_KEYWORD_RE = re.compile(r"\bJOIN\b", re.IGNORECASE)

_JOIN_TYPE_SQL: dict[str, str] = {
    "inner": "INNER JOIN",
    "left": "LEFT JOIN",
}

_VALID_AGGREGATIONS: frozenset[str] = frozenset({
    "SUM", "AVG", "COUNT", "COUNT_DISTINCT", "MIN", "MAX",
})

_VALID_ORDER_DIRECTIONS: frozenset[str] = frozenset({"ASC", "DESC"})


class JoinCompilationError(ValueError):
    """Raised when a structured IR join cannot be safely compiled."""


@dataclass(frozen=True)
class TableSource:
    """In-memory bytes and optional Excel sheet name for an authorized table."""

    file_bytes: bytes
    source_sheet: str | None = None


# ---------------------------------------------------------------------------
# IR → SQL compilation
# ---------------------------------------------------------------------------

def _quote(identifier: str) -> str:
    """Double-quote a SQL identifier, escaping embedded double-quotes."""
    return '"' + identifier.replace('"', '""') + '"'


def _compile_column_ref(
    ref: str,
    *,
    participating_tables: set[str],
    has_joins: bool,
) -> str:
    """Compile a column reference (qualified ``table.column`` or bare ``column``).

    When ``ref`` starts with a participating table name followed by ``.``:
      - In multi-table queries (``has_joins=True``), emit ``"table"."column"``.
      - In single-table queries (``has_joins=False``), the table is registered
        as ``"data"``, so strip the redundant ``source.`` prefix and emit
        ``"column"``.

    Otherwise, quote ``ref`` as a single identifier (safe for unqualified
    columns, metric aliases in ORDER BY, and literal column names containing
    dots such as ``v1.2``). Never splits on an unknown or unjoined table name.
    """
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError(f"Column reference must be a non-empty string, got {ref!r}")

    if "." in ref:
        table_part, col_part = ref.split(".", 1)
        if col_part and table_part in participating_tables:
            if has_joins:
                return f"{_quote(table_part)}.{_quote(col_part)}"
            return _quote(col_part)

    return _quote(ref)


def _compile_metric(
    metric: dict[str, Any],
    *,
    participating_tables: set[str],
    has_joins: bool,
) -> str:
    """Compile a single metric dict to a SQL expression.

    Examples:
        {"column": "revenue", "aggregation": "SUM"}          → SUM("revenue")
        {"column": "orders.amount", "aggregation": "SUM"}    → SUM("orders"."amount")
        {"column": "id", "aggregation": "COUNT_DISTINCT"}     → COUNT(DISTINCT "id")
        {"column": "x", "aggregation": "AVG", "alias": "avg"} → AVG("x") AS "avg"
    """
    col = _compile_column_ref(
        metric["column"],
        participating_tables=participating_tables,
        has_joins=has_joins,
    )
    agg = metric["aggregation"]
    if agg not in _VALID_AGGREGATIONS:
        raise ValueError(f"Unsupported aggregation function: {agg!r}")
    if agg == "COUNT_DISTINCT":
        expr = f"COUNT(DISTINCT {col})"
    else:
        expr = f"{agg}({col})"
    alias = metric.get("alias")
    if alias:
        expr += f" AS {_quote(alias)}"
    return expr


def _compile_filter(
    f: dict[str, Any],
    *,
    participating_tables: set[str],
    has_joins: bool,
) -> str:
    """Compile a single filter dict to a SQL WHERE clause fragment."""
    col = _compile_column_ref(
        f["column"],
        participating_tables=participating_tables,
        has_joins=has_joins,
    )
    op = f["operator"]
    val = f.get("value")

    if op in ("IS NULL", "IS NOT NULL"):
        return f"{col} {op}"

    if op == "BETWEEN":
        if not isinstance(val, list) or len(val) != 2:
            raise ValueError(f"BETWEEN filter requires a 2-element list, got {val!r}")
        return f"{col} BETWEEN {_literal(val[0])} AND {_literal(val[1])}"

    if op in ("IN", "NOT IN"):
        if not isinstance(val, list):
            raise ValueError(f"{op} filter requires a list, got {val!r}")
        items = ", ".join(_literal(v) for v in val)
        return f"{col} {op} ({items})"

    return f"{col} {op} {_literal(val)}"


def _literal(value: Any) -> str:
    """Convert a Python value to a SQL literal.

    Strings are single-quoted (with internal quotes escaped).
    Booleans become TRUE/FALSE. Numbers pass through as-is. None becomes NULL.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"Non-finite numeric literal is not allowed: {value!r}")
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _find_matching_relationship(
    left: str,
    left_column: str,
    right: str,
    right_column: str,
    known_relationships: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Find a matching relationship record (in either direction) for a join pair."""
    pair_a = (left, left_column)
    pair_b = (right, right_column)
    best_match: Mapping[str, Any] | None = None
    best_rank: tuple[int, float] = (-1, -1.0)

    for rel in known_relationships:
        src_pair = (rel.get("source_table"), rel.get("source_column"))
        tgt_pair = (rel.get("target_table"), rel.get("target_column"))
        if (src_pair == pair_a and tgt_pair == pair_b) or (
            src_pair == pair_b and tgt_pair == pair_a
        ):
            confirmed = 1 if bool(rel.get("confirmed", False)) else 0
            try:
                conf = float(rel.get("confidence", 0.0))
            except (TypeError, ValueError):
                conf = 0.0
            rank = (confirmed, conf)
            if rank > best_rank:
                best_rank = rank
                best_match = rel

    return best_match


def _compile_joins(
    source: str,
    joins: list[dict[str, Any]],
    *,
    min_relationship_confidence: float | None,
    known_relationships: Sequence[Mapping[str, Any]] | None,
    max_joins: int | None = None,
) -> tuple[list[str], set[str]]:
    """Compile the IR ``joins`` array into SQL JOIN clauses.

    Returns ``(join_clauses, participating_tables)``.
    """
    join_limit = settings.max_query_joins if max_joins is None else max_joins
    if len(joins) > join_limit:
        raise JoinCompilationError(
            f"Query contains {len(joins)} joins, which exceeds the maximum "
            f"allowed limit of {join_limit} joins."
        )

    participating_tables: set[str] = {source}
    join_clauses: list[str] = []

    for idx, join in enumerate(joins):
        left = join.get("left")
        right = join.get("right")
        left_col = join.get("left_column")
        right_col = join.get("right_column")
        join_type = join.get("join_type")

        for field_name, val in (
            ("left", left),
            ("right", right),
            ("left_column", left_col),
            ("right_column", right_col),
        ):
            if not isinstance(val, str) or not val.strip():
                raise JoinCompilationError(
                    f"Join[{idx}] has invalid or empty '{field_name}'."
                )

        if join_type not in _JOIN_TYPE_SQL:
            raise JoinCompilationError(
                f"Join[{idx}] has unsupported join_type {join_type!r}; "
                f"expected one of {sorted(_JOIN_TYPE_SQL)}."
            )

        if left == right:
            raise JoinCompilationError(
                f"Join[{idx}] cannot self-join table '{left}'."
            )

        if left not in participating_tables:
            raise JoinCompilationError(
                f"Join[{idx}] left table '{left}' is not connected to source '{source}'."
            )

        if right in participating_tables:
            raise JoinCompilationError(
                f"Join[{idx}] right table '{right}' is already joined."
            )

        # Relationship confidence sanity check: do not silently compile a join
        # backed by a low-confidence unconfirmed relationship.
        if min_relationship_confidence is not None:
            matched_rel = (
                _find_matching_relationship(
                    left, left_col, right, right_col, known_relationships
                )
                if known_relationships is not None
                else None
            )
            if matched_rel is not None:
                if not bool(matched_rel.get("confirmed", False)):
                    db_conf = float(matched_rel.get("confidence", 0.0))
                    if db_conf < min_relationship_confidence:
                        raise JoinCompilationError(
                            f"Join[{idx}] ({left}.{left_col} = {right}.{right_col}) "
                            f"uses low-confidence relationship ({db_conf:.3f} < "
                            f"{min_relationship_confidence:.3f})."
                        )
            else:
                rel_conf = join.get("relationship_confidence")
                if rel_conf is not None:
                    if isinstance(rel_conf, bool) or not math.isfinite(float(rel_conf)):
                        raise JoinCompilationError(
                            f"Join[{idx}] has invalid relationship_confidence {rel_conf!r}."
                        )
                    if float(rel_conf) < min_relationship_confidence:
                        raise JoinCompilationError(
                            f"Join[{idx}] ({left}.{left_col} = {right}.{right_col}) "
                            f"has relationship_confidence {float(rel_conf):.3f} below "
                            f"minimum threshold {min_relationship_confidence:.3f}."
                        )

        join_kw = _JOIN_TYPE_SQL[join_type]
        join_clauses.append(
            f"{join_kw} {_quote(right)} "
            f"ON {_quote(left)}.{_quote(left_col)} = {_quote(right)}.{_quote(right_col)}"
        )
        participating_tables.add(right)

    return join_clauses, participating_tables


def compile_ir(
    ir: dict[str, Any],
    *,
    min_relationship_confidence: float | None = MIN_JOIN_RELATIONSHIP_CONFIDENCE,
    known_relationships: Sequence[Mapping[str, Any]] | None = None,
    max_joins: int | None = None,
) -> str:
    """Compile a validated structured IR dict into DuckDB SQL.

    Assumes ``ir`` has already been validated by ``ir.validator.validate_ir()``.

    - For single-table queries (``joins`` absent or empty), the source table is
      mapped to DuckDB view ``"data"`` (preserving L4.3 single-table behavior).
    - For multi-table queries (non-empty ``joins``), ``FROM`` and ``JOIN``
      clauses reference each participating table by its quoted catalog name,
      matching the views registered by ``execute_multi_table_query()``.

    Returns a SELECT statement string.
    """
    source = ir["source"]
    if not isinstance(source, str) or not source.strip():
        raise ValueError("IR 'source' must be a non-empty table name.")

    joins = ir.get("joins") or []
    has_joins = len(joins) > 0

    if has_joins:
        join_clauses, participating_tables = _compile_joins(
            source,
            joins,
            min_relationship_confidence=min_relationship_confidence,
            known_relationships=known_relationships,
            max_joins=max_joins,
        )
    else:
        join_clauses = []
        participating_tables = {source}

    parts: list[str] = []

    # --- SELECT clause ---------------------------------------------------
    select_exprs: list[str] = []

    metrics = ir.get("metrics", [])
    dimensions = ir.get("dimensions", [])
    group_by = ir.get("group_by", [])

    if metrics:
        select_exprs.extend(
            _compile_metric(
                m,
                participating_tables=participating_tables,
                has_joins=has_joins,
            )
            for m in metrics
        )

    compiled_dims: list[str] = []
    if dimensions:
        compiled_dims = [
            _compile_column_ref(
                d,
                participating_tables=participating_tables,
                has_joins=has_joins,
            )
            for d in dimensions
        ]
        select_exprs.extend(compiled_dims)

    # Auto-include group_by columns in SELECT when they aren't already
    # covered by dimensions — SQL requires grouped columns to appear
    # in SELECT, and it's what users expect in results.
    compiled_dims_set = set(compiled_dims)
    compiled_group_by: list[str] = []
    for g in group_by:
        compiled_g = _compile_column_ref(
            g,
            participating_tables=participating_tables,
            has_joins=has_joins,
        )
        compiled_group_by.append(compiled_g)
        if compiled_g not in compiled_dims_set:
            select_exprs.append(compiled_g)
            compiled_dims_set.add(compiled_g)

    # If nothing explicit was requested, select everything (preview/lookup
    # without explicit dimensions).
    if not select_exprs:
        select_exprs.append("*")

    parts.append("SELECT " + ", ".join(select_exprs))

    # --- FROM / JOIN clauses ---------------------------------------------
    if has_joins:
        parts.append(f"FROM {_quote(source)}")
        parts.extend(join_clauses)
    else:
        # Single-table queries always bind to the ephemeral "data" view.
        parts.append('FROM "data"')

    # --- WHERE clause ----------------------------------------------------
    filters = ir.get("filters", [])
    if filters:
        where_clauses = [
            _compile_filter(
                f,
                participating_tables=participating_tables,
                has_joins=has_joins,
            )
            for f in filters
        ]
        parts.append("WHERE " + " AND ".join(where_clauses))

    # --- GROUP BY --------------------------------------------------------
    if compiled_group_by:
        parts.append("GROUP BY " + ", ".join(compiled_group_by))

    # --- ORDER BY --------------------------------------------------------
    order_by = ir.get("order_by", [])
    if order_by:
        clauses: list[str] = []
        for o in order_by:
            direction = str(o["direction"]).upper()
            if direction not in _VALID_ORDER_DIRECTIONS:
                raise ValueError(f"Unsupported ORDER BY direction: {o['direction']!r}")
            col_expr = _compile_column_ref(
                o["column"],
                participating_tables=participating_tables,
                has_joins=has_joins,
            )
            clauses.append(f"{col_expr} {direction}")
        parts.append("ORDER BY " + ", ".join(clauses))

    # --- LIMIT -----------------------------------------------------------
    limit = ir.get("limit")
    if limit is not None:
        parts.append(f"LIMIT {int(limit)}")

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

class ComplexityCapError(Exception):
    """Raised when a query exceeds a complexity cap (row count, join count, memory, timeout)."""


class QueryTimeoutError(ComplexityCapError):
    """Raised when a DuckDB query exceeds the configured execution timeout."""


class FileLoadError(Exception):
    """Raised when the source data file cannot be loaded (I/O / parse error).

    Distinct from duckdb.Error (SQL execution failure) so callers can decide
    whether to attempt LLM-based repair (only useful for SQL errors, not I/O).
    """


def _load_dataframe_from_bytes(
    file_bytes: bytes,
    source_sheet: str | None,
) -> pd.DataFrame:
    """Load file bytes into a DataFrame using the shared bounded parsers.

    For CSV (source_sheet is None): validates CSV column-count limit before
    calling pandas read_csv with UTF-8 / latin-1 fallback.

    For Excel (source_sheet is the exact sheet name): validates archive/XML
    bounds via `open_validated_workbook` (guaranteeing workbook closure) and
    uses `_sheet_to_dataframe` with merged-cell and dimension caps.

    Raises:
        FileLoadError: if the file cannot be loaded (bad format, missing
            sheet, encoding failure, resource-limit violation, etc.).
    """
    if source_sheet is None:
        # Guard against binary .xlsx (ZIP) bytes passed without source_sheet
        # (e.g. a legacy catalog_tables row uploaded before source_sheet existed).
        if file_bytes[:4] == b"PK\x03\x04":
            raise FileLoadError(
                "Excel workbook is missing source_sheet metadata and cannot be loaded as CSV."
            )
        # --- CSV path (shared column-count limit + UTF-8/latin-1 decode) ---
        try:
            text = decode_csv_bytes(file_bytes)
            validate_csv_header_columns(text)
        except CSVValidationError as exc:
            raise FileLoadError(str(exc)) from exc
        try:
            df = pd.read_csv(io.StringIO(text))
        except Exception as exc:
            raise FileLoadError("CSV parsing failed: file is malformed or unreadable.") from exc
        if df.empty or len(df.columns) == 0:
            raise FileLoadError("CSV is empty or has no columns.")
        if len(df.columns) > settings.max_csv_columns:
            raise FileLoadError(
                f"CSV exceeds maximum allowed column count ({settings.max_csv_columns:,})."
            )
        df.columns = [str(c).strip() for c in df.columns]
        return df

    else:
        # --- Excel path — shared bounded validation + guaranteed close ----
        from app.ingestion.excel_parser import _sheet_to_dataframe

        try:
            with open_validated_workbook(file_bytes) as wb:
                if source_sheet not in wb.sheetnames:
                    raise FileLoadError(
                        f"Sheet '{source_sheet}' not found in workbook."
                    )

                ws = wb[source_sheet]
                if ws.sheet_state != "visible":
                    raise FileLoadError(
                        f"Sheet '{source_sheet}' is hidden and cannot be queried."
                    )

                df = _sheet_to_dataframe(ws, source_sheet)
                if df is None:
                    raise FileLoadError(
                        f"Sheet '{source_sheet}' is empty or could not be parsed."
                    )
                return df
        except FileLoadError:
            raise
        except ExcelValidationError as exc:
            raise FileLoadError(f"Could not open Excel workbook: {exc}") from exc
        except Exception as exc:
            raise FileLoadError("Could not open Excel workbook.") from exc


def _create_hardened_connection(
    *,
    memory_limit_mb: int,
    threads: int,
) -> duckdb.DuckDBPyConnection:
    """Create an isolated, hardened in-memory DuckDB connection (P0-6).

    Configures memory and thread caps, disables external filesystem/network
    access and automatic/community/unsigned extension installation/loading,
    disables disk temp spilling, and locks configuration against runtime SQL
    tampering.
    """
    if memory_limit_mb < 1:
        raise ValueError("DuckDB memory_limit_mb must be >= 1.")
    if threads < 1:
        raise ValueError("DuckDB threads must be >= 1.")
    return duckdb.connect(
        ":memory:",
        config={
            "memory_limit": f"{int(memory_limit_mb)}MB",
            "threads": int(threads),
            "enable_external_access": False,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "allow_unsigned_extensions": False,
            "allow_community_extensions": False,
            "max_temp_directory_size": "0B",
            "lock_configuration": True,
        },
    )


def _execute_in_duckdb(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    timeout_seconds: int | float,
    max_returned_rows: int,
) -> dict[str, Any]:
    """Run ``sql`` against a DuckDB connection with bounded fetching, timeout
    cancellation, and synchronized single-close cleanup.

    Note: ``max_returned_rows`` caps fetched output rows via ``fetchmany`` and
    makes truncation explicit; it is NOT relied upon to protect against
    intermediate join explosion (which is bounded by ``max_query_joins``,
    ``max_rows_scanned``, ``memory_limit``, ``max_temp_directory_size='0B'``,
    ``threads=1``, and ``timeout_seconds``).

    This helper takes ownership of closing ``con`` so that a timed-out query
    never races ``con.close()`` concurrently with an unwinding worker thread.
    """
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0.")
    if max_returned_rows < 1:
        raise ValueError("max_returned_rows must be >= 1.")

    result_container: dict[str, Any] = {}
    error_container: list[Exception] = []
    cancel_event = threading.Event()
    close_lock = threading.Lock()
    state = {"timed_out": False, "closed": False}

    def _safe_close_once() -> None:
        with close_lock:
            if state["closed"]:
                return
            state["closed"] = True
        try:
            con.close()
        except Exception:
            pass

    def _run_query() -> None:
        try:
            if cancel_event.is_set():
                return
            cursor = con.execute(sql)
            columns = [desc[0] for desc in (cursor.description or [])]
            # Bounded fetch: request one extra row to detect truncation without
            # materializing an unbounded result set in Python memory.
            fetched = cursor.fetchmany(max_returned_rows + 1)
            truncated = len(fetched) > max_returned_rows
            rows = fetched[:max_returned_rows]
            result_container["columns"] = columns
            result_container["rows"] = [list(row) for row in rows]
            if truncated:
                result_container["truncated"] = True
                result_container["max_returned_rows"] = max_returned_rows
        except duckdb.OutOfMemoryException as exc:
            error_container.append(
                ComplexityCapError(
                    "Query exceeded the configured memory limit. "
                    "Try a simpler query or add filters."
                )
            )
        except Exception as exc:
            error_container.append(exc)
        finally:
            # If the caller already timed out and handed off cleanup, close
            # the connection now that execution has safely unwound.
            should_close = False
            with close_lock:
                if state["timed_out"] and not state["closed"]:
                    state["closed"] = True
                    should_close = True
            if should_close:
                try:
                    con.close()
                except Exception:
                    pass

    thread = threading.Thread(target=_run_query, daemon=True)
    thread.start()
    thread.join(timeout=timeout_seconds)

    if thread.is_alive():
        cancel_event.set()
        # Repeatedly nudge interrupt across short joins so DuckDB aborts
        # promptly even if the interrupt arrives right at statement start.
        for _ in range(10):
            try:
                con.interrupt()
            except Exception:
                pass
            thread.join(timeout=0.2)
            if not thread.is_alive():
                break

        with close_lock:
            if thread.is_alive():
                # Hand off cleanup to worker's finally block to avoid closing
                # the connection concurrently while C++ execution unwinds.
                state["timed_out"] = True
                close_here = False
            else:
                close_here = not state["closed"]
                state["closed"] = True
        if close_here:
            try:
                con.close()
            except Exception:
                pass

        raise QueryTimeoutError(
            f"Query exceeded the {timeout_seconds}s timeout. "
            f"Try a simpler query or reduce the dataset size."
        )

    _safe_close_once()

    if error_container:
        raise error_container[0]

    return result_container


def execute_query(
    sql: str,
    file_bytes: bytes,
    *,
    source_sheet: str | None = None,
    max_rows: int | None = None,
    timeout_seconds: int | float | None = None,
    max_returned_rows: int | None = None,
    memory_limit_mb: int | None = None,
    threads: int | None = None,
) -> dict[str, Any]:
    """Execute a compiled SQL query against CSV or Excel data using DuckDB.

    1. Runs safety_validator.validate_sql_safety(sql) — NEVER skip.
    2. Loads the file bytes into a pandas DataFrame via _load_dataframe_from_bytes:
       - CSV  (source_sheet=None)       : column-bounded read_csv with UTF-8/latin-1 fallback.
       - Excel (source_sheet='SheetName'): shared bounded validation + openpyxl.
    3. Enforces input row-count cap BEFORE DuckDB execution.
    4. Creates a hardened in-memory DuckDB connection (memory, threads, no external
       access, no extension auto-install/load, locked config).
    5. Executes with timeout cancellation and bounded ``fetchmany`` output cap.

    Returns:
        Dict with ``columns`` and ``rows`` (and ``truncated=True``,
        ``max_returned_rows`` when output exceeds the returned-row limit).
    """
    if max_rows is None:
        max_rows = settings.max_rows_scanned
    if timeout_seconds is None:
        timeout_seconds = settings.query_timeout_seconds
    if max_returned_rows is None:
        max_returned_rows = settings.max_returned_rows
    if memory_limit_mb is None:
        memory_limit_mb = settings.duckdb_memory_limit_mb
    if threads is None:
        threads = settings.duckdb_threads

    # --- Step 1: safety check (NON-NEGOTIABLE) ----------------------------
    validate_sql_safety(sql)

    # --- Step 2: load into DataFrame (raises FileLoadError — do not repair)
    df = _load_dataframe_from_bytes(file_bytes, source_sheet)

    # --- Step 3: row-count cap (L4.4) -------------------------------------
    row_count = len(df)
    if row_count > max_rows:
        raise ComplexityCapError(
            f"Source data has {row_count:,} rows, which exceeds the "
            f"maximum of {max_rows:,} rows. Reduce the dataset size "
            f"or increase the row cap."
        )

    # --- Step 4: hardened DuckDB connection + bounded execution -----------
    con = _create_hardened_connection(
        memory_limit_mb=memory_limit_mb,
        threads=threads,
    )
    try:
        con.register("data", df)
    except Exception:
        con.close()
        raise
    return _execute_in_duckdb(con, sql, timeout_seconds, max_returned_rows)


def execute_multi_table_query(
    sql: str,
    tables: Mapping[str, TableSource],
    *,
    max_rows: int | None = None,
    timeout_seconds: int | float | None = None,
    max_returned_rows: int | None = None,
    max_joins: int | None = None,
    memory_limit_mb: int | None = None,
    threads: int | None = None,
) -> dict[str, Any]:
    """Execute a compiled multi-table SQL query against authorized TableSources.

    1. Runs ``safety_validator.validate_sql_safety(sql)`` — NEVER skip.
    2. Enforces ``max_joins`` (both participating table count and SQL JOIN count)
       BEFORE loading data or creating DuckDB views.
    3. Loads each participating table into a pandas DataFrame (CSV or Excel).
    4. Enforces total input row-count cap across all participating tables.
    5. Registers each authorized table in a hardened in-memory DuckDB connection
       (memory cap, single thread, external access & extensions disabled).
    6. Executes with timeout cancellation and bounded ``fetchmany`` output cap.

    Callers MUST authorize every table's workspace ownership and Storage access
    before passing ``tables`` here.
    """
    if max_rows is None:
        max_rows = settings.max_rows_scanned
    if timeout_seconds is None:
        timeout_seconds = settings.query_timeout_seconds
    if max_returned_rows is None:
        max_returned_rows = settings.max_returned_rows
    if max_joins is None:
        max_joins = settings.max_query_joins
    if memory_limit_mb is None:
        memory_limit_mb = settings.duckdb_memory_limit_mb
    if threads is None:
        threads = settings.duckdb_threads

    # --- Step 1: safety check (NON-NEGOTIABLE) ----------------------------
    validate_sql_safety(sql)

    if not tables:
        raise ValueError("execute_multi_table_query requires at least one table.")

    # --- Step 1.5: enforce join count cap (P0-6) --------------------------
    sql_join_count = len(_JOIN_KEYWORD_RE.findall(sql))
    if sql_join_count > max_joins or len(tables) > (max_joins + 1):
        raise ComplexityCapError(
            f"Query exceeds the maximum allowed limit of {max_joins} joins."
        )

    # --- Step 2: load all participating DataFrames ------------------------
    dataframes: dict[str, pd.DataFrame] = {}
    total_rows = 0
    for table_name, source in tables.items():
        if not isinstance(table_name, str) or not table_name.strip():
            raise ValueError(f"Invalid table name in execution sources: {table_name!r}")
        df = _load_dataframe_from_bytes(source.file_bytes, source.source_sheet)
        dataframes[table_name] = df
        total_rows += len(df)

    # --- Step 3: complexity row-count cap across participating tables -----
    if total_rows > max_rows:
        raise ComplexityCapError(
            f"Participating tables have {total_rows:,} total rows, which exceeds the "
            f"maximum of {max_rows:,} rows. Reduce the dataset size "
            f"or increase the row cap."
        )

    # --- Step 4: register all views in hardened DuckDB & execute ----------
    con = _create_hardened_connection(
        memory_limit_mb=memory_limit_mb,
        threads=threads,
    )
    try:
        for table_name, df in dataframes.items():
            con.register(table_name, df)
    except Exception:
        con.close()
        raise
    return _execute_in_duckdb(con, sql, timeout_seconds, max_returned_rows)
