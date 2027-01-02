"""
Query router — POST /workspaces/{id}/query.

Implemented in tickets L5.4 (Session 5) + L6.1 repair loop (Session 6);
hardened in SH-1; extended in P2.3 for workspace-isolated multi-table joins.

Orchestrates the full pipeline:
  0. Write-intent pre-check (question-level)
  1. Primary table + file authorization via RLS & SH-1 Storage metadata checks
  1.5. Workspace catalog tables & relationships lookup via RLS (multi-table context)
  2. LLM planner (NL → IR, single-table or multi-table)
  3. Confidence check (L5.3 + P2.3.4 relationship confidence fallback)
  4. IR validation (L4.1 + P2.3.1 structured join validation)
  4.5. Join & workspace isolation safety check (P2.3.3 — BEFORE Storage access)
  5. IR → SQL compilation (L4.3 + P2.3.2) + SQL safety check (L4.2 — BEFORE Storage access)
  6. Authorized Storage fetch (SH-1 boundary, deduplicated by file_id)
  7. DuckDB execution with caps (L4.4 + P2.3.2 single- or multi-table)
  8. On genuine SQL error → one bounded repair attempt (L6.1 + P2.3.3 re-validation)
  9. Return results + generated SQL
"""
from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import re

import duckdb

from app.core.concurrency import ConcurrencyLimitExceededError, heavy_op_limiter
from app.core.config import settings
from app.core.logging import get_logger
from app.core.rate_limit import enforce_user_limit
from app.core.security import CurrentUser, require_user
from app.catalog.service import (
    get_tables,
    get_table_with_columns,
    get_workspace_relationships,
    get_workspace_tables_with_columns,
)
from app.execution.duckdb_backend import (
    compile_ir,
    execute_multi_table_query,
    execute_query,
    ComplexityCapError,
    FileLoadError,
    JoinCompilationError,
    QueryTimeoutError,
    TableSource,
)
from app.execution.safety_validator import (
    JoinSafetyError,
    SQLSafetyError,
    validate_join_safety,
    validate_sql_safety,
)
from app.ingestion.storage import (
    AuthorizedStorageObject,
    StoragePathValidationError,
    authorize_storage_object,
    fetch_file,
    parse_canonical_uuid,
)
from app.ir.validator import validate_ir, IRValidationError
from app.llm.confidence import check_confidence
from app.llm.planner import plan_query
from app.llm.provider_interface import LLMProviderError, LLMValidationError
from app.llm.repair import attempt_repair, QueryRepairFailed
from app.query_pipeline.history import (
    QueryHistoryListResponse,
    WorkspaceNotFoundError,
    list_query_history,
    save_query_history,
)

logger = get_logger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    table_id: str = Field(..., description="Catalog table ID to query against.")


class QueryResponse(BaseModel):
    request_id: UUID | None = None
    columns: list[str]
    rows: list[list[Any]]
    sql: str
    confidence: float
    ir: dict[str, Any] | None = None
    repaired: bool = False
    truncated: bool = False
    max_returned_rows: int | None = None
    history_saved: bool = False


class FallbackResponse(BaseModel):
    fallback: bool = True
    message: str
    confidence: float


# ---------------------------------------------------------------------------
# Write-intent pre-check — rejects questions that ask for mutations.
#
# The safety validator (L4.2) already blocks write keywords in compiled SQL.
# This layer catches the case where the LLM silently answers a mutation
# question with a SELECT (e.g. "delete all North rows" → returns those rows
# instead of refusing). We reject at the question level so the user gets
# a clear message, not a confusing silent SELECT.
# ---------------------------------------------------------------------------
_WRITE_INTENT_KEYWORDS: frozenset[str] = frozenset({
    "delete", "drop", "insert", "update", "alter", "truncate",
    "remove", "erase", "destroy", "wipe",
})
_WRITE_INTENT_RE = re.compile(
    r"\b(" + "|".join(re.escape(kw) for kw in sorted(_WRITE_INTENT_KEYWORDS)) + r")\b",
    re.IGNORECASE,
)

