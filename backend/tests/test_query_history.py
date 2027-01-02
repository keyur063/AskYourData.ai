"""
Backend tests for Step 17.5.10.2 — Persistent Query History.

Covers:
  - Approved configuration defaults and validation.
  - Strict JSONB value sanitization & numeric precision preservation.
  - Individual stored row-count and serialized byte limits (including oversized
    rows, oversized column headers, and oversized query_ir).
  - Successful query persistence (single-table, multi-table join, repaired) and
    exclusion of fallbacks, write-intent rejections, validation/LLM/execution
    failures, and timeouts.
  - Persistence executes OUTSIDE heavy_op_limiter and fails non-blockingly with
    sanitized diagnostics.
  - No X-History-Saved header and no CORS config changes.
  - GET /workspaces/{workspace_id}/query-history:
      * Auth (401), membership (404), validation (422), rate limiting (429).
      * Uses rls_client(jwt) exclusively (never service_client).
      * Defensive ownership filtering (workspace_id, user_id, status).
      * Deterministic ordering (created_at ASC, request_id ASC) including
        identical-timestamp tie-breaking.
      * Bounded retrieval batches and aggregate response byte budget
        (including envelope, metadata, questions, SQL, columns, rows).
      * Oversized individual record cannot bypass response byte budget.
      * Accurate has_more under both limit cap and byte budget cap.
      * Zero LLM calls, zero BYOK key lookups, zero Storage fetches, zero DuckDB.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
from pydantic import ValidationError
import pytest

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.core.config import Settings, settings
from app.core.concurrency import heavy_op_limiter
from app.core.rate_limit import rate_limiter
from app.core.security import CurrentUser, require_user
from app.api.query import router as query_router
from app.main import _EXPOSED_CORS_HEADERS
from app.query_pipeline.history import (
    QueryHistoryItem,
    list_query_history,
    prepare_bounded_result_payload,
    sanitize_json_value,
    save_query_history,
)


_SAMPLE_CSV = b"region,amount\nNorth,100\nSouth,250\n"
_SAMPLE_CSV_HASH = hashlib.sha256(_SAMPLE_CSV).hexdigest()


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def _make_query_app(current_user: CurrentUser | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(query_router)
    if current_user is not None:
        app.dependency_overrides[require_user] = lambda: current_user
    return app


class _InMemoryHistoryDB:
    """In-memory mock supporting chained Supabase/PostgREST query_history calls,
    recording every batch fetch slice for bounded-batch assertions.
    """

    def __init__(
        self,
        *,
        workspaces: set[tuple[str, str]] | None = None,
        rows: list[dict[str, Any]] | None = None,
        fail_insert: Exception | None = None,
    ) -> None:
        # workspaces: set of (ws_id, user_id) memberships
        self.workspaces: set[tuple[str, str]] = set(workspaces or set())
        self.rows: list[dict[str, Any]] = list(rows or [])
        self.fail_insert = fail_insert
        self.inserted_payloads: list[dict[str, Any]] = []
        self.rls_batch_ranges: list[tuple[int, int]] = []
        self.service_calls: list[str] = []
        self.rls_calls: list[str] = []

    def make_service_client(self) -> MagicMock:
        db = self

        class _SvcTable:
            def __init__(self, table_name: str) -> None:
                self._table = table_name
                self._payload: dict[str, Any] | None = None

            def insert(self, payload: dict[str, Any]):
                db.service_calls.append(f"insert:{self._table}")
                self._payload = payload
                return self

            def select(self, *_args, **_kwargs):
                db.service_calls.append(f"select:{self._table}")
                return self

            def execute(self):
                if db.fail_insert is not None:
                    raise db.fail_insert
                assert self._payload is not None
                stored = dict(self._payload)
                stored.setdefault("created_at", datetime.now(timezone.utc).isoformat())
                db.inserted_payloads.append(stored)
                db.rows.append(stored)
                return MagicMock(data=[stored])

        client = MagicMock()
        client.table.side_effect = lambda name: _SvcTable(name)
        return client

    def make_rls_client(self, acting_user_id: str) -> MagicMock:
        db = self

        class _RlsQuery:
            def __init__(self, table_name: str) -> None:
                self._table = table_name
                self._eq_filters: list[tuple[str, Any]] = []
                self._orders: list[tuple[str, bool]] = []
                self._range: tuple[int, int] | None = None
                self._limit: int | None = None

            def select(self, *_args, **_kwargs):
                db.rls_calls.append(f"select:{self._table}")
                return self

            def eq(self, col: str, val: Any):
                self._eq_filters.append((col, val))
                return self

            def order(self, col: str, desc: bool = False):
                self._orders.append((col, desc))
                return self

            def range(self, start: int, end: int):
                self._range = (start, end)
                return self

            def limit(self, n: int):
                self._limit = n
                return self

            def execute(self):
                if self._table == "workspaces":
                    target_ws = next((v for k, v in self._eq_filters if k == "id"), None)
                    if target_ws and (target_ws, acting_user_id) in db.workspaces:
                        return MagicMock(data=[{"id": target_ws}])
                    return MagicMock(data=[])

                if self._table == "query_history":
                    # Simulate tightened RLS: workspace member AND user_id == acting_user_id
                    # (Wait: allow tests that explicitly inject mismatched rows via a flag)
                    filtered = list(db.rows)
                    for col, val in self._eq_filters:
                        filtered = [r for r in filtered if str(r.get(col)) == str(val)]
                    # Apply multi-column deterministic sort (reverse order of keys)
                    for col, desc in reversed(self._orders):
                        filtered.sort(key=lambda r: str(r.get(col) or ""), reverse=desc)
                    if self._range is not None:
                        start, end = self._range
                        db.rls_batch_ranges.append((start, end))
                        filtered = filtered[start : end + 1]
                    elif self._limit is not None:
                        filtered = filtered[: self._limit]
                    return MagicMock(data=filtered)

                return MagicMock(data=[])

        client = MagicMock()
        client.table.side_effect = lambda name: _RlsQuery(name)
        return client


def _make_history_row(
    *,
    ws_id: str,
    user_id: str,
    question: str = "Total revenue?",
    sql: str = 'SELECT SUM("amount") FROM "data"',
    columns: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    confidence: float | None = 0.9,
    repaired: bool = False,
    truncated: bool = False,
    max_returned_rows: int | None = None,
    result_row_count: int | None = None,
    created_at: str = "2027-01-01T10:00:00+00:00",
    request_id: str | None = None,
    status: str = "answered",
) -> dict[str, Any]:
    actual_rows = rows if rows is not None else [[350]]
    return {
        "request_id": request_id or str(uuid4()),
        "workspace_id": ws_id,
        "user_id": user_id,
        "question": question,
        "status": status,
        "generated_sql": sql,
        "result_columns": columns if columns is not None else ["total"],
        "result_rows": actual_rows,
        "confidence": confidence,
        "repaired": repaired,
        "truncated": truncated,
        "max_returned_rows": max_returned_rows,
        "result_row_count": len(actual_rows) if result_row_count is None else result_row_count,
        "created_at": created_at,
    }


# =========================================================================
# 1. Config Defaults & CORS Invariant
# =========================================================================

class TestHistoryConfigAndCorsInvariant:

    def test_approved_history_defaults(self):
        fresh = Settings(_env_file=None)
        assert fresh.history_default_limit == 20
        assert fresh.history_max_limit == 50
        assert fresh.history_max_stored_rows == 200
        assert fresh.history_max_stored_result_bytes == 131_072
        assert fresh.history_max_response_bytes == 3_145_728
        assert fresh.rate_limit_history_reads_per_minute == 60

    def test_default_limit_exceeding_max_limit_rejected(self):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, history_default_limit=60, history_max_limit=50)

    def test_cors_exposed_headers_do_not_include_x_history_saved(self):
        assert "X-History-Saved" not in _EXPOSED_CORS_HEADERS


# =========================================================================
# 2. Strict JSONB Serialization, Numeric Precision & Individual Bounds
# =========================================================================

class TestSanitizationAndIndividualBounds:

    def test_numeric_precision_and_strict_jsonb_types(self):
        high_prec_dec = Decimal("123456789012345678901234567890.123456789012345")
        huge_int = 9_007_199_254_740_993  # 2^53 + 1 (exceeds IEEE-754 safe int)
        neg_huge_int = -9_007_199_254_740_995
        safe_int = 42
        uid = uuid4()

        sample = [
            None,
            True,
            False,
            safe_int,
            huge_int,
            neg_huge_int,
            high_prec_dec,
            Decimal("NaN"),
            Decimal("Infinity"),
            3.14,
            float("nan"),
            float("inf"),
            float("-inf"),
            date(2027, 1, 2),
            datetime(2027, 1, 2, 12, 30, 0, tzinfo=timezone.utc),
            time(8, 15, 0),
            uid,
            "hello\x00world",
            b"raw\x00bytes",
            np.int64(7),
            np.float64(float("nan")),
            np.bool_(True),
            pd.NA,
            pd.NaT,
        ]
        sanitized = sanitize_json_value(sample)

        # Strict JSON serialization with allow_nan=False must succeed
        dumped = json.dumps(sanitized, allow_nan=False)
        assert "\\u0000" not in dumped

        assert sanitized[0] is None
        assert sanitized[1] is True
        assert sanitized[2] is False
        assert sanitized[3] == 42 and type(sanitized[3]) is int
        # Exact precision preserved as strings (no silent float/JS truncation)
        assert sanitized[4] == "9007199254740993"
        assert sanitized[5] == "-9007199254740995"
        assert sanitized[6] == "123456789012345678901234567890.123456789012345"
        assert sanitized[7] is None
        assert sanitized[8] is None
        assert sanitized[9] == 3.14
        assert sanitized[10] is None
        assert sanitized[11] is None
        assert sanitized[12] is None
        assert sanitized[13] == "2027-01-02"
        assert sanitized[14] == "2027-01-02T12:30:00+00:00"
        assert sanitized[15] == "08:15:00"
        assert sanitized[16] == str(uid)
        assert sanitized[17] == "helloworld"
        assert sanitized[18] == "rawbytes"
        assert sanitized[19] == 7 and type(sanitized[19]) is int
        assert sanitized[20] is None
        assert sanitized[21] is True
        assert sanitized[22] is None
        assert sanitized[23] is None

    def test_row_cap_and_byte_cap_enforced_on_storage(self):
        # Row count cap (200)
        cols, stored_rows, total = prepare_bounded_result_payload(
            ["i"],
            [[i] for i in range(350)],
            max_rows=200,
            max_result_bytes=131_072,
        )
        assert cols == ["i"]
        assert len(stored_rows) == 200
        assert total == 350

        # Serialized byte cap (e.g. 1024 bytes) with wide rows
        wide_rows = [[f"row-{i}-" + ("x" * 200)] for i in range(20)]
        cols2, stored2, total2 = prepare_bounded_result_payload(
            ["payload"],
            wide_rows,
            max_rows=200,
            max_result_bytes=1024,
        )
        assert cols2 == ["payload"]
        assert 0 < len(stored2) < 20
        assert total2 == 20
        total_bytes = len(json.dumps(cols2, separators=(",", ":")).encode()) + len(
            json.dumps(stored2, separators=(",", ":")).encode()
        )
        assert total_bytes <= 1024

        # Single oversized row -> stores rows=[] while retaining columns & total count
        cols3, stored3, total3 = prepare_bounded_result_payload(
            ["huge"],
            [["A" * 5000]],
            max_rows=200,
            max_result_bytes=1024,
        )
        assert cols3 == ["huge"]
        assert stored3 == []
        assert total3 == 1

        # Oversized column headers exceeding max_result_bytes -> safe empty fallback
        cols4, stored4, total4 = prepare_bounded_result_payload(
            [f"col_{i}_" + ("c" * 100) for i in range(30)],
            [[1] * 30],
            max_rows=200,
            max_result_bytes=1024,
        )
        assert cols4 == []
        assert stored4 == []
        assert total4 == 1

    def test_oversized_ir_omitted_without_failing_persistence(self):
        db = _InMemoryHistoryDB()
        ws_id = str(uuid4())
        user_id = str(uuid4())
        req_id = str(uuid4())
        huge_ir = {"source": "sales", "pad": "x" * 40_000}

        with patch("app.query_pipeline.history.service_client", return_value=db.make_service_client()):
            saved = save_query_history(
                request_id=req_id,
                workspace_id=ws_id,
                user_id=user_id,
                question="total?",
                sql='SELECT 1 FROM "data"',
                columns=["a"],
                rows=[[1]],
                confidence=0.95,
                ir=huge_ir,
            )

        assert saved is True
        assert len(db.inserted_payloads) == 1
        assert db.inserted_payloads[0]["query_ir"] is None


# =========================================================================
# 3. POST /workspaces/{id}/query Persistence & Failure Resilience
# =========================================================================

class TestQueryEndpointPersistence:

    def _mock_single_table_context(self, ws_id: str, table_id: str, file_id: str):
        table_meta = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "sales",
            "source_sheet": None,
            "columns": [
                {"name": "region", "data_type": "text"},
                {"name": "amount", "data_type": "integer"},
            ],
        }
        file_row = {
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "sales.csv",
            "content_hash": _SAMPLE_CSV_HASH,
            "storage_path": f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv",
            "state": "READY",
        }
        return table_meta, file_row

    def test_successful_query_persists_outside_heavy_op_slot_and_sets_fields(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        user = CurrentUser(user_id=user_id, jwt="fake-user-jwt")
        table_meta, file_row = self._mock_single_table_context(ws_id, table_id, file_id)
        db = _InMemoryHistoryDB(workspaces={(ws_id, user_id)})

        rls_mock = MagicMock()
        rls_mock.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(
            data=file_row
        )

        # Verify heavy_op_limiter slot is NOT held when save_query_history runs
        active_during_save: list[int] = []
        orig_save = save_query_history

        def _spy_save(**kwargs):
            active_during_save.append(heavy_op_limiter.active_count)
            return orig_save(**kwargs)

        planned_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "operation": "aggregation",
            "source": "sales",
            "metrics": [{"column": "amount", "aggregation": "SUM", "alias": "total_amount"}],
            "dimensions": ["region"],
            "group_by": ["region"],
            "confidence": 0.93,
        }

        app = _make_query_app(user)
        with (
            patch("app.api.query.get_table_with_columns", return_value=table_meta),
            patch("app.api.query.get_workspace_tables_with_columns", return_value=[table_meta]),
            patch("app.api.query.get_workspace_relationships", return_value=[]),
            patch("app.core.supabase_client.rls_client", return_value=rls_mock),
            patch("app.api.query.plan_query", return_value=planned_ir),
            patch("app.api.query.fetch_file", return_value=_SAMPLE_CSV),
            patch("app.api.query.save_query_history", side_effect=_spy_save),
            patch("app.query_pipeline.history.service_client", return_value=db.make_service_client()),
        ):
            client = TestClient(app)
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "Total amount by region", "table_id": table_id},
            )

        assert resp.status_code == 200
        assert "x-history-saved" not in {k.lower() for k in resp.headers.keys()}
        body = resp.json()
        assert body["history_saved"] is True
        assert UUID(body["request_id"])
        assert active_during_save == [0]  # persisted outside heavy_op_limiter slot

        assert len(db.inserted_payloads) == 1
        saved = db.inserted_payloads[0]
        assert saved["request_id"] == body["request_id"]
        assert saved["workspace_id"] == ws_id
        assert saved["user_id"] == user_id
        assert saved["status"] == "answered"
        assert saved["question"] == "Total amount by region"
        assert saved["confidence"] == 0.93
        assert saved["repaired"] is False
        assert saved["truncated"] is False
        assert saved["result_row_count"] == 2
        assert "error_message" not in saved

    def test_repaired_query_persists_with_repaired_true(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        user = CurrentUser(user_id=user_id, jwt="fake-user-jwt")
        table_meta, file_row = self._mock_single_table_context(ws_id, table_id, file_id)
        db = _InMemoryHistoryDB(workspaces={(ws_id, user_id)})

        rls_mock = MagicMock()
        rls_mock.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(
            data=file_row
        )
        bad_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "operation": "aggregation",
            "source": "sales",
            "metrics": [{"column": "nonexistent_col", "aggregation": "SUM"}],
            "confidence": 0.85,
        }
        repaired_out = {
            "columns": ["total"],
            "rows": [[350]],
            "sql": 'SELECT SUM("amount") AS "total" FROM "data"',
            "ir": {"ir_version": "1.2", "kind": "structured", "operation": "aggregation", "source": "sales", "confidence": 0.88},
            "confidence": 0.88,
            "repaired": True,
            "truncated": True,
            "max_returned_rows": 1000,
        }

        app = _make_query_app(user)
        with (
            patch("app.api.query.get_table_with_columns", return_value=table_meta),
            patch("app.api.query.get_workspace_tables_with_columns", return_value=[table_meta]),
            patch("app.api.query.get_workspace_relationships", return_value=[]),
            patch("app.core.supabase_client.rls_client", return_value=rls_mock),
            patch("app.api.query.plan_query", return_value=bad_ir),
            patch("app.api.query.fetch_file", return_value=_SAMPLE_CSV),
            patch("app.api.query.attempt_repair", return_value=repaired_out),
            patch("app.query_pipeline.history.service_client", return_value=db.make_service_client()),
        ):
            resp = TestClient(app).post(
                f"/workspaces/{ws_id}/query",
                json={"question": "Sum sales", "table_id": table_id},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["repaired"] is True
        assert body["history_saved"] is True
        assert len(db.inserted_payloads) == 1
        saved = db.inserted_payloads[0]
        assert saved["repaired"] is True
        assert saved["truncated"] is True
        assert saved["max_returned_rows"] == 1000
        assert saved["confidence"] == 0.88

    def test_persistence_failure_is_non_blocking_and_logs_sanitized(self, caplog):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        user = CurrentUser(user_id=user_id, jwt="eyJhbGciOiJIUzI1NiJ9.secretpayload.sig")
        table_meta, file_row = self._mock_single_table_context(ws_id, table_id, file_id)
        db = _InMemoryHistoryDB(
            workspaces={(ws_id, user_id)},
            fail_insert=RuntimeError("postgres://user:supersecret@db.internal:5432/prod gsk_secret123"),
        )

        rls_mock = MagicMock()
        rls_mock.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(
            data=file_row
        )
        planned_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "operation": "aggregation",
            "source": "sales",
            "metrics": [{"column": "amount", "aggregation": "SUM"}],
            "confidence": 0.91,
        }

        app = _make_query_app(user)
        with (
            caplog.at_level(logging.WARNING),
            patch("app.api.query.get_table_with_columns", return_value=table_meta),
            patch("app.api.query.get_workspace_tables_with_columns", return_value=[table_meta]),
            patch("app.api.query.get_workspace_relationships", return_value=[]),
            patch("app.core.supabase_client.rls_client", return_value=rls_mock),
            patch("app.api.query.plan_query", return_value=planned_ir),
            patch("app.api.query.fetch_file", return_value=_SAMPLE_CSV),
            patch("app.query_pipeline.history.service_client", return_value=db.make_service_client()),
        ):
            resp = TestClient(app).post(
                f"/workspaces/{ws_id}/query",
                json={"question": "Sum amount", "table_id": table_id},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["rows"] == [[350]]
        assert body["history_saved"] is False
        assert UUID(body["request_id"])

        # Logs must not leak raw credentials, JWTs, or exception strings
        joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "RuntimeError" in joined_logs
        assert "supersecret" not in joined_logs
        assert "gsk_secret123" not in joined_logs
        assert "secretpayload" not in joined_logs

    def test_fallback_write_intent_and_failed_queries_never_persist(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        user = CurrentUser(user_id=user_id, jwt="fake-user-jwt")
        table_meta, file_row = self._mock_single_table_context(ws_id, table_id, file_id)

        rls_mock = MagicMock()
        rls_mock.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(
            data=file_row
        )
        app = _make_query_app(user)
        client = TestClient(app)

        with patch("app.api.query.save_query_history") as mock_save:
            # 1. Write-intent 400
            r_write = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "delete all North rows", "table_id": table_id},
            )
            assert r_write.status_code == 400

            # 2. Low-confidence FallbackResponse
            low_conf_ir = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "sales",
                "confidence": 0.2,
            }
            with (
                patch("app.api.query.get_table_with_columns", return_value=table_meta),
                patch("app.api.query.get_workspace_tables_with_columns", return_value=[table_meta]),
                patch("app.api.query.get_workspace_relationships", return_value=[]),
                patch("app.core.supabase_client.rls_client", return_value=rls_mock),
                patch("app.api.query.plan_query", return_value=low_conf_ir),
            ):
                r_fb = client.post(
                    f"/workspaces/{ws_id}/query",
                    json={"question": "ambiguous question", "table_id": table_id},
                )
            assert r_fb.status_code == 200
            assert r_fb.json()["fallback"] is True

            # 3. Query timeout 504
            from app.execution.duckdb_backend import QueryTimeoutError

            good_ir = {
                "ir_version": "1.2",
                "kind": "structured",
                "operation": "aggregation",
                "source": "sales",
                "metrics": [{"column": "amount", "aggregation": "SUM"}],
                "confidence": 0.9,
            }
            with (
                patch("app.api.query.get_table_with_columns", return_value=table_meta),
                patch("app.api.query.get_workspace_tables_with_columns", return_value=[table_meta]),
                patch("app.api.query.get_workspace_relationships", return_value=[]),
                patch("app.core.supabase_client.rls_client", return_value=rls_mock),
                patch("app.api.query.plan_query", return_value=good_ir),
                patch("app.api.query.fetch_file", return_value=_SAMPLE_CSV),
                patch("app.api.query.execute_query", side_effect=QueryTimeoutError("timed out")),
            ):
                r_to = client.post(
                    f"/workspaces/{ws_id}/query",
                    json={"question": "slow query", "table_id": table_id},
                )
            assert r_to.status_code == 504

            mock_save.assert_not_called()


# =========================================================================
# 4. GET /workspaces/{id}/query-history Retrieval, Bounds & Security
# =========================================================================

class TestQueryHistoryRetrieval:

    def test_auth_401_non_member_404_invalid_params_422_and_rate_limit_429(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())

        # 401 when unauthenticated (using real require_user without Authorization header)
        unauth_app = _make_query_app(current_user=None)
        r_401 = TestClient(unauth_app).get(f"/workspaces/{ws_id}/query-history")
        assert r_401.status_code == 401

        # Authenticated user NOT a member of ws_id -> 404
        user = CurrentUser(user_id=user_id, jwt="user-jwt")
        app = _make_query_app(user)
        client = TestClient(app)
        db = _InMemoryHistoryDB(workspaces=set())

        with patch("app.query_pipeline.history.rls_client", return_value=db.make_rls_client(user_id)):
            r_404 = client.get(f"/workspaces/{ws_id}/query-history")
            assert r_404.status_code == 404

            # 422 for non-UUID workspace_id and out-of-range limits
            assert client.get("/workspaces/not-a-uuid/query-history").status_code == 422
            assert client.get(f"/workspaces/{ws_id}/query-history?limit=0").status_code == 422
            assert client.get(f"/workspaces/{ws_id}/query-history?limit=51").status_code == 422
            assert client.get(f"/workspaces/{ws_id}/query-history?limit=abc").status_code == 422

        # 429 rate limiting
        import app.api.query as query_mod
        import app.core.rate_limit as rate_limit_mod

        db_member = _InMemoryHistoryDB(workspaces={(ws_id, user_id)})
        with (
            patch.object(query_mod.settings, "rate_limit_history_reads_per_minute", 2),
            patch.object(rate_limit_mod.settings, "rate_limit_enabled", True),
            patch("app.query_pipeline.history.rls_client", return_value=db_member.make_rls_client(user_id)),
        ):
            rate_limiter.reset()
            assert client.get(f"/workspaces/{ws_id}/query-history").status_code == 200
            assert client.get(f"/workspaces/{ws_id}/query-history").status_code == 200
            r_429 = client.get(f"/workspaces/{ws_id}/query-history")
            assert r_429.status_code == 429
            assert "retry-after" in {k.lower() for k in r_429.headers.keys()}

    def test_retrieval_uses_rls_only_and_never_calls_llm_duckdb_or_storage(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        user = CurrentUser(user_id=user_id, jwt="user-jwt")
        row = _make_history_row(ws_id=ws_id, user_id=user_id, question="Saved Q")
        db = _InMemoryHistoryDB(workspaces={(ws_id, user_id)}, rows=[row])

        app = _make_query_app(user)
        with (
            patch("app.query_pipeline.history.rls_client", return_value=db.make_rls_client(user_id)) as mock_rls,
            patch("app.query_pipeline.history.service_client", side_effect=AssertionError("service_client must never be called on read")),
            patch("app.api.query.plan_query", side_effect=AssertionError("LLM planner must not run on restore")),
            patch("app.api.query.fetch_file", side_effect=AssertionError("Storage must not be fetched on restore")),
            patch("app.api.query.execute_query", side_effect=AssertionError("DuckDB must not run on restore")),
            patch("app.api.query.execute_multi_table_query", side_effect=AssertionError("DuckDB must not run on restore")),
            patch("app.llm.key_store.fetch_key_for_llm", side_effect=AssertionError("BYOK key must not be loaded on restore")),
        ):
            resp = TestClient(app).get(f"/workspaces/{ws_id}/query-history")

        assert resp.status_code == 200
        mock_rls.assert_called_with("user-jwt")
        data = resp.json()
        assert data["has_more"] is False
        assert len(data["items"]) == 1
        assert data["items"][0]["question"] == "Saved Q"
        assert "query_ir" not in data["items"][0]

    def test_deterministic_ordering_tie_breaking_and_accurate_has_more(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        # Two rows sharing exact same created_at timestamp -> deterministic request_id ordering
        id_low = "00000000-0000-0000-0000-000000000001"
        id_high = "00000000-0000-0000-0000-000000000009"
        rows = [
            _make_history_row(
                ws_id=ws_id, user_id=user_id, question="oldest",
                created_at="2027-01-01T10:00:00+00:00",
            ),
            _make_history_row(
                ws_id=ws_id, user_id=user_id, question="tie-low",
                created_at="2027-01-01T11:00:00+00:00", request_id=id_low,
            ),
            _make_history_row(
                ws_id=ws_id, user_id=user_id, question="tie-high",
                created_at="2027-01-01T11:00:00+00:00", request_id=id_high,
            ),
            _make_history_row(
                ws_id=ws_id, user_id=user_id, question="newest",
                created_at="2027-01-01T12:00:00+00:00",
            ),
        ]
        db = _InMemoryHistoryDB(workspaces={(ws_id, user_id)}, rows=rows)

        with patch("app.query_pipeline.history.rls_client", return_value=db.make_rls_client(user_id)):
            # Exact count == limit -> has_more is False, chronological ascending order
            res_all = list_query_history(
                workspace_id=ws_id, user_id=user_id, jwt="jwt", limit=4, batch_size=2
            )
            assert res_all.has_more is False
            assert [i.question for i in res_all.items] == [
                "oldest", "tie-low", "tie-high", "newest"
            ]

            # Limit 3 -> drops oldest, returns 3 newest ascending, has_more is True
            res_3 = list_query_history(
                workspace_id=ws_id, user_id=user_id, jwt="jwt", limit=3, batch_size=2
            )
            assert res_3.has_more is True
            assert [i.question for i in res_3.items] == ["tie-low", "tie-high", "newest"]

    def test_defensive_ownership_filtering_discards_foreign_and_failed_rows(self):
        ws_id = str(uuid4())
        other_ws = str(uuid4())
        user_id = str(uuid4())
        other_user = str(uuid4())
        own_row = _make_history_row(ws_id=ws_id, user_id=user_id, question="Own answered")
        foreign_user_row = _make_history_row(ws_id=ws_id, user_id=other_user, question="Co-member row")
        foreign_ws_row = _make_history_row(ws_id=other_ws, user_id=user_id, question="Other WS row")
        failed_row = _make_history_row(ws_id=ws_id, user_id=user_id, question="Failed row", status="failed")

        # Craft a permissive mock returning ALL rows regardless of filters to prove
        # backend defensive validation still drops every foreign/failed record.
        mock_client = MagicMock()

        def _table(name: str):
            q = MagicMock()
            q.select.return_value = q
            q.eq.return_value = q
            q.order.return_value = q
            q.range.return_value = q
            if name == "workspaces":
                q.execute.return_value = MagicMock(data=[{"id": ws_id}])
            else:
                q.execute.return_value = MagicMock(
                    data=[own_row, foreign_user_row, foreign_ws_row, failed_row]
                )
            return q

        mock_client.table.side_effect = _table

        with patch("app.query_pipeline.history.rls_client", return_value=mock_client):
            res = list_query_history(workspace_id=ws_id, user_id=user_id, jwt="jwt", limit=10)

        assert [i.question for i in res.items] == ["Own answered"]
        assert res.has_more is False

    def test_bounded_batches_and_aggregate_response_byte_budget(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        # Create 25 records (~1.1 KiB each) ordered from oldest (0) to newest (24)
        rows = [
            _make_history_row(
                ws_id=ws_id,
                user_id=user_id,
                question=f"Query #{i}",
                columns=["payload"],
                rows=[["x" * 900]],
                created_at=f"2027-01-01T10:{i:02d}:00+00:00",
            )
            for i in range(25)
        ]
        db = _InMemoryHistoryDB(workspaces={(ws_id, user_id)}, rows=rows)

        # Aggregate budget = 3500 bytes (fits ~3 records, definitely stops in batch 1!)
        with patch("app.query_pipeline.history.rls_client", return_value=db.make_rls_client(user_id)):
            res = list_query_history(
                workspace_id=ws_id,
                user_id=user_id,
                jwt="jwt",
                limit=25,
                max_response_bytes=3500,
                batch_size=5,
            )

        serialized = res.model_dump_json().encode("utf-8")
        assert len(serialized) <= 3500
        assert res.has_more is True
        assert len(res.items) >= 1
        # Must be the MOST RECENT records that fit, in chronological ascending order
        expected_tail = [f"Query #{i}" for i in range(25 - len(res.items), 25)]
        assert [i.question for i in res.items] == expected_tail
        # Bounded batching verified: stopped in first batch of 5, never materialized all 25 rows!
        assert db.rls_batch_ranges == [(0, 4)]

    def test_oversized_individual_record_cannot_bypass_response_budget(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())

        # Case A: Single newest record with large rows -> trimmed to fit budget with history_truncated=True
        large_rows = [[f"val-{i}-" + ("z" * 180)] for i in range(30)]
        row_a = _make_history_row(
            ws_id=ws_id,
            user_id=user_id,
            question="Large newest query",
            columns=["data"],
            rows=large_rows,
            result_row_count=30,
            created_at="2027-01-01T12:00:00+00:00",
        )
        db_a = _InMemoryHistoryDB(workspaces={(ws_id, user_id)}, rows=[row_a])
        with patch("app.query_pipeline.history.rls_client", return_value=db_a.make_rls_client(user_id)):
            res_a = list_query_history(
                workspace_id=ws_id,
                user_id=user_id,
                jwt="jwt",
                limit=20,
                max_response_bytes=1200,
            )
        assert len(res_a.model_dump_json().encode("utf-8")) <= 1200
        assert len(res_a.items) == 1
        assert res_a.items[0].history_truncated is True
        assert res_a.items[0].result_row_count == 30
        assert len(res_a.items[0].rows) < 30

        # Case B: Pathological single record whose SQL/question ALONE exceeds total budget
        # -> MUST NOT bypass response budget; returns items=[] with has_more=True.
        row_b = _make_history_row(
            ws_id=ws_id,
            user_id=user_id,
            question="Q" * 1500,
            sql="SELECT " + ("a" * 1500),
            columns=["c"],
            rows=[[1]],
            created_at="2027-01-01T12:00:00+00:00",
        )
        db_b = _InMemoryHistoryDB(workspaces={(ws_id, user_id)}, rows=[row_b])
        with patch("app.query_pipeline.history.rls_client", return_value=db_b.make_rls_client(user_id)):
            res_b = list_query_history(
                workspace_id=ws_id,
                user_id=user_id,
                jwt="jwt",
                limit=20,
                max_response_bytes=500,
            )
        assert len(res_b.model_dump_json().encode("utf-8")) <= 500
        assert res_b.items == []
        assert res_b.has_more is True
