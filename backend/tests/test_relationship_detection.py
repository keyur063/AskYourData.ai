"""
Automated tests for P2.2.1 — Name + type-based relationship detection.

Note on test isolation:
  Database interactions in this file use an in-memory mock of Supabase's
  PostgREST query builder behind `rls_client` (no live Supabase network calls).
  Live Supabase persistence and RLS verification must be run separately against
  the real project.

Coverage:
  1. Exact matching meaningful key names with compatible types.
  2. Supported naming variations (case/separator/camelCase, abbreviations,
     prefixes, table-qualified FK-to-PK, compatible key suffixes).
  3. Matching names with incompatible datatypes.
  4. Generic `id` (and other bare generic key) columns not producing false positives.
  5. Generic non-key columns not producing relationships.
  6. Unrelated tables producing no relationships.
  7. Self-table relationship rejection.
  8. Duplicate and mirrored relationship prevention.
  9. Idempotent repeated detection & protection of confirmed / non-name_similarity rows.
  10. Workspace isolation (pure detector + RLS client + authorized table enforcement).
  11. Confidence score bounds [0, 1] (numeric(4,3)) and deterministic ordering.
  12. Multi-sheet Excel ingestion triggering relationship detection once after all sheets.
  13. Separate CSV uploads triggering CSV-to-CSV relationship detection.
  14. Mixed CSV and Excel uploads triggering CSV-to-Excel relationships.
  15. Relationship persistence failure handling (explicit exception + non-silent upload header/log).
  16. Real local fixture (`test-multitable.xlsx`) parsing + schema inference + detection,
      plus preservation of existing CSV/Excel ingestion and DuckDB query execution.
"""
from __future__ import annotations

import datetime
import io
import logging
import os
from pathlib import Path
from typing import Any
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
from app.catalog.relationship_detection import (
    ColumnMetadata,
    DETECTION_METHOD_NAME_SIMILARITY,
    RelationshipCandidate,
    RelationshipDetectionError,
    TableMetadata,
    are_types_compatible,
    detect_and_persist_relationships,
    detect_relationships,
    normalize_identifier,
    persist_relationships,
)
from app.core.security import CurrentUser, require_user
from app.execution.duckdb_backend import compile_ir, execute_query
from app.ingestion.excel_parser import parse_excel
from app.ingestion.schema_inference import infer_schema
from app.ingestion.storage import authorize_storage_object, build_storage_path


# ---------------------------------------------------------------------------
# Helpers & in-memory PostgREST/Supabase mock (strictly for mocked tests)
# ---------------------------------------------------------------------------

def _tbl(
    name: str,
    columns: list[tuple[str, str]],
    *,
    workspace_id: str = "ws-1",
    table_id: str | None = None,
    source_sheet: str | None = None,
) -> TableMetadata:
    return TableMetadata(
        id=table_id or str(uuid4()),
        workspace_id=workspace_id,
        name=name,
        source_sheet=source_sheet,
        columns=tuple(ColumnMetadata(name=c, data_type=t) for c, t in columns),
    )


