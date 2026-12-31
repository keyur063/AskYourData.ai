"""
Files router — POST /workspaces/{id}/files, GET /workspaces/{id}/files/{file_id}.

P2.1.2: extended to handle .xlsx uploads alongside .csv.
Original L2.1 implementation for .csv.

Upload flow (synchronous — one request/response cycle):
  1. Validate file (extension, size) — .csv or .xlsx
  2. Parse: CSV → single DataFrame; Excel → list of (sheet_name, DataFrame)
  3. Compute content hash (SHA-256 of raw bytes)
  4. Check for duplicate (same workspace + hash)
  5. Upload raw bytes to Supabase Storage
  6. Insert `files` row with state = READY
  7. For each sheet/table: infer schema + write catalog entry
  8. Run name + type + value-overlap relationship detection once across the workspace
  9. Return the file record

For Excel, step 7 creates one catalog_tables row per sheet, all sharing
the same file_id. Sheet names become the logical table names (slugified
from the workbook filename + sheet name: e.g. company_employees from
workbook "company.xlsx", sheet "Employees").

Relationship detection failure handling (step 8):
  - Detection runs once after all visible sheets are catalogued (never per
    sheet) and compares newly catalogued tables against all other tables in
    the same workspace using the caller's authenticated RLS client.
  - Because the file is already uploaded to Storage, marked READY in `files`,
    and catalogued in `catalog_tables`/`catalog_columns`, a detection or
    relationship-persistence error does NOT roll back or convert the upload
    to 500 (which would leave the file stored and cause 409 Conflict on retry).
  - Instead, errors are never silently swallowed: `detect_and_persist_relationships`
    raises `RelationshipDetectionError`, the upload endpoint logs the failure
    with full stack trace at ERROR level, and sets the response header
    `X-Relationship-Detection: failed` (vs `ok` or `skipped`).
"""
import hashlib
import re
from typing import Annotated
from uuid import UUID
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
import pandas as pd
from postgrest.exceptions import APIError
from pydantic import BaseModel

from app.core.concurrency import ConcurrencyLimitExceededError, heavy_op_limiter
from app.core.config import settings
from app.core.logging import get_logger
from app.core.rate_limit import enforce_user_limit
from app.core.security import CurrentUser, require_user
from app.core.supabase_client import rls_client, service_client
from app.ingestion.excel_parser import parse_excel
from app.ingestion.parser import parse_csv
from app.ingestion.schema_inference import infer_schema
from app.ingestion.storage import (
    StorageObjectExistsError,
    StoragePathValidationError,
    delete_storage_object,
    upload_file,
    validate_upload_filename,
)
from app.ingestion.validators import validate_upload
from app.catalog.relationship_detection import detect_and_persist_relationships
from app.catalog.service import create_catalog_entry

logger = get_logger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Response schema
# ---------------------------------------------------------------------------

class FileOut(BaseModel):
    id: UUID
    workspace_id: UUID
    filename: str
    storage_path: str
    content_hash: str
    size_bytes: int
    row_count: int | None = None
    state: str
    error_message: str | None = None
    uploaded_by: UUID
    created_at: datetime


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _slugify(name: str) -> str:
    """Convert a display name to a SQL-safe logical table name.

    "Sheet 1" → "sheet_1", "Orders & Returns" → "orders_returns"
    """
    s = name.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = s.strip("_")
    return s or "sheet"


def _is_definitive_db_insert_failure(exc: Exception) -> bool:
    """Return True iff `exc` is a definitive database/PostgREST rejection (not a transport/timeout ambiguity).

    Ambiguous network, transport, timeout, or transient server errors return
    False so callers never delete a Storage object whose DB insert may have
    actually committed.
    """
    if not isinstance(exc, APIError):
        return False
    code = str(getattr(exc, "code", "") or "").strip().upper()
    if not code:
        return False
    # PostgreSQL SQLSTATE client/constraint classes (data, integrity, syntax/privilege)
    if len(code) == 5 and code[:2] in {"22", "23", "42"}:
        return True
    # PostgREST deterministic request/schema rejection codes (PGRST1xx / PGRST2xx)
    if code.startswith(("PGRST1", "PGRST2")):
        return True
    return False


