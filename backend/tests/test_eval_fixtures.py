"""
L7.1 — Automated evaluation: 10 fixture questions against sales.csv.

These tests verify the compiler + executor pipeline end-to-end using the
10 fixture IRs from L5.2. The LLM planning step is bypassed — we pass the
known-correct IRs directly to compile_ir() and execute_query().

This is the offline half of L7.1. The manual half (asking the same
questions through the UI with a real Groq key) is documented in
docs/eval-L7.1.md.

Expected answers are computed from tests/fixtures/sales.csv:
  region,product,quantity,price  (12 rows)
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "test")
from cryptography.fernet import Fernet
os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()

from app.execution.duckdb_backend import compile_ir, execute_query

# ---------------------------------------------------------------------------
# Fixture CSV
# ---------------------------------------------------------------------------

_CSV = (Path(__file__).parent / "fixtures" / "sales.csv").read_bytes()

# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def run(ir: dict) -> dict:
    """Strip confidence, compile IR, execute against fixture CSV."""
    clean_ir = {k: v for k, v in ir.items() if k != "confidence"}
    sql = compile_ir(clean_ir)
    return execute_query(sql, _CSV)


# ---------------------------------------------------------------------------
# Q1: "What is the total quantity?"
# ---------------------------------------------------------------------------

class TestQ1TotalQuantity:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "quantity", "aggregation": "SUM", "alias": "total_quantity"}],
        }
        r = run(ir)
        assert r["columns"] == ["total_quantity"]
        assert r["rows"] == [[165]]


# ---------------------------------------------------------------------------
# Q2: "What is the average price?"
# ---------------------------------------------------------------------------

class TestQ2AvgPrice:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "price", "aggregation": "AVG", "alias": "avg_price"}],
        }
        r = run(ir)
        assert r["columns"] == ["avg_price"]
        assert abs(r["rows"][0][0] - 9.99) < 0.001


# ---------------------------------------------------------------------------
# Q3: "Total quantity by region"
# ---------------------------------------------------------------------------

class TestQ3TotalByRegion:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "quantity", "aggregation": "SUM", "alias": "total"}],
            "group_by": ["region"],
        }
        r = run(ir)
        assert "region" in r["columns"]
        assert "total" in r["columns"]
        # All 4 regions present, totals sum to 165
        total_col = r["columns"].index("total")
        grand_total = sum(row[total_col] for row in r["rows"])
        assert grand_total == 165
        assert len(r["rows"]) == 4  # North, South, East, West


# ---------------------------------------------------------------------------
# Q4: "Show rows where region is North"
# ---------------------------------------------------------------------------

class TestQ4FilterNorth:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "filter",
            "dimensions": ["region", "product", "quantity", "price"],
            "filters": [{"column": "region", "operator": "=", "value": "North"}],
        }
        r = run(ir)
        assert "region" in r["columns"]
        assert len(r["rows"]) == 4  # 4 North rows in fixture
        region_col = r["columns"].index("region")
        assert all(row[region_col] == "North" for row in r["rows"])


# ---------------------------------------------------------------------------
# Q5: "Top 3 products by quantity"
# ---------------------------------------------------------------------------

class TestQ5Top3Products:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "quantity", "aggregation": "SUM", "alias": "total"}],
            "group_by": ["product"],
            "order_by": [{"column": "total", "direction": "DESC"}],
            "limit": 3,
        }
        r = run(ir)
        assert len(r["rows"]) == 3
        total_col = r["columns"].index("total")
        product_col = r["columns"].index("product")
        # Top product by quantity is Widget C (64)
        assert r["rows"][0][product_col] == "Widget C"
        assert r["rows"][0][total_col] == 64
        # Second is Widget B (62)
        assert r["rows"][1][product_col] == "Widget B"
        assert r["rows"][1][total_col] == 62


# ---------------------------------------------------------------------------
# Q6: "How many unique products?"
# ---------------------------------------------------------------------------

class TestQ6UniqueProducts:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "product", "aggregation": "COUNT_DISTINCT", "alias": "unique_products"}],
        }
        r = run(ir)
        assert r["columns"] == ["unique_products"]
        assert r["rows"] == [[3]]  # Widget A, B, C


# ---------------------------------------------------------------------------
# Q7: "Min and max price"
# ---------------------------------------------------------------------------

class TestQ7MinMaxPrice:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [
                {"column": "price", "aggregation": "MIN", "alias": "min_price"},
                {"column": "price", "aggregation": "MAX", "alias": "max_price"},
            ],
        }
        r = run(ir)
        assert set(r["columns"]) == {"min_price", "max_price"}
        min_col = r["columns"].index("min_price")
        max_col = r["columns"].index("max_price")
        assert abs(r["rows"][0][min_col] - 4.99) < 0.001
        assert abs(r["rows"][0][max_col] - 14.99) < 0.001


# ---------------------------------------------------------------------------
# Q8: "Preview first 5 rows"
# ---------------------------------------------------------------------------

class TestQ8Preview:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "preview",
            "limit": 5,
        }
        r = run(ir)
        assert len(r["rows"]) == 5
        # All 4 columns present in preview
        for col in ["region", "product", "quantity", "price"]:
            assert col in r["columns"]


# ---------------------------------------------------------------------------
# Q9: "Products with quantity greater than 10"
# ---------------------------------------------------------------------------

class TestQ9QuantityGt10:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "filter",
            "dimensions": ["product", "quantity"],
            "filters": [{"column": "quantity", "operator": ">", "value": 10}],
        }
        r = run(ir)
        assert "quantity" in r["columns"]
        qty_col = r["columns"].index("quantity")
        # 8 rows have quantity > 10 in the fixture
        assert len(r["rows"]) == 8
        assert all(row[qty_col] > 10 for row in r["rows"])


# ---------------------------------------------------------------------------
# Q10: "Count of rows by product sorted alphabetically"
# ---------------------------------------------------------------------------

class TestQ10CountByProduct:
    def test_result(self):
        ir = {
            "ir_version": "1.2", "kind": "structured", "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "product", "aggregation": "COUNT", "alias": "count"}],
            "group_by": ["product"],
            "order_by": [{"column": "product", "direction": "ASC"}],
        }
        r = run(ir)
        product_col = r["columns"].index("product")
        count_col = r["columns"].index("count")
        products = [row[product_col] for row in r["rows"]]
        counts = [row[count_col] for row in r["rows"]]
        # Alphabetical order: A, B, C
        assert products == ["Widget A", "Widget B", "Widget C"]
        # 4 rows each in the fixture
        assert counts == [4, 4, 4]


# ===========================================================================
# P2.4.1 — Multi-Table Evaluation Benchmarks (Q11–Q16)
#
# Full-pipeline deterministic evaluation harness:
#   1. Real ingestion + schema inference (parse_csv / parse_excel + infer_schema)
#   2. Real deterministic relationship detection (P2.2.1 + P2.2.2 value overlap)
#   3. Real POST /workspaces/{id}/query orchestration (real plan_query prompt
#      builder + output schema check + check_confidence + validate_ir +
#      validate_join_safety + compile_ir + validate_sql_safety + SH-1 Storage
#      authorization + DuckDB multi-table execution), mocking only the remote
#      Groq network call and Supabase I/O so no paid API calls are required.
# ===========================================================================

import hashlib
import io
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import jsonschema
import openpyxl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.query import router as query_router
from app.catalog.relationship_detection import (
    ColumnMetadata,
    TableMetadata,
    detect_relationships,
    refine_candidates_with_value_overlap,
)
from app.core.security import CurrentUser, require_user
from app.execution.safety_validator import validate_sql_safety
from app.ingestion.excel_parser import parse_excel
from app.ingestion.parser import parse_csv
from app.ingestion.schema_inference import infer_schema
from app.ir.validator import validate_ir

_FIXTURES_DIR = Path(__file__).parent / "fixtures"
_EVAL_CUSTOMERS_BYTES = (_FIXTURES_DIR / "eval_customers.csv").read_bytes()
_EVAL_ORDERS_BYTES = (_FIXTURES_DIR / "eval_orders.csv").read_bytes()
_EVAL_ORDER_ITEMS_BYTES = (_FIXTURES_DIR / "eval_order_items.csv").read_bytes()


def _build_hr_directory_xlsx() -> bytes:
    """Deterministic multi-sheet workbook with merged banner, unmatched dept, and hidden sheet."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    # Sheet 1: Departments — blank leading row + merged title banner + 4 rows (Legal has 0 employees)
    ws_dept = wb.create_sheet("Departments")
    ws_dept.append([None, None, None])
    ws_dept.append(["FY2026 Department Directory", None, None])
    ws_dept.merge_cells("A2:C2")
    ws_dept.append(["dept_id", "department_name", "location"])
    ws_dept.append(["D10", "Engineering", "Bengaluru"])
    ws_dept.append(["D20", "Product", "London"])
    ws_dept.append(["D30", "Finance", "New York"])
    ws_dept.append(["D40", "Legal", "London"])

    # Sheet 2: Employees — 5 rows across D10, D20, D30
    ws_emp = wb.create_sheet("Employees")
    ws_emp.append(["emp_id", "employee_name", "dept_id", "salary"])
    ws_emp.append(["E01", "Kiran Rao", "D10", 140000])
    ws_emp.append(["E02", "Maya Lin", "D10", 160000])
    ws_emp.append(["E03", "Noah Smith", "D20", 130000])
    ws_emp.append(["E04", "Priya Nair", "D30", 115000])
    ws_emp.append(["E05", "Samir Khan", "D20", 120000])

    # Sheet 3: Hidden sheet (must be ignored by ingestion)
    ws_hidden = wb.create_sheet("InternalNotes")
    ws_hidden.sheet_state = "hidden"
    ws_hidden.append(["confidential_note"])
    ws_hidden.append(["ignore hidden sheet"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


_HR_WORKBOOK_BYTES = _build_hr_directory_xlsx()


def _build_eval_workspace_from_files(
    file_specs: list[tuple[str, bytes]],
) -> dict[str, Any]:
    """Ingest fixture CSV/XLSX files into an in-memory workspace with real P2.2 relationships."""
    ws_id = str(uuid4())
    files_by_id: dict[str, dict[str, Any]] = {}
    bytes_by_file_id: dict[str, bytes] = {}
    catalog_tables: list[dict[str, Any]] = []
    catalog_columns: list[dict[str, Any]] = []
    table_metas: list[TableMetadata] = []
    dfs_by_table_id: dict[str, Any] = {}

    for filename, raw_bytes in file_specs:
        file_id = str(uuid4())
        digest = hashlib.sha256(raw_bytes).hexdigest()
        files_by_id[file_id] = {
            "id": file_id,
            "workspace_id": ws_id,
            "filename": filename,
            "content_hash": digest,
            "storage_path": f"{ws_id}/{digest}/{filename}",
            "state": "READY",
        }
        bytes_by_file_id[file_id] = raw_bytes

        stem = filename.rsplit(".", 1)[0].lower()
        if filename.lower().endswith(".xlsx"):
            sheets = parse_excel(raw_bytes)
            parsed_tables = [
                (f"{stem}_{sheet_name.lower()}", sheet_name, df)
                for sheet_name, df in sheets
            ]
        else:
            df = parse_csv(raw_bytes)
            parsed_tables = [(stem, None, df)]

        for logical_name, source_sheet, df in parsed_tables:
            table_id = str(uuid4())
            inferred = infer_schema(df)
            col_rows = [
                {
                    "id": str(uuid4()),
                    "workspace_id": ws_id,
                    "table_id": table_id,
                    "name": c["name"],
                    "data_type": c["data_type"],
                    "nullable": c["nullable"],
                }
                for c in inferred
            ]
            catalog_columns.extend(col_rows)
            catalog_tables.append({
                "id": table_id,
                "workspace_id": ws_id,
                "file_id": file_id,
                "name": logical_name,
                "row_count": len(df),
                "source_sheet": source_sheet,
                "columns": col_rows,
            })
            table_metas.append(
                TableMetadata(
                    id=table_id,
                    workspace_id=ws_id,
                    name=logical_name,
                    columns=tuple(
                        ColumnMetadata(
                            name=c["name"],
                            data_type=c["data_type"],
                            nullable=c["nullable"],
                        )
                        for c in inferred
                    ),
                    source_sheet=source_sheet,
                    file_id=file_id,
                    row_count=len(df),
                )
            )
            dfs_by_table_id[table_id] = df

    name_candidates = detect_relationships(table_metas, workspace_id=ws_id)
    refined_candidates, _refuted = refine_candidates_with_value_overlap(
        table_metas,
        name_candidates,
        dfs_by_table_id,
    )
    relationships = [
        {
            "id": str(uuid4()),
            "workspace_id": ws_id,
            "source_table_id": cand.source_table_id,
            "source_column": cand.source_column,
            "target_table_id": cand.target_table_id,
            "target_column": cand.target_column,
            "confidence": cand.confidence,
            "detection_method": cand.detection_method,
            "confirmed": False,
        }
        for cand in refined_candidates
    ]

    return {
        "ws_id": ws_id,
        "files_by_id": files_by_id,
        "bytes_by_file_id": bytes_by_file_id,
        "tables_by_name": {t["name"]: t for t in catalog_tables},
        "catalog_tables": catalog_tables,
        "catalog_columns": catalog_columns,
        "relationships": relationships,
    }


def _run_end_to_end_eval_question(
    env: dict[str, Any],
    *,
    primary_table_name: str,
    question: str,
    mock_planner_ir: dict[str, Any],
) -> tuple[dict[str, Any], str, MagicMock]:
    """Execute a natural-language question through POST /workspaces/{id}/query."""

    class _EvalRLSQuery:
        def __init__(self, table_name: str):
            self._table = table_name
            self._filters: dict[str, Any] = {}
            self._single = False

        def select(self, *_a, **_kw):
            return self

        def eq(self, col: str, val: Any):
            self._filters[col] = val
            return self

        def order(self, *_a, **_kw):
            return self

        def maybe_single(self):
            self._single = True
            return self

        def execute(self):
            resp = MagicMock()
            if self._table == "files":
                row = env["files_by_id"].get(self._filters.get("id"))
                ws = self._filters.get("workspace_id")
                if row and (ws is None or row["workspace_id"] == ws):
                    resp.data = row if self._single else [row]
                else:
                    resp.data = None if self._single else []
                return resp

            rows = {
                "catalog_tables": env["catalog_tables"],
                "catalog_columns": env["catalog_columns"],
                "relationships": env["relationships"],
            }.get(self._table, [])
            matched = [
                r for r in rows
                if all(r.get(k) == v for k, v in self._filters.items())
            ]
            resp.data = (matched[0] if matched else None) if self._single else matched
            return resp

    mock_rls = MagicMock()
    mock_rls.table.side_effect = lambda name: _EvalRLSQuery(name)

    captured_prompts: list[str] = []

    def _fake_groq_generate(*, user_id, purpose, messages, output_schema=None, workspace_id=None):
        assert purpose == "query_planning"
        assert workspace_id == env["ws_id"]
        assert output_schema is not None
        # Enforce exact same JSON Schema check as real GroqAdapter.generate()
        jsonschema.validate(mock_planner_ir, output_schema)
        captured_prompts.append(messages[1]["content"])
        return mock_planner_ir

    app = FastAPI()
    app.include_router(query_router)
    uid = str(uuid4())
    app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=uid, jwt="eval-jwt")
    client = TestClient(app, raise_server_exceptions=False)

    primary_table = env["tables_by_name"][primary_table_name]

    with (
        patch("app.core.supabase_client.rls_client", return_value=mock_rls),
        patch("app.llm.planner.GroqAdapter") as mock_adapter_cls,
        patch(
            "app.api.query.fetch_file",
            side_effect=lambda **kw: env["bytes_by_file_id"][kw["file_id"]],
        ) as spy_fetch,
    ):
        mock_adapter_cls.return_value.generate.side_effect = _fake_groq_generate
        resp = client.post(
            f"/workspaces/{env['ws_id']}/query",
            json={"question": question, "table_id": primary_table["id"]},
        )

    assert resp.status_code == 200, f"Unexpected status {resp.status_code}: {resp.text}"
    body = resp.json()
    validate_ir({k: v for k, v in body["ir"].items() if k != "confidence"})
    validate_sql_safety(body["sql"])
    assert len(captured_prompts) == 1
    return body, captured_prompts[0], spy_fetch


# ---------------------------------------------------------------------------
# Q11 (P2.4.1 #1): Two-table INNER JOIN with aggregation
# ---------------------------------------------------------------------------

class TestQ11TwoTableInnerJoinAggregation:
    """Two-table INNER JOIN with SUM aggregation grouped by customer tier."""

    QUESTION = "What is the total order revenue for each customer tier, ordered from highest to lowest?"

    def test_end_to_end_benchmark(self):
        env = _build_eval_workspace_from_files([
            ("eval_customers.csv", _EVAL_CUSTOMERS_BYTES),
            ("eval_orders.csv", _EVAL_ORDERS_BYTES),
        ])
        assert len(env["relationships"]) == 1
        detected_conf = env["relationships"][0]["confidence"]
        assert detected_conf >= 0.90

        expected_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "eval_orders",
            "joins": [{
                "left": "eval_orders",
                "right": "eval_customers",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
                "relationship_confidence": detected_conf,
            }],
            "operation": "aggregation",
            "metrics": [
                {"column": "eval_orders.order_total", "aggregation": "SUM", "alias": "total_revenue"}
            ],
            "group_by": ["eval_customers.tier"],
            "order_by": [{"column": "total_revenue", "direction": "DESC"}],
            "confidence": 0.95,
        }

        result, prompt_text, spy_fetch = _run_end_to_end_eval_question(
            env,
            primary_table_name="eval_orders",
            question=self.QUESTION,
            mock_planner_ir=expected_ir,
        )

        # Prompt & IR/SQL semantic assertions
        assert self.QUESTION in prompt_text
        assert "eval_customers" in prompt_text
        assert "customer_id" in prompt_text
        assert 'INNER JOIN "eval_customers"' in result["sql"]
        assert 'GROUP BY "eval_customers"."tier"' in result["sql"]
        assert spy_fetch.call_count == 2

        # Exact execution results (ORD-107 / CUST-99 excluded by INNER JOIN)
        assert result["columns"] == ["total_revenue", "tier"]
        assert result["rows"] == [
            [1110.0, "Enterprise"],
            [150.0, "Growth"],
            [75.0, "Starter"],
        ]