def _build_multitable_xlsx_bytes() -> bytes:
    """In-memory workbook matching D:\\askyourdata\\test-multitable.xlsx."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    ws_orders = wb.create_sheet("Orders")
    ws_orders.append(["order_id", "customer_id", "product", "amount", "order_date"])
    ws_orders.append(["ORD001", "C101", "Wireless Mouse", 24.99, datetime.datetime(2026, 1, 5)])
    ws_orders.append(["ORD002", "C102", "USB-C Hub", 39.50, datetime.datetime(2026, 1, 7)])
    ws_orders.append(["ORD003", "C101", "Mechanical Keyboard", 89.00, datetime.datetime(2026, 1, 12)])
    ws_orders.append(["ORD004", "C103", "Laptop Stand", 45.00, datetime.datetime(2026, 1, 15)])
    ws_orders.append(["ORD005", "C104", "Webcam HD", 59.99, datetime.datetime(2026, 1, 18)])
    ws_orders.append(["ORD006", "C102", "Wireless Mouse", 24.99, datetime.datetime(2026, 1, 20)])
    ws_orders.append(["ORD007", "C105", "USB-C Hub", 39.50, datetime.datetime(2026, 1, 22)])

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

    ws_prod = wb.create_sheet("Products")
    ws_prod.append(["sku", "category", "unit_price"])
    ws_prod.append(["SKU-9001", "Accessories", 24.99])
    ws_prod.append(["SKU-9002", "Accessories", 39.50])
    ws_prod.append(["SKU-9003", "Peripherals", 89.00])
    ws_prod.append(["SKU-9004", "Furniture", 45.00])
    ws_prod.append(["SKU-9005", "Electronics", 59.99])

    ws_notes = wb.create_sheet("Notes")
    ws_notes.sheet_state = "hidden"
    ws_notes.append(["internal note"])
    ws_notes.append(["this sheet is intentionally hidden"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class FakeQueryBuilder:
    """Minimal in-memory PostgREST query builder supporting RLS workspace filtering."""

    def __init__(self, store: "FakeSupabaseStore", table_name: str, allowed_workspaces: set[str] | None):
        self._store = store
        self._table = table_name
        self._allowed_workspaces = allowed_workspaces
        self._op: str = "select"
        self._filters: list[tuple[str, str, Any]] = []
        self._payload: Any = None

    def select(self, _cols: str = "*") -> "FakeQueryBuilder":
        self._op = "select"
        return self

    def insert(self, payload: dict | list[dict]) -> "FakeQueryBuilder":
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload: dict) -> "FakeQueryBuilder":
        self._op = "update"
        self._payload = payload
        return self

    def delete(self) -> "FakeQueryBuilder":
        self._op = "delete"
        return self

    def eq(self, column: str, value: Any) -> "FakeQueryBuilder":
        self._filters.append(("eq", column, value))
        return self

    def in_(self, column: str, values: list[Any]) -> "FakeQueryBuilder":
        self._filters.append(("in", column, {str(v) for v in values}))
        return self

    def _matches_filters(self, row: dict) -> bool:
        for kind, col, val in self._filters:
            if kind == "eq" and str(row.get(col)) != str(val):
                return False
            if kind == "in" and str(row.get(col)) not in val:
                return False
        return True

    def _row_visible(self, row: dict) -> bool:
        if self._allowed_workspaces is None:
            return True
        ws_col = "id" if self._table == "workspaces" else "workspace_id"
        return str(row.get(ws_col)) in self._allowed_workspaces

    def execute(self):
        self._store.ops.append((self._table, self._op))

        if self._store.fail_on and self._store.fail_on == (self._table, self._op):
            raise RuntimeError(f"Simulated DB failure on {self._table}.{self._op}")

        rows = self._store.tables[self._table]
        resp = MagicMock()

        if self._op == "select":
            matched = []
            for row in rows:
                if not self._row_visible(row):
                    continue
                if self._matches_filters(row):
                    matched.append(dict(row))
            resp.data = matched
            return resp

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted = []
            for item in items:
                record = dict(item)
                if "id" not in record:
                    record["id"] = str(uuid4())
                if "created_at" not in record:
                    record["created_at"] = "2026-01-01T00:00:00Z"
                if self._allowed_workspaces is not None:
                    ws_val = str(record.get("workspace_id"))
                    if ws_val not in self._allowed_workspaces:
                        raise PermissionError(f"RLS violation inserting into {self._table}")
                if self._table == "catalog_tables":
                    # Enforce catalog_tables_workspace_id_id_key: UNIQUE (workspace_id, id)
                    ws_id_key = (str(record["workspace_id"]), str(record["id"]))
                    for existing in rows:
                        if (str(existing["workspace_id"]), str(existing["id"])) == ws_id_key:
                            raise RuntimeError(
                                'duplicate key value violates unique constraint "catalog_tables_workspace_id_id_key"'
                            )
                # Enforce relationships constraints like Postgres
                if self._table == "relationships":
                    ws_id_str = str(record["workspace_id"])
                    src_key = (ws_id_str, str(record["source_table_id"]))
                    tgt_key = (ws_id_str, str(record["target_table_id"]))
                    catalog_keys = {
                        (str(t["workspace_id"]), str(t["id"]))
                        for t in self._store.tables["catalog_tables"]
                    }
                    if src_key not in catalog_keys:
                        raise RuntimeError(
                            'insert or update on table "relationships" violates foreign key constraint '
                            '"relationships_source_workspace_fkey"'
                        )
                    if tgt_key not in catalog_keys:
                        raise RuntimeError(
                            'insert or update on table "relationships" violates foreign key constraint '
                            '"relationships_target_workspace_fkey"'
                        )
                    conf_val = float(record["confidence"])
                    if not (0.0 <= conf_val <= 1.0):
                        raise RuntimeError(
                            'new row for relation "relationships" violates check constraint '
                            '"relationships_confidence_check"'
                        )
                    unique_key = (
                        str(record["source_table_id"]),
                        record["source_column"],
                        str(record["target_table_id"]),
                        record["target_column"],
                    )
                    for existing in rows:
                        existing_key = (
                            str(existing["source_table_id"]),
                            existing["source_column"],
                            str(existing["target_table_id"]),
                            existing["target_column"],
                        )
                        if existing_key == unique_key:
                            raise RuntimeError("duplicate key value violates unique constraint")
                rows.append(record)
                inserted.append(dict(record))
            resp.data = inserted
            return resp

        if self._op == "update":
            updated = []
            for row in rows:
                if not self._row_visible(row):
                    continue
                if self._matches_filters(row):
                    row.update(self._payload)
                    updated.append(dict(row))
            resp.data = updated
            return resp

        if self._op == "delete":
            kept = []
            deleted = []
            for row in rows:
                if self._row_visible(row) and self._matches_filters(row):
                    deleted.append(dict(row))
                else:
                    kept.append(row)
            self._store.tables[self._table] = kept
            # Simulate ON DELETE CASCADE from catalog_tables (workspace_id, id) to relationships
            if self._table == "catalog_tables" and deleted:
                deleted_keys = {(str(d["workspace_id"]), str(d["id"])) for d in deleted}
                self._store.tables["relationships"] = [
                    rel for rel in self._store.tables["relationships"]
                    if (str(rel["workspace_id"]), str(rel["source_table_id"])) not in deleted_keys
                    and (str(rel["workspace_id"]), str(rel["target_table_id"])) not in deleted_keys
                ]
            resp.data = deleted
            return resp

        raise ValueError(f"Unsupported op {self._op}")


class FakeSupabaseClient:
    def __init__(self, store: "FakeSupabaseStore", allowed_workspaces: set[str] | None):
        self._store = store
        self._allowed_workspaces = allowed_workspaces

    def table(self, name: str) -> FakeQueryBuilder:
        return FakeQueryBuilder(self._store, name, self._allowed_workspaces)


class FakeSupabaseStore:
    def __init__(self):
        self.tables: dict[str, list[dict]] = {
            "workspaces": [],
            "files": [],
            "catalog_tables": [],
            "catalog_columns": [],
            "relationships": [],
        }
        self.ops: list[tuple[str, str]] = []
        self.fail_on: tuple[str, str] | None = None
        self.storage: dict[str, bytes] = {}

    def upload(self, ws: str, h: str, fn: str, raw: bytes) -> str:
        path = build_storage_path(ws, h, fn)
        self.storage[path] = raw
        return path

    def download(
        self,
        *,
        workspace_id: str,
        file_id: str,
        storage_path: str,
        expected_content_hash: str,
        expected_filename: str,
    ) -> bytes:
        authorized = authorize_storage_object(
            workspace_id=workspace_id,
            file_id=file_id,
            storage_path=storage_path,
            expected_content_hash=expected_content_hash,
            expected_filename=expected_filename,
        )
        if authorized.storage_path not in self.storage:
            raise FileNotFoundError("Mock storage object not found")
        return self.storage[authorized.storage_path]

    def rls_for(self, allowed_workspaces: set[str]) -> FakeSupabaseClient:
        return FakeSupabaseClient(self, allowed_workspaces)

    def service(self) -> FakeSupabaseClient:
        return FakeSupabaseClient(self, None)


def _make_files_test_client(user_id: str | None = None, jwt: str = "user-jwt") -> TestClient:
    app = FastAPI()
    app.include_router(files_router)
    uid = user_id or str(uuid4())
    app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=uid, jwt=jwt)
    return TestClient(app)


# =========================================================================
# 1. Exact matching meaningful key names with compatible types
# =========================================================================

class TestExactMeaningfulKeys:

    def test_exact_customer_id_text_match_high_confidence(self):
        orders = _tbl("orders", [("order_id", "text"), ("customer_id", "text"), ("amount", "float")])
        customers = _tbl("customers", [("customer_id", "text"), ("customer_name", "text")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        rel = rels[0]
        assert rel.source_table_id == orders.id
        assert rel.source_column == "customer_id"
        assert rel.target_table_id == customers.id
        assert rel.target_column == "customer_id"
        assert rel.confidence > 0.8
        assert rel.confidence == 0.95
        assert rel.detection_method == DETECTION_METHOD_NAME_SIMILARITY

    def test_exact_integer_key_match(self):
        employees = _tbl("employees", [("employee_id", "integer"), ("department_id", "integer")])
        departments = _tbl("departments", [("department_id", "integer"), ("name", "text")])

        rels = detect_relationships([employees, departments])
        assert len(rels) == 1
        assert rels[0].source_column == "department_id"
        assert rels[0].target_column == "department_id"
        assert rels[0].confidence == 0.95

    def test_exact_natural_domain_key_sku(self):
        inventory = _tbl("inventory", [("sku", "text"), ("warehouse", "text")])
        products = _tbl("products", [("sku", "text"), ("unit_price", "float")])

        rels = detect_relationships([inventory, products])
        assert len(rels) == 1
        assert rels[0].source_column == "sku"
        assert rels[0].target_column == "sku"
        assert rels[0].confidence == 0.95

    def test_nullable_pandas_int_vs_float_key_compatible_with_penalty(self):
        orders = _tbl("orders", [("order_id", "integer"), ("customer_id", "float")])
        customers = _tbl("customers", [("customer_id", "integer"), ("region", "text")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        assert rels[0].confidence == 0.87
        assert 0.8 < rels[0].confidence < 0.95


# =========================================================================
# 2. Supported naming variations
# =========================================================================

class TestNamingVariations:

    def test_normalize_identifier_handles_camel_case_and_separators(self):
        assert normalize_identifier("CustomerID") == "customer_id"
        assert normalize_identifier("customerId") == "customer_id"
        assert normalize_identifier("customer-id") == "customer_id"
        assert normalize_identifier("Customer ID") == "customer_id"
        assert normalize_identifier("SKUCode") == "sku_code"

    def test_case_camelcase_and_separator_variations_preserve_original_names(self):
        orders = _tbl("orders", [("CustomerID", "text"), ("amount", "float")])
        customers = _tbl("customers", [("customer_id", "text"), ("region", "text")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        assert rels[0].source_column == "CustomerID"
        assert rels[0].target_column == "customer_id"
        assert rels[0].confidence == 0.92

    def test_unambiguous_abbreviation_cust_id_to_customer_id(self):
        orders = _tbl("orders", [("cust_id", "integer"), ("total", "float")])
        customers = _tbl("customers", [("customer_id", "integer"), ("region", "text")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        assert rels[0].source_column == "cust_id"
        assert rels[0].target_column == "customer_id"
        assert rels[0].confidence == 0.86

    def test_fk_prefix_and_id_prefix_variations(self):
        orders = _tbl("orders", [("fk_customer_id", "integer")])
        shipments = _tbl("shipments", [("id_customer", "integer")])

        rels = detect_relationships([orders, shipments])
        assert len(rels) == 1
        assert {rels[0].source_column, rels[0].target_column} == {"fk_customer_id", "id_customer"}
        assert rels[0].confidence == 0.86

    def test_table_qualified_fk_to_pk_id_match(self):
        orders = _tbl("orders", [("id", "integer"), ("customer_id", "integer"), ("amount", "float")])
        customers = _tbl("customers", [("id", "integer"), ("name", "text")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        rel = rels[0]
        assert rel.source_table_id == orders.id
        assert rel.source_column == "customer_id"
        assert rel.target_table_id == customers.id
        assert rel.target_column == "id"
        assert rel.confidence == 0.85

    def test_table_qualified_fk_to_pk_with_abbreviation_and_source_sheet(self):
        employees = _tbl(
            "company_employees",
            [("id", "integer"), ("dept_id", "integer")],
            source_sheet="Employees",
        )
        departments = _tbl(
            "company_departments",
            [("id", "integer"), ("name", "text")],
            source_sheet="Departments",
        )

        rels = detect_relationships([employees, departments])
        assert len(rels) == 1
        assert rels[0].source_table_id == employees.id
        assert rels[0].source_column == "dept_id"
        assert rels[0].target_table_id == departments.id
        assert rels[0].target_column == "id"
        assert rels[0].confidence == 0.82

    def test_table_qualified_pk_suppressed_when_direct_key_exists(self):
        orders = _tbl("orders", [("customer_id", "integer")])
        customers = _tbl("customers", [("id", "integer"), ("customer_id", "integer")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        assert rels[0].target_column == "customer_id"
        assert rels[0].confidence == 0.95

    def test_compatible_key_suffixes_customer_id_vs_customer_key(self):
        orders = _tbl("orders", [("customer_id", "text")])
        customers = _tbl("customers", [("customer_key", "text")])

        rels = detect_relationships([orders, customers])
        assert len(rels) == 1
        assert rels[0].confidence == 0.78

    def test_table_qualified_natural_key_product_sku_to_products_sku(self):
        # Verify direction is invariant regardless of whether products.id < orders.id or vice versa.
        for orders_id, products_id in [("aaa-orders", "zzz-products"), ("zzz-orders", "aaa-products")]:
            orders = _tbl("orders", [("order_id", "text"), ("product_sku", "text")], table_id=orders_id)
            products = _tbl("products", [("sku", "text"), ("unit_price", "float")], table_id=products_id)

            rels = detect_relationships([orders, products])
            assert len(rels) == 1
            assert rels[0].source_table_id == orders.id
            assert rels[0].source_column == "product_sku"
            assert rels[0].target_table_id == products.id
            assert rels[0].target_column == "sku"
            assert rels[0].confidence == 0.85


# =========================================================================
# 3. Incompatible datatypes
# =========================================================================

class TestIncompatibleDatatypes:

    @pytest.mark.parametrize("type_a,type_b", [
        ("integer", "text"),
        ("text", "integer"),
        ("float", "text"),
        ("integer", "boolean"),
        ("text", "boolean"),
        ("boolean", "boolean"),
        ("text", "datetime"),
        ("integer", "datetime"),
        ("datetime", "datetime"),
        ("duration", "duration"),
        ("unknown_custom", "unknown_custom"),
    ])
    def test_incompatible_types_rejected(self, type_a: str, type_b: str):
        assert not are_types_compatible(type_a, type_b)
        orders = _tbl("orders", [("customer_id", type_a)])
        customers = _tbl("customers", [("customer_id", type_b)])
        assert detect_relationships([orders, customers]) == []


# =========================================================================
# 4 & 5. Generic `id` and generic non-key columns rejected
# =========================================================================

class TestGenericColumnsRejected:

    @pytest.mark.parametrize("generic_key", ["id", "ID", "code", "key", "uuid", "ref", "number", "row_id", "record_id"])
    def test_generic_bare_and_technical_keys_produce_no_relationship(self, generic_key: str):
        t1 = _tbl("orders", [(generic_key, "integer")])
        t2 = _tbl("customers", [(generic_key, "integer")])
        assert detect_relationships([t1, t2]) == []

    def test_generic_non_key_columns_produce_no_relationship(self):
        cols = [
            ("id", "integer"),
            ("name", "text"),
            ("date", "datetime"),
            ("status", "text"),
            ("description", "text"),
            ("region", "text"),
            ("category", "text"),
            ("amount", "float"),
            ("created_at", "datetime"),
            ("notes", "text"),
        ]
        t1 = _tbl("orders", cols)
        t2 = _tbl("shipments", cols)
        assert detect_relationships([t1, t2]) == []


# =========================================================================
# 6. Unrelated tables
# =========================================================================

class TestUnrelatedTables:

    def test_unrelated_tables_produce_no_relationships(self):
        orders = _tbl("orders", [("order_id", "text"), ("product", "text"), ("amount", "float")])
        products = _tbl("products", [("sku", "text"), ("category", "text"), ("unit_price", "float")])
        weather = _tbl("weather", [("station_id", "text"), ("temperature", "float"), ("observed_date", "datetime")])

        assert detect_relationships([orders, products, weather]) == []


# =========================================================================
# 7. Self-table relationship rejection
# =========================================================================

class TestSelfTableRejection:

    def test_single_table_never_links_to_itself(self):
        # Even with duplicate table passed twice or matching entity + id columns inside one table
        customers = _tbl("customers", [("id", "integer"), ("customer_id", "integer"), ("parent_customer_id", "integer")])
        assert detect_relationships([customers]) == []
        assert detect_relationships([customers, customers]) == []

    def test_persist_rejects_self_table_candidate(self):
        tid = str(uuid4())
        bad = RelationshipCandidate(
            workspace_id="ws-1",
            source_table_id=tid,
            source_column="customer_id",
            target_table_id=tid,
            target_column="customer_id",
            confidence=0.95,
        )
        with pytest.raises(RelationshipDetectionError, match="Self-table"):
            persist_relationships("ws-1", [bad], jwt="fake-jwt")


# =========================================================================
# 8 & 9. Duplicate/mirrored prevention & idempotent persistence
# =========================================================================

class TestIdempotencyAndDuplicatePrevention:

    def test_no_duplicate_or_mirrored_candidates_regardless_of_input_order(self):
        t_orders = _tbl("orders", [("customer_id", "text")], table_id="t-orders")
        t_customers = _tbl("customers", [("customer_id", "text")], table_id="t-customers")

        rels_1 = detect_relationships([t_orders, t_customers])
        rels_2 = detect_relationships([t_customers, t_orders])

        assert len(rels_1) == 1
        assert rels_1 == rels_2
        assert rels_1[0].source_table_id == "t-orders"
        assert rels_1[0].target_table_id == "t-customers"

    def test_repeated_detection_is_idempotent(self):
        ws_id = str(uuid4())
        t_orders_id = str(uuid4())
        t_cust_id = str(uuid4())
        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_orders_id, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_cust_id, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t_orders_id, "name": "customer_id", "data_type": "text", "nullable": False},
            {"id": "c2", "workspace_id": ws_id, "table_id": t_cust_id, "name": "customer_id", "data_type": "text", "nullable": False},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            first = detect_and_persist_relationships(ws_id, jwt="valid-jwt")
            second = detect_and_persist_relationships(ws_id, jwt="valid-jwt")

        assert first.inserted == 1
        assert first.updated == 0
        assert second.inserted == 0
        assert second.updated == 0
        assert second.skipped_unchanged == 1
        assert len(store.tables["relationships"]) == 1

    def test_mirrored_and_confirmed_or_other_method_rows_are_never_overwritten(self):
        ws_id = str(uuid4())
        t_orders_id = str(uuid4())
        t_cust_id = str(uuid4())
        t_inv_id = str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_orders_id, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_cust_id, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
            {"id": t_inv_id, "workspace_id": ws_id, "file_id": "f3", "name": "invoices", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t_orders_id, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_id, "table_id": t_cust_id, "name": "customer_id", "data_type": "text"},
            {"id": "c3", "workspace_id": ws_id, "table_id": t_inv_id, "name": "customer_id", "data_type": "text"},
        ])

        # Pre-seed a MIRRORED manually confirmed relationship (Customers -> Orders)
        store.tables["relationships"].append({
            "id": "rel-manual",
            "workspace_id": ws_id,
            "source_table_id": t_cust_id,
            "source_column": "customer_id",
            "target_table_id": t_orders_id,
            "target_column": "customer_id",
            "confidence": 1.0,
            "detection_method": "manual",
            "confirmed": True,
        })
        # Pre-seed a value_overlap relationship (Invoices -> Customers)
        store.tables["relationships"].append({
            "id": "rel-overlap",
            "workspace_id": ws_id,
            "source_table_id": t_inv_id,
            "source_column": "customer_id",
            "target_table_id": t_cust_id,
            "target_column": "customer_id",
            "confidence": 0.99,
            "detection_method": "value_overlap",
            "confirmed": False,
        })

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            summary = detect_and_persist_relationships(ws_id, jwt="valid-jwt")

        # 3 pairs detected: (Orders, Customers), (Invoices, Customers), (Orders, Invoices)
        # 2 protected (manual mirrored + value_overlap), 1 newly inserted (Orders <-> Invoices)
        assert len(summary.detected) == 3
        assert summary.skipped_protected == 2
        assert summary.inserted == 1
        assert len(store.tables["relationships"]) == 3

        by_id = {r["id"]: r for r in store.tables["relationships"]}
        assert by_id["rel-manual"]["confidence"] == 1.0
        assert by_id["rel-manual"]["detection_method"] == "manual"
        assert by_id["rel-manual"]["confirmed"] is True
        assert by_id["rel-overlap"]["confidence"] == 0.99
        assert by_id["rel-overlap"]["detection_method"] == "value_overlap"

    def test_existing_unconfirmed_name_similarity_with_different_confidence_updates_in_place(self):
        ws_id = str(uuid4())
        t_orders_id = str(uuid4())
        t_cust_id = str(uuid4())
        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_orders_id, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_cust_id, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t_orders_id, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_id, "table_id": t_cust_id, "name": "customer_id", "data_type": "text"},
        ])
        # Pre-seed mirrored unconfirmed name_similarity row with stale confidence
        store.tables["relationships"].append({
            "id": "rel-old",
            "workspace_id": ws_id,
            "source_table_id": t_cust_id,
            "source_column": "customer_id",
            "target_table_id": t_orders_id,
            "target_column": "customer_id",
            "confidence": 0.70,
            "detection_method": "name_similarity",
            "confirmed": False,
        })

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            summary = detect_and_persist_relationships(ws_id, jwt="valid-jwt")

        assert summary.inserted == 0
        assert summary.updated == 1
        assert len(store.tables["relationships"]) == 1
        assert store.tables["relationships"][0]["id"] == "rel-old"
        assert store.tables["relationships"][0]["confidence"] == 0.95


# =========================================================================
# 10. Workspace isolation
# =========================================================================

class TestWorkspaceIsolation:

    def test_pure_detector_never_compares_tables_across_workspaces(self):
        orders_ws_a = _tbl("orders", [("customer_id", "text")], workspace_id="ws-a")
        customers_ws_b = _tbl("customers", [("customer_id", "text")], workspace_id="ws-b")

        assert detect_relationships([orders_ws_a, customers_ws_b]) == []
        assert detect_relationships([orders_ws_a, customers_ws_b], workspace_id="ws-a") == []

    def test_detect_and_persist_uses_rls_client_and_isolates_workspaces(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t_a1, t_a2 = str(uuid4()), str(uuid4())
        t_b1 = str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_a1, "workspace_id": ws_a, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_a2, "workspace_id": ws_a, "file_id": "f2", "name": "customers", "source_sheet": None},
            {"id": t_b1, "workspace_id": ws_b, "file_id": "f3", "name": "invoices", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_a, "table_id": t_a1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_a, "table_id": t_a2, "name": "customer_id", "data_type": "text"},
            {"id": "c3", "workspace_id": ws_b, "table_id": t_b1, "name": "customer_id", "data_type": "text"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})) as mock_rls,
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()) as mock_svc,
        ):
            summary = detect_and_persist_relationships(ws_a, jwt="jwt-for-a")

        assert mock_rls.called
        assert mock_svc.called
        assert all(call.args == ("jwt-for-a",) for call in mock_rls.call_args_list)
        assert summary.inserted == 1
        assert len(store.tables["relationships"]) == 1
        rel = store.tables["relationships"][0]
        assert rel["workspace_id"] == ws_a
        assert {rel["source_table_id"], rel["target_table_id"]} == {t_a1, t_a2}
        assert t_b1 not in {rel["source_table_id"], rel["target_table_id"]}

    def test_persist_rejects_candidate_referencing_unauthorized_table(self):
        ws_a = str(uuid4())
        cand = RelationshipCandidate(
            workspace_id=ws_a,
            source_table_id="t-a1",
            source_column="customer_id",
            target_table_id="t-outside-ws",
            target_column="customer_id",
            confidence=0.95,
        )
        with pytest.raises(RelationshipDetectionError, match="outside workspace"):
            persist_relationships(
                ws_a,
                [cand],
                jwt="jwt-for-a",
                authorized_table_ids=frozenset({"t-a1", "t-a2"}),
            )

    def test_composite_fk_rejects_cross_workspace_target_even_without_app_allowlist(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t_a1 = str(uuid4())
        t_b1 = str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_a1, "workspace_id": ws_a, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_b1, "workspace_id": ws_b, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])

        cross_ws_target = RelationshipCandidate(
            workspace_id=ws_a,
            source_table_id=t_a1,
            source_column="customer_id",
            target_table_id=t_b1,
            target_column="customer_id",
            confidence=0.95,
        )

        # SH-4: Even without caller-supplied authorized_table_ids, persist_relationships
        # verifies catalog ownership via RLS and rejects BEFORE calling service_client().
        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()) as spy_svc,
        ):
            with pytest.raises(RelationshipDetectionError, match="unauthorized table"):
                persist_relationships(ws_a, [cross_ws_target], jwt="jwt-for-a")
            spy_svc.assert_not_called()

        # Defense-in-depth: DB composite FK also rejects cross-workspace target_table_id.
        with pytest.raises(RuntimeError, match="relationships_target_workspace_fkey"):
            store.service().table("relationships").insert({
                "workspace_id": ws_a,
                "source_table_id": t_a1,
                "source_column": "customer_id",
                "target_table_id": t_b1,
                "target_column": "customer_id",
                "confidence": 0.95,
                "detection_method": "name_similarity",
                "confirmed": False,
            }).execute()

        assert store.tables["relationships"] == []

    def test_composite_fk_rejects_cross_workspace_source_even_without_app_allowlist(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t_a1 = str(uuid4())
        t_b1 = str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_a1, "workspace_id": ws_a, "file_id": "f1", "name": "customers", "source_sheet": None},
            {"id": t_b1, "workspace_id": ws_b, "file_id": "f2", "name": "orders", "source_sheet": None},
        ])

        cross_ws_source = RelationshipCandidate(
            workspace_id=ws_a,
            source_table_id=t_b1,
            source_column="customer_id",
            target_table_id=t_a1,
            target_column="customer_id",
            confidence=0.95,
        )

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()) as spy_svc,
        ):
            with pytest.raises(RelationshipDetectionError, match="unauthorized table"):
                persist_relationships(ws_a, [cross_ws_source], jwt="jwt-for-a")
            spy_svc.assert_not_called()

        with pytest.raises(RuntimeError, match="relationships_source_workspace_fkey"):
            store.service().table("relationships").insert({
                "workspace_id": ws_a,
                "source_table_id": t_b1,
                "source_column": "customer_id",
                "target_table_id": t_a1,
                "target_column": "customer_id",
                "confidence": 0.95,
                "detection_method": "name_similarity",
                "confirmed": False,
            }).execute()

        assert store.tables["relationships"] == []

    def test_deleting_catalog_table_cascades_dependent_relationships_in_workspace(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t_a1, t_a2, t_a3 = str(uuid4()), str(uuid4()), str(uuid4())
        t_b1, t_b2 = str(uuid4()), str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_a1, "workspace_id": ws_a, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_a2, "workspace_id": ws_a, "file_id": "f2", "name": "customers", "source_sheet": None},
            {"id": t_a3, "workspace_id": ws_a, "file_id": "f3", "name": "invoices", "source_sheet": None},
            {"id": t_b1, "workspace_id": ws_b, "file_id": "f4", "name": "orders", "source_sheet": None},
            {"id": t_b2, "workspace_id": ws_b, "file_id": "f5", "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_a, "table_id": t_a1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_a, "table_id": t_a2, "name": "customer_id", "data_type": "text"},
            {"id": "c3", "workspace_id": ws_a, "table_id": t_a3, "name": "customer_id", "data_type": "text"},
            {"id": "c4", "workspace_id": ws_b, "table_id": t_b1, "name": "customer_id", "data_type": "text"},
            {"id": "c5", "workspace_id": ws_b, "table_id": t_b2, "name": "customer_id", "data_type": "text"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            detect_and_persist_relationships(ws_a, jwt="jwt-for-a")
        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_b})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            detect_and_persist_relationships(ws_b, jwt="jwt-for-b")

        # ws_a has 3 pairs (orders<->customers, invoices<->customers, orders<->invoices); ws_b has 1 pair
        assert len(store.tables["relationships"]) == 4

        # Deleting customers (t_a2) cascades the 2 relationships referencing it, preserving orders<->invoices and ws_b
        store.rls_for({ws_a}).table("catalog_tables").delete().eq("id", t_a2).execute()
        remaining = store.tables["relationships"]
        assert len(remaining) == 2
        assert all(
            r["source_table_id"] != t_a2 and r["target_table_id"] != t_a2
            for r in remaining
        )
        assert {r["workspace_id"] for r in remaining} == {ws_a, ws_b}


# =========================================================================
# 11. Confidence score bounds and deterministic results
# =========================================================================

class TestConfidenceBoundsAndDeterminism:

    def test_scores_bounded_and_deterministic_under_permutations(self):
        t1 = _tbl("orders", [("order_id", "text"), ("customer_id", "text"), ("dept_id", "float")], table_id="t1")
        t2 = _tbl("customers", [("customer_id", "text"), ("customer_key", "text")], table_id="t2")
        t3 = _tbl("departments", [("id", "integer"), ("name", "text")], table_id="t3")

        baseline = detect_relationships([t1, t2, t3])
        reversed_order = detect_relationships([t3, t2, t1])
        shuffled_cols_t1 = _tbl("orders", list(reversed([(c.name, c.data_type) for c in t1.columns])), table_id="t1")
        permuted = detect_relationships([t2, shuffled_cols_t1, t3])

        assert baseline == reversed_order == permuted
        assert len(baseline) >= 2
        for rel in baseline:
            assert 0.0 <= rel.confidence <= 1.0
            assert round(rel.confidence, 3) == rel.confidence
            assert rel.detection_method == DETECTION_METHOD_NAME_SIMILARITY


# =========================================================================
# 12, 13, 14, 15. Ingestion integration (mocked DB) + failure handling
# =========================================================================

class TestIngestionIntegrationMockedDB:
    """Mocked HTTP upload integration tests (in-memory FakeSupabaseStore, not live Supabase)."""

    def _wire_upload_mocks(self, store: FakeSupabaseStore, ws_id: str, user_id: str):
        store.tables["workspaces"].append({"id": ws_id, "name": "Test WS", "created_by": user_id})

        def _fake_create_catalog_entry(
            workspace_id: str,
            file_id: str,
            table_name: str,
            row_count: int,
            columns: list[dict],
            source_sheet: str | None = None,
        ) -> dict:
            tid = str(uuid4())
            table_row = {
                "id": tid,
                "workspace_id": workspace_id,
                "file_id": file_id,
                "name": table_name,
                "row_count": row_count,
                "source_sheet": source_sheet,
            }
            store.tables["catalog_tables"].append(table_row)
            for col in columns:
                store.tables["catalog_columns"].append({
                    "id": str(uuid4()),
                    "workspace_id": workspace_id,
                    "table_id": tid,
                    "name": col["name"],
                    "data_type": col["data_type"],
                    "nullable": col["nullable"],
                })
            return table_row

        return _fake_create_catalog_entry

    def test_multisheet_excel_upload_runs_detection_once_after_all_sheets(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        store = FakeSupabaseStore()
        fake_create = self._wire_upload_mocks(store, ws_id, user_id)
        xlsx_bytes = _build_multitable_xlsx_bytes()

        rls = store.rls_for({ws_id})
        svc = store.service()

        with (
            patch("app.api.files.rls_client", return_value=rls),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch(
                "app.api.files.detect_and_persist_relationships",
                wraps=detect_and_persist_relationships,
            ) as spy_detect,
        ):
            client = _make_files_test_client(user_id=user_id, jwt="ws-jwt")
            resp = client.post(
                f"/workspaces/{ws_id}/files",
                files={
                    "file": (
                        "test-multitable.xlsx",
                        xlsx_bytes,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

        assert resp.status_code == 201
        assert resp.headers.get("X-Relationship-Detection") == "ok"

        # Detection must run ONCE after all 3 visible sheets, NOT 3 times!
        assert spy_detect.call_count == 1
        assert len(spy_detect.call_args.kwargs["new_table_ids"]) == 3

        # 3 visible sheets catalogued; hidden Notes excluded
        tables_by_sheet = {t["source_sheet"]: t for t in store.tables["catalog_tables"]}
        assert set(tables_by_sheet.keys()) == {"Orders", "Customers", "Products"}

        # Exactly 1 relationship persisted: Orders.customer_id -> Customers.customer_id
        # (P2.2.2 confirms 5/5 = 100% FK value overlap and boosts 0.95 -> 0.99)
        assert len(store.tables["relationships"]) == 1
        rel = store.tables["relationships"][0]
        assert rel["workspace_id"] == ws_id
        assert rel["source_table_id"] == tables_by_sheet["Orders"]["id"]
        assert rel["source_column"] == "customer_id"
        assert rel["target_table_id"] == tables_by_sheet["Customers"]["id"]
        assert rel["target_column"] == "customer_id"
        assert rel["confidence"] == 0.99
        assert rel["confidence"] > 0.8
        assert rel["detection_method"] == "value_overlap"
        assert rel["confirmed"] is False

    def test_separate_csv_uploads_detect_csv_to_csv_relationship(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        store = FakeSupabaseStore()
        fake_create = self._wire_upload_mocks(store, ws_id, user_id)

        customers_csv = b"customer_id,customer_name,region\nC101,Aarav,West\nC102,Diya,North\n"
        orders_csv = b"order_id,customer_id,amount\nO1,C101,50.0\nO2,C102,75.0\n"

        rls = store.rls_for({ws_id})
        svc = store.service()

        with (
            patch("app.api.files.rls_client", return_value=rls),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            client = _make_files_test_client(user_id=user_id, jwt="ws-jwt")
            r1 = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("customers.csv", customers_csv, "text/csv")},
            )
            assert r1.status_code == 201
            assert len(store.tables["relationships"]) == 0

            r2 = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("orders.csv", orders_csv, "text/csv")},
            )
            assert r2.status_code == 201
            assert r2.headers.get("X-Relationship-Detection") == "ok"

        tables_by_name = {t["name"]: t for t in store.tables["catalog_tables"]}
        assert len(store.tables["relationships"]) == 1
        rel = store.tables["relationships"][0]
        assert rel["source_table_id"] == tables_by_name["orders"]["id"]
        assert rel["source_column"] == "customer_id"
        assert rel["target_table_id"] == tables_by_name["customers"]["id"]
        assert rel["target_column"] == "customer_id"
        # 2-row sample (< 3 usable observations) is inconclusive -> preserves name_similarity
        assert rel["confidence"] == 0.95
        assert rel["detection_method"] == "name_similarity"

    def test_mixed_excel_and_csv_uploads_detect_cross_format_relationships(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        store = FakeSupabaseStore()
        fake_create = self._wire_upload_mocks(store, ws_id, user_id)

        xlsx_bytes = _build_multitable_xlsx_bytes()
        invoices_csv = b"invoice_id,order_id,customer_id,paid_amount\nINV1,ORD001,C101,24.99\n"

        rls = store.rls_for({ws_id})
        svc = store.service()

        with (
            patch("app.api.files.rls_client", return_value=rls),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            client = _make_files_test_client(user_id=user_id, jwt="ws-jwt")
            r1 = client.post(
                f"/workspaces/{ws_id}/files",
                files={
                    "file": (
                        "test-multitable.xlsx",
                        xlsx_bytes,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert r1.status_code == 201
            assert len(store.tables["relationships"]) == 1

            r2 = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("invoices.csv", invoices_csv, "text/csv")},
            )
            assert r2.status_code == 201
            assert r2.headers.get("X-Relationship-Detection") == "ok"

        tables_by_name = {t["name"]: t for t in store.tables["catalog_tables"]}
        orders_id = tables_by_name["test_multitable_orders"]["id"]
        customers_id = tables_by_name["test_multitable_customers"]["id"]
        products_id = tables_by_name["test_multitable_products"]["id"]
        invoices_id = tables_by_name["invoices"]["id"]

        # Expected relationships:
        #   1. Orders.customer_id -> Customers.customer_id (Excel-to-Excel)
        #   2. invoices.order_id -> Orders.order_id (CSV-to-Excel)
        #   3. invoices.customer_id -> Customers.customer_id (CSV-to-Excel)
        #   4. invoices.customer_id <-> Orders.customer_id (CSV-to-Excel shared key)
        # Products remains completely unrelated.
        rel_pairs = {
            frozenset({(r["source_table_id"], r["source_column"]), (r["target_table_id"], r["target_column"])})
            for r in store.tables["relationships"]
        }
        assert len(store.tables["relationships"]) == 4
        assert frozenset({(orders_id, "customer_id"), (customers_id, "customer_id")}) in rel_pairs
        assert frozenset({(invoices_id, "order_id"), (orders_id, "order_id")}) in rel_pairs
        assert frozenset({(invoices_id, "customer_id"), (customers_id, "customer_id")}) in rel_pairs
        assert frozenset({(invoices_id, "customer_id"), (orders_id, "customer_id")}) in rel_pairs
        assert all(
            r["source_table_id"] != products_id and r["target_table_id"] != products_id
            for r in store.tables["relationships"]
        )

    def test_persistence_failure_raises_in_detector_and_surfaces_on_upload(self, caplog):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        store = FakeSupabaseStore()
        fake_create = self._wire_upload_mocks(store, ws_id, user_id)
        store.fail_on = ("relationships", "insert")

        rls = store.rls_for({ws_id})
        svc = store.service()
        xlsx_bytes = _build_multitable_xlsx_bytes()

        # 1. Upload endpoint preserves READY 201 response, logs ERROR, and sets explicit failure header
        with (
            patch("app.api.files.rls_client", return_value=rls),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
            caplog.at_level(logging.ERROR),
        ):
            client = _make_files_test_client(user_id=user_id, jwt="ws-jwt")
            resp = client.post(
                f"/workspaces/{ws_id}/files",
                files={
                    "file": (
                        "test-multitable.xlsx",
                        xlsx_bytes,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

        assert resp.status_code == 201
        assert resp.headers.get("X-Relationship-Detection") == "failed"
        assert any("relationship detection failed" in rec.message for rec in caplog.records)

        # 2. Direct call to detect_and_persist_relationships NEVER swallows persistence errors
        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            with pytest.raises(RelationshipDetectionError, match="Failed to persist"):
                detect_and_persist_relationships(ws_id, jwt="ws-jwt")


# =========================================================================
# 16. Real local fixture `test-multitable.xlsx` & execution preservation
# =========================================================================

class TestLocalMultitableFixtureAndExecutionPreservation:

    def test_local_test_multitable_xlsx_fixture_detection_and_execution(self):
        fixture_path = Path(__file__).resolve().parents[2] / "test-multitable.xlsx"
        if not fixture_path.exists():
            pytest.skip(f"Local fixture not present at {fixture_path}")

        raw = fixture_path.read_bytes()
        sheets = parse_excel(raw)
        assert [name for name, _ in sheets] == ["Orders", "Customers", "Products"]

        ws_id = str(uuid4())
        tables = [
            TableMetadata(
                id=f"tbl-{sheet_name.lower()}",
                workspace_id=ws_id,
                name=f"test_multitable_{sheet_name.lower()}",
                source_sheet=sheet_name,
                columns=tuple(
                    ColumnMetadata(
                        name=col["name"],
                        data_type=col["data_type"],
                        nullable=col["nullable"],
                    )
                    for col in infer_schema(df)
                ),
            )
            for sheet_name, df in sheets
        ]

        rels = detect_relationships(tables, workspace_id=ws_id)
        assert len(rels) == 1
        rel = rels[0]
        assert rel.source_table_id == "tbl-orders"
        assert rel.source_column == "customer_id"
        assert rel.target_table_id == "tbl-customers"
        assert rel.target_column == "customer_id"
        assert rel.confidence > 0.8
        assert rel.confidence == 0.95
        assert rel.detection_method == "name_similarity"

        # Verify existing single-table DuckDB execution on Excel still works identically
        sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "test_multitable_orders",
            "operation": "aggregation",
            "metrics": [{"column": "order_id", "aggregation": "COUNT", "alias": "cnt"}],
        })
        result = execute_query(sql, raw, source_sheet="Orders")
        assert result["rows"] == [[7]]
