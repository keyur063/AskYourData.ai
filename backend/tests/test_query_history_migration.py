"""
Real local PostgreSQL 15+ migration and RLS verification for Migration #7
(`db/schema-phase2-query-history.sql`).

Tests:
  - Migration file inventory, preservation of migrations #1-#6, README order,
    and absence of new SECURITY DEFINER functions.
  - Fresh 7-step deployment, upgrade from 6-step DB with pre-existing rows,
    and idempotent re-run of Migration #7.
  - Co-member isolation in the same workspace (User A vs User B).
  - Cross-workspace isolation.
  - Removed-member access denial (revoked membership hides own earlier rows).
  - Authenticated direct-write denial and anon access denial; service_role CRUD.
  - Defensive rollback if an extra permissive RLS policy exists on query_history.
  - Check constraint enforcement on confidence, max_returned_rows, result_row_count.
  - Preserved workspace ON DELETE CASCADE and llm_usage ON DELETE SET NULL (request_id).

Never connects to any remote Supabase database — runs exclusively against an
isolated ephemeral local PostgreSQL cluster.
"""
from __future__ import annotations

from pathlib import Path
import re
from uuid import uuid4

import pytest

from tests.test_session1_hardening import (
    DB_DIR,
    MIGRATION_FILES as HISTORICAL_MIGRATIONS,
    README_PATH,
    LocalPostgresCluster,
    _find_postgres_bin_dir,
)

QUERY_HISTORY_MIGRATION_PATH = DB_DIR / "schema-phase2-query-history.sql"
ALL_SEVEN_MIGRATIONS = [*HISTORICAL_MIGRATIONS, QUERY_HISTORY_MIGRATION_PATH]


@pytest.fixture(scope="module")
def pg_cluster():
    bin_dir = _find_postgres_bin_dir()
    if bin_dir is None:
        pytest.skip("Local PostgreSQL 15+ binaries not found; cannot run real PG migration tests.")
    cluster = LocalPostgresCluster(bin_dir)
    cluster.start()
    try:
        yield cluster
    finally:
        cluster.stop()


def _create_db_through_migration_6(pg: LocalPostgresCluster) -> str:
    """Create an isolated Supabase-like DB with migrations #1..#6 applied."""
    dbname = pg.create_supabase_like_db()
    pg.run_file(HISTORICAL_MIGRATIONS[5], dbname=dbname)
    return dbname


def _seed_multi_user_workspace(pg: LocalPostgresCluster, dbname: str) -> dict[str, str]:
    """Seed two workspaces where User A and User B are co-members of Workspace A,
    and User B is sole owner/member of Workspace B.
    """
    ids = {
        "user_a": str(uuid4()),
        "user_b": str(uuid4()),
        "ws_a": str(uuid4()),
        "ws_b": str(uuid4()),
        "qh_a_ws_a": str(uuid4()),
        "qh_b_ws_a": str(uuid4()),
        "qh_b_ws_b": str(uuid4()),
        "usage_a": str(uuid4()),
    }
    seed_sql = f"""
    INSERT INTO auth.users (id, email) VALUES
        ('{ids["user_a"]}', 'alice@example.com'),
        ('{ids["user_b"]}', 'bob@example.com');

    INSERT INTO public.workspaces (id, name, created_by) VALUES
        ('{ids["ws_a"]}', 'Shared Workspace A', '{ids["user_a"]}'),
        ('{ids["ws_b"]}', 'Private Workspace B', '{ids["user_b"]}');

    -- Add User B as a co-member of Workspace A
    INSERT INTO public.workspace_members (workspace_id, user_id, role) VALUES
        ('{ids["ws_a"]}', '{ids["user_b"]}', 'member');

    -- Pre-existing query_history rows prior to Migration #7
    INSERT INTO public.query_history (request_id, workspace_id, user_id, question, status, generated_sql) VALUES
        ('{ids["qh_a_ws_a"]}', '{ids["ws_a"]}', '{ids["user_a"]}', 'Alice question in WS A', 'answered', 'SELECT 1'),
        ('{ids["qh_b_ws_a"]}', '{ids["ws_a"]}', '{ids["user_b"]}', 'Bob question in WS A', 'answered', 'SELECT 2'),
        ('{ids["qh_b_ws_b"]}', '{ids["ws_b"]}', '{ids["user_b"]}', 'Bob question in WS B', 'answered', 'SELECT 3');

    INSERT INTO public.llm_usage (id, request_id, workspace_id, user_id, provider, model, purpose, input_tokens, output_tokens) VALUES
        ('{ids["usage_a"]}', '{ids["qh_a_ws_a"]}', '{ids["ws_a"]}', '{ids["user_a"]}', 'groq', 'test-model', 'query_planning', 50, 25);
    """
    pg.run_script(seed_sql, dbname=dbname)
    return ids


