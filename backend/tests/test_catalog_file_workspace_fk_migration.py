"""
Regression tests for the SH-3 corrective migration:
  db/schema-phase2-catalog-tables-file-workspace-fk.sql

Covers:
  1. Preservation of all four historical migrations and documentation of the
     5-step SQL deployment order in README.md.
  2. Structural SQL verification of transactionality, idempotency, participating
     `uuid NOT NULL` column checks, full `pg_constraint` verification of
     `files_workspace_id_id_key` and `catalog_tables_workspace_file_fkey`
     (schema/relation, constraint type, ordered local and referenced columns,
     validated status, non-deferrability, `ON DELETE CASCADE`, `ON UPDATE NO ACTION`,
     `MATCH SIMPLE`), verification of legacy `catalog_tables_file_id_fkey`
     definition before dropping, and preservation of RLS and unrelated constraints.
  3. Relational-engine verification (via stdlib `sqlite3` with `PRAGMA foreign_keys = ON`
     — explicitly representing relational FK/cascade simulation, separate from
     actual PostgreSQL 18 cluster verification) of:
       - valid same-workspace CSV and multi-sheet Excel catalog-to-file references
       - rejection of cross-workspace `catalog_tables` INSERT and UPDATE
       - rejection of incompatible parent `files.workspace_id` UPDATE
       - file deletion and workspace deletion `ON DELETE CASCADE` behavior
       - preservation of `relationships` composite workspace-scoped FKs
"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
DB_DIR = REPO_ROOT / "db"
README_PATH = REPO_ROOT / "README.md"

SCHEMA_LEAN_PATH = DB_DIR / "schema-lean.sql"
SCHEMA_PHASE2_DELTA_PATH = DB_DIR / "schema-phase2-delta.sql"
SOURCE_SHEET_MIGRATION_PATH = DB_DIR / "schema-phase2-catalog-tables-source-sheet.sql"
RELATIONSHIPS_FK_MIGRATION_PATH = DB_DIR / "schema-phase2-relationships-workspace-fk.sql"
CATALOG_FILE_FK_MIGRATION_PATH = DB_DIR / "schema-phase2-catalog-tables-file-workspace-fk.sql"


def _strip_sql_comments(sql: str) -> str:
    """Remove `--` line comments so structural checks inspect executable SQL."""
    lines = []
    for line in sql.splitlines():
        code = re.sub(r"--.*$", "", line)
        if code.strip():
            lines.append(code)
    return "\n".join(lines)


# =========================================================================
# 1. Migration SQL structure, defensive verification, ordering & README
# =========================================================================

class TestCatalogTablesFileWorkspaceFkMigrationSQL:

    def test_all_five_migrations_exist_and_historical_migrations_preserved(self):
        for p in (
            SCHEMA_LEAN_PATH,
            SCHEMA_PHASE2_DELTA_PATH,
            SOURCE_SHEET_MIGRATION_PATH,
            RELATIONSHIPS_FK_MIGRATION_PATH,
            CATALOG_FILE_FK_MIGRATION_PATH,
        ):
            assert p.is_file(), f"Expected migration file missing: {p}"

        # Historical schema-lean.sql must retain its original single-column FK definition.
        lean_sql = _strip_sql_comments(SCHEMA_LEAN_PATH.read_text(encoding="utf-8")).lower()
        assert "file_id         uuid not null references files(id) on delete cascade" in lean_sql
        assert "files_workspace_id_id_key" not in lean_sql
        assert "catalog_tables_workspace_file_fkey" not in lean_sql

    def test_readme_documents_five_step_deployment_order(self):
        readme = README_PATH.read_text(encoding="utf-8")
        expected_sequence = [
            "db/schema-lean.sql",
            "db/schema-phase2-delta.sql",
            "db/schema-phase2-catalog-tables-source-sheet.sql",
            "db/schema-phase2-relationships-workspace-fk.sql",
            "db/schema-phase2-catalog-tables-file-workspace-fk.sql",
        ]
        positions = []
        for path_str in expected_sequence:
            idx = readme.find(path_str)
            assert idx != -1, f"README.md missing deployment step for {path_str}"
            positions.append(idx)

        assert positions == sorted(positions)

    def test_migration_is_transactional_and_orders_constraints_safely(self):
        sql = _strip_sql_comments(CATALOG_FILE_FK_MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        assert re.search(r"\bbegin\s*;", sql)
        assert re.search(r"\bcommit\s*;", sql)

        files_unique_match = re.search(
            r"alter\s+table\s+public\.files\s+"
            r"add\s+constraint\s+files_workspace_id_id_key\s+"
            r"unique\s*\(\s*workspace_id\s*,\s*id\s*\)",
            sql,
        )
        composite_fk_match = re.search(
            r"alter\s+table\s+public\.catalog_tables\s+"
            r"add\s+constraint\s+catalog_tables_workspace_file_fkey\s+"
            r"foreign\s+key\s*\(\s*workspace_id\s*,\s*file_id\s*\)\s+"
            r"references\s+public\.files\s*\(\s*workspace_id\s*,\s*id\s*\)\s+"
            r"on\s+delete\s+cascade\s+"
            r"on\s+update\s+no\s+action",
            sql,
        )
        drop_legacy_match = re.search(
            r"alter\s+table\s+public\.catalog_tables\s+"
            r"drop\s+constraint\s+catalog_tables_file_id_fkey",
            sql,
        )

        assert files_unique_match is not None
        assert composite_fk_match is not None
        assert drop_legacy_match is not None

        # Strict ordering:
        #   1. UNIQUE (workspace_id, id) on public.files
        #   2. Composite FK on public.catalog_tables
        #   3. Legacy single-column FK drop ONLY after full verification
        assert files_unique_match.start() < composite_fk_match.start()
        assert composite_fk_match.end() < drop_legacy_match.start()

    def test_migration_is_idempotent_and_verifies_columns_and_constraints_before_legacy_drop(self):
        sql = _strip_sql_comments(CATALOG_FILE_FK_MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        drop_match = re.search(
            r"alter\s+table\s+public\.catalog_tables\s+drop\s+constraint\s+catalog_tables_file_id_fkey",
            sql,
        )
        assert drop_match is not None
        before_drop = sql[: drop_match.start()]

        # Idempotent IF NOT EXISTS guards for both added constraints
        for con_name in ("files_workspace_id_id_key", "catalog_tables_workspace_file_fkey"):
            guard_re = (
                r"if\s+not\s+exists\s*\(\s*select\s+1\s+from\s+pg_constraint[\s\S]*?"
                rf"conname\s*=\s*'{con_name}'[\s\S]*?\)\s*then"
            )
            assert re.search(guard_re, before_drop), f"Missing pg_constraint guard for {con_name}"

        # Verifies participating columns are uuid NOT NULL
        assert "v_col_type is distinct from 'uuid'" in before_drop
        assert "v_col_notnull is distinct from true" in before_drop

        # Verifies files_workspace_id_id_key full definition before drop
        assert re.search(
            r"v_contype\s+is\s+distinct\s+from\s+'u'[\s\S]*?"
            r"v_local_cols\s+is\s+distinct\s+from\s+array\['workspace_id',\s*'id'\]::text\[\][\s\S]*?"
            r"v_validated\s+is\s+distinct\s+from\s+true[\s\S]*?"
            r"v_deferrable\s+is\s+distinct\s+from\s+false[\s\S]*?"
            r"v_deferred\s+is\s+distinct\s+from\s+false[\s\S]*?"
            r"raise\s+exception[\s\S]*?files_workspace_id_id_key",
            before_drop,
        )

        # Verifies catalog_tables_workspace_file_fkey full definition (delete, update, match, deferrable, validated)
        assert re.search(
            r"v_contype\s+is\s+distinct\s+from\s+'f'[\s\S]*?"
            r"v_local_cols\s+is\s+distinct\s+from\s+array\['workspace_id',\s*'file_id'\]::text\[\][\s\S]*?"
            r"v_ref_schema\s+is\s+distinct\s+from\s+'public'[\s\S]*?"
            r"v_ref_table\s+is\s+distinct\s+from\s+'files'[\s\S]*?"
            r"v_ref_cols\s+is\s+distinct\s+from\s+array\['workspace_id',\s*'id'\]::text\[\][\s\S]*?"
            r"v_deltype\s+is\s+distinct\s+from\s+'c'[\s\S]*?"
            r"v_updtype\s+is\s+distinct\s+from\s+'a'[\s\S]*?"
            r"v_matchtype\s+is\s+distinct\s+from\s+'s'[\s\S]*?"
            r"v_validated\s+is\s+distinct\s+from\s+true[\s\S]*?"
            r"v_deferrable\s+is\s+distinct\s+from\s+false[\s\S]*?"
            r"v_deferred\s+is\s+distinct\s+from\s+false[\s\S]*?"
            r"raise\s+exception[\s\S]*?catalog_tables_workspace_file_fkey",
            before_drop,
        )

        # Verifies legacy catalog_tables_file_id_fkey definition BEFORE dropping it if present
        assert re.search(
            r"if\s+exists\s*\(\s*select\s+1\s+from\s+pg_constraint[\s\S]*?"
            r"conname\s*=\s*'catalog_tables_file_id_fkey'[\s\S]*?\)\s*then[\s\S]*?"
            r"v_local_cols\s+is\s+distinct\s+from\s+array\['file_id'\]::text\[\][\s\S]*?"
            r"v_ref_table\s+is\s+distinct\s+from\s+'files'[\s\S]*?"
            r"v_ref_cols\s+is\s+distinct\s+from\s+array\['id'\]::text\[\][\s\S]*?"
            r"v_deltype\s+is\s+distinct\s+from\s+'c'[\s\S]*?"
            r"raise\s+exception[\s\S]*?catalog_tables_file_id_fkey",
            before_drop,
        )

    def test_migration_preserves_rls_and_unrelated_constraints(self):
        sql = _strip_sql_comments(CATALOG_FILE_FK_MIGRATION_PATH.read_text(encoding="utf-8")).lower()
        forbidden = [
            "disable row level security",
            "drop policy",
            "alter policy",
            "drop table",
            "drop column",
            "files_pkey",
            "catalog_tables_pkey",
            "files_workspace_id_fkey",
            "catalog_tables_workspace_id_fkey",
            "catalog_tables_workspace_id_id_key",
            "catalog_tables_workspace_id_name_key",
            "files_workspace_id_content_hash_key",
            "relationships_source_workspace_fkey",
            "relationships_target_workspace_fkey",
        ]
        for token in forbidden:
            assert token not in sql, f"Migration must not touch '{token}'"


# =========================================================================
# 2. Relational-engine simulation (stdlib sqlite3; not live PostgreSQL)
# =========================================================================

def _create_post_sh3_sqlite_db() -> sqlite3.Connection:
    """In-memory SQLite relational model of workspaces, files, catalog_tables, and relationships."""
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE workspaces (
            id TEXT PRIMARY KEY
        );

        CREATE TABLE files (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            UNIQUE (workspace_id, content_hash),
            CONSTRAINT files_workspace_id_id_key UNIQUE (workspace_id, id)
        );

        CREATE TABLE catalog_tables (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            file_id TEXT NOT NULL,
            name TEXT NOT NULL,
            source_sheet TEXT,
            UNIQUE (workspace_id, name),
            CONSTRAINT catalog_tables_workspace_id_id_key UNIQUE (workspace_id, id),
            CONSTRAINT catalog_tables_workspace_file_fkey
                FOREIGN KEY (workspace_id, file_id)
                REFERENCES files (workspace_id, id)
                ON DELETE CASCADE
                ON UPDATE NO ACTION
        );

        CREATE TABLE catalog_columns (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            table_id TEXT NOT NULL REFERENCES catalog_tables(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            UNIQUE (table_id, name)
        );

        CREATE TABLE relationships (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            source_table_id TEXT NOT NULL,
            source_column TEXT NOT NULL,
            target_table_id TEXT NOT NULL,
            target_column TEXT NOT NULL,
            confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
            UNIQUE (source_table_id, source_column, target_table_id, target_column),
            CONSTRAINT relationships_source_workspace_fkey
                FOREIGN KEY (workspace_id, source_table_id)
                REFERENCES catalog_tables (workspace_id, id)
                ON DELETE CASCADE,
            CONSTRAINT relationships_target_workspace_fkey
                FOREIGN KEY (workspace_id, target_table_id)
                REFERENCES catalog_tables (workspace_id, id)
                ON DELETE CASCADE
        );
        """
    )
    return conn