# ---------------------------------------------------------------------------
# Q12 (P2.4.1 #2): LEFT JOIN preserving unmatched records
# ---------------------------------------------------------------------------

class TestQ12LeftJoinPreservingUnmatchedRecords:
    """LEFT JOIN from customers to orders preserving zero-order customers."""

    QUESTION = (
        "List every customer name with their number of orders, including "
        "customers who have never placed an order, sorted alphabetically by customer name."
    )

    def test_end_to_end_benchmark(self):
        env = _build_eval_workspace_from_files([
            ("eval_customers.csv", _EVAL_CUSTOMERS_BYTES),
            ("eval_orders.csv", _EVAL_ORDERS_BYTES),
        ])
        detected_conf = env["relationships"][0]["confidence"]

        expected_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "eval_customers",
            "joins": [{
                "left": "eval_customers",
                "right": "eval_orders",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "left",
                "relationship_confidence": detected_conf,
            }],
            "operation": "aggregation",
            "metrics": [
                {"column": "eval_orders.order_id", "aggregation": "COUNT", "alias": "order_count"}
            ],
            "group_by": ["eval_customers.customer_name"],
            "order_by": [{"column": "eval_customers.customer_name", "direction": "ASC"}],
            "confidence": 0.94,
        }

        result, prompt_text, _spy_fetch = _run_end_to_end_eval_question(
            env,
            primary_table_name="eval_customers",
            question=self.QUESTION,
            mock_planner_ir=expected_ir,
        )

        assert self.QUESTION in prompt_text
        assert 'LEFT JOIN "eval_orders"' in result["sql"]
        assert result["columns"] == ["order_count", "customer_name"]
        # Elena Rossi and Farhan Ali have 0 orders and MUST be preserved
        assert result["rows"] == [
            [2, "Asha Patel"],
            [1, "Ben Carter"],
            [2, "Clara Gomez"],
            [1, "David Kim"],
            [0, "Elena Rossi"],
            [0, "Farhan Ali"],
        ]