def _is_unique_violation(exc: Exception) -> bool:
    return isinstance(exc, APIError) and str(getattr(exc, "code", "") or "").strip() == "23505"


def _cleanup_unreferenced_storage_object(
    *,
    workspace_id: str,
    content_hash: str,
    filename: str,
    storage_path: str,
) -> None:
    """Compensating Storage cleanup ONLY when confirmed unreferenced in `files`.

    Never deletes if a `files` row references `(workspace_id, storage_path)` or
    if the verification lookup itself fails ambiguously.
    """
    try:
        ref_check = (
            service_client()
            .table("files")
            .select("id")
            .eq("workspace_id", workspace_id)
            .eq("storage_path", storage_path)
            .execute()
        )
    except Exception as check_exc:
        logger.warning(
            "Skipping compensating Storage delete ws=%s hash_prefix=%s: "
            "metadata verification failed err_type=%s",
            workspace_id, content_hash[:12], type(check_exc).__name__,
        )
        return

    if ref_check.data:
        logger.warning(
            "Skipping compensating Storage delete ws=%s hash_prefix=%s: "
            "object is referenced by an existing files record",
            workspace_id, content_hash[:12],
        )
        return

    try:
        delete_storage_object(
            workspace_id=workspace_id,
            content_hash=content_hash,
            filename=filename,
            storage_path=storage_path,
        )
    except Exception as del_exc:
        logger.error(
            "Compensating Storage delete failed ws=%s hash_prefix=%s err_type=%s",
            workspace_id, content_hash[:12], type(del_exc).__name__,
        )


def _derive_table_name(base_stem: str, sheet_name: str, total_sheets: int) -> str:
    """Build the logical table name for a sheet.

    Single-sheet workbooks (or CSV): just the file stem.
    Multi-sheet: file_stem + "_" + slugified sheet name.

    Examples:
      company.xlsx / sheet "Employees" / 3 sheets → "company_employees"
      data.csv / (no sheet)                        → "data"
      report.xlsx / sheet "Summary" / 1 sheet      → "report"
    """
    stem = _slugify(base_stem)
    if total_sheets > 1:
        return f"{stem}_{_slugify(sheet_name)}"
    return stem


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _verify_workspace_membership(ws_id: str, jwt: str) -> None:
    """Verify caller belongs to workspace via RLS (runs off the event loop)."""
    try:
        ws_check = (
            rls_client(jwt)
            .table("workspaces")
            .select("id")
            .eq("id", ws_id)
            .execute()
        )
    except Exception as exc:
        logger.error("workspace check failed ws=%s err_type=%s", ws_id, type(exc).__name__)
        raise HTTPException(status_code=500, detail="Workspace lookup failed.") from exc

    if not ws_check.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace not found or you are not a member.",
        )