class TestCatalogFileCompositeFkRelationalSemantics:

    def _seed(self, conn: sqlite3.Connection) -> dict[str, str]:
        ids = {
            "ws_a": str(uuid4()),
            "ws_b": str(uuid4()),
            "f_a_csv": str(uuid4()),
            "f_a_xlsx": str(uuid4()),
            "f_b_csv": str(uuid4()),
            "t_a_csv": str(uuid4()),
            "t_a_orders": str(uuid4()),
            "t_a_customers": str(uuid4()),
            "t_b_csv": str(uuid4()),
        }
        conn.executemany(
            "INSERT INTO workspaces (id) VALUES (?)",
            [(ids["ws_a"],), (ids["ws_b"],)],
        )
        conn.executemany(
            "INSERT INTO files (id, workspace_id, filename, content_hash) VALUES (?, ?, ?, ?)",
            [
                (ids["f_a_csv"], ids["ws_a"], "sales.csv", "a" * 64),
                (ids["f_a_xlsx"], ids["ws_a"], "workbook.xlsx", "b" * 64),
                (ids["f_b_csv"], ids["ws_b"], "wsb.csv", "c" * 64),
            ],
        )
        conn.executemany(
            "INSERT INTO catalog_tables (id, workspace_id, file_id, name, source_sheet) VALUES (?, ?, ?, ?, ?)",
            [
                (ids["t_a_csv"], ids["ws_a"], ids["f_a_csv"], "sales", None),
                (ids["t_a_orders"], ids["ws_a"], ids["f_a_xlsx"], "workbook_orders", "Orders"),
                (ids["t_a_customers"], ids["ws_a"], ids["f_a_xlsx"], "workbook_customers", "Customers"),
                (ids["t_b_csv"], ids["ws_b"], ids["f_b_csv"], "wsb", None),
            ],
        )
        conn.execute(
            """
            INSERT INTO relationships (
                id, workspace_id, source_table_id, source_column,
                target_table_id, target_column, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid4()), ids["ws_a"], ids["t_a_orders"], "customer_id", ids["t_a_customers"], "customer_id", 0.99),
        )
        return ids

    def test_same_workspace_csv_and_multisheet_excel_references_succeed(self):
        conn = _create_post_sh3_sqlite_db()
        ids = self._seed(conn)
        count = conn.execute(
            "SELECT COUNT(*) FROM catalog_tables WHERE workspace_id = ?", (ids["ws_a"],)
        ).fetchone()[0]
        assert count == 3

    def test_cross_workspace_catalog_to_file_insert_rejected(self):
        conn = _create_post_sh3_sqlite_db()
        ids = self._seed(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO catalog_tables (id, workspace_id, file_id, name) VALUES (?, ?, ?, ?)",
                (str(uuid4()), ids["ws_a"], ids["f_b_csv"], "cross_ws_table"),
            )

    def test_cross_workspace_catalog_to_file_update_rejected(self):
        conn = _create_post_sh3_sqlite_db()
        ids = self._seed(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE catalog_tables SET file_id = ? WHERE id = ?",
                (ids["f_b_csv"], ids["t_a_csv"]),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE catalog_tables SET workspace_id = ? WHERE id = ?",
                (ids["ws_b"], ids["t_a_csv"]),
            )

    def test_incompatible_parent_file_workspace_update_rejected(self):
        conn = _create_post_sh3_sqlite_db()
        ids = self._seed(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE files SET workspace_id = ? WHERE id = ?",
                (ids["ws_b"], ids["f_a_csv"]),
            )

    def test_file_and_workspace_deletion_cascades_cleanly(self):
        conn = _create_post_sh3_sqlite_db()
        ids = self._seed(conn)

        # Deleting multi-sheet Excel file cascades its 2 catalog_tables and dependent relationship
        conn.execute("DELETE FROM files WHERE id = ?", (ids["f_a_xlsx"],))
        assert conn.execute(
            "SELECT COUNT(*) FROM catalog_tables WHERE workspace_id = ?", (ids["ws_a"],)
        ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM relationships").fetchone()[0] == 0

        # Deleting workspace A cascades remaining file and catalog table without touching workspace B
        conn.execute("DELETE FROM workspaces WHERE id = ?", (ids["ws_a"],))
        assert conn.execute(
            "SELECT COUNT(*) FROM files WHERE workspace_id = ?", (ids["ws_a"],)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM catalog_tables WHERE workspace_id = ?", (ids["ws_b"],)
        ).fetchone()[0] == 1