# ---------------------------------------------------------------------------
# Q13 (P2.4.1 #3): Three-table chained join (A -> B -> C)
# ---------------------------------------------------------------------------

class TestQ13ThreeTableChainedJoin:
    """True 2-hop linear chain: eval_order_items -> eval_orders -> eval_customers."""

    QUESTION = (
        "Show each line item ID alongside its product category, line amount, "
        "and the customer name who ordered it, sorted by item ID."
    )

    def test_end_to_end_benchmark(self):
        env = _build_eval_workspace_from_files([
            ("eval_customers.csv", _EVAL_CUSTOMERS_BYTES),
            ("eval_orders.csv", _EVAL_ORDERS_BYTES),
            ("eval_order_items.csv", _EVAL_ORDER_ITEMS_BYTES),
        ])
        # Two distinct relationships detected: items<->orders and orders<->customers
        assert len(env["relationships"]) == 2

        expected_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "eval_order_items",
            "joins": [
                {
                    "left": "eval_order_items",
                    "right": "eval_orders",
                    "left_column": "order_id",
                    "right_column": "order_id",
                    "join_type": "inner",
                    "relationship_confidence": 0.99,
                },
                {
                    "left": "eval_orders",
                    "right": "eval_customers",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                    "relationship_confidence": 0.95,
                },
            ],
            "operation": "lookup",
            "dimensions": [
                "eval_order_items.item_id",
                "eval_order_items.product_category",
                "eval_customers.customer_name",
                "eval_order_items.line_amount",
            ],
            "order_by": [{"column": "eval_order_items.item_id", "direction": "ASC"}],
            "confidence": 0.93,
        }

        result, prompt_text, spy_fetch = _run_end_to_end_eval_question(
            env,
            primary_table_name="eval_order_items",
            question=self.QUESTION,
            mock_planner_ir=expected_ir,
        )

        assert "eval_orders" in prompt_text
        assert "eval_customers" in prompt_text
        assert (
            'INNER JOIN "eval_orders" ON "eval_order_items"."order_id" = "eval_orders"."order_id"'
            in result["sql"]
        )
        assert (
            'INNER JOIN "eval_customers" ON "eval_orders"."customer_id" = "eval_customers"."customer_id"'
            in result["sql"]
        )
        assert spy_fetch.call_count == 3

        # ITEM-8 (ORD-107 -> CUST-99) is excluded by the second hop INNER JOIN
        assert result["columns"] == ["item_id", "product_category", "customer_name", "line_amount"]
        assert result["rows"] == [
            ["ITEM-1", "Analytics", "Asha Patel", 200.0],
            ["ITEM-2", "Security", "Asha Patel", 120.0],
            ["ITEM-3", "Analytics", "Ben Carter", 150.0],
            ["ITEM-4", "Storage", "Asha Patel", 90.0],
            ["ITEM-5", "Security", "Clara Gomez", 480.0],
            ["ITEM-6", "Storage", "David Kim", 75.0],
            ["ITEM-7", "Analytics", "Clara Gomez", 220.0],
        ]