# Strip server filesystem paths (Windows drive paths & Unix system/temp paths)
# and accidental credential/token patterns before returning any error string.
_SERVER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s'\"<>|]+|/(?:tmp|var|home|Users|app|opt|etc|usr|private)[/][^\s'\"<>|]+)"
)
_SENSITIVE_TOKEN_RE = re.compile(
    r"(?:gsk_[A-Za-z0-9_-]{8,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*)*|postgres(?:ql)?://[^\s'\"<>]+|Bearer\s+[A-Za-z0-9._~+/-]+=*)",
    re.IGNORECASE,
)


def _sanitize_error_for_client(message: str) -> str:
    """Remove server filesystem paths and credential tokens before returning to client."""
    cleaned = _SERVER_PATH_RE.sub("[redacted-path]", message)
    return _SENSITIVE_TOKEN_RE.sub("[redacted-secret]", cleaned)


def _authorize_workspace_file(
    ws_id: str,
    canonical_file_id: str,
    jwt: str,
    *,
    table_id: str,
) -> AuthorizedStorageObject:
    """Retrieve and authorize a workspace file record via RLS + SH-1 checks."""
    from app.core.supabase_client import rls_client

    try:
        file_resp = (
            rls_client(jwt)
            .table("files")
            .select("id, workspace_id, filename, content_hash, storage_path, state")
            .eq("id", canonical_file_id)
            .eq("workspace_id", ws_id)
            .maybe_single()
            .execute()
        )
    except Exception as exc:
        logger.error(
            "Source file metadata lookup failed ws=%s table=%s file=%s err_type=%s",
            ws_id, table_id, canonical_file_id, type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not load the source data file. Please try again or re-upload the file.",
        ) from exc

    file_row = getattr(file_resp, "data", None) if file_resp is not None else None
    if not isinstance(file_row, dict):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source file not found.",
        )

    returned_file_id = parse_canonical_uuid(file_row.get("id"))
    returned_file_ws = parse_canonical_uuid(file_row.get("workspace_id"))
    if returned_file_id != canonical_file_id or returned_file_ws != ws_id:
        logger.warning(
            "Source file identity mismatch ws=%s table=%s file=%s",
            ws_id, table_id, canonical_file_id,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source file not found.",
        )

    if file_row.get("state") != "READY":
        logger.warning(
            "Source file not in READY state ws=%s table=%s file=%s",
            ws_id, table_id, canonical_file_id,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Source file is not ready for querying.",
        )

    try:
        return authorize_storage_object(
            workspace_id=ws_id,
            file_id=canonical_file_id,
            storage_path=file_row.get("storage_path"),
            expected_content_hash=file_row.get("content_hash"),
            expected_filename=file_row.get("filename"),
        )
    except StoragePathValidationError as exc:
        logger.error(
            "Invalid source file storage metadata ws=%s table=%s file=%s reason=%s",
            ws_id, table_id, canonical_file_id, exc.reason_code,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not load the source data file. Please re-upload the file.",
        ) from exc


