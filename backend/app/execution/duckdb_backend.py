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
import threading
from typing import Any

import duckdb
import pandas as pd

from app.execution.safety_validator import validate_sql_safety


# ---------------------------------------------------------------------------
# Constants & Exceptions
# ---------------------------------------------------------------------------

MIN_JOIN_RELATIONSHIP_CONFIDENCE = 0.5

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
) -> tuple[list[str], set[str]]:
    """Compile the IR ``joins`` array into SQL JOIN clauses.

    Returns ``(join_clauses, participating_tables)``.
    """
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
    """Raised when a query exceeds a complexity cap (row count, timeout)."""


class FileLoadError(Exception):
    """Raised when the source data file cannot be loaded (I/O / parse error).

    Distinct from duckdb.Error (SQL execution failure) so callers can decide
    whether to attempt LLM-based repair (only useful for SQL errors, not I/O).
    """


def _load_dataframe_from_bytes(
    file_bytes: bytes,
    source_sheet: str | None,
) -> pd.DataFrame:
    """Load file bytes into a DataFrame using the correct parser.

    For CSV (source_sheet is None): pandas read_csv with UTF-8 / latin-1
    fallback, matching the ingestion parser.

    For Excel (source_sheet is the exact sheet name): openpyxl with the same
    merged-cell un-merging and offset-header detection used during ingestion,
    so column names at query time are identical to what was catalogued.

    Raises:
        FileLoadError: if the file cannot be loaded (bad format, missing
            sheet, encoding failure, etc.).
    """
    if source_sheet is None:
        # Guard against binary .xlsx (ZIP) bytes passed without source_sheet
        # (e.g. a legacy catalog_tables row uploaded before source_sheet existed).
        if file_bytes[:4] == b"PK\x03\x04":
            raise FileLoadError(
                "Excel workbook is missing source_sheet metadata and cannot be loaded as CSV."
            )
        # --- CSV path (identical to ingestion parser logic) ---------------
        text: str | None = None
        for encoding in ("utf-8", "latin-1"):
            try:
                text = file_bytes.decode(encoding)
                break
            except (UnicodeDecodeError, ValueError):
                continue
        if text is None:
            raise FileLoadError("Could not decode CSV file — unsupported character encoding.")
        try:
            df = pd.read_csv(io.StringIO(text))
        except Exception as exc:
            raise FileLoadError(f"CSV parsing failed: {exc}") from exc
        if df.empty or len(df.columns) == 0:
            raise FileLoadError("CSV is empty or has no columns.")
        df.columns = [str(c).strip() for c in df.columns]
        return df

    else:
        # --- Excel path — reuse ingestion logic exactly -------------------
        # Import here to avoid circular imports at module level.
        import openpyxl
        from app.ingestion.excel_parser import _sheet_to_dataframe

        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        except Exception as exc:
            raise FileLoadError(f"Could not open Excel workbook: {exc}") from exc

        if source_sheet not in wb.sheetnames:
            raise FileLoadError(
                f"Sheet '{source_sheet}' not found in workbook. "
                f"Available sheets: {wb.sheetnames}"
            )

        ws = wb[source_sheet]
        if ws.sheet_state != "visible":
            raise FileLoadError(f"Sheet '{source_sheet}' is hidden and cannot be queried.")

        df = _sheet_to_dataframe(ws, source_sheet)
        if df is None:
            raise FileLoadError(f"Sheet '{source_sheet}' is empty or could not be parsed.")
        return df