# ---------------------------------------------------------------------------
# Q14 (P2.4.1 #4): Join with cross-table filtering and aggregation
# ---------------------------------------------------------------------------

class TestQ14JoinWithFilteringAndAggregation:
    """Chained join combining filters across multiple tables with multi-metric aggregation."""

    QUESTION = (
        "For completed orders placed by customers in the North or West regions, "
        "what is the total line amount and total quantity sold per product category, "
        "ordered by total line amount descending?"
    )

    def test_end_to_end_benchmark(self):
        env = _build_eval_workspace_from_files([
            ("eval_customers.csv", _EVAL_CUSTOMERS_BYTES),
            ("eval_orders.csv", _EVAL_ORDERS_BYTES),
            ("eval_order_items.csv", _EVAL_ORDER_ITEMS_BYTES),
        ])

        expected_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "eval_order_items",
            "joins": [
                {
                    "left": "eval_order_items",
                    "right": "eval_orders",
                    "left_column": "order_id",
                    "right_column": "order_id",
                    "join_type": "inner",
                    "relationship_confidence": 0.99,
                },
                {
                    "left": "eval_orders",
                    "right": "eval_customers",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                    "relationship_confidence": 0.95,
                },
            ],
            "operation": "aggregation",
            "metrics": [
                {"column": "eval_order_items.line_amount", "aggregation": "SUM", "alias": "total_amount"},
                {"column": "eval_order_items.quantity", "aggregation": "SUM", "alias": "total_qty"},
            ],
            "group_by": ["eval_order_items.product_category"],
            "filters": [
                {"column": "eval_orders.order_status", "operator": "=", "value": "completed"},
                {"column": "eval_customers.region", "operator": "IN", "value": ["North", "West"]},
            ],
            "order_by": [{"column": "total_amount", "direction": "DESC"}],
            "confidence": 0.92,
        }

        result, _prompt_text, _spy_fetch = _run_end_to_end_eval_question(
            env,
            primary_table_name="eval_order_items",
            question=self.QUESTION,
            mock_planner_ir=expected_ir,
        )

        assert "\"eval_orders\".\"order_status\" = 'completed'" in result["sql"]
        assert "\"eval_customers\".\"region\" IN ('North', 'West')" in result["sql"]
        assert result["columns"] == ["total_amount", "total_qty", "product_category"]
        # Security: ITEM-2 (120, qty 1) + ITEM-5 (480, qty 4) = 600.0, 5
        # Analytics: ITEM-1 (200, qty 2) + ITEM-3 (150, qty 3) + ITEM-7 (220, qty 2) = 570.0, 7
        # Storage excluded (ORD-103 cancelled, CUST-04 South)
        assert result["rows"] == [
            [600.0, 5, "Security"],
            [570.0, 7, "Analytics"],
        ]


