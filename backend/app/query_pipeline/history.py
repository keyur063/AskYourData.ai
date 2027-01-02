"""
Persistent query history service — bounded storage and RLS-enforced retrieval.

Implemented for Step 17.5.10.2:
  - Persists successful QueryResponse outcomes only (`status = 'answered'`) via
    `service_client()` AFTER workspace/file authorization and execution succeed
    (required because SH-4 revoked `INSERT` from `authenticated`).
  - Sanitizes all JSONB payloads without silently losing numeric precision
    (`Decimal` and integers beyond IEEE-754 safe range are serialized as exact
    strings; non-finite floats become `None`; NUL bytes are stripped).
  - Enforces both stored row-count (`history_max_stored_rows`) and serialized
    result byte (`history_max_stored_result_bytes`) limits on write.
  - Retrieves history strictly via `rls_client(jwt)` with explicit workspace
    membership verification, `(workspace_id, user_id, status='answered')`
    filters, post-query defensive ownership validation, bounded retrieval
    batches, and exact aggregate JSON response byte budgeting
    (`history_max_response_bytes`).
  - Never invokes LLMs, DuckDB, query planning, BYOK key retrieval, or Storage.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time
from decimal import Decimal
import json
import math
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from app.core.config import settings
from app.core.logging import get_logger
from app.core.supabase_client import rls_client, service_client
from app.ingestion.storage import parse_canonical_uuid

logger = get_logger(__name__)

# IEEE-754 double-precision exact integer bound (2^53 - 1).
# Integers outside [-JS_MAX_SAFE_INT, JS_MAX_SAFE_INT] are serialized as strings
# so JSON/JavaScript consumers never suffer silent precision loss.
_JS_MAX_SAFE_INT = 9_007_199_254_740_991

# Defensive upper bound for stored query_ir JSONB (not returned to the UI).
_MAX_STORED_IR_BYTES = 32_768

# Default per-roundtrip fetch size so the backend never materializes an
# unbounded set of potentially large records before checking the byte budget.
_DEFAULT_FETCH_BATCH_SIZE = 10

# Conservative UTF-8 byte overhead for `{"items":[],"has_more":false}` (29 bytes).
_RESPONSE_ENVELOPE_BYTES = len(b'{"items":[],"has_more":false}')

_HISTORY_SELECT_COLUMNS = (
    "request_id, workspace_id, user_id, question, status, generated_sql, "
    "result_columns, result_rows, confidence, repaired, truncated, "
    "max_returned_rows, result_row_count, created_at"
)


class WorkspaceNotFoundError(Exception):
    """Raised when the workspace does not exist or caller is not a member."""


class QueryHistoryItem(BaseModel):
    request_id: UUID
    question: str
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    confidence: float | None = None
    repaired: bool = False
    truncated: bool = False
    max_returned_rows: int | None = None
    result_row_count: int | None = None
    history_truncated: bool = False
    created_at: datetime


class QueryHistoryListResponse(BaseModel):
    items: list[QueryHistoryItem]
    has_more: bool


# ---------------------------------------------------------------------------
# Strict JSONB sanitization & byte-budget helpers
# ---------------------------------------------------------------------------

def _sanitize_text(value: str) -> str:
    """Remove NUL characters rejected by PostgreSQL text/jsonb."""
    return value.replace("\x00", "")


def _unwrap_scalar(value: Any) -> Any:
    """Unwrap pandas/numpy scalars without requiring eager numpy/pandas imports."""
    if value is None:
        return None

    # Exact Python built-ins fast path (does NOT match subclasses like pd.NaT or np.float64).
    val_type = type(value)
    if val_type in (bool, int, float, str, Decimal, date, datetime, time, UUID, bytes, bytearray, memoryview, list, tuple, dict):
        return value

    # Handle pandas NA / NaT sentinels safely (NaTType subclasses datetime).
    type_name = val_type.__name__
    type_mod = getattr(val_type, "__module__", "")
    if type_name in ("NAType", "NaTType") and type_mod.startswith("pandas"):
        return None

    # Unwrap numpy scalar types (e.g. np.int64, np.float64, np.bool_).
    if type_mod.startswith("numpy") and hasattr(value, "item") and callable(value.item):
        try:
            return value.item()
        except Exception:
            pass

    return value


def sanitize_json_value(value: Any) -> Any:
    """Convert a Python/DuckDB value into a strict PostgreSQL JSONB-safe value
    without silently losing numeric precision.
    """
    value = _unwrap_scalar(value)

    if value is None:
        return None

    # bool must be checked before int because isinstance(True, int) is True.
    if isinstance(value, bool):
        return value

    if isinstance(value, int):
        if -_JS_MAX_SAFE_INT <= value <= _JS_MAX_SAFE_INT:
            return value
        return str(value)

    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        # Preserve exact arbitrary decimal precision instead of rounding via float.
        return _sanitize_text(str(value))

    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return None

    if isinstance(value, (datetime, date, time)):
        return _sanitize_text(value.isoformat())

    if isinstance(value, UUID):
        return str(value)

    if isinstance(value, str):
        return _sanitize_text(value)

    if isinstance(value, (bytes, bytearray, memoryview)):
        return _sanitize_text(bytes(value).decode("utf-8", errors="replace"))

    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item) for item in value]

    if isinstance(value, dict):
        return {
            _sanitize_text(str(k)): sanitize_json_value(v)
            for k, v in value.items()
        }

    return _sanitize_text(str(value))


def _json_utf8_bytes(value: Any) -> int:
    """Return exact compact UTF-8 JSON byte length (rejecting NaN/Infinity)."""
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return len(encoded)


def _sanitize_confidence(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    if numeric < 0.0 or numeric > 1.0:
        return None
    return numeric


def _sanitize_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return None
    return numeric if numeric >= 1 else None


def _sanitize_non_negative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return None
    return numeric if numeric >= 0 else None


def prepare_bounded_result_payload(
    columns: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    *,
    max_rows: int,
    max_result_bytes: int,
) -> tuple[list[str], list[list[Any]], int]:
    """Sanitize and bound `result_columns` and `result_rows` to row and byte caps.

    Guarantees:
      - `len(stored_rows) <= max_rows`
      - `_json_utf8_bytes(stored_columns) + _json_utf8_bytes(stored_rows) <= max_result_bytes`
      - `result_row_count` reflects the original returned row count before capping.
      - If even `columns` alone exceeds `max_result_bytes`, returns `([], [], result_row_count)`.
    """
    result_row_count = len(rows)
    sanitized_columns = [_sanitize_text(str(col)) for col in columns]
    cols_bytes = _json_utf8_bytes(sanitized_columns)

    # Reserve at least 2 bytes for empty JSON array `[]`.
    if cols_bytes + 2 > max_result_bytes:
        return [], [], result_row_count

    stored_rows: list[list[Any]] = []
    rows_bytes = 2  # `[]`

    for raw_row in rows[:max_rows]:
        if isinstance(raw_row, (list, tuple)):
            sanitized_row = [sanitize_json_value(cell) for cell in raw_row]
        else:
            sanitized_row = [sanitize_json_value(raw_row)]

        row_bytes = _json_utf8_bytes(sanitized_row)
        delta = row_bytes + (1 if stored_rows else 0)
        if cols_bytes + rows_bytes + delta > max_result_bytes:
            break
        stored_rows.append(sanitized_row)
        rows_bytes += delta

    return sanitized_columns, stored_rows, result_row_count


def _prepare_bounded_ir(ir: Any) -> dict[str, Any] | None:
    if not isinstance(ir, dict):
        return None
    sanitized = sanitize_json_value(ir)
    if not isinstance(sanitized, dict):
        return None
    if _json_utf8_bytes(sanitized) > _MAX_STORED_IR_BYTES:
        return None
    return sanitized


# ---------------------------------------------------------------------------
# Persistence (authorized write path via service_client)
# ---------------------------------------------------------------------------

def save_query_history(
    *,
    request_id: str,
    workspace_id: str,
    user_id: str,
    question: str,
    sql: str,
    columns: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    confidence: float | None,
    ir: dict[str, Any] | None = None,
    repaired: bool = False,
    truncated: bool = False,
    max_returned_rows: int | None = None,
) -> bool:
    """Persist a successful query result to `public.query_history` (best-effort).

    Must ONLY be called after workspace membership, table/file authorization,
    and DuckDB query execution have succeeded. Never raises — returns True on
    successful insert and False on failure (with sanitized error logging).
    """
    canonical_req_id = parse_canonical_uuid(request_id)
    canonical_ws_id = parse_canonical_uuid(workspace_id)
    canonical_user_id = parse_canonical_uuid(user_id)
    if not canonical_req_id or not canonical_ws_id or not canonical_user_id:
        logger.warning(
            "Skipping query history persistence due to non-canonical identifiers "
            "ws_valid=%s user_valid=%s req_valid=%s",
            bool(canonical_ws_id),
            bool(canonical_user_id),
            bool(canonical_req_id),
        )
        return False

    try:
        stored_columns, stored_rows, result_row_count = prepare_bounded_result_payload(
            columns,
            rows,
            max_rows=settings.history_max_stored_rows,
            max_result_bytes=settings.history_max_stored_result_bytes,
        )
        payload: dict[str, Any] = {
            "request_id": canonical_req_id,
            "workspace_id": canonical_ws_id,
            "user_id": canonical_user_id,
            "question": _sanitize_text(str(question)),
            "status": "answered",
            "query_ir": _prepare_bounded_ir(ir),
            "generated_sql": _sanitize_text(str(sql)),
            "result_columns": stored_columns,
            "result_rows": stored_rows,
            "confidence": _sanitize_confidence(confidence),
            "repaired": bool(repaired),
            "truncated": bool(truncated),
            "max_returned_rows": _sanitize_positive_int(max_returned_rows),
            "result_row_count": result_row_count,
        }

        result = (
            service_client()
            .table("query_history")
            .insert(payload)
            .execute()
        )
        if not getattr(result, "data", None):
            logger.warning(
                "Query history insert returned no data ws=%s user=%s request_id=%s",
                canonical_ws_id,
                canonical_user_id,
                canonical_req_id,
            )
            return False
        return True
    except Exception as exc:
        logger.warning(
            "Query history persistence failed ws=%s user=%s request_id=%s err_type=%s",
            canonical_ws_id,
            canonical_user_id,
            canonical_req_id,
            type(exc).__name__,
        )
        return False


# ---------------------------------------------------------------------------
# Retrieval (authenticated RLS read path via rls_client)
# ---------------------------------------------------------------------------

def _verify_workspace_membership_for_history(ws_id: str, jwt: str) -> None:
    """Confirm caller is an authenticated member of `ws_id` via RLS."""
    ws_check = (
        rls_client(jwt)
        .table("workspaces")
        .select("id")
        .eq("id", ws_id)
        .execute()
    )
    rows = getattr(ws_check, "data", None) or []
    matched = any(
        isinstance(row, dict) and parse_canonical_uuid(row.get("id")) == ws_id
        for row in rows
    )
    if not matched:
        raise WorkspaceNotFoundError("Workspace not found or caller is not a member.")


def _parse_history_row(
    raw: Any,
    *,
    expected_ws_id: str,
    expected_user_id: str,
) -> QueryHistoryItem | None:
    """Validate ownership/shape and map a raw DB row to `QueryHistoryItem`."""
    if not isinstance(raw, dict):
        return None

    row_req_id = parse_canonical_uuid(raw.get("request_id"))
    row_ws_id = parse_canonical_uuid(raw.get("workspace_id"))
    row_user_id = parse_canonical_uuid(raw.get("user_id"))
    row_status = raw.get("status")

    if (
        row_req_id is None
        or row_ws_id != expected_ws_id
        or row_user_id != expected_user_id
        or row_status != "answered"
    ):
        logger.warning(
            "Discarding mismatched or invalid query_history row ws=%s user=%s",
            expected_ws_id,
            expected_user_id,
        )
        return None

    question = raw.get("question")
    sql = raw.get("generated_sql")
    created_at = raw.get("created_at")
    if not isinstance(question, str) or not isinstance(sql, str) or created_at is None:
        return None

    raw_cols = raw.get("result_columns")
    columns: list[str] = (
        [_sanitize_text(str(c)) for c in raw_cols]
        if isinstance(raw_cols, list)
        else []
    )

    raw_rows = raw.get("result_rows")
    rows: list[list[Any]] = []
    if isinstance(raw_rows, list):
        for r in raw_rows:
            if isinstance(r, list):
                rows.append([sanitize_json_value(cell) for cell in r])
            else:
                rows.append([sanitize_json_value(r)])

    stored_row_count = len(rows)
    result_row_count = _sanitize_non_negative_int(raw.get("result_row_count"))
    if result_row_count is None:
        result_row_count = stored_row_count

    history_truncated = result_row_count > stored_row_count

    try:
        return QueryHistoryItem(
            request_id=UUID(row_req_id),
            question=_sanitize_text(question),
            sql=_sanitize_text(sql),
            columns=columns,
            rows=rows,
            confidence=_sanitize_confidence(raw.get("confidence")),
            repaired=bool(raw.get("repaired", False)),
            truncated=bool(raw.get("truncated", False)),
            max_returned_rows=_sanitize_positive_int(raw.get("max_returned_rows")),
            result_row_count=result_row_count,
            history_truncated=history_truncated,
            created_at=created_at,
        )
    except Exception:
        logger.warning(
            "Discarding unparseable query_history row ws=%s user=%s request_id=%s",
            expected_ws_id,
            expected_user_id,
            row_req_id,
        )
        return None


def _item_json_bytes(item: QueryHistoryItem) -> int:
    return len(item.model_dump_json().encode("utf-8"))


def _fit_single_oversized_item(
    item: QueryHistoryItem,
    *,
    max_item_bytes: int,
) -> QueryHistoryItem | None:
    """Attempt to shrink an oversized single item's rows so it fits within
    `max_item_bytes` without ever exceeding the aggregate response budget.

    Returns the trimmed item (with `history_truncated=True`) if it fits, or
    `None` if even the metadata/question/SQL shell exceeds `max_item_bytes`.
    """
    if max_item_bytes <= 0:
        return None

    shell = item.model_copy(
        update={
            "rows": [],
            "history_truncated": True,
        }
    )
    if _item_json_bytes(shell) > max_item_bytes:
        # Try dropping oversized column headers as well while preserving
        # question, SQL, and metadata.
        shell_no_cols = shell.model_copy(update={"columns": []})
        if _item_json_bytes(shell_no_cols) > max_item_bytes:
            return None
        return shell_no_cols

    if not item.rows:
        return shell

    # Binary search for the maximum prefix of rows that fits strictly within
    # `max_item_bytes`.
    low = 0
    high = len(item.rows)
    best_item = shell
    while low < high:
        mid = (low + high + 1) // 2
        candidate = item.model_copy(
            update={
                "rows": item.rows[:mid],
                "history_truncated": (
                    (item.result_row_count is not None and item.result_row_count > mid)
                    or mid < len(item.rows)
                ),
            }
        )
        if _item_json_bytes(candidate) <= max_item_bytes:
            best_item = candidate
            low = mid
        else:
            high = mid - 1

    return best_item


def list_query_history(
    *,
    workspace_id: str,
    user_id: str,
    jwt: str,
    limit: int,
    max_response_bytes: int | None = None,
    batch_size: int = _DEFAULT_FETCH_BATCH_SIZE,
) -> QueryHistoryListResponse:
    """Retrieve bounded, chronologically ordered query history via RLS.

    Enforces:
      - Explicit workspace membership check via `rls_client(jwt)`.
      - `rls_client(jwt)` query filtered by `(workspace_id, user_id, status='answered')`.
      - Post-query defensive canonical ownership verification.
      - Bounded retrieval batches so oversized history is never materialized all at once.
      - Exact aggregate serialized JSON response byte limit (`max_response_bytes`).
      - Deterministic ordering (`created_at ASC, request_id ASC`) and accurate `has_more`.
    """
    canonical_ws_id = parse_canonical_uuid(workspace_id)
    canonical_user_id = parse_canonical_uuid(user_id)
    if not canonical_ws_id or not canonical_user_id:
        raise WorkspaceNotFoundError("Invalid workspace or user identifier.")

    _verify_workspace_membership_for_history(canonical_ws_id, jwt)

    effective_budget = (
        settings.history_max_response_bytes
        if max_response_bytes is None
        else int(max_response_bytes)
    )
    safe_batch_cap = max(1, int(batch_size))

    client = rls_client(jwt)
    accepted_newest_first: list[QueryHistoryItem] = []
    seen_ids: set[str] = set()
    used_bytes = _RESPONSE_ENVELOPE_BYTES
    has_more = False
    offset = 0

    while True:
        remaining_slots = limit - len(accepted_newest_first)
        # Fetch at most `safe_batch_cap` rows per round-trip, plus 1-row lookahead
        # when remaining_slots == 0 to compute `has_more` accurately.
        req_count = min(safe_batch_cap, remaining_slots + 1)

        resp = (
            client.table("query_history")
            .select(_HISTORY_SELECT_COLUMNS)
            .eq("workspace_id", canonical_ws_id)
            .eq("user_id", canonical_user_id)
            .eq("status", "answered")
            .order("created_at", desc=True)
            .order("request_id", desc=True)
            .range(offset, offset + req_count - 1)
            .execute()
        )
        batch = getattr(resp, "data", None) or []
        if not batch:
            break

        stop_fetching = False
        for raw_row in batch:
            item = _parse_history_row(
                raw_row,
                expected_ws_id=canonical_ws_id,
                expected_user_id=canonical_user_id,
            )
            if item is None:
                continue

            req_id_key = str(item.request_id)
            if req_id_key in seen_ids:
                continue
            seen_ids.add(req_id_key)

            # Lookahead hit: an additional eligible record exists beyond `limit`.
            if len(accepted_newest_first) >= limit:
                has_more = True
                stop_fetching = True
                break

            sep_bytes = 1 if accepted_newest_first else 0
            item_bytes = _item_json_bytes(item)

            if used_bytes + sep_bytes + item_bytes <= effective_budget:
                accepted_newest_first.append(item)
                used_bytes += sep_bytes + item_bytes
                continue

            # Aggregate budget exceeded.
            if not accepted_newest_first:
                # Never allow a single oversized record to bypass the response budget.
                fitted = _fit_single_oversized_item(
                    item,
                    max_item_bytes=effective_budget - _RESPONSE_ENVELOPE_BYTES,
                )
                if fitted is not None:
                    fitted_bytes = _item_json_bytes(fitted)
                    if _RESPONSE_ENVELOPE_BYTES + fitted_bytes <= effective_budget:
                        accepted_newest_first.append(fitted)
                        used_bytes = _RESPONSE_ENVELOPE_BYTES + fitted_bytes
                        continue

            has_more = True
            stop_fetching = True
            break

        if stop_fetching or len(batch) < req_count:
            break

        offset += len(batch)

    # Reverse newest-first slice into chronological ascending order (oldest -> newest).
    items = list(reversed(accepted_newest_first))
    response = QueryHistoryListResponse(items=items, has_more=has_more)

    # Final defensive invariant: serialized JSON response must never exceed budget.
    while response.items and len(response.model_dump_json().encode("utf-8")) > effective_budget:
        response.items.pop(0)  # drop oldest first to keep the most recent records
        response.has_more = True

    return response
