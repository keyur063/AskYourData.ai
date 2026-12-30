"""
Tests for Excel query execution, source_sheet handling, repair-loop gating on
I/O errors, and server-path sanitization in API error responses.
"""
from __future__ import annotations

import datetime
import io
import os
from unittest.mock import MagicMock, patch
from uuid import uuid4

import openpyxl
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Ensure test encryption key is set before importing app modules.
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.core.config import Settings
import app.core.config as config_mod
if not config_mod.settings.encryption_key:
    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    config_mod.settings = Settings()

from app.api.files import router as files_router
from app.api.query import router as query_router, _sanitize_error_for_client
from app.core.security import CurrentUser, require_user
from app.execution.duckdb_backend import (
    FileLoadError,
    compile_ir,
    execute_query,
)
from app.llm.repair import QueryRepairFailed


# ---------------------------------------------------------------------------
# Fixture workbook matching test-multitable.xlsx structure
# ---------------------------------------------------------------------------

def _build_multitable_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    # Sheet 1: Orders (7 rows)
    ws_orders = wb.create_sheet("Orders")
    ws_orders.append(["order_id", "customer_id", "product", "amount", "order_date"])
    ws_orders.append(["ORD001", "C101", "Wireless Mouse", 24.99, datetime.datetime(2026, 1, 5)])
    ws_orders.append(["ORD002", "C102", "USB-C Hub", 39.50, datetime.datetime(2026, 1, 7)])
    ws_orders.append(["ORD003", "C101", "Mechanical Keyboard", 89.00, datetime.datetime(2026, 1, 12)])
    ws_orders.append(["ORD004", "C103", "Laptop Stand", 45.00, datetime.datetime(2026, 1, 15)])
    ws_orders.append(["ORD005", "C104", "Webcam HD", 59.99, datetime.datetime(2026, 1, 18)])
    ws_orders.append(["ORD006", "C102", "Wireless Mouse", 24.99, datetime.datetime(2026, 1, 20)])
    ws_orders.append(["ORD007", "C105", "USB-C Hub", 39.50, datetime.datetime(2026, 1, 22)])

    # Sheet 2: Customers (blank leading row + merged title row + header + 5 rows)
    ws_cust = wb.create_sheet("Customers")
    ws_cust.append([None, None, None])
    ws_cust.append(["Customer Master Data", None, None])
    ws_cust.merge_cells("A2:C2")
    ws_cust.append(["customer_id", "customer_name", "region"])
    ws_cust.append(["C101", "Aarav Mehta", "West"])
    ws_cust.append(["C102", "Diya Shah", "North"])
    ws_cust.append(["C103", "Kabir Nair", "South"])
    ws_cust.append(["C104", "Myra Iyer", "East"])
    ws_cust.append(["C105", "Vihaan Rao", "West"])

    # Sheet 3: Products (5 rows; avg = 51.696, max = SKU-9003 @ 89.00)
    ws_prod = wb.create_sheet("Products")
    ws_prod.append(["sku", "category", "unit_price"])
    ws_prod.append(["SKU-9001", "Accessories", 24.99])
    ws_prod.append(["SKU-9002", "Accessories", 39.50])
    ws_prod.append(["SKU-9003", "Peripherals", 89.00])
    ws_prod.append(["SKU-9004", "Furniture", 45.00])
    ws_prod.append(["SKU-9005", "Electronics", 59.99])

    # Sheet 4: Notes (hidden)
    ws_notes = wb.create_sheet("Notes")
    ws_notes.sheet_state = "hidden"
    ws_notes.append(["internal note"])
    ws_notes.append(["this sheet is intentionally hidden"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


_MULTITABLE_BYTES = _build_multitable_xlsx()


# =========================================================================
# DuckDB Excel execution tests
# =========================================================================

class TestExcelExecution:
    """execute_query loads the exact source_sheet from .xlsx bytes."""

    def test_products_average_unit_price(self):
        sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_products",
            "operation": "aggregation",
            "metrics": [{"column": "unit_price", "aggregation": "AVG", "alias": "avg_price"}],
        })
        result = execute_query(sql, _MULTITABLE_BYTES, source_sheet="Products")
        assert result["columns"] == ["avg_price"]
        assert abs(result["rows"][0][0] - 51.696) < 0.01

    def test_products_highest_unit_price(self):
        sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_products",
            "operation": "preview",
            "dimensions": ["sku", "unit_price"],
            "order_by": [{"column": "unit_price", "direction": "DESC"}],
            "limit": 1,
        })
        result = execute_query(sql, _MULTITABLE_BYTES, source_sheet="Products")
        assert result["rows"] == [["SKU-9003", 89.0]]

    def test_orders_count(self):
        sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_orders",
            "operation": "aggregation",
            "metrics": [{"column": "order_id", "aggregation": "COUNT", "alias": "order_count"}],
        })
        result = execute_query(sql, _MULTITABLE_BYTES, source_sheet="Orders")
        assert result["rows"] == [[7]]

    def test_customers_count_and_clean_columns(self):
        """Customers sheet has blank row + merged title row above real header."""
        preview_sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_customers",
            "operation": "preview",
        })
        preview = execute_query(preview_sql, _MULTITABLE_BYTES, source_sheet="Customers")
        assert preview["columns"] == ["customer_id", "customer_name", "region"]
        assert len(preview["rows"]) == 5

        count_sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_customers",
            "operation": "aggregation",
            "metrics": [{"column": "customer_id", "aggregation": "COUNT", "alias": "cnt"}],
        })
        count_res = execute_query(count_sql, _MULTITABLE_BYTES, source_sheet="Customers")
        assert count_res["rows"] == [[5]]

    def test_hidden_sheet_raises_file_load_error(self):
        with pytest.raises(FileLoadError, match="hidden"):
            execute_query('SELECT * FROM "data"', _MULTITABLE_BYTES, source_sheet="Notes")

    def test_missing_sheet_raises_file_load_error(self):
        with pytest.raises(FileLoadError, match="not found"):
            execute_query('SELECT * FROM "data"', _MULTITABLE_BYTES, source_sheet="DoesNotExist")

    def test_xlsx_bytes_with_none_source_sheet_raises_file_load_error(self):
        """Legacy xlsx bytes without source_sheet must not be parsed as latin-1 CSV."""
        with pytest.raises(FileLoadError, match="source_sheet"):
            execute_query('SELECT * FROM "data"', _MULTITABLE_BYTES, source_sheet=None)

    def test_corrupt_xlsx_raises_file_load_error(self):
        with pytest.raises(FileLoadError, match="Could not open Excel workbook"):
            execute_query('SELECT * FROM "data"', b"not-a-zip-file", source_sheet="Products")