def _process_validated_upload(
    *,
    ws_id: str,
    user_id: str,
    jwt: str,
    filename: str,
    raw: bytes,
    ext: str,
) -> tuple[dict, str]:
    """Run synchronous heavy upload processing inside the bounded heavy-op pool.

    Returns `(file_row, relationship_detection_header_value)`.
    """
    # ── 2. Parse file into (sheet_name, DataFrame) pairs ─────────────────
    if ext == ".xlsx":
        sheets = parse_excel(raw)  # [(sheet_name, df), ...]
        total_row_count = sum(len(df) for _, df in sheets)
    else:
        df = parse_csv(raw)
        stem = filename.rsplit(".", 1)[0] if "." in filename else filename
        sheets = [(stem, df)]
        total_row_count = len(df)

    # ── 3. Content hash for deduplication ────────────────────────────────
    content_hash = hashlib.sha256(raw).hexdigest()

    # ── 4. Duplicate check ───────────────────────────────────────────────
    dup_check = (
        service_client()
        .table("files")
        .select("id")
        .eq("workspace_id", ws_id)
        .eq("content_hash", content_hash)
        .execute()
    )
    if dup_check.data:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This file has already been uploaded to this workspace "
                f"(content hash: {content_hash[:12]}...)."
            ),
        )

    # ── 5. Upload to Supabase Storage (upsert disabled; canonical MIME) ──
    created_storage_object = False
    try:
        storage_path = upload_file(ws_id, content_hash, filename, raw)
        created_storage_object = True
    except StoragePathValidationError as exc:
        logger.warning(
            "storage path validation failed ws=%s reason=%s",
            ws_id, exc.reason_code,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except StorageObjectExistsError as exc:
        logger.warning(
            "storage object collision ws=%s hash_prefix=%s",
            ws_id, content_hash[:12],
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This file already exists in workspace storage "
                f"(content hash: {content_hash[:12]}...)."
            ),
        ) from exc
    except Exception as exc:
        logger.error("storage upload failed ws=%s err_type=%s", ws_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to upload file to storage.",
        ) from exc

    # ── 6. Insert files row as READY ─────────────────────────────────────
    try:
        result = (
            service_client()
            .table("files")
            .insert({
                "workspace_id": ws_id,
                "filename": filename,
                "storage_path": storage_path,
                "content_hash": content_hash,
                "size_bytes": len(raw),
                "row_count": total_row_count,
                "state": "READY",
                "uploaded_by": user_id,
            })
            .execute()
        )
    except Exception as exc:
        logger.error("files insert failed ws=%s err_type=%s", ws_id, type(exc).__name__)
        if created_storage_object and _is_definitive_db_insert_failure(exc):
            _cleanup_unreferenced_storage_object(
                workspace_id=ws_id,
                content_hash=content_hash,
                filename=filename,
                storage_path=storage_path,
            )
        elif created_storage_object:
            logger.warning(
                "Ambiguous files insert failure ws=%s hash_prefix=%s — preserving Storage object",
                ws_id, content_hash[:12],
            )
        if _is_unique_violation(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"This file has already been uploaded to this workspace "
                    f"(content hash: {content_hash[:12]}...)."
                ),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save file record.",
        ) from exc

    if not result.data:
        raise HTTPException(status_code=500, detail="File insert returned no data.")

    file_row = result.data[0]
    file_id = file_row["id"]

    # ── 7. Schema inference + catalog write (one entry per sheet) ────────
    base_stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    catalog_errors: list[str] = []
    created_table_ids: list[str] = []
    preloaded_dataframes: dict[str, pd.DataFrame] = {}
    for sheet_name, df in sheets:
        try:
            columns = infer_schema(df)
            table_name = _derive_table_name(base_stem, sheet_name, len(sheets))
            source_sheet = sheet_name if ext == ".xlsx" else None
            table_row = create_catalog_entry(
                workspace_id=ws_id,
                file_id=file_id,
                table_name=table_name,
                row_count=len(df),
                columns=columns,
                source_sheet=source_sheet,
            )
            if isinstance(table_row, dict) and table_row.get("id"):
                tid_str = str(table_row["id"])
                created_table_ids.append(tid_str)
                preloaded_dataframes[tid_str] = df
            logger.info(
                "catalog entry created file=%s sheet='%s' table='%s' rows=%d",
                file_id, sheet_name, table_name, len(df),
            )
        except Exception as exc:
            logger.error(
                "catalog write failed file=%s sheet='%s' err_type=%s",
                file_id, sheet_name, type(exc).__name__,
            )
            catalog_errors.append(f"Sheet '{sheet_name}': {type(exc).__name__}")

    if catalog_errors:
        logger.warning(
            "file=%s uploaded but %d catalog entries failed: %s",
            file_id, len(catalog_errors), "; ".join(catalog_errors),
        )

    # ── 8. Relationship detection (once after all sheets are catalogued) ──
    rel_header = "skipped"
    if created_table_ids:
        try:
            rel_summary = detect_and_persist_relationships(
                workspace_id=ws_id,
                jwt=jwt,
                new_table_ids=created_table_ids,
                preloaded_dataframes=preloaded_dataframes,
            )
            rel_header = "ok"
            logger.info(
                "relationship detection complete file=%s ws=%s detected=%d inserted=%d updated=%d deleted=%d skipped=%d",
                file_id,
                ws_id,
                len(rel_summary.detected),
                rel_summary.inserted,
                rel_summary.updated,
                rel_summary.deleted,
                rel_summary.skipped,
            )
        except Exception as exc:
            logger.error(
                "relationship detection failed file=%s ws=%s err_type=%s",
                file_id,
                ws_id,
                type(exc).__name__,
                exc_info=not settings.is_production,
            )
            rel_header = "failed"

    logger.info(
        "file uploaded id=%s ws=%s name=%s sheets=%d total_rows=%d",
        file_id, ws_id, filename, len(sheets), total_row_count,
    )
    return file_row, rel_header


