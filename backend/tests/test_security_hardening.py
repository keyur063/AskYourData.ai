"""
Comprehensive security-hardening regression tests for SH-1 and SH-2.

Covers:
  1. Centralized filename, SHA-256 content-hash, canonical UUID, and Storage-path
     validation (`app.ingestion.storage`).
  2. Privileged Storage authorization boundary (`fetch_file`, `upload_file`):
     no raw-path download fallback, independent verification before
     `service_client()` access.
  3. SH-2 upload filename enforcement (`validate_upload`, `POST /workspaces/{id}/files`):
     unsafe filenames rejected with HTTP 400 before parsing, Storage upload, or
     DB persistence; legitimate filenames (including internal spaces, Unicode,
     multiple dots, and safe internal consecutive dots like `sales..2026.csv`)
     accepted verbatim without silent sanitization; all `%`, `?`, `#`, control/
     format (`Cc`/`Cf`), malformed Unicode (`Cs`/U+FFFD), path separators,
     Windows drive prefixes, leading-dot/dot-only/empty/whitespace stems, and
     >255-char / >255-UTF-8-byte filenames rejected.
  4. SH-1 query retrieval hardening (`POST /workspaces/{id}/query`):
     RLS-scoped table & file lookup, explicit verification of returned table ID,
     table workspace_id, file ID, file workspace_id, `state == "READY"` (409),
     and exact Storage path (500) BEFORE `plan_query` or `fetch_file`, with zero
     raw path or sensitive metadata leakage in responses or logs; preservation
     of valid CSV & multi-sheet Excel query execution and write-intent pre-check.
  5. Shared validator consistency across upload, query execution, and P2.2.2
     historical relationship detection.

All tests use synthetic fixtures and isolated mocks (no live Supabase network calls).
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import openpyxl
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.core.config import Settings
import app.core.config as config_mod
if not config_mod.settings.encryption_key:
    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    config_mod.settings = Settings()

import app.ingestion.storage as storage_mod
from app.api.files import router as files_router
from app.api.query import router as query_router
from app.catalog.relationship_detection import (
    RelationshipDetectionError,
    _validate_workspace_storage_path,
    detect_and_persist_relationships,
)
from app.core.security import CurrentUser, require_user
from app.ingestion.storage import (
    StoragePathValidationError,
    authorize_storage_object,
    build_storage_path,
    fetch_file,
    upload_file,
    validate_canonical_uuid,
    validate_content_hash,
    validate_upload_filename,
    validate_upload_filename_with_ext,
    validate_workspace_storage_path,
)
from tests.test_relationship_detection import FakeSupabaseStore


# ---------------------------------------------------------------------------
# Synthetic fixtures & helpers
# ---------------------------------------------------------------------------

_SAMPLE_CSV = b"region,amount\nNorth,100\nSouth,250\n"
_SAMPLE_CSV_HASH = hashlib.sha256(_SAMPLE_CSV).hexdigest()


def _build_sample_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    ws_orders = wb.create_sheet("Orders")
    ws_orders.append(["order_id", "amount"])
    ws_orders.append(["O1", 40.0])
    ws_orders.append(["O2", 60.0])
    ws_products = wb.create_sheet("Products")
    ws_products.append(["sku", "unit_price"])
    ws_products.append(["SKU-1", 25.0])
    ws_products.append(["SKU-2", 75.0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


_SAMPLE_XLSX = _build_sample_xlsx()
_SAMPLE_XLSX_HASH = hashlib.sha256(_SAMPLE_XLSX).hexdigest()


def _make_app_client(user_id: str | None = None, jwt: str = "test-user-jwt") -> TestClient:
    app = FastAPI()
    app.include_router(files_router)
    app.include_router(query_router)
    uid = user_id or str(uuid4())
    app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=uid, jwt=jwt)
    return TestClient(app, raise_server_exceptions=False)


def _build_rls_file_mock(file_row: dict[str, Any] | None) -> MagicMock:
    mock_rls = MagicMock()
    (
        mock_rls.table.return_value
        .select.return_value
        .eq.return_value
        .eq.return_value
        .maybe_single.return_value
        .execute.return_value
    ).data = file_row
    return mock_rls


# =========================================================================
# 1. Storage-layer authorization boundary (no raw-path bypass)
# =========================================================================

class TestPrivilegedStorageBoundary:
    """fetch_file and upload_file independently enforce workspace/path invariants."""

    def test_no_raw_path_fetch_signature_or_fallback_exists(self):
        ws_id = str(uuid4())
        raw_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv"

        # Positional raw-path invocation must fail with TypeError without calling service_client.
        with patch("app.ingestion.storage.service_client") as mock_svc:
            with pytest.raises(TypeError):
                fetch_file(raw_path)  # type: ignore[misc]
            mock_svc.assert_not_called()

        # Module must not expose any raw download helper bypassing metadata validation.
        public_funcs = [name for name in dir(storage_mod) if "download" in name.lower() or "raw" in name.lower()]
        assert public_funcs == []

    @pytest.mark.parametrize(
        "override_kwargs",
        [
            {"workspace_id": "not-a-uuid"},
            {"workspace_id": str(uuid4()).upper()},
            {"file_id": "not-a-uuid"},
            {"file_id": ""},
            {"expected_content_hash": "short_hash"},
            {"expected_content_hash": _SAMPLE_CSV_HASH.upper()},
            {"expected_filename": "../sales.csv"},
            {"expected_filename": "100%_sales.csv"},
            {"storage_path": "wrong/path/sales.csv"},
        ],
    )
    def test_fetch_file_rejects_invalid_or_mismatched_metadata_before_service_client(
        self, override_kwargs: dict[str, Any]
    ):
        ws_id = str(uuid4())
        file_id = str(uuid4())
        base_kwargs: dict[str, Any] = {
            "workspace_id": ws_id,
            "file_id": file_id,
            "storage_path": f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv",
            "expected_content_hash": _SAMPLE_CSV_HASH,
            "expected_filename": "sales.csv",
        }
        base_kwargs.update(override_kwargs)

        with patch("app.ingestion.storage.service_client") as mock_svc:
            with pytest.raises(StoragePathValidationError):
                fetch_file(**base_kwargs)
            mock_svc.assert_not_called()

    def test_fetch_file_rejects_cross_workspace_path_even_when_all_components_look_well_formed(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        file_id = str(uuid4())

        with patch("app.ingestion.storage.service_client") as mock_svc:
            with pytest.raises(StoragePathValidationError) as exc_info:
                fetch_file(
                    workspace_id=ws_a,
                    file_id=file_id,
                    storage_path=f"{ws_b}/{_SAMPLE_CSV_HASH}/sales.csv",
                    expected_content_hash=_SAMPLE_CSV_HASH,
                    expected_filename="sales.csv",
                )
            assert exc_info.value.reason_code == "storage_path_mismatch"
            mock_svc.assert_not_called()

    def test_fetch_file_allows_exact_authorized_metadata(self):
        ws_id = str(uuid4())
        file_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv"

        with patch("app.ingestion.storage.service_client") as mock_svc:
            mock_svc.return_value.storage.from_.return_value.download.return_value = _SAMPLE_CSV
            data = fetch_file(
                workspace_id=ws_id,
                file_id=file_id,
                storage_path=expected_path,
                expected_content_hash=_SAMPLE_CSV_HASH,
                expected_filename="sales.csv",
            )

        assert data == _SAMPLE_CSV
        mock_svc.return_value.storage.from_.assert_called_once_with("files")
        mock_svc.return_value.storage.from_.return_value.download.assert_called_once_with(expected_path)

    @pytest.mark.parametrize(
        "ws_arg,hash_arg,filename_arg",
        [
            ("bad-ws", _SAMPLE_CSV_HASH, "sales.csv"),
            (str(uuid4()), "not-sha256", "sales.csv"),
            (str(uuid4()), _SAMPLE_CSV_HASH, "../../other_ws/sales.csv"),
            (str(uuid4()), _SAMPLE_CSV_HASH, "sales%202026.csv"),
            (str(uuid4()), _SAMPLE_CSV_HASH, "C:sales.csv"),
        ],
    )
    def test_upload_file_rejects_invalid_components_before_service_client(
        self, ws_arg: str, hash_arg: str, filename_arg: str
    ):
        with patch("app.ingestion.storage.service_client") as mock_svc:
            with pytest.raises(StoragePathValidationError):
                upload_file(ws_arg, hash_arg, filename_arg, _SAMPLE_CSV)
            mock_svc.assert_not_called()


# =========================================================================
# 2. SH-2 — Filename, UTF-8 length, Unicode, and content-hash validation
# =========================================================================

class TestFilenameAndHashValidation:
    """Fail-closed SH-2 rules with zero silent sanitization or renaming."""

    @pytest.mark.parametrize(
        "valid_filename,expected_ext",
        [
            ("sales.csv", ".csv"),
            ("Report.CSV", ".csv"),
            ("Workbook.XLSX", ".xlsx"),
            ("Q1 2026 Sales Report.csv", ".csv"),
            ("Sales (FY26) [Final] - West_01.xlsx", ".xlsx"),
            ("sales.2026.v2.final.csv", ".csv"),
            ("sales..2026.csv", ".csv"),
            ("quarterly...summary..v2.xlsx", ".xlsx"),
            ("données_clients_2026.csv", ".csv"),
            ("売上データ_2026.xlsx", ".xlsx"),
            # Exact 255-char / 255-byte ASCII boundary
            ("a" * 251 + ".csv", ".csv"),
            # Multi-byte UTF-8 boundary: 125 * 2 + 1 + 4 = 255 UTF-8 bytes (130 chars)
            ("é" * 125 + "a.csv", ".csv"),
            # 3-byte CJK UTF-8 boundary: 83 * 3 + 2 + 4 = 255 UTF-8 bytes (89 chars)
            ("売" * 83 + "ab.csv", ".csv"),
        ],
    )
    def test_legitimate_filenames_accepted_verbatim(self, valid_filename: str, expected_ext: str):
        returned_name, ext = validate_upload_filename_with_ext(valid_filename)
        assert returned_name == valid_filename
        assert ext == expected_ext
        assert len(returned_name.encode("utf-8")) <= 255

    @pytest.mark.parametrize(
        "unsafe_filename",
        [
            None,
            "",
            "   ",
            # Leading / trailing whitespace (ASCII & Unicode)
            " sales.csv",
            "sales.csv ",
            "\tsales.csv",
            "sales.csv\n",
            "\u00a0sales.csv",
            "sales.csv\u3000",
            # Path separators & traversal
            "dir/sales.csv",
            "/sales.csv",
            "../sales.csv",
            "../../ws_b/hash/victim.csv",
            "a/../sales.csv",
            "./sales.csv",
            "dir\\sales.csv",
            "\\sales.csv",
            "..\\sales.csv",
            "\\\\server\\share\\sales.csv",
            # Windows drive prefixes
            "C:sales.csv",
            "d:report.xlsx",
            "C:\\Users\\alice\\sales.csv",
            # Empty, dot-only, whitespace-only, and leading-dot stems
            ".",
            "..",
            ".csv",
            ".xlsx",
            "..csv",
            "...csv",
            ".hidden.csv",
            "..sales.csv",
            ".sales..2026.csv",
            # Null bytes, ASCII control chars, C1 control & Unicode format/bidi (Cc / Cf)
            "sales\x00.csv",
            "sales\x01.csv",
            "sales\x1f.csv",
            "sales\x7f.csv",
            "sales\r\n.csv",
            "sales\x85.csv",
            "sales\u202ecsv.xlsx",   # Right-to-Left Override (Cf)
            "sales\u200b.csv",       # Zero-Width Space (Cf)
            "\ufeffsales.csv",       # UTF-8 BOM / ZWNBSP (Cf)
            # Malformed Unicode (unpaired UTF-16 surrogates Cs & U+FFFD / noncharacters)
            "sales\ud800.csv",
            "sales\udfff.csv",
            "sales\ufffd.csv",
            "sales\ufffe.csv",
            "sales\uffff.csv",
            # Question marks, hash signs, and ALL percent characters
            "sales?foo=1.csv",
            "sales#fragment.csv",
            "100%_sales.csv",
            "sales%report.csv",
            "sales%20report.csv",
            "..%2fsales.csv",
            "..%2Fsales.csv",
            "a%5cb.csv",
            "%2e%2e.csv",
            "sales%00.csv",
            # Length boundaries (>255 chars OR >255 UTF-8 bytes)
            "a" * 252 + ".csv",          # 256 ASCII chars / 256 bytes
            "é" * 125 + "ab.csv",        # 131 chars, 256 UTF-8 bytes
            "売" * 84 + ".csv",          # 88 chars, 256 UTF-8 bytes
            # Unsupported or missing extensions
            "sales",
            "sales.txt",
            "sales.xls",
            "sales.csv.exe",
            "sales.xlsx.zip",
        ],
    )
    def test_unsafe_or_unsupported_filenames_rejected_fail_closed(self, unsafe_filename: str | None):
        with pytest.raises(StoragePathValidationError):
            validate_upload_filename(unsafe_filename)

    @pytest.mark.parametrize(
        "bad_hash",
        [
            None,
            "",
            "abc123",
            "a" * 63,
            "a" * 65,
            "A" * 64,                    # uppercase rejected (hashlib.sha256().hexdigest() is lowercase)
            "g" * 64,                    # non-hex
            "../" + "a" * 61,
            "a" * 32 + " " + "a" * 31,
        ],
    )
    def test_content_hash_requires_64_char_lowercase_sha256_hex(self, bad_hash: str | None):
        with pytest.raises(StoragePathValidationError) as exc_info:
            validate_content_hash(bad_hash)
        assert exc_info.value.reason_code == "invalid_content_hash"


class TestUploadEndpointFilenameSecurity:
    """POST /workspaces/{id}/files rejects unsafe filenames before parsing or persistence."""

    @pytest.mark.parametrize(
        "bad_filename",
        [
            "../../other_ws/hash/victim.csv",
            "..\\victim.csv",
            "C:sales.csv",
            "100%_sales.csv",
            "..%2fsales.csv",
            "sales?override=1.csv",
            "sales#frag.csv",
            ".hidden.csv",
            "..csv",
            " sales.csv",
            "sales.csv ",
            "sales\u202e.csv",
            "sales\ufffd.csv",
            "é" * 125 + "ab.csv",
        ],
    )
    def test_unsafe_upload_filename_rejected_before_parse_storage_or_db(
        self, bad_filename: str, caplog
    ):
        ws_id = str(uuid4())
        mock_rls = MagicMock()
        mock_rls.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": ws_id}
        ]

        with (
            patch("app.api.files.rls_client", return_value=mock_rls),
            patch("app.api.files.parse_csv") as spy_parse_csv,
            patch("app.api.files.parse_excel") as spy_parse_excel,
            patch("app.api.files.upload_file") as spy_upload,
            patch("app.api.files.service_client") as spy_svc,
            patch("app.api.files.create_catalog_entry") as spy_catalog,
            caplog.at_level(logging.DEBUG),
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": (bad_filename, _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 400
        spy_parse_csv.assert_not_called()
        spy_parse_excel.assert_not_called()
        spy_upload.assert_not_called()
        spy_svc.assert_not_called()
        spy_catalog.assert_not_called()
        # Response and logs must not echo raw traversal targets
        assert "victim.csv" not in resp.text
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "victim.csv" not in logged

    @pytest.mark.parametrize(
        "good_filename",
        [
            "sales..2026.csv",
            "Q1 2026 Sales (Final) [v2].csv",
            "données_clients_2026.csv",
        ],
    )
    def test_legitimate_upload_filenames_succeed_and_preserve_exact_name(self, good_filename: str):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        file_id = str(uuid4())

        mock_rls = MagicMock()
        mock_rls.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": ws_id}
        ]
        mock_svc = MagicMock()
        mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []

        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/{good_filename}"
        mock_svc.table.return_value.insert.return_value.execute.return_value.data = [{
            "id": file_id,
            "workspace_id": ws_id,
            "filename": good_filename,
            "storage_path": expected_path,
            "content_hash": _SAMPLE_CSV_HASH,
            "size_bytes": len(_SAMPLE_CSV),
            "row_count": 2,
            "state": "READY",
            "error_message": None,
            "uploaded_by": user_id,
            "created_at": "2026-01-01T00:00:00Z",
        }]

        with (
            patch("app.api.files.rls_client", return_value=mock_rls),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.ingestion.storage.service_client") as mock_storage_svc,
            patch("app.api.files.create_catalog_entry", return_value={"id": str(uuid4())}),
            patch("app.api.files.detect_and_persist_relationships") as mock_rel,
        ):
            mock_rel.return_value = MagicMock(
                detected=(), inserted=0, updated=0, deleted=0, skipped=0
            )
            client = _make_app_client(user_id=user_id)
            resp = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": (good_filename, _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 201
        body = resp.json()
        assert body["filename"] == good_filename
        assert body["storage_path"] == expected_path
        mock_storage_svc.return_value.storage.from_.return_value.upload.assert_called_once()
        upload_kwargs = mock_storage_svc.return_value.storage.from_.return_value.upload.call_args.kwargs
        assert upload_kwargs["path"] == expected_path


# =========================================================================
# 3. SH-1 — Query endpoint pre-LLM authorization & Storage retrieval hardening
# =========================================================================

class TestQueryStorageRetrievalHardening:
    """POST /workspaces/{id}/query verifies identity, READY state, and Storage path before LLM or fetch."""

    def test_valid_csv_query_executes_and_passes_authorized_context_to_fetch_file(self):
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales..2026.csv"

        table_row = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "sales_2026",
            "source_sheet": None,
            "columns": [
                {"name": "region", "data_type": "text"},
                {"name": "amount", "data_type": "integer"},
            ],
        }
        file_row = {
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "sales..2026.csv",
            "content_hash": _SAMPLE_CSV_HASH,
            "storage_path": expected_path,
            "state": "READY",
        }
        files_table_mock = MagicMock()
        (
            files_table_mock
            .select.return_value
            .eq.return_value
            .eq.return_value
            .maybe_single.return_value
            .execute.return_value
        ).data = file_row
        other_table_mock = MagicMock()
        other_table_mock.select.return_value.eq.return_value.order.return_value.execute.return_value.data = []
        other_table_mock.select.return_value.eq.return_value.execute.return_value.data = []

        mock_rls = MagicMock()
        mock_rls.table.side_effect = lambda tbl: files_table_mock if tbl == "files" else other_table_mock

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file", return_value=_SAMPLE_CSV) as mock_fetch,
        ):
            mock_plan.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "sales_2026",
                "operation": "aggregation",
                "metrics": [{"column": "amount", "aggregation": "SUM", "alias": "total_amount"}],
                "confidence": 0.96,
            }
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "What is the total amount?", "table_id": table_id},
            )

        assert resp.status_code == 200
        assert resp.json()["rows"] == [[350]]
        # Verify RLS files lookup happened once, selected required columns, and filtered by BOTH id and workspace_id
        files_calls = [c for c in mock_rls.table.call_args_list if c.args == ("files",)]
        assert len(files_calls) == 1
        select_arg = files_table_mock.select.call_args.args[0]
        for col in ("id", "workspace_id", "filename", "content_hash", "storage_path", "state"):
            assert col in select_arg
        first_eq = files_table_mock.select.return_value.eq.call_args.args
        second_eq = files_table_mock.select.return_value.eq.return_value.eq.call_args.args
        assert {first_eq, second_eq} == {("id", file_id), ("workspace_id", ws_id)}

        mock_fetch.assert_called_once_with(
            workspace_id=ws_id,
            file_id=file_id,
            storage_path=expected_path,
            expected_content_hash=_SAMPLE_CSV_HASH,
            expected_filename="sales..2026.csv",
        )

    def test_valid_multisheet_excel_query_executes_with_exact_source_sheet(self):
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_XLSX_HASH}/Q1 Workbook.xlsx"

        table_row = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "q1_workbook_products",
            "source_sheet": "Products",
            "columns": [
                {"name": "sku", "data_type": "text"},
                {"name": "unit_price", "data_type": "decimal"},
            ],
        }
        file_row = {
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "Q1 Workbook.xlsx",
            "content_hash": _SAMPLE_XLSX_HASH,
            "storage_path": expected_path,
            "state": "READY",
        }

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.core.supabase_client.rls_client", return_value=_build_rls_file_mock(file_row)),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file", return_value=_SAMPLE_XLSX) as mock_fetch,
        ):
            mock_plan.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "q1_workbook_products",
                "operation": "aggregation",
                "metrics": [{"column": "unit_price", "aggregation": "AVG", "alias": "avg_price"}],
                "confidence": 0.95,
            }
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "Average unit price?", "table_id": table_id},
            )

        assert resp.status_code == 200
        assert resp.json()["rows"] == [[50.0]]
        mock_fetch.assert_called_once_with(
            workspace_id=ws_id,
            file_id=file_id,
            storage_path=expected_path,
            expected_content_hash=_SAMPLE_XLSX_HASH,
            expected_filename="Q1 Workbook.xlsx",
        )

    def test_write_intent_rejected_before_table_file_llm_or_storage(self):
        ws_id = str(uuid4())
        with (
            patch("app.api.query.get_table_with_columns") as spy_table,
            patch("app.core.supabase_client.rls_client") as spy_rls,
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "drop all records now", "table_id": str(uuid4())},
            )

        assert resp.status_code == 400
        assert "read-only" in resp.json()["detail"].lower()
        spy_table.assert_not_called()
        spy_rls.assert_not_called()
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

    @pytest.mark.parametrize(
        "table_modifier",
        [
            # Table not found
            lambda _ws, _tid, _fid, _other_ws: None,
            # Wrong returned table ID
            lambda ws, _tid, fid, _other_ws: {
                "id": str(uuid4()),
                "workspace_id": ws,
                "file_id": fid,
                "name": "sales",
                "columns": [],
            },
            # Wrong returned table workspace_id
            lambda _ws, tid, fid, other_ws: {
                "id": tid,
                "workspace_id": other_ws,
                "file_id": fid,
                "name": "sales",
                "columns": [],
            },
            # Missing table id
            lambda ws, _tid, fid, _other_ws: {
                "workspace_id": ws,
                "file_id": fid,
                "name": "sales",
                "columns": [],
            },
            # Missing table workspace_id
            lambda _ws, tid, fid, _other_ws: {
                "id": tid,
                "file_id": fid,
                "name": "sales",
                "columns": [],
            },
            # Missing file_id
            lambda ws, tid, _fid, _other_ws: {
                "id": tid,
                "workspace_id": ws,
                "file_id": None,
                "name": "sales",
                "columns": [],
            },
            # Malformed non-UUID file_id
            lambda ws, tid, _fid, _other_ws: {
                "id": tid,
                "workspace_id": ws,
                "file_id": "not-a-valid-uuid",
                "name": "sales",
                "columns": [],
            },
        ],
    )
    def test_missing_or_mismatched_table_identity_returns_404_before_llm_or_fetch(
        self, table_modifier
    ):
        ws_id = str(uuid4())
        other_ws = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        mocked_table = table_modifier(ws_id, table_id, file_id, other_ws)

        with (
            patch("app.api.query.get_table_with_columns", return_value=mocked_table),
            patch("app.core.supabase_client.rls_client") as spy_rls,
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "total amount", "table_id": table_id},
            )

        assert resp.status_code == 404
        spy_rls.assert_not_called()
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

    def test_non_uuid_requested_table_id_returns_404_before_db_llm_or_fetch(self):
        ws_id = str(uuid4())
        with (
            patch("app.api.query.get_table_with_columns") as spy_table,
            patch("app.core.supabase_client.rls_client") as spy_rls,
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "total amount", "table_id": "not-a-uuid"},
            )

        assert resp.status_code == 404
        spy_table.assert_not_called()
        spy_rls.assert_not_called()
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

    @pytest.mark.parametrize(
        "file_modifier",
        [
            # File record missing / filtered by RLS
            lambda _ws, _fid, _other_ws: None,
            # Wrong returned file ID
            lambda ws, _fid, _other_ws: {
                "id": str(uuid4()),
                "workspace_id": ws,
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws}/{_SAMPLE_CSV_HASH}/sales.csv",
                "state": "READY",
            },
            # Wrong returned file workspace_id
            lambda _ws, fid, other_ws: {
                "id": fid,
                "workspace_id": other_ws,
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{other_ws}/{_SAMPLE_CSV_HASH}/sales.csv",
                "state": "READY",
            },
            # Missing returned file id
            lambda ws, _fid, _other_ws: {
                "workspace_id": ws,
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws}/{_SAMPLE_CSV_HASH}/sales.csv",
                "state": "READY",
            },
            # Missing returned file workspace_id
            lambda ws, fid, _other_ws: {
                "id": fid,
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws}/{_SAMPLE_CSV_HASH}/sales.csv",
                "state": "READY",
            },
        ],
    )
    def test_missing_or_mismatched_file_identity_returns_404_before_llm_or_fetch(
        self, file_modifier
    ):
        ws_id = str(uuid4())
        other_ws = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())

        table_row = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "sales",
            "columns": [{"name": "amount", "data_type": "integer"}],
        }
        mocked_file = file_modifier(ws_id, file_id, other_ws)

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.core.supabase_client.rls_client", return_value=_build_rls_file_mock(mocked_file)),
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "total amount", "table_id": table_id},
            )

        assert resp.status_code == 404
        assert resp.json()["detail"] == "Source file not found."
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

    @pytest.mark.parametrize("non_ready_state", ["UPLOADING", "PROCESSING", "FAILED", None, ""])
    def test_non_ready_file_returns_409_before_llm_or_fetch(self, non_ready_state: str | None):
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        table_row = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "sales",
            "columns": [{"name": "amount", "data_type": "integer"}],
        }
        file_row = {
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "sales.csv",
            "content_hash": _SAMPLE_CSV_HASH,
            "storage_path": f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv",
            "state": non_ready_state,
        }

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.core.supabase_client.rls_client", return_value=_build_rls_file_mock(file_row)),
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "total amount", "table_id": table_id},
            )

        assert resp.status_code == 409
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

    @pytest.mark.parametrize(
        "corrupt_meta_fn",
        [
            # storage_path points to another workspace
            lambda ws_a, ws_b: {
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws_b}/{_SAMPLE_CSV_HASH}/SECRET_TENANT_B.csv",
            },
            # storage_path contains relative traversal
            lambda ws_a, ws_b: {
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws_a}/{_SAMPLE_CSV_HASH}/../../{ws_b}/{_SAMPLE_CSV_HASH}/SECRET_TENANT_B.csv",
            },
            # filename + storage_path both tampered with traversal
            lambda ws_a, _ws_b: {
                "filename": "../../SECRET_TENANT_B.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws_a}/{_SAMPLE_CSV_HASH}/../../SECRET_TENANT_B.csv",
            },
            # filename contains percent encoding
            lambda ws_a, _ws_b: {
                "filename": "..%2fSECRET_TENANT_B.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws_a}/{_SAMPLE_CSV_HASH}/..%2fSECRET_TENANT_B.csv",
            },
            # non-SHA-256 content_hash
            lambda ws_a, _ws_b: {
                "filename": "sales.csv",
                "content_hash": "not_sha256_SECRET_HASH",
                "storage_path": f"{ws_a}/not_sha256_SECRET_HASH/sales.csv",
            },
            # mismatched content_hash vs storage_path
            lambda ws_a, _ws_b: {
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws_a}/{'f' * 64}/sales.csv",
            },
            # mismatched filename vs storage_path
            lambda ws_a, _ws_b: {
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": f"{ws_a}/{_SAMPLE_CSV_HASH}/SECRET_TENANT_B.csv",
            },
            # missing storage_path
            lambda _ws_a, _ws_b: {
                "filename": "sales.csv",
                "content_hash": _SAMPLE_CSV_HASH,
                "storage_path": None,
            },
        ],
    )
    def test_malformed_or_inconsistent_storage_metadata_returns_500_before_llm_or_fetch_without_leaking_paths(
        self, corrupt_meta_fn, caplog
    ):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())

        table_row = {
            "id": table_id,
            "workspace_id": ws_a,
            "file_id": file_id,
            "name": "sales",
            "columns": [{"name": "amount", "data_type": "integer"}],
        }
        file_row = {
            "id": file_id,
            "workspace_id": ws_a,
            "state": "READY",
            **corrupt_meta_fn(ws_a, ws_b),
        }

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.core.supabase_client.rls_client", return_value=_build_rls_file_mock(file_row)),
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
            caplog.at_level(logging.DEBUG),
        ):
            client = _make_app_client()
            resp = client.post(
                f"/workspaces/{ws_a}/query",
                json={"question": "total amount", "table_id": table_id},
            )

        assert resp.status_code == 500
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

        # Neither HTTP body nor logs may expose raw storage_path, foreign workspace ID, or unsafe filename
        assert "SECRET_TENANT_B" not in resp.text
        assert "SECRET_HASH" not in resp.text
        assert ws_b not in resp.text
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "SECRET_TENANT_B" not in logged
        assert "SECRET_HASH" not in logged
        assert ws_b not in logged


# =========================================================================
# 4. Shared validator consistency across upload, query, and P2.2.2 detection
# =========================================================================

class TestCrossModuleValidatorConsistency:
    """Upload, query execution, and P2.2.2 historical detection share one exact policy."""

    @pytest.mark.parametrize(
        "filename,content_hash,path_template,should_pass",
        [
            ("sales.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", True),
            ("sales..2026.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", True),
            ("Q1 2026 Données (Final).xlsx", _SAMPLE_XLSX_HASH, "{ws}/{h}/{fn}", True),
            ("../sales.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            ("100%_sales.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            ("..%2fsales.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            ("sales?a=1.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            ("sales#frag.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            (".hidden.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            ("sales\u202e.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/{fn}", False),
            ("sales.csv", "non_sha256_short_hash", "{ws}/{h}/{fn}", False),
            ("sales.csv", _SAMPLE_CSV_HASH, "{ws}/{h}/other.csv", False),
        ],
    )
    def test_identical_accept_reject_decisions_across_all_three_boundaries(
        self,
        filename: str,
        content_hash: str,
        path_template: str,
        should_pass: bool,
    ):
        ws_id = str(uuid4())
        file_id = str(uuid4())
        storage_path = path_template.format(ws=ws_id, h=content_hash, fn=filename)

        # 1. Upload path construction (`build_storage_path`) + exact path match
        upload_ok = True
        try:
            built = build_storage_path(ws_id, content_hash, filename)
            if built != storage_path:
                upload_ok = False
        except StoragePathValidationError:
            upload_ok = False

        # 2. Query authorization boundary (`authorize_storage_object`)
        query_ok = True
        try:
            authorize_storage_object(
                workspace_id=ws_id,
                file_id=file_id,
                storage_path=storage_path,
                expected_content_hash=content_hash,
                expected_filename=filename,
            )
        except StoragePathValidationError:
            query_ok = False

        # 3. P2.2.2 relationship detection boundary (`_validate_workspace_storage_path`)
        rel_ok = True
        try:
            _validate_workspace_storage_path(
                ws_id,
                storage_path,
                expected_content_hash=content_hash,
                expected_filename=filename,
            )
        except RelationshipDetectionError:
            rel_ok = False

        assert upload_ok is should_pass
        assert query_ok is should_pass
        assert rel_ok is should_pass

    def test_p2_2_2_historical_detection_accepts_safe_internal_consecutive_dots_filename(self):
        ws_id = str(uuid4())
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())
        b1 = b"customer_id\nC1\nC2\nC3\nC4\nC5\n"
        b2 = b"customer_id,name\nC1,A\nC2,B\nC3,C\nC4,D\nC5,E\n"
        h1 = hashlib.sha256(b1).hexdigest()
        h2 = hashlib.sha256(b2).hexdigest()

        store = FakeSupabaseStore()
        p1 = store.upload(ws_id, h1, "orders..2026.csv", b1)
        p2 = store.upload(ws_id, h2, "customers..2026.csv", b2)

        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": f1, "name": "orders_2026", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": f2, "name": "customers_2026", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_id, "table_id": t2, "name": "customer_id", "data_type": "text"},
        ])
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_id, "filename": "orders..2026.csv", "content_hash": h1, "storage_path": p1, "size_bytes": len(b1), "state": "READY"},
            {"id": f2, "workspace_id": ws_id, "filename": "customers..2026.csv", "content_hash": h2, "storage_path": p2, "size_bytes": len(b2), "state": "READY"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            summary = detect_and_persist_relationships(ws_id, jwt="jwt-ws")

        assert summary.inserted == 1
        assert store.tables["relationships"][0]["confidence"] == 0.99
        assert store.tables["relationships"][0]["detection_method"] == "value_overlap"