def _execute_in_duckdb(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Run ``sql`` against an already-populated DuckDB connection with timeout."""
    result_container: dict[str, Any] = {}
    error_container: list[Exception] = []

    def _run_query():
        try:
            result = con.execute(sql)
            columns = [desc[0] for desc in result.description]
            rows = result.fetchall()
            result_container["columns"] = columns
            result_container["rows"] = [list(row) for row in rows]
        except Exception as exc:
            error_container.append(exc)

    thread = threading.Thread(target=_run_query, daemon=True)
    thread.start()
    thread.join(timeout=timeout_seconds)

    if thread.is_alive():
        con.interrupt()
        thread.join(timeout=2)
        raise ComplexityCapError(
            f"Query exceeded the {timeout_seconds}s timeout. "
            f"Try a simpler query or reduce the dataset size."
        )

    if error_container:
        raise error_container[0]

    return result_container


def execute_query(
    sql: str,
    file_bytes: bytes,
    *,
    source_sheet: str | None = None,
    max_rows: int | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Execute a compiled SQL query against CSV or Excel data using DuckDB.

    1. Runs safety_validator.validate_sql_safety(sql) — NEVER skip.
    2. Loads the file bytes into a pandas DataFrame via _load_dataframe_from_bytes:
       - CSV  (source_sheet=None)       : read_csv with UTF-8/latin-1 fallback.
       - Excel (source_sheet='SheetName'): openpyxl with the same merged-cell
         and offset-header logic used at ingestion time.
    3. Registers the DataFrame as a DuckDB relation named ``"data"``.
    4. **Complexity caps (L4.4):** checks row count; executes with timeout.
    5. Returns ``{"columns": [...], "rows": [...]}``.

    Args:
        sql           : SQL string (output of compile_ir).
        file_bytes    : Raw file bytes from Supabase Storage (.csv or .xlsx).
        source_sheet  : None for CSV; exact sheet name for Excel.
        max_rows      : Override for max rows scanned (defaults to settings).
        timeout_seconds: Override for query timeout (defaults to settings).

    Returns:
        Dict with ``columns`` (list of column name strings) and ``rows``
        (list of row lists).

    Raises:
        SQLSafetyError    : if the SQL fails the safety check.
        FileLoadError     : if the data file cannot be loaded (I/O / parse).
                            Callers should NOT pass this to the LLM repair loop.
        ComplexityCapError: if rows exceed cap or query times out.
        duckdb.Error      : on DuckDB execution failures (SQL errors).
    """
    from app.core.config import settings

    if max_rows is None:
        max_rows = settings.max_rows_scanned
    if timeout_seconds is None:
        timeout_seconds = settings.query_timeout_seconds

    # --- Step 1: safety check (NON-NEGOTIABLE) ----------------------------
    validate_sql_safety(sql)

    # --- Step 2: load into DataFrame (raises FileLoadError — do not repair)
    df = _load_dataframe_from_bytes(file_bytes, source_sheet)

    # --- Step 3: register DataFrame with DuckDB (no temp files, no path leak)
    con = duckdb.connect(":memory:")
    try:
        con.register("data", df)

        # --- Step 3.5: row-count cap (L4.4) --------------------------------
        row_count = len(df)
        if row_count > max_rows:
            raise ComplexityCapError(
                f"Source data has {row_count:,} rows, which exceeds the "
                f"maximum of {max_rows:,} rows. Reduce the dataset size "
                f"or increase the row cap."
            )

        # --- Step 4: execute with timeout (L4.4) ---------------------------
        return _execute_in_duckdb(con, sql, timeout_seconds)
    finally:
        con.close()


def execute_multi_table_query(
    sql: str,
    tables: Mapping[str, TableSource],
    *,
    max_rows: int | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Execute a compiled multi-table SQL query against authorized TableSources.

    1. Runs ``safety_validator.validate_sql_safety(sql)`` — NEVER skip.
    2. Loads each participating table into a pandas DataFrame (CSV or Excel).
    3. Enforces total row-count cap across all participating tables.
    4. Registers each authorized table by its catalog name in an isolated
       in-memory DuckDB connection (no filesystem paths, no external attachments).
    5. Executes with timeout and returns ``{"columns": [...], "rows": [...]}``.

    Callers MUST authorize every table's workspace ownership and Storage access
    before passing ``tables`` here.
    """
    from app.core.config import settings

    if max_rows is None:
        max_rows = settings.max_rows_scanned
    if timeout_seconds is None:
        timeout_seconds = settings.query_timeout_seconds

    # --- Step 1: safety check (NON-NEGOTIABLE) ----------------------------
    validate_sql_safety(sql)

    if not tables:
        raise ValueError("execute_multi_table_query requires at least one table.")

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

    # --- Step 4: register all views & execute with timeout ----------------
    con = duckdb.connect(":memory:")
    try:
        for table_name, df in dataframes.items():
            con.register(table_name, df)
        return _execute_in_duckdb(con, sql, timeout_seconds)
    finally:
        con.close()
