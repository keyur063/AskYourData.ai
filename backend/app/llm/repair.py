"""
Query repair — L6.1 (Session 6); extended in P2.3 to preserve workspace
join safety and multi-table execution bounds during bounded repair.

On DuckDB execution error, sends the error + original IR back to the LLM
for one repair attempt (capped by settings.max_query_repair_attempts).

If the repair succeeds, returns the fixed IR. If it fails, raises with
both the original and repair error for a clear user-facing message.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any

import duckdb

from app.core.config import settings
from app.core.logging import get_logger
from app.execution.duckdb_backend import (
    compile_ir,
    execute_multi_table_query,
    execute_query,
    ComplexityCapError,
    FileLoadError,
    JoinCompilationError,
    TableSource,
)
from app.execution.safety_validator import (
    JoinSafetyError,
    SQLSafetyError,
    validate_join_safety,
)
from app.ir.validator import validate_ir, IRValidationError
from app.llm.adapters.groq_adapter import GroqAdapter
from app.llm.provider_interface import LLMProviderError, LLMValidationError

logger = get_logger(__name__)

# JSON Schema for the repair response — same as planner output
# (imported lazily to avoid circular dependency issues).
_REPAIR_SCHEMA: dict[str, Any] | None = None


def _get_repair_schema() -> dict[str, Any]:
    global _REPAIR_SCHEMA
    if _REPAIR_SCHEMA is None:
        import json as _json
        from pathlib import Path
        schema_path = Path(__file__).parent / "schemas" / "query_planning_output.schema.json"
        with open(schema_path, "r", encoding="utf-8") as f:
            _REPAIR_SCHEMA = _json.load(f)
    return _REPAIR_SCHEMA


_REPAIR_SYSTEM_PROMPT = """\
You are a SQL query repair assistant. A previous query plan produced an IR \
(intermediate representation) that compiled to SQL, but execution failed with \
an error.

Your job: fix the IR so it produces valid SQL that will execute successfully.

Rules:
1. Output ONLY valid JSON — no markdown, no commentary.
2. Keep ir_version "1.2" and kind "structured".
3. Fix the specific error described below. Common fixes:
   - Wrong column name → use the correct name from the column list.
   - Ambiguous column in a join → qualify as "table_name.column_name".
   - Invalid aggregation on a text column → remove the metric or change column.
   - Missing GROUP BY → add the appropriate group_by columns.