# ---------------------------------------------------------------------------
# Q15 & Q16 (P2.4.1 #5): Multi-sheet Excel joins (INNER + LEFT on messy workbook)
# ---------------------------------------------------------------------------

class TestQ15MultiSheetExcelInnerJoinAggregation:
    """Multi-sheet Excel INNER JOIN across Employees and merged-header Departments."""

    QUESTION = (
        "In the HR directory workbook, what is the total salary budget and "
        "average salary for each department name, ordered by total salary descending?"
    )

    def test_end_to_end_benchmark(self):
        env = _build_eval_workspace_from_files([
            ("hr_directory.xlsx", _HR_WORKBOOK_BYTES),
        ])
        # Hidden sheet 'InternalNotes' skipped; only Departments and Employees catalogued
        assert set(env["tables_by_name"].keys()) == {
            "hr_directory_departments",
            "hr_directory_employees",
        }
        assert len(env["relationships"]) == 1
        rel_conf = env["relationships"][0]["confidence"]

        expected_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "hr_directory_employees",
            "joins": [{
                "left": "hr_directory_employees",
                "right": "hr_directory_departments",
                "left_column": "dept_id",
                "right_column": "dept_id",
                "join_type": "inner",
                "relationship_confidence": rel_conf,
            }],
            "operation": "aggregation",
            "metrics": [
                {"column": "hr_directory_employees.salary", "aggregation": "SUM", "alias": "total_salary"},
                {"column": "hr_directory_employees.salary", "aggregation": "AVG", "alias": "avg_salary"},
            ],
            "group_by": ["hr_directory_departments.department_name"],
            "order_by": [{"column": "total_salary", "direction": "DESC"}],
            "confidence": 0.96,
        }

        result, prompt_text, spy_fetch = _run_end_to_end_eval_question(
            env,
            primary_table_name="hr_directory_employees",
            question=self.QUESTION,
            mock_planner_ir=expected_ir,
        )

        assert "hr_directory_departments" in prompt_text
        assert "dept_id" in prompt_text
        # Shared workbook fetched once despite joining two sheets
        assert spy_fetch.call_count == 1
        assert result["columns"] == ["total_salary", "avg_salary", "department_name"]
        assert result["rows"] == [
            [300000, 150000.0, "Engineering"],
            [250000, 125000.0, "Product"],
            [115000, 115000.0, "Finance"],
        ]