# =========================================================================
# Query endpoint: repair-loop gating & path sanitization
# =========================================================================

def _make_test_client() -> TestClient:
    app = FastAPI()
    app.include_router(files_router)
    app.include_router(query_router)
    app.dependency_overrides[require_user] = lambda: CurrentUser(
        user_id=str(uuid4()), jwt="fake-jwt"
    )
    return TestClient(app)


def _mock_file_lookup(
    workspace_id: str,
    file_id: str,
    filename: str = "test.xlsx",
    content_hash: str = "a" * 64,
    state: str = "READY",
):
    mock_rls = MagicMock()
    (
        mock_rls.table.return_value
        .select.return_value
        .eq.return_value
        .eq.return_value
        .maybe_single.return_value
        .execute.return_value
    ).data = {
        "id": file_id,
        "workspace_id": workspace_id,
        "filename": filename,
        "content_hash": content_hash,
        "storage_path": f"{workspace_id}/{content_hash}/{filename}",
        "state": state,
    }
    return mock_rls


class TestQueryErrorHandlingAndSanitization:
    """File/I/O errors skip LLM repair and never leak server filesystem paths."""

    def test_sanitize_strips_windows_and_unix_paths(self):
        raw = (
            "Invalid Input Error: Error when sniffing file "
            "'C:/Users/DELL/AppData/Local/Temp/tmpjfecalfh.csv' "
            "and /tmp/secret_file.csv or D:\\askyourdata\\backend\\data.csv"
        )
        cleaned = _sanitize_error_for_client(raw)
        assert "C:/Users" not in cleaned
        assert "tmpjfecalfh.csv" not in cleaned
        assert "/tmp/secret_file.csv" not in cleaned
        assert "D:\\askyourdata" not in cleaned
        assert "[redacted-path]" in cleaned

    @patch("app.api.query.attempt_repair")
    @patch("app.api.query.fetch_file")
    @patch("app.core.supabase_client.rls_client")
    @patch("app.api.query.plan_query")
    @patch("app.api.query.get_table_with_columns")
    def test_file_load_error_skips_repair_and_hides_paths(
        self,
        mock_get_table,
        mock_plan,
        mock_rls_client,
        mock_fetch_file,
        mock_repair,
    ):
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        mock_get_table.return_value = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "test_multitable_products",
            "source_sheet": "Products",
            "columns": [{"name": "unit_price", "data_type": "decimal"}],
        }
        mock_plan.return_value = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_products",
            "operation": "aggregation",
            "metrics": [{"column": "unit_price", "aggregation": "AVG"}],
            "confidence": 0.95,
        }
        mock_rls_client.return_value = _mock_file_lookup(ws_id, file_id)
        # Return corrupt bytes so _load_dataframe_from_bytes raises FileLoadError
        mock_fetch_file.return_value = b"corrupt-xlsx-bytes"

        client = _make_test_client()
        resp = client.post(
            f"/workspaces/{ws_id}/query",
            json={"question": "average unit price", "table_id": table_id},
        )

        assert resp.status_code == 500
        mock_repair.assert_not_called()
        detail = resp.json()["detail"]
        assert "Could not load the source data file" in detail
        assert "C:/" not in detail
        assert "C:\\" not in detail

    @patch("app.api.query.attempt_repair")
    @patch("app.api.query.fetch_file")
    @patch("app.core.supabase_client.rls_client")
    @patch("app.api.query.plan_query")
    @patch("app.api.query.get_table_with_columns")
    def test_storage_fetch_error_skips_repair_and_returns_clean_500(
        self,
        mock_get_table,
        mock_plan,
        mock_rls_client,
        mock_fetch_file,
        mock_repair,
    ):
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        mock_get_table.return_value = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "sales",
            "source_sheet": None,
            "columns": [{"name": "price", "data_type": "decimal"}],
        }
        mock_plan.return_value = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "price", "aggregation": "AVG"}],
            "confidence": 0.95,
        }
        mock_rls_client.return_value = _mock_file_lookup(ws_id, file_id, filename="sales.csv")
        mock_fetch_file.side_effect = RuntimeError("Storage error at C:/Users/DELL/Temp/x")

        client = _make_test_client()
        resp = client.post(
            f"/workspaces/{ws_id}/query",
            json={"question": "average price", "table_id": table_id},
        )

        assert resp.status_code == 500
        mock_repair.assert_not_called()
        detail = resp.json()["detail"]
        assert "C:/Users" not in detail

    @patch("app.api.query.attempt_repair")
    @patch("app.api.query.fetch_file")
    @patch("app.core.supabase_client.rls_client")
    @patch("app.api.query.plan_query")
    @patch("app.api.query.get_table_with_columns")
    def test_genuine_sql_error_still_runs_repair_and_sanitizes_failure(
        self,
        mock_get_table,
        mock_plan,
        mock_rls_client,
        mock_fetch_file,
        mock_repair,
    ):
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        mock_get_table.return_value = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "test_multitable_products",
            "source_sheet": "Products",
            "columns": [{"name": "unit_price", "data_type": "decimal"}],
        }
        # Deliberately bad column name triggers DuckDB BinderException (SQL error)
        mock_plan.return_value = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_products",
            "operation": "aggregation",
            "metrics": [{"column": "nonexistent_col", "aggregation": "AVG"}],
            "confidence": 0.95,
        }
        mock_rls_client.return_value = _mock_file_lookup(ws_id, file_id)
        mock_fetch_file.return_value = _MULTITABLE_BYTES
        mock_repair.side_effect = QueryRepairFailed(
            original_sql='SELECT AVG("nonexistent_col") FROM "data"',
            original_error='Binder Error near C:/Users/DELL/AppData/Local/Temp/foo.csv',
            repair_error="still failed",
        )

        client = _make_test_client()
        resp = client.post(
            f"/workspaces/{ws_id}/query",
            json={"question": "average unit price", "table_id": table_id},
        )

        assert resp.status_code == 422
        mock_repair.assert_called_once()
        # Confirm source_sheet was passed into attempt_repair
        assert mock_repair.call_args.kwargs["source_sheet"] == "Products"
        detail = resp.json()["detail"]
        assert "C:/Users/DELL" not in detail
        assert "[redacted-path]" in detail


