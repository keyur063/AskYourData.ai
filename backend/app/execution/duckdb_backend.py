"""
DuckDB execution backend — compiles validated IR to SQL, executes it.

Implemented in ticket L4.3 (Session 4).
P2.1.2 extension: handles .xlsx source files via openpyxl (same pipeline
as ingestion) so the correct sheet and header-detection logic is used.

Flow (must follow this order every call):
  1. safety_validator.validate_sql_safety(sql)  ← NEVER skip
  2. Load data into a pandas DataFrame (CSV or xlsx sheet)
  3. complexity caps check (rows scanned, timeout) ← L4.4
  4. duckdb.execute(sql) against the in-memory DataFrame view
  5. Return results as {"columns": [...], "rows": [...]}
"""
from __future__ import annotations

import io
from typing import Any

import duckdb
import pandas as pd

from app.execution.safety_validator import validate_sql_safety


# ---------------------------------------------------------------------------
# IR → SQL compilation
# ---------------------------------------------------------------------------

def _quote(identifier: str) -> str:
    """Double-quote a SQL identifier, escaping embedded double-quotes."""
    return '"' + identifier.replace('"', '""') + '"'


def _compile_metric(metric: dict[str, Any]) -> str:
    """Compile a single metric dict to a SQL expression.

    Examples:
        {"column": "revenue", "aggregation": "SUM"}          → SUM("revenue")
        {"column": "id", "aggregation": "COUNT_DISTINCT"}     → COUNT(DISTINCT "id")
        {"column": "x", "aggregation": "AVG", "alias": "avg"} → AVG("x") AS "avg"
    """
    col = _quote(metric["column"])
    agg = metric["aggregation"]
    if agg == "COUNT_DISTINCT":
        expr = f"COUNT(DISTINCT {col})"
    else:
        expr = f"{agg}({col})"
    alias = metric.get("alias")
    if alias:
        expr += f" AS {_quote(alias)}"
    return expr


def _compile_filter(f: dict[str, Any]) -> str:
    """Compile a single filter dict to a SQL WHERE clause fragment."""
    col = _quote(f["column"])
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
    Numbers pass through as-is.  None becomes NULL.
    """
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def compile_ir(ir: dict[str, Any]) -> str:
    """Compile a validated structured IR dict into DuckDB SQL.

    Assumes ir has already been validated by ir.validator.validate_ir().
    The source table name from the IR is mapped to a DuckDB view/table
    named ``"data"`` at execution time (see execute_query), so this
    compiler emits ``FROM "data"`` regardless of the IR source name.

    Returns a SELECT statement string.
    """
    parts: list[str] = []

    # --- SELECT clause ---------------------------------------------------
    select_exprs: list[str] = []

    metrics = ir.get("metrics", [])
    dimensions = ir.get("dimensions", [])
    group_by = ir.get("group_by", [])

    if metrics:
        select_exprs.extend(_compile_metric(m) for m in metrics)
    if dimensions:
        select_exprs.extend(_quote(d) for d in dimensions)

    # Auto-include group_by columns in SELECT when they aren't already
    # covered by dimensions — SQL requires grouped columns to appear
    # in SELECT, and it's what users expect in results.
    dims_set = set(dimensions)
    for g in group_by:
        if g not in dims_set:
            select_exprs.append(_quote(g))

    # If nothing explicit was requested, select everything (preview/lookup
    # without explicit dimensions).
    if not select_exprs:
        select_exprs.append("*")

    parts.append("SELECT " + ", ".join(select_exprs))

    # --- FROM clause (always "data" — the ephemeral table name) ----------
    parts.append('FROM "data"')

    # --- WHERE clause ----------------------------------------------------
    filters = ir.get("filters", [])
    if filters:
        where_clauses = [_compile_filter(f) for f in filters]
        parts.append("WHERE " + " AND ".join(where_clauses))

    # --- GROUP BY --------------------------------------------------------
    if group_by:
        parts.append("GROUP BY " + ", ".join(_quote(g) for g in group_by))

    # --- ORDER BY --------------------------------------------------------
    order_by = ir.get("order_by", [])
    if order_by:
        clauses = [f"{_quote(o['column'])} {o['direction']}" for o in order_by]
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
    import threading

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
    finally:
        con.close()