4. Do NOT change the intent of the original query or reference tables outside the provided schema.
5. Set confidence to reflect how sure you are the fix is correct.
"""


def attempt_repair(
    user_id: str,
    original_ir: dict[str, Any],
    original_sql: str,
    error_message: str,
    columns_description: str,
    file_bytes: bytes | None = None,
    source_sheet: str | None = None,
    *,
    workspace_id: str | None = None,
    authorized_tables: Sequence[Mapping[str, Any]] | None = None,
    table_sources: Mapping[str, TableSource] | None = None,
    known_relationships: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attempt to repair a failed query IR via one LLM call.

    Args:
        user_id: UUID of the calling user (for BYOK key lookup).
        original_ir: The IR that failed.
        original_sql: The compiled SQL that failed.
        error_message: The DuckDB error message.
        columns_description: Column metadata for context.
        file_bytes: Raw file bytes (.csv or .xlsx) for single-table re-execution.
        source_sheet: Exact Excel sheet name (None for CSV tables).
        workspace_id: Authenticated workspace UUID (for join safety re-validation).
        authorized_tables: Authorized workspace catalog tables for join safety.
        table_sources: Already-authorized in-memory TableSources for multi-table
            re-execution (repair may only access tables already authorized here).
        known_relationships: Authorized workspace relationships for confidence checks.

    Returns:
        A dict with ``{"columns": ..., "rows": ..., "sql": ..., "ir": ...,
        "repaired": True}`` on successful repair.

    Raises:
        QueryRepairFailed: if the repair attempt also fails.
    """
    max_attempts = settings.max_query_repair_attempts

    logger.info(
        "Attempting query repair (max %d attempt(s)): error=%s",
        max_attempts, error_message[:200],
    )

    user_message = (
        f"Original IR:\n```json\n{json.dumps(original_ir, indent=2)}\n```\n\n"
        f"Compiled SQL:\n```sql\n{original_sql}\n```\n\n"
        f"Execution error:\n```\n{error_message}\n```\n\n"
        f"Available columns: {columns_description}\n\n"
        f"Fix the IR to resolve this error."
    )

    messages = [
        {"role": "system", "content": _REPAIR_SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

    adapter = GroqAdapter()

    last_error = error_message
    for attempt in range(1, max_attempts + 1):
        logger.info("Repair attempt %d/%d", attempt, max_attempts)

        try:
            repaired_ir = adapter.generate(
                user_id=user_id,
                purpose="query_repair",
                messages=messages,
                output_schema=_get_repair_schema(),
                workspace_id=workspace_id,
            )
        except (LLMProviderError, LLMValidationError) as exc:
            last_error = f"Repair LLM call failed: {exc}"
            logger.warning("Repair LLM call failed on attempt %d: %s", attempt, exc)
            continue

        # Validate the repaired IR (strip confidence — it's a planner
        # field, not part of the query IR schema).
        ir_for_validation = {k: v for k, v in repaired_ir.items() if k != "confidence"}
        try:
            validate_ir(ir_for_validation)
        except IRValidationError as exc:
            last_error = f"Repaired IR failed validation: {exc}"
            logger.warning("Repaired IR invalid on attempt %d: %s", attempt, exc)
            continue

        repaired_has_joins = bool(repaired_ir.get("joins"))

        # Re-enforce workspace & catalog join safety on repaired IR
        participating_tables: list[str] | None = None
        if workspace_id is not None and authorized_tables is not None:
            try:
                participating_tables = validate_join_safety(
                    ir_for_validation,
                    workspace_id=workspace_id,
                    authorized_tables=authorized_tables,
                    strict_columns=repaired_has_joins,
                )
            except JoinSafetyError as exc:
                last_error = (
                    f"Repaired IR failed workspace/join safety ({exc.reason_code})."
                )
                logger.warning(
                    "Repaired IR failed join safety on attempt %d: reason=%s",
                    attempt,
                    exc.reason_code,
                )
                continue

        # Compile
        try:
            repaired_sql = compile_ir(
                ir_for_validation,
                known_relationships=known_relationships,
            )
        except (JoinCompilationError, ValueError) as exc:
            last_error = f"Repaired IR failed compilation: {exc}"
            logger.warning("Repaired IR failed compilation on attempt %d: %s", attempt, exc)
            continue

        # Execute (multi-table only against already-authorized table_sources)
        try:
            if repaired_has_joins:
                if not table_sources:
                    last_error = "Repaired multi-table query has no authorized table sources."
                    continue
                needed_tables = participating_tables or (
                    [repaired_ir["source"]] + [j["right"] for j in repaired_ir["joins"]]
                )
                missing = [t for t in needed_tables if t not in table_sources]
                if missing:
                    last_error = (
                        f"Repaired query referenced table(s) not authorized for this request: {missing}"
                    )
                    logger.warning("Repaired query referenced non-loaded table(s) on attempt %d", attempt)
                    continue
                scoped_sources = {t: table_sources[t] for t in needed_tables}
                result = execute_multi_table_query(repaired_sql, scoped_sources)
            else:
                if table_sources is not None:
                    if repaired_ir["source"] not in table_sources:
                        last_error = (
                            "Repaired single-table query referenced a table not "
                            "authorized for this request."
                        )
                        logger.warning(
                            "Repaired single-table query referenced non-loaded table on attempt %d",
                            attempt,
                        )
                        continue
                    src = table_sources[repaired_ir["source"]]
                    result = execute_query(
                        repaired_sql,
                        src.file_bytes,
                        source_sheet=src.source_sheet,
                    )
                elif file_bytes is not None:
                    result = execute_query(
                        repaired_sql,
                        file_bytes,
                        source_sheet=source_sheet,
                    )
                else:
                    last_error = "Repaired single-table query has no authorized file bytes."
                    continue
        except (FileLoadError, OSError, duckdb.IOException):
            # Never loop on file-loading / I/O errors; propagate to caller.
            raise
        except (SQLSafetyError, ComplexityCapError, Exception) as exc:
            last_error = f"Repaired query still failed: {exc}"
            logger.warning("Repaired query failed on attempt %d: %s", attempt, exc)
            continue

        # Success!
        logger.info("Repair succeeded on attempt %d", attempt)
        repaired_out: dict[str, Any] = {
            "columns": result["columns"],
            "rows": result["rows"],
            "sql": repaired_sql,
            "ir": repaired_ir,
            "confidence": repaired_ir.get("confidence", 0.0),
            "repaired": True,
        }
        if result.get("truncated"):
            repaired_out["truncated"] = True
            repaired_out["max_returned_rows"] = result.get("max_returned_rows")
        return repaired_out

    # All attempts exhausted
    raise QueryRepairFailed(
        original_sql=original_sql,
        original_error=error_message,
        repair_error=last_error,
    )


class QueryRepairFailed(Exception):
    """Raised when all repair attempts fail."""

    def __init__(self, original_sql: str, original_error: str, repair_error: str):
        self.original_sql = original_sql
        self.original_error = original_error
        self.repair_error = repair_error
        super().__init__(
            f"Query failed and repair attempt also failed.\n"
            f"Original error: {original_error}\n"
            f"Repair error: {repair_error}"
        )