class TestQ16MultiSheetExcelLeftJoinUnmatchedDepartment:
    """Multi-sheet Excel LEFT JOIN preserving the zero-employee Legal department."""

    QUESTION = (
        "List every department name in the HR directory workbook along with its "
        "employee headcount, including departments with zero employees, sorted alphabetically."
    )

    def test_end_to_end_benchmark(self):
        env = _build_eval_workspace_from_files([
            ("hr_directory.xlsx", _HR_WORKBOOK_BYTES),
        ])
        rel_conf = env["relationships"][0]["confidence"]

        expected_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "hr_directory_departments",
            "joins": [{
                "left": "hr_directory_departments",
                "right": "hr_directory_employees",
                "left_column": "dept_id",
                "right_column": "dept_id",
                "join_type": "left",
                "relationship_confidence": rel_conf,
            }],
            "operation": "aggregation",
            "metrics": [
                {"column": "hr_directory_employees.emp_id", "aggregation": "COUNT", "alias": "headcount"}
            ],
            "group_by": ["hr_directory_departments.department_name"],
            "order_by": [{"column": "hr_directory_departments.department_name", "direction": "ASC"}],
            "confidence": 0.95,
        }

        result, _prompt_text, spy_fetch = _run_end_to_end_eval_question(
            env,
            primary_table_name="hr_directory_departments",
            question=self.QUESTION,
            mock_planner_ir=expected_ir,
        )

        assert spy_fetch.call_count == 1
        assert 'LEFT JOIN "hr_directory_employees"' in result["sql"]
        assert result["columns"] == ["headcount", "department_name"]
        assert result["rows"] == [
            [2, "Engineering"],
            [1, "Finance"],
            [0, "Legal"],
            [2, "Product"],
        ]