class TestMigration7InventoryAndDocs:

    def test_all_seven_migrations_exist_and_no_security_definer(self):
        for path in ALL_SEVEN_MIGRATIONS:
            assert path.is_file(), f"Missing migration file: {path}"

        raw_sql = QUERY_HISTORY_MIGRATION_PATH.read_text(encoding="utf-8")
        sql = "\n".join(re.sub(r"--.*$", "", line) for line in raw_sql.splitlines()).lower()
        assert "create function" not in sql
        assert "create or replace function" not in sql
        assert "security definer" not in sql

    def test_readme_documents_seven_step_deployment_order(self):
        readme = README_PATH.read_text(encoding="utf-8")
        expected = [
            "db/schema-lean.sql",
            "db/schema-phase2-delta.sql",
            "db/schema-phase2-catalog-tables-source-sheet.sql",
            "db/schema-phase2-relationships-workspace-fk.sql",
            "db/schema-phase2-catalog-tables-file-workspace-fk.sql",
            "db/schema-phase2-metadata-permissions-and-workspace-fks.sql",
            "db/schema-phase2-query-history.sql",
        ]
        positions = [readme.find(item) for item in expected]
        assert all(pos != -1 for pos in positions), f"Missing README migration entries: {positions}"
        assert positions == sorted(positions)