# =========================================================================
# Upload endpoint: source_sheet population (.xlsx vs .csv) + hidden sheet
# =========================================================================

class TestUploadSourceSheet:
    """Upload endpoint stores exact source_sheet for Excel and None for CSV."""

    @patch("app.api.files.create_catalog_entry")
    @patch("app.api.files.upload_file", return_value="ws/hash/test-multitable.xlsx")
    @patch("app.api.files.service_client")
    @patch("app.api.files.rls_client")
    def test_xlsx_upload_populates_source_sheet_and_skips_hidden(
        self, mock_rls, mock_svc, mock_upload, mock_create_catalog
    ):
        ws_id = str(uuid4())
        file_id = str(uuid4())
        user_id = str(uuid4())

        # Workspace check passes
        mock_rls.return_value.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": ws_id}
        ]
        # Duplicate check empty, files insert succeeds
        svc = mock_svc.return_value
        svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        svc.table.return_value.insert.return_value.execute.return_value.data = [{
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "test-multitable.xlsx",
            "storage_path": "ws/hash/test-multitable.xlsx",
            "content_hash": "abc123",
            "size_bytes": len(_MULTITABLE_BYTES),
            "row_count": 17,
            "state": "READY",
            "error_message": None,
            "uploaded_by": user_id,
            "created_at": "2026-01-01T00:00:00Z",
        }]

        client = _make_test_client()
        resp = client.post(
            f"/workspaces/{ws_id}/files",
            files={"file": ("test-multitable.xlsx", _MULTITABLE_BYTES, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert resp.status_code == 201
        assert mock_create_catalog.call_count == 3

        calls = [c.kwargs for c in mock_create_catalog.call_args_list]
        sheet_by_table = {c["table_name"]: c["source_sheet"] for c in calls}
        rows_by_sheet = {c["source_sheet"]: c["row_count"] for c in calls}
        cols_by_sheet = {c["source_sheet"]: [col["name"] for col in c["columns"]] for c in calls}

        # Exact original sheet names stored, hidden Notes excluded
        assert set(rows_by_sheet.keys()) == {"Orders", "Customers", "Products"}
        assert "Notes" not in rows_by_sheet
        assert sheet_by_table == {
            "test_multitable_orders": "Orders",
            "test_multitable_customers": "Customers",
            "test_multitable_products": "Products",
        }
        assert rows_by_sheet == {"Orders": 7, "Customers": 5, "Products": 5}
        assert cols_by_sheet["Customers"] == ["customer_id", "customer_name", "region"]

    @patch("app.api.files.create_catalog_entry")
    @patch("app.api.files.upload_file", return_value="ws/hash/sales.csv")
    @patch("app.api.files.service_client")
    @patch("app.api.files.rls_client")
    def test_csv_upload_sets_source_sheet_none(
        self, mock_rls, mock_svc, mock_upload, mock_create_catalog
    ):
        ws_id = str(uuid4())
        file_id = str(uuid4())
        user_id = str(uuid4())
        csv_bytes = b"region,amount\nNorth,100\nSouth,200\n"

        mock_rls.return_value.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": ws_id}
        ]
        svc = mock_svc.return_value
        svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        svc.table.return_value.insert.return_value.execute.return_value.data = [{
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "sales.csv",
            "storage_path": "ws/hash/sales.csv",
            "content_hash": "def456",
            "size_bytes": len(csv_bytes),
            "row_count": 2,
            "state": "READY",
            "error_message": None,
            "uploaded_by": user_id,
            "created_at": "2026-01-01T00:00:00Z",
        }]

        client = _make_test_client()
        resp = client.post(
            f"/workspaces/{ws_id}/files",
            files={"file": ("sales.csv", csv_bytes, "text/csv")},
        )
        assert resp.status_code == 201
        mock_create_catalog.assert_called_once()
        assert mock_create_catalog.call_args.kwargs["source_sheet"] is None
        assert mock_create_catalog.call_args.kwargs["table_name"] == "sales"

