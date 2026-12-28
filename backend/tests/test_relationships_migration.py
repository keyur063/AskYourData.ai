"""
Regression tests for the P2.2.1 corrective relationships workspace-FK migration.

Covers:
  1. Migration file structure, transactionality, idempotency, strict
     pg_constraint definition verification (constraint type, local columns &
     order, referenced table & columns, ON DELETE CASCADE, validated status,
     exception-on-mismatch before dropping legacy FKs), and preservation of
     previously applied migrations and existing schema guarantees.
  2. Relational-engine verification (via stdlib sqlite3 with foreign keys
     enabled) of the composite workspace-scoped FK semantics:
       - same-workspace relationships succeed
       - cross-workspace source_table_id or target_table_id is rejected
       - ON DELETE CASCADE from catalog_tables and workspaces works as expected
       - preserved confidence CHECK and directional UNIQUE constraints remain
         enforced
"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
DB_DIR = REPO_ROOT / "db"
SCHEMA_LEAN_PATH = DB_DIR / "schema-lean.sql"
SCHEMA_PHASE2_DELTA_PATH = DB_DIR / "schema-phase2-delta.sql"
MIGRATION_PATH = DB_DIR / "schema-phase2-relationships-workspace-fk.sql"


def _strip_sql_comments(sql: str) -> str:
    """Remove `--` line comments so structural checks inspect executable SQL."""
    lines = []
    for line in sql.splitlines():
        code = re.sub(r"--.*$", "", line)
        if code.strip():
            lines.append(code)
    return "\n".join(lines)


# =========================================================================
# 1. Migration SQL structure, verification, ordering, and preservation
# =========================================================================

class TestRelationshipsWorkspaceFkMigrationSQL:

    def test_migration_files_exist_and_historical_migrations_preserved(self):
        assert SCHEMA_LEAN_PATH.is_file()
        assert SCHEMA_PHASE2_DELTA_PATH.is_file()
        assert MIGRATION_PATH.is_file()

        # Previously applied migrations must not be rewritten to remove baseline DDL.
        delta_sql = _strip_sql_comments(SCHEMA_PHASE2_DELTA_PATH.read_text(encoding="utf-8")).lower()
        assert "create table if not exists relationships" in delta_sql
        assert "check (confidence >= 0 and confidence <= 1)" in delta_sql
        assert "unique (source_table_id, source_column, target_table_id, target_column)" in delta_sql
        assert "alter table relationships enable row level security" in delta_sql
        assert "create policy ws_isolation_relationships on relationships" in delta_sql
        assert "references catalog_tables(id) on delete cascade" in delta_sql

        lean_sql = _strip_sql_comments(SCHEMA_LEAN_PATH.read_text(encoding="utf-8")).lower()
        assert "create table catalog_tables" in lean_sql
        assert "create policy ws_isolation_catalog_tables on catalog_tables" in lean_sql

    def test_corrective_migration_defines_exact_constraints_in_safe_order(self):
        raw_sql = MIGRATION_PATH.read_text(encoding="utf-8")
        sql = _strip_sql_comments(raw_sql)
        lower = sql.lower()

        # Runs atomically in a transaction.
        assert re.search(r"\bbegin\s*;", lower)
        assert re.search(r"\bcommit\s*;", lower)

        # Required constraint statements match the verified live Supabase schema.
        cat_unique_match = re.search(
            r"alter\s+table\s+public\.catalog_tables\s+"
            r"add\s+constraint\s+catalog_tables_workspace_id_id_key\s+"
            r"unique\s*\(\s*workspace_id\s*,\s*id\s*\)",
            lower,
        )
        src_fk_match = re.search(
            r"alter\s+table\s+public\.relationships\s+"
            r"add\s+constraint\s+relationships_source_workspace_fkey\s+"
            r"foreign\s+key\s*\(\s*workspace_id\s*,\s*source_table_id\s*\)\s+"
            r"references\s+public\.catalog_tables\s*\(\s*workspace_id\s*,\s*id\s*\)\s+"
            r"on\s+delete\s+cascade",
            lower,
        )
        tgt_fk_match = re.search(
            r"alter\s+table\s+public\.relationships\s+"
            r"add\s+constraint\s+relationships_target_workspace_fkey\s+"
            r"foreign\s+key\s*\(\s*workspace_id\s*,\s*target_table_id\s*\)\s+"
            r"references\s+public\.catalog_tables\s*\(\s*workspace_id\s*,\s*id\s*\)\s+"
            r"on\s+delete\s+cascade",
            lower,
        )
        drop_legacy_match = re.search(
            r"alter\s+table\s+public\.relationships\s+"
            r"drop\s+constraint\s+if\s+exists\s+relationships_source_table_id_fkey\s*,\s*"
            r"drop\s+constraint\s+if\s+exists\s+relationships_target_table_id_fkey",
            lower,
        )

        assert cat_unique_match is not None
        assert src_fk_match is not None
        assert tgt_fk_match is not None
        assert drop_legacy_match is not None

        # Strict ordering:
        #   1. catalog_tables UNIQUE (workspace_id, id) before composite FKs
        #   2. composite FKs before dropping legacy single-column FKs
        assert cat_unique_match.start() < src_fk_match.start()
        assert cat_unique_match.start() < tgt_fk_match.start()
        assert src_fk_match.end() < drop_legacy_match.start()
        assert tgt_fk_match.end() < drop_legacy_match.start()

    def test_corrective_migration_is_idempotent_for_already_patched_supabase(self):
        sql = _strip_sql_comments(MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        # All three ADD CONSTRAINT operations are guarded via pg_constraint checks.
        for constraint_name in (
            "catalog_tables_workspace_id_id_key",
            "relationships_source_workspace_fkey",
            "relationships_target_workspace_fkey",
        ):
            guard_pattern = (
                r"if\s+not\s+exists\s*\(\s*select\s+1\s+from\s+pg_constraint[\s\S]*?"
                rf"conname\s*=\s*'{constraint_name}'[\s\S]*?\)\s*then"
            )
            assert re.search(guard_pattern, sql), (
                f"Missing pg_constraint IF NOT EXISTS guard for {constraint_name}"
            )

        # Legacy FK drops use IF EXISTS so re-running after manual patch is a safe no-op.
        assert "drop constraint if exists relationships_source_table_id_fkey" in sql
        assert "drop constraint if exists relationships_target_table_id_fkey" in sql

    def test_corrective_migration_verifies_full_constraint_definitions_before_dropping_legacy_fks(self):
        sql = _strip_sql_comments(MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        drop_match = re.search(
            r"alter\s+table\s+public\.relationships\s+drop\s+constraint\s+if\s+exists\s+relationships_source_table_id_fkey",
            sql,
        )
        assert drop_match is not None
        before_drop = sql[: drop_match.start()]

        # Verifies local column order via unnest(c.conkey) WITH ORDINALITY
        # and referenced column order via unnest(c.confkey) WITH ORDINALITY.
        assert len(re.findall(r"unnest\s*\(\s*c\.conkey\s*\)\s+with\s+ordinality", before_drop)) == 3
        assert len(re.findall(r"unnest\s*\(\s*c\.confkey\s*\)\s+with\s+ordinality", before_drop)) == 2

        # Verifies catalog_tables_workspace_id_id_key: type 'u', exact columns, validated, raises on mismatch.
        assert re.search(
            r"v_contype\s+is\s+distinct\s+from\s+'u'[\s\S]*?"
            r"v_local_cols\s+is\s+distinct\s+from\s+array\['workspace_id',\s*'id'\]::text\[\][\s\S]*?"
            r"v_validated\s+is\s+distinct\s+from\s+true[\s\S]*?"
            r"raise\s+exception[\s\S]*?catalog_tables_workspace_id_id_key",
            before_drop,
        )

        # Verifies both composite FKs: type 'f', local column order, referenced public.catalog_tables(workspace_id, id),
        # ON DELETE CASCADE (confdeltype = 'c'), validated status, and raises on mismatch BEFORE dropping legacy FKs.
        for fk_name, local_col in (
            ("relationships_source_workspace_fkey", "source_table_id"),
            ("relationships_target_workspace_fkey", "target_table_id"),
        ):
            assert re.search(
                r"v_contype\s+is\s+distinct\s+from\s+'f'[\s\S]*?"
                rf"v_local_cols\s+is\s+distinct\s+from\s+array\['workspace_id',\s*'{local_col}'\]::text\[\][\s\S]*?"
                r"v_ref_schema\s+is\s+distinct\s+from\s+'public'[\s\S]*?"
                r"v_ref_table\s+is\s+distinct\s+from\s+'catalog_tables'[\s\S]*?"
                r"v_ref_cols\s+is\s+distinct\s+from\s+array\['workspace_id',\s*'id'\]::text\[\][\s\S]*?"
                r"v_deltype\s+is\s+distinct\s+from\s+'c'[\s\S]*?"
                r"v_validated\s+is\s+distinct\s+from\s+true[\s\S]*?"
                rf"raise\s+exception[\s\S]*?{fk_name}",
                before_drop,
            ), f"Missing full definition verification before legacy FK drop for {fk_name}"

    def test_corrective_migration_preserves_rls_pks_checks_and_uniqueness(self):
        sql = _strip_sql_comments(MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        # Must never alter/drop RLS policies, disable RLS, or touch unrelated constraints.
        forbidden = [
            "disable row level security",
            "drop policy",
            "alter policy",
            "drop table",
            "relationships_pkey",
            "catalog_tables_pkey",
            "relationships_confidence_check",
            "relationships_source_table_id_source_column_target_table_id",
            "relationships_workspace_id_fkey",
        ]
        for token in forbidden:
            assert token not in sql, f"Migration must not touch '{token}'"


# =========================================================================
# 2. Relational-engine verification of composite FK & preserved constraints
# =========================================================================

def _create_post_migration_sqlite_db() -> sqlite3.Connection:
    """Create an in-memory SQLite mirror of the post-migration relational constraints.

    Note: Tests relational integrity semantics (composite FKs, cascades, CHECK,
    directional UNIQUE) using stdlib sqlite3 — does NOT touch live Supabase.
    """
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE workspaces (
            id TEXT PRIMARY KEY
        );

        CREATE TABLE catalog_tables (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            UNIQUE (workspace_id, name),
            CONSTRAINT catalog_tables_workspace_id_id_key UNIQUE (workspace_id, id)
        );

        CREATE TABLE relationships (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            source_table_id TEXT NOT NULL,
            source_column TEXT NOT NULL,
            target_table_id TEXT NOT NULL,
            target_column TEXT NOT NULL,
            confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
            detection_method TEXT NOT NULL DEFAULT 'name_similarity',
            confirmed INTEGER NOT NULL DEFAULT 0,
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


class TestCompositeForeignKeyRelationalSemantics:

    def _seed_two_workspaces(self, conn: sqlite3.Connection) -> dict[str, str]:
        ids = {
            "ws_a": str(uuid4()),
            "ws_b": str(uuid4()),
            "t_a1": str(uuid4()),
            "t_a2": str(uuid4()),
            "t_b1": str(uuid4()),
            "t_b2": str(uuid4()),
        }
        conn.execute("INSERT INTO workspaces (id) VALUES (?)", (ids["ws_a"],))
        conn.execute("INSERT INTO workspaces (id) VALUES (?)", (ids["ws_b"],))
        conn.executemany(
            "INSERT INTO catalog_tables (id, workspace_id, name) VALUES (?, ?, ?)",
            [
                (ids["t_a1"], ids["ws_a"], "orders"),
                (ids["t_a2"], ids["ws_a"], "customers"),
                (ids["t_b1"], ids["ws_b"], "orders"),
                (ids["t_b2"], ids["ws_b"], "customers"),
            ],
        )
        return ids

    def test_same_workspace_relationship_succeeds(self):
        conn = _create_post_migration_sqlite_db()
        ids = self._seed_two_workspaces(conn)

        conn.execute(
            """
            INSERT INTO relationships (
                id, workspace_id, source_table_id, source_column,
                target_table_id, target_column, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid4()), ids["ws_a"], ids["t_a1"], "customer_id", ids["t_a2"], "customer_id", 0.95),
        )
        count = conn.execute("SELECT COUNT(*) FROM relationships").fetchone()[0]
        assert count == 1

    def test_cross_workspace_target_table_is_rejected(self):
        conn = _create_post_migration_sqlite_db()
        ids = self._seed_two_workspaces(conn)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO relationships (
                    id, workspace_id, source_table_id, source_column,
                    target_table_id, target_column, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(uuid4()), ids["ws_a"], ids["t_a1"], "customer_id", ids["t_b2"], "customer_id", 0.95),
            )

    def test_cross_workspace_source_table_is_rejected(self):
        conn = _create_post_migration_sqlite_db()
        ids = self._seed_two_workspaces(conn)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO relationships (
                    id, workspace_id, source_table_id, source_column,
                    target_table_id, target_column, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(uuid4()), ids["ws_a"], ids["t_b1"], "customer_id", ids["t_a2"], "customer_id", 0.95),
            )

    def test_mismatched_workspace_for_both_tables_is_rejected(self):
        conn = _create_post_migration_sqlite_db()
        ids = self._seed_two_workspaces(conn)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO relationships (
                    id, workspace_id, source_table_id, source_column,
                    target_table_id, target_column, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(uuid4()), ids["ws_a"], ids["t_b1"], "customer_id", ids["t_b2"], "customer_id", 0.95),
            )

    def test_cascade_delete_from_catalog_tables_and_workspaces_preserved(self):
        conn = _create_post_migration_sqlite_db()
        ids = self._seed_two_workspaces(conn)

        conn.executemany(
            """
            INSERT INTO relationships (
                id, workspace_id, source_table_id, source_column,
                target_table_id, target_column, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (str(uuid4()), ids["ws_a"], ids["t_a1"], "customer_id", ids["t_a2"], "customer_id", 0.95),
                (str(uuid4()), ids["ws_b"], ids["t_b1"], "customer_id", ids["t_b2"], "customer_id", 0.95),
            ],
        )

        # Deleting a catalog table cascades its relationships without touching other workspaces.
        conn.execute("DELETE FROM catalog_tables WHERE id = ?", (ids["t_a2"],))
        rows = conn.execute("SELECT workspace_id FROM relationships").fetchall()
        assert rows == [(ids["ws_b"],)]

        # Deleting a workspace cascades its tables and relationships.
        conn.execute("DELETE FROM workspaces WHERE id = ?", (ids["ws_b"],))
        assert conn.execute("SELECT COUNT(*) FROM relationships").fetchone()[0] == 0

    def test_confidence_check_and_directional_uniqueness_preserved(self):
        conn = _create_post_migration_sqlite_db()
        ids = self._seed_two_workspaces(conn)

        # Confidence bounds [0, 1] enforced.
        for bad_conf in (-0.001, 1.001):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO relationships (
                        id, workspace_id, source_table_id, source_column,
                        target_table_id, target_column, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (str(uuid4()), ids["ws_a"], ids["t_a1"], "customer_id", ids["t_a2"], "customer_id", bad_conf),
                )

        # Valid insert at boundary succeeds.
        conn.execute(
            """
            INSERT INTO relationships (
                id, workspace_id, source_table_id, source_column,
                target_table_id, target_column, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(uuid4()), ids["ws_a"], ids["t_a1"], "customer_id", ids["t_a2"], "customer_id", 1.0),
        )

        # Directional duplicate rejected.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO relationships (
                    id, workspace_id, source_table_id, source_column,
                    target_table_id, target_column, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(uuid4()), ids["ws_a"], ids["t_a1"], "customer_id", ids["t_a2"], "customer_id", 0.8),
            )