class TestRealPostgresMigration7:

    def test_fresh_install_upgrade_idempotency_and_rls_isolation(
        self, pg_cluster: LocalPostgresCluster
    ):
        # 1. Fresh 7-step install on an empty database
        fresh_db = _create_db_through_migration_6(pg_cluster)
        pg_cluster.run_file(QUERY_HISTORY_MIGRATION_PATH, dbname=fresh_db)
        # Idempotent re-run on fresh DB
        pg_cluster.run_file(QUERY_HISTORY_MIGRATION_PATH, dbname=fresh_db)

        # 2. Upgrade from migration #6 with pre-existing multi-user data
        dbname = _create_db_through_migration_6(pg_cluster)
        ids = _seed_multi_user_workspace(pg_cluster, dbname)

        # Before Migration #7, co-member User A could see BOTH rows in Workspace A (2 rows)
        pre_res = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE authenticated;
            SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
            SELECT count(*) FROM public.query_history WHERE workspace_id = '{ids["ws_a"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        assert pre_res.stdout.strip().splitlines()[-1] == "2"

        # Apply Migration #7 and re-run for idempotency
        pg_cluster.run_file(QUERY_HISTORY_MIGRATION_PATH, dbname=dbname)
        pg_cluster.run_file(QUERY_HISTORY_MIGRATION_PATH, dbname=dbname)

        # Verify pre-existing rows preserved with default repaired=false, truncated=false
        preserved = pg_cluster.run_script(
            f"""
            SELECT count(*), bool_and(repaired = false), bool_and(truncated = false)
            FROM public.query_history;
            """,
            dbname=dbname,
        )
        assert preserved.stdout.strip().splitlines()[-1] == "3|t|t"

        # Co-member isolation in Workspace A: User A sees ONLY User A's row (1), not User B's
        alice_ws_a = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE authenticated;
            SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
            SELECT request_id::text FROM public.query_history WHERE workspace_id = '{ids["ws_a"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        alice_rows = [ln.strip() for ln in alice_ws_a.stdout.splitlines() if ln.strip()]
        assert alice_rows[-1:] == [ids["qh_a_ws_a"]]

        # Co-member isolation in Workspace A: User B sees ONLY User B's row in WS A
        bob_ws_a = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE authenticated;
            SELECT set_config('request.jwt.claim.sub', '{ids["user_b"]}', true);
            SELECT request_id::text FROM public.query_history WHERE workspace_id = '{ids["ws_a"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        bob_rows = [ln.strip() for ln in bob_ws_a.stdout.splitlines() if ln.strip()]
        assert bob_rows[-1:] == [ids["qh_b_ws_a"]]

        # Cross-workspace isolation: User A cannot see Workspace B rows
        alice_ws_b = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE authenticated;
            SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
            SELECT count(*) FROM public.query_history WHERE workspace_id = '{ids["ws_b"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        assert alice_ws_b.stdout.strip().splitlines()[-1] == "0"

        # Removed-member access denial: remove User B from Workspace A -> User B can no
        # longer see their own earlier row in Workspace A, while still seeing WS B.
        pg_cluster.run_sql(
            f"DELETE FROM public.workspace_members WHERE workspace_id = '{ids['ws_a']}' AND user_id = '{ids['user_b']}';",
            dbname=dbname,
        )
        bob_after_removal = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE authenticated;
            SELECT set_config('request.jwt.claim.sub', '{ids["user_b"]}', true);
            SELECT count(*) FROM public.query_history WHERE workspace_id = '{ids["ws_a"]}';
            SELECT count(*) FROM public.query_history WHERE workspace_id = '{ids["ws_b"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        lines = [ln.strip() for ln in bob_after_removal.stdout.splitlines() if ln.strip()]
        assert lines[-2:] == ["0", "1"]

        # Authenticated direct writes remain denied
        for stmt in (
            f"INSERT INTO public.query_history (workspace_id, user_id, question, status) VALUES ('{ids['ws_a']}', '{ids['user_a']}', 'forged', 'answered');",
            f"UPDATE public.query_history SET question = 'tampered' WHERE request_id = '{ids['qh_a_ws_a']}';",
            f"DELETE FROM public.query_history WHERE request_id = '{ids['qh_a_ws_a']}';",
        ):
            proc = pg_cluster.run_script(
                f"""
                BEGIN;
                SET LOCAL ROLE authenticated;
                SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
                {stmt}
                COMMIT;
                """,
                dbname=dbname,
                check=False,
            )
            assert proc.returncode != 0
            assert "permission denied" in proc.stderr.lower()

        # anon has zero access
        anon_proc = pg_cluster.run_script(
            "BEGIN; SET LOCAL ROLE anon; SELECT count(*) FROM public.query_history; COMMIT;",
            dbname=dbname,
            check=False,
        )
        assert anon_proc.returncode != 0
        assert "permission denied" in anon_proc.stderr.lower()

        # service_role can insert full metadata row and verify index exists
        svc_proc = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            INSERT INTO public.query_history (
                workspace_id, user_id, question, status, generated_sql,
                result_columns, result_rows, confidence, repaired, truncated,
                max_returned_rows, result_row_count
            ) VALUES (
                '{ids["ws_a"]}', '{ids["user_a"]}', 'Revenue sum', 'answered',
                'SELECT SUM(revenue) FROM "data"', '["sum"]'::jsonb, '[[100]]'::jsonb,
                0.92, true, true, 1000, 1000
            );
            SELECT count(*) FROM public.query_history WHERE workspace_id = '{ids["ws_a"]}' AND user_id = '{ids["user_a"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        assert svc_proc.stdout.strip().splitlines()[-1] == "2"

    def test_check_constraints_and_cascades_preserved(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = _create_db_through_migration_6(pg_cluster)
        ids = _seed_multi_user_workspace(pg_cluster, dbname)
        pg_cluster.run_file(QUERY_HISTORY_MIGRATION_PATH, dbname=dbname)

        # Invalid confidence (> 1.0 or < 0.0) rejected
        for bad_conf in ("1.5", "-0.1"):
            proc = pg_cluster.run_script(
                f"""
                INSERT INTO public.query_history (workspace_id, user_id, question, status, confidence)
                VALUES ('{ids["ws_a"]}', '{ids["user_a"]}', 'bad conf', 'answered', {bad_conf});
                """,
                dbname=dbname,
                check=False,
            )
            assert proc.returncode != 0
            assert "query_history_confidence_check" in proc.stderr

        # Invalid max_returned_rows (< 1) rejected
        proc_max = pg_cluster.run_script(
            f"""
            INSERT INTO public.query_history (workspace_id, user_id, question, status, max_returned_rows)
            VALUES ('{ids["ws_a"]}', '{ids["user_a"]}', 'bad max', 'answered', 0);
            """,
            dbname=dbname,
            check=False,
        )
        assert proc_max.returncode != 0
        assert "query_history_max_returned_rows_check" in proc_max.stderr

        # Invalid result_row_count (< 0) rejected
        proc_rc = pg_cluster.run_script(
            f"""
            INSERT INTO public.query_history (workspace_id, user_id, question, status, result_row_count)
            VALUES ('{ids["ws_a"]}', '{ids["user_a"]}', 'bad rc', 'answered', -1);
            """,
            dbname=dbname,
            check=False,
        )
        assert proc_rc.returncode != 0
        assert "query_history_result_row_count_check" in proc_rc.stderr

        # Deleting a query_history row preserves llm_usage.workspace_id and sets request_id = NULL
        set_null_res = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            DELETE FROM public.query_history WHERE request_id = '{ids["qh_a_ws_a"]}';
            SELECT (request_id IS NULL)::text || '|' || workspace_id::text
            FROM public.llm_usage WHERE id = '{ids["usage_a"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        assert set_null_res.stdout.strip().splitlines()[-1] == f"true|{ids['ws_a']}"

        # Deleting workspace cascades cleanly to query_history
        cascade_res = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            DELETE FROM public.workspaces WHERE id = '{ids["ws_b"]}';
            SELECT count(*) FROM public.query_history WHERE workspace_id = '{ids["ws_b"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        assert cascade_res.stdout.strip().splitlines()[-1] == "0"

    def test_extra_permissive_bypass_policy_fails_and_rolls_back(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = _create_db_through_migration_6(pg_cluster)

        # Inject an extra permissive SELECT policy that would bypass user_id ownership
        pg_cluster.run_sql(
            """
            CREATE POLICY stray_bypass_policy ON public.query_history
                FOR SELECT TO authenticated
                USING (true);
            """,
            dbname=dbname,
        )

        proc = pg_cluster.run_file(QUERY_HISTORY_MIGRATION_PATH, dbname=dbname, check=False)
        assert proc.returncode != 0
        assert "additional permissive rls policy" in proc.stderr.lower()

        # Confirm entire transaction rolled back cleanly (new columns not added)
        col_check = pg_cluster.run_sql(
            """
            SELECT count(*) FROM pg_attribute a
            JOIN pg_class t ON t.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'public' AND t.relname = 'query_history'
              AND a.attname = 'confidence' AND NOT a.attisdropped;
            """,
            dbname=dbname,
        )
        assert col_check.stdout.strip() == "0"
