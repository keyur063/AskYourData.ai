"""
Regression tests for db/schema-phase2-catalog-tables-source-sheet.sql.

Covers:
  1. Presence of the corrective migration without modifying historical
     migrations or the approved relationships workspace-FK migration.
  2. Transactionality (BEGIN / COMMIT) and idempotent ADD COLUMN IF NOT EXISTS
     for nullable `text` with no explicit DEFAULT.
  3. Strict pg_attribute / pg_attrdef verification of data type (`text`),
     nullability (`attnotnull = false`), absence of default (`atthasdef = false`
     and `pg_get_expr(...) IS NULL`), and non-identity / non-generated status,
     raising an exception on incompatibility.
  4. Preservation of existing data, RLS policies, constraints, and indexes
     (no destructive DDL).
  5. Documentation of the complete 4-step SQL deployment order in README.md.
"""
from __future__ import annotations

from pathlib import Path
import re


REPO_ROOT = Path(__file__).resolve().parents[2]
DB_DIR = REPO_ROOT / "db"
README_PATH = REPO_ROOT / "README.md"
SCHEMA_LEAN_PATH = DB_DIR / "schema-lean.sql"
SCHEMA_PHASE2_DELTA_PATH = DB_DIR / "schema-phase2-delta.sql"
SOURCE_SHEET_MIGRATION_PATH = DB_DIR / "schema-phase2-catalog-tables-source-sheet.sql"
RELATIONSHIPS_FK_MIGRATION_PATH = DB_DIR / "schema-phase2-relationships-workspace-fk.sql"


def _strip_sql_comments(sql: str) -> str:
    """Remove `--` line comments so structural checks inspect executable SQL."""
    lines = []
    for line in sql.splitlines():
        code = re.sub(r"--.*$", "", line)
        if code.strip():
            lines.append(code)
    return "\n".join(lines)


class TestCatalogTablesSourceSheetMigration:

    def test_migration_file_exists_and_historical_migrations_untouched(self):
        assert SOURCE_SHEET_MIGRATION_PATH.is_file()
        assert SCHEMA_LEAN_PATH.is_file()
        assert SCHEMA_PHASE2_DELTA_PATH.is_file()
        assert RELATIONSHIPS_FK_MIGRATION_PATH.is_file()

        # Historical schema-lean.sql must remain untouched (no retroactive source_sheet edit).
        lean_sql = _strip_sql_comments(SCHEMA_LEAN_PATH.read_text(encoding="utf-8")).lower()
        assert "source_sheet" not in lean_sql

    def test_adds_nullable_text_without_default_in_transaction(self):
        sql = _strip_sql_comments(SOURCE_SHEET_MIGRATION_PATH.read_text(encoding="utf-8"))
        lower = sql.lower()

        assert re.search(r"\bbegin\s*;", lower)
        assert re.search(r"\bcommit\s*;", lower)

        # Guarded via pg_attribute IF NOT EXISTS and adds nullable text with no DEFAULT or NOT NULL.
        guard_match = re.search(
            r"if\s+not\s+exists\s*\(\s*select\s+1\s+from\s+pg_attribute[\s\S]*?"
            r"attname\s*=\s*'source_sheet'[\s\S]*?\)\s*then",
            lower,
        )
        add_col_match = re.search(
            r"alter\s+table\s+public\.catalog_tables\s+"
            r"add\s+column\s+source_sheet\s+text\s*;",
            lower,
        )
        assert guard_match is not None
        assert add_col_match is not None
        assert guard_match.start() < add_col_match.start()

    def test_verifies_type_nullability_and_absence_of_default_and_raises_on_mismatch(self):
        sql = _strip_sql_comments(SOURCE_SHEET_MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        # Queries pg_attribute + pg_attrdef for public.catalog_tables.source_sheet
        assert "from pg_attribute" in sql
        assert "left join pg_attrdef" in sql
        assert "format_type(a.atttypid, a.atttypmod)" in sql
        assert "not a.attisdropped" in sql

        # Verifies type = 'text', attnotnull = false, no default, not identity/generated, and raises exception.
        assert re.search(
            r"v_data_type\s+is\s+distinct\s+from\s+'text'[\s\S]*?"
            r"v_notnull\s+is\s+distinct\s+from\s+false[\s\S]*?"
            r"v_hasdef\s+is\s+distinct\s+from\s+false[\s\S]*?"
            r"v_default_expr\s+is\s+not\s+null[\s\S]*?"
            r"raise\s+exception[\s\S]*?public\.catalog_tables\.source_sheet",
            sql,
        )

    def test_preserves_data_rls_constraints_and_indexes(self):
        sql = _strip_sql_comments(SOURCE_SHEET_MIGRATION_PATH.read_text(encoding="utf-8")).lower()

        forbidden = [
            "drop column",
            "drop table",
            "drop constraint",
            "drop index",
            "drop policy",
            "alter policy",
            "disable row level security",
            "delete from",
            "truncate",
            "update public.catalog_tables",
            "set not null",
            "set default",
        ]
        for token in forbidden:
            assert token not in sql, f"Migration must not contain destructive/mutating clause '{token}'"

    def test_readme_documents_complete_sql_deployment_order(self):
        readme = README_PATH.read_text(encoding="utf-8")

        expected_sequence = [
            "db/schema-lean.sql",
            "db/schema-phase2-delta.sql",
            "db/schema-phase2-catalog-tables-source-sheet.sql",
            "db/schema-phase2-relationships-workspace-fk.sql",
        ]
        positions = []
        for path_str in expected_sequence:
            idx = readme.find(path_str)
            assert idx != -1, f"README.md missing deployment step for {path_str}"
            positions.append(idx)

        assert positions == sorted(positions), (
            f"README.md SQL deployment order does not match expected sequence: {expected_sequence}"
        )