def _load_authorized_workspace_context(
    ws_id: str,
    primary_table: dict[str, Any],
    primary_table_id: str,
    jwt: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load and validate workspace tables + relationships via RLS.

    Guarantees:
      - Only tables with canonical IDs and matching ``workspace_id == ws_id``
        are returned.
      - The verified ``primary_table`` is always included.
      - Only relationships with ``workspace_id == ws_id`` connecting two
        distinct authorized tables in this workspace (on existing columns)
        are returned, enriched with ``source_table`` and ``target_table`` names.
    """
    try:
        raw_tables = get_workspace_tables_with_columns(ws_id, jwt)
        raw_relationships = get_workspace_relationships(ws_id, jwt)
    except Exception as exc:
        logger.error(
            "Workspace catalog/relationship lookup failed ws=%s table=%s err_type=%s",
            ws_id, primary_table_id, type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not load workspace schema metadata. Please try again.",
        ) from exc

    tables_by_id: dict[str, dict[str, Any]] = {primary_table_id: primary_table}
    for tbl in raw_tables:
        if not isinstance(tbl, dict):
            continue
        tid = parse_canonical_uuid(tbl.get("id"))
        tws = parse_canonical_uuid(tbl.get("workspace_id"))
        tfid = parse_canonical_uuid(tbl.get("file_id"))
        tname = tbl.get("name")
        if (
            tid is None
            or tws != ws_id
            or tfid is None
            or not isinstance(tname, str)
            or not tname.strip()
        ):
            continue
        if tid != primary_table_id:
            tables_by_id[tid] = tbl

    authorized_tables = list(tables_by_id.values())

    cols_by_table_id: dict[str, set[str]] = {
        tid: {
            col["name"]
            for col in (tbl.get("columns") or [])
            if isinstance(col, dict) and isinstance(col.get("name"), str)
        }
        for tid, tbl in tables_by_id.items()
    }

    resolved_relationships: list[dict[str, Any]] = []
    for rel in raw_relationships:
        if not isinstance(rel, dict):
            continue
        rws = parse_canonical_uuid(rel.get("workspace_id"))
        src_tid = parse_canonical_uuid(rel.get("source_table_id"))
        tgt_tid = parse_canonical_uuid(rel.get("target_table_id"))
        src_col = rel.get("source_column")
        tgt_col = rel.get("target_column")
        if (
            rws != ws_id
            or src_tid is None
            or tgt_tid is None
            or src_tid == tgt_tid
            or src_tid not in tables_by_id
            or tgt_tid not in tables_by_id
            or not isinstance(src_col, str)
            or not isinstance(tgt_col, str)
            or src_col not in cols_by_table_id[src_tid]
            or tgt_col not in cols_by_table_id[tgt_tid]
        ):
            continue
        resolved_relationships.append({
            **rel,
            "source_table": tables_by_id[src_tid]["name"],
            "target_table": tables_by_id[tgt_tid]["name"],
        })

    return authorized_tables, resolved_relationships


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

def _execute_query_pipeline_sync(
    *,
    ws_id: str,
    body: QueryRequest,
    current_user: CurrentUser,
) -> QueryResponse | FallbackResponse:
    """Synchronous query pipeline executed inside the bounded heavy-op pool."""
    # --- Step 1: Look up & verify primary catalog table + file (RLS) ------
    # Authorization and metadata validation MUST succeed before invoking
    # plan_query or any BYOK LLM call, and before privileged Storage access.
    requested_table_id = parse_canonical_uuid(body.table_id)
    if requested_table_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found in this workspace.",
        )

    table = get_table_with_columns(ws_id, requested_table_id, current_user.jwt)
    if not isinstance(table, dict):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found in this workspace.",
        )

    returned_table_id = parse_canonical_uuid(table.get("id"))
    returned_table_ws = parse_canonical_uuid(table.get("workspace_id"))
    if returned_table_id != requested_table_id or returned_table_ws != ws_id:
        logger.warning(
            "Catalog table identity mismatch ws=%s table=%s",
            ws_id, requested_table_id,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Table not found in this workspace.",
        )

    canonical_file_id = parse_canonical_uuid(table.get("file_id"))
    if canonical_file_id is None:
        logger.warning(
            "Catalog table missing valid file_id ws=%s table=%s",
            ws_id, requested_table_id,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source file not found.",
        )

    authorized_file = _authorize_workspace_file(
        ws_id,
        canonical_file_id,
        current_user.jwt,
        table_id=requested_table_id,
    )

    # --- Step 1.5: Load workspace catalog & relationships (RLS) -----------
    authorized_workspace_tables, resolved_relationships = _load_authorized_workspace_context(
        ws_id,
        table,
        requested_table_id,
        current_user.jwt,
    )
    other_tables = [
        t for t in authorized_workspace_tables
        if parse_canonical_uuid(t.get("id")) != requested_table_id
    ]
    tables_by_name: dict[str, dict[str, Any]] = {
        t["name"]: t for t in authorized_workspace_tables
    }

    table_name = table["name"]
    columns = table.get("columns", [])

    columns_description = ", ".join(
        f"{col['name']} ({col['data_type']})" for col in columns
    )

    # --- Step 2: Plan (NL → IR) -------------------------------------------
    try:
        if other_tables:
            ir = plan_query(
                user_id=current_user.user_id,
                question=body.question,
                table_name=table_name,
                columns_description=columns_description,
                workspace_id=ws_id,
                related_tables=other_tables,
                relationships=resolved_relationships,
            )
        else:
            ir = plan_query(
                user_id=current_user.user_id,
                question=body.question,
                table_name=table_name,
                columns_description=columns_description,
                workspace_id=ws_id,
            )
    except LLMProviderError as exc:
        logger.error("Planner failed ws=%s err_type=%s", ws_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"LLM service error: {exc}",
        ) from exc
    except LLMValidationError as exc:
        logger.warning("Planner output invalid ws=%s err_type=%s", ws_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Planner produced an invalid query plan. Please rephrase your question and try again.",
        ) from exc

    # --- Step 3: Confidence check (L5.3 + P2.3.4) -------------------------
    fallback = check_confidence(ir, relationships=resolved_relationships)
    if fallback is not None:
        return FallbackResponse(**fallback)

    # --- Step 4: Validate IR (L4.1 + P2.3.1) ------------------------------
    # Strip 'confidence' — it's a planner field, not in the IR schema.
    ir_for_validation = {k: v for k, v in ir.items() if k != "confidence"}
    try:
        validate_ir(ir_for_validation)
    except IRValidationError as exc:
        logger.warning("IR validation failed ws=%s err=%s", ws_id, exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"IR validation error: {exc}",
        ) from exc

    # --- Step 4.5: Join & workspace isolation safety check (P2.3.3) -------
    # MUST run before privileged Storage access or DuckDB execution.
    has_joins = bool(ir_for_validation.get("joins"))
    try:
        participating_tables = validate_join_safety(
            ir_for_validation,
            workspace_id=ws_id,
            authorized_tables=authorized_workspace_tables,
            strict_columns=has_joins,
        )
    except JoinSafetyError as exc:
        logger.warning(
            "Join safety rejected ws=%s table=%s reason=%s",
            ws_id, requested_table_id, exc.reason_code,
        )
        if exc.reason_code in ("cross_workspace_table", "unauthorized_table"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Query references an unauthorized table outside this workspace.",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Join safety validation failed: {exc}",
        ) from exc

    # --- Step 5: Compile IR → SQL (L4.3 + P2.3.2) + SQL safety (L4.2) -----
    try:
        sql = compile_ir(
            ir_for_validation,
            known_relationships=resolved_relationships if has_joins else None,
        )
    except (JoinCompilationError, ValueError) as exc:
        logger.warning(
            "IR compilation failed ws=%s table=%s err=%s",
            ws_id, requested_table_id, exc,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Query compilation error: {exc}",
        ) from exc

    try:
        validate_sql_safety(sql)
    except SQLSafetyError as exc:
        logger.error("Safety violation in generated SQL: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Generated SQL failed safety check: {exc}",
        ) from exc

    # --- Step 6: Authorize & Fetch ALL participating files (SH-1 boundary)
    authorized_files_by_id: dict[str, AuthorizedStorageObject] = {
        canonical_file_id: authorized_file,
    }
    table_file_ids: dict[str, str] = {}
    for tname in participating_tables:
        tbl_meta = tables_by_name[tname]
        tbl_fid = parse_canonical_uuid(tbl_meta.get("file_id"))
        tbl_tid = parse_canonical_uuid(tbl_meta.get("id")) or requested_table_id
        if tbl_fid is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Source file not found.",
            )
        if tbl_fid not in authorized_files_by_id:
            authorized_files_by_id[tbl_fid] = _authorize_workspace_file(
                ws_id,
                tbl_fid,
                current_user.jwt,
                table_id=tbl_tid,
            )
        table_file_ids[tname] = tbl_fid

    # Download each distinct authorized file once through the SH-1 boundary.
    file_bytes_by_id: dict[str, bytes] = {}
    for fid in dict.fromkeys(table_file_ids.values()):
        auth_obj = authorized_files_by_id[fid]
        try:
            file_bytes_by_id[fid] = fetch_file(
                workspace_id=auth_obj.workspace_id,
                file_id=auth_obj.file_id,
                storage_path=auth_obj.storage_path,
                expected_content_hash=auth_obj.content_hash,
                expected_filename=auth_obj.filename,
            )
        except Exception as exc:
            logger.error(
                "Source file fetch failed ws=%s table=%s file=%s err_type=%s",
                ws_id, requested_table_id, fid, type(exc).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Could not load the source data file. Please try again or re-upload the file.",
            ) from exc

    table_sources: dict[str, TableSource] = {
        tname: TableSource(
            file_bytes=file_bytes_by_id[table_file_ids[tname]],
            source_sheet=tables_by_name[tname].get("source_sheet"),
        )
        for tname in participating_tables
    }

    # --- Step 7: Execute (L4.2 safety + L4.3/P2.3.2 DuckDB + P0-6 caps) --
    try:
        if has_joins:
            result = execute_multi_table_query(sql, table_sources)
        else:
            primary_src = table_sources[participating_tables[0]]
            result = execute_query(
                sql,
                primary_src.file_bytes,
                source_sheet=primary_src.source_sheet,
            )
    except (FileLoadError, OSError, duckdb.IOException) as exc:
        logger.error(
            "File load failed ws=%s table=%s file=%s err_type=%s",
            ws_id, requested_table_id, canonical_file_id, type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not load the source data file. Please re-upload the file.",
        ) from exc
    except SQLSafetyError as exc:
        logger.error("Safety violation in generated SQL: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Generated SQL failed safety check: {exc}",
        ) from exc
    except QueryTimeoutError as exc:
        logger.warning("Query timed out ws=%s table=%s", ws_id, requested_table_id)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=str(exc),
        ) from exc
    except ComplexityCapError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(exc),
        ) from exc
    except Exception as exec_err:
        # --- Step 8: Repair attempt (L6.1) — genuine SQL errors only ------
        logger.warning(
            "Execution failed, attempting repair ws=%s table=%s err_type=%s",
            ws_id, requested_table_id, type(exec_err).__name__,
        )
        try:
            if has_joins:
                repair_cols_desc = "; ".join(
                    f"{tname}("
                    + ", ".join(
                        f"{c['name']} ({c['data_type']})"
                        for c in (tables_by_name[tname].get("columns") or [])
                    )
                    + ")"
                    for tname in participating_tables
                )
                repaired = attempt_repair(
                    user_id=current_user.user_id,
                    original_ir=ir,
                    original_sql=sql,
                    error_message=str(exec_err),
                    columns_description=repair_cols_desc,
                    workspace_id=ws_id,
                    authorized_tables=authorized_workspace_tables,
                    table_sources=table_sources,
                    known_relationships=resolved_relationships,
                )
            else:
                primary_src = table_sources[participating_tables[0]]
                repaired = attempt_repair(
                    user_id=current_user.user_id,
                    original_ir=ir,
                    original_sql=sql,
                    error_message=str(exec_err),
                    columns_description=columns_description,
                    file_bytes=primary_src.file_bytes,
                    source_sheet=primary_src.source_sheet,
                    workspace_id=ws_id,
                    authorized_tables=authorized_workspace_tables,
                    table_sources=table_sources,
                    known_relationships=resolved_relationships,
                )
            return QueryResponse(
                columns=repaired["columns"],
                rows=repaired["rows"],
                sql=repaired["sql"],
                confidence=repaired["confidence"],
                ir=repaired["ir"],
                repaired=True,
                truncated=bool(repaired.get("truncated", False)),
                max_returned_rows=repaired.get("max_returned_rows"),
            )
        except (FileLoadError, OSError, duckdb.IOException) as io_err:
            logger.error(
                "File load failed during repair ws=%s table=%s file=%s err_type=%s",
                ws_id, requested_table_id, canonical_file_id, type(io_err).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Could not load the source data file. Please re-upload the file.",
            ) from io_err
        except QueryRepairFailed as repair_err:
            logger.error(
                "Query failed and could not be repaired ws=%s table=%s",
                ws_id, requested_table_id,
            )
            safe_error = _sanitize_error_for_client(repair_err.original_error)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Query failed and could not be repaired.\n"
                    f"Original error: {safe_error}\n"
                    f"Attempted SQL: {repair_err.original_sql}"
                ),
            ) from repair_err

    # --- Step 9: Return results -------------------------------------------
    confidence = ir.get("confidence", 0.0)
    return QueryResponse(
        columns=result["columns"],
        rows=result["rows"],
        sql=sql,
        confidence=confidence,
        ir=ir,
        truncated=bool(result.get("truncated", False)),
        max_returned_rows=result.get("max_returned_rows"),
    )


@router.post(
    "/workspaces/{workspace_id}/query",
    response_model=QueryResponse | FallbackResponse,
)
async def query_workspace(
    workspace_id: UUID,
    body: QueryRequest,
    request: Request,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_user)],
):
    """Execute a natural-language query against workspace table(s).

    Full pipeline: rate-limit → write-intent check → bounded heavy-op execution
    (primary & workspace catalog auth → planner → confidence check → IR validation →
    join/workspace safety → SQL compilation & SQL safety → authorized Storage fetch →
    hardened DuckDB execution → optional bounded repair) → best-effort query
    history persistence (outside the heavy-op slot, successful queries only).
    """
    enforce_user_limit(
        "query",
        current_user.user_id,
        settings.rate_limit_queries_per_minute,
    )
    ws_id = str(workspace_id)

    # --- Step 0: Write-intent check (question-level) ----------------------
    m = _WRITE_INTENT_RE.search(body.question)
    if m:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This platform is read-only — '{m.group(0)}' operations are not "
                f"supported. Only questions that read or summarise data are allowed."
            ),
        )

    try:
        outcome = await heavy_op_limiter.run(
            _execute_query_pipeline_sync,
            ws_id=ws_id,
            body=body,
            current_user=current_user,
        )
    except ConcurrencyLimitExceededError as exc:
        logger.warning("Query rejected due to heavy-op saturation ws=%s", ws_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Server is busy processing other requests. Please retry shortly.",
            headers={"Retry-After": "5"},
        ) from exc

    if isinstance(outcome, QueryResponse):
        req_id_str = (
            parse_canonical_uuid(getattr(request.state, "request_id", None))
            or str(uuid4())
        )
        saved = await run_in_threadpool(
            save_query_history,
            request_id=req_id_str,
            workspace_id=ws_id,
            user_id=current_user.user_id,
            question=body.question,
            sql=outcome.sql,
            columns=outcome.columns,
            rows=outcome.rows,
            confidence=outcome.confidence,
            ir=outcome.ir,
            repaired=outcome.repaired,
            truncated=outcome.truncated,
            max_returned_rows=outcome.max_returned_rows,
        )
        outcome.request_id = UUID(req_id_str)
        outcome.history_saved = saved
        if outcome.truncated:
            response.headers["X-Result-Truncated"] = "true"
    return outcome


@router.get(
    "/workspaces/{workspace_id}/query-history",
    response_model=QueryHistoryListResponse,
)
async def get_workspace_query_history(
    workspace_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_user)],
    limit: int | None = Query(default=None),
):
    """Retrieve persisted successful query history for the authenticated user
    in the specified workspace (RLS-enforced, bounded, chronological order).
    """
    enforce_user_limit(
        "history_read",
        current_user.user_id,
        settings.rate_limit_history_reads_per_minute,
    )

    effective_limit = (
        settings.history_default_limit if limit is None else limit
    )
    if effective_limit < 1 or effective_limit > settings.history_max_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"limit must be between 1 and {settings.history_max_limit}."
            ),
        )

    ws_id = str(workspace_id)
    try:
        return await run_in_threadpool(
            list_query_history,
            workspace_id=ws_id,
            user_id=current_user.user_id,
            jwt=current_user.jwt,
            limit=effective_limit,
        )
    except WorkspaceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace not found or you are not a member.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Query history lookup failed ws=%s user=%s err_type=%s",
            ws_id,
            current_user.user_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not load query history. Please try again.",
        ) from exc