@router.post(
    "/workspaces/{workspace_id}/files",
    status_code=status.HTTP_201_CREATED,
    response_model=FileOut,
)
async def upload_file_endpoint(
    workspace_id: UUID,
    file: UploadFile,
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_user)],
):
    """Upload a CSV or Excel (.xlsx) file to a workspace.

    Validates, parses, stores, and returns READY in one call while keeping
    the FastAPI event loop non-blocking and bounding concurrent heavy work.
    Rejects oversized files (413), unsupported/invalid files (400),
    duplicates (409), rate-limited callers (429), and saturated capacity (503).
    """
    enforce_user_limit(
        "upload",
        current_user.user_id,
        settings.rate_limit_uploads_per_minute,
    )
    ws_id = str(workspace_id)

    # ── 0. Verify workspace membership (off the event loop) ──────────────
    await run_in_threadpool(_verify_workspace_membership, ws_id, current_user.jwt)

    # ── 1. Validate (filename, extension, bounded chunked size read) ─────
    raw, ext = await validate_upload(file)
    try:
        filename = validate_upload_filename(file.filename)
    except StoragePathValidationError as exc:
        logger.warning("upload filename rejected ws=%s reason=%s", ws_id, exc.reason_code)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # ── 2–8. Execute heavy parse/storage/catalog/relationship work bounded ─
    try:
        file_row, rel_header = await heavy_op_limiter.run(
            _process_validated_upload,
            ws_id=ws_id,
            user_id=current_user.user_id,
            jwt=current_user.jwt,
            filename=filename,
            raw=raw,
            ext=ext,
        )
    except ConcurrencyLimitExceededError as exc:
        logger.warning("Upload rejected due to heavy-op saturation ws=%s", ws_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Server is busy processing other requests. Please retry shortly.",
            headers={"Retry-After": "5"},
        ) from exc

    response.headers["X-Relationship-Detection"] = rel_header
    return file_row


@router.get(
    "/workspaces/{workspace_id}/files/{file_id}",
    response_model=FileOut,
)
def get_file(
    workspace_id: UUID,
    file_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_user)],
):
    """Get metadata for a single file (RLS-enforced)."""
    result = (
        rls_client(current_user.jwt)
        .table("files")
        .select("*")
        .eq("id", str(file_id))
        .eq("workspace_id", str(workspace_id))
        .execute()
    )
    if not result.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File not found.",
        )
    return result.data[0]


@router.get(
    "/workspaces/{workspace_id}/files",
    response_model=list[FileOut],
)
def list_files(
    workspace_id: UUID,
    current_user: Annotated[CurrentUser, Depends(require_user)],
):
    """List all files in a workspace (RLS-enforced)."""
    result = (
        rls_client(current_user.jwt)
        .table("files")
        .select("*")
        .eq("workspace_id", str(workspace_id))
        .order("created_at", desc=True)
        .execute()
    )
    return result.data
