"""
Session 1 Pre-deployment Hardening regression & PostgreSQL integration tests:
  - SH-4: Backend-managed metadata permissions (SELECT-only authenticated,
          user_api_keys lockdown, service_role preservation, authorized
          persist_relationships writes).
  - SH-5: Workspace-scoped composite foreign keys on catalog_columns and
          llm_usage (+ explicit workspace filtering in catalog column retrieval).
  - SH-6: Storage integrity (canonical CSV/XLSX MIME types, upsert=false,
          collision handling, conservative compensating cleanup).
  - P1-2: Workspace-scoped llm_usage logging through planner and repair.

Real PostgreSQL verification:
  When PostgreSQL 15+ binaries (`initdb`, `pg_ctl`, `psql`) are available
  locally (e.g. C:\\Program Files\\PostgreSQL\\18\\bin), these tests spin up an
  isolated temporary PostgreSQL cluster in a temp directory, simulate Supabase's
  `anon` / `authenticated` / `service_role` roles + `auth.users` / `auth.uid()`
  + default broad `public` table grants, and execute all six actual SQL
  migration files against real PostgreSQL.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx
from postgrest.exceptions import APIError
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from storage3.exceptions import StorageApiError

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.core.config import Settings
import app.core.config as config_mod
if not config_mod.settings.encryption_key:
    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    config_mod.settings = Settings()

from app.api.files import router as files_router
from app.api.query import router as query_router
from app.catalog.relationship_detection import (
    RelationshipCandidate,
    RelationshipDetectionError,
    persist_relationships,
)
from app.catalog.service import get_table_with_columns
from app.core.security import CurrentUser, require_user
from app.ingestion.storage import (
    EXTENSION_MIME_TYPES,
    StorageObjectExistsError,
    StoragePathValidationError,
    delete_storage_object,
    get_canonical_mime_type,
    upload_file,
)
from app.llm.adapters.groq_adapter import GroqAdapter
from app.llm.planner import plan_query
from app.llm.repair import attempt_repair
from tests.test_relationship_detection import FakeSupabaseStore


REPO_ROOT = Path(__file__).resolve().parents[2]
DB_DIR = REPO_ROOT / "db"
README_PATH = REPO_ROOT / "README.md"

MIGRATION_FILES = [
    DB_DIR / "schema-lean.sql",
    DB_DIR / "schema-phase2-delta.sql",
    DB_DIR / "schema-phase2-catalog-tables-source-sheet.sql",
    DB_DIR / "schema-phase2-relationships-workspace-fk.sql",
    DB_DIR / "schema-phase2-catalog-tables-file-workspace-fk.sql",
    DB_DIR / "schema-phase2-metadata-permissions-and-workspace-fks.sql",
]
SH4_SH5_MIGRATION_PATH = MIGRATION_FILES[-1]

_SAMPLE_CSV = b"region,amount\nNorth,100\nSouth,250\n"
_SAMPLE_CSV_HASH = hashlib.sha256(_SAMPLE_CSV).hexdigest()


def _find_postgres_bin_dir() -> Path | None:
    """Locate local PostgreSQL 15+ bin directory (initdb, pg_ctl, psql)."""
    exe = ".exe" if os.name == "nt" else ""
    in_path = shutil.which("initdb") and shutil.which("pg_ctl") and shutil.which("psql")
    if in_path:
        return Path(shutil.which("psql")).parent  # type: ignore[arg-type]

    pg_root = Path(r"C:\Program Files\PostgreSQL")
    if pg_root.is_dir():
        versions: list[tuple[int, Path]] = []
        for entry in pg_root.iterdir():
            if entry.is_dir() and entry.name.isdigit():
                bin_dir = entry / "bin"
                if (
                    (bin_dir / f"initdb{exe}").is_file()
                    and (bin_dir / f"pg_ctl{exe}").is_file()
                    and (bin_dir / f"psql{exe}").is_file()
                ):
                    versions.append((int(entry.name), bin_dir))
        versions.sort(reverse=True)
        for ver, bin_dir in versions:
            if ver >= 15:
                return bin_dir
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LocalPostgresCluster:
    """Ephemeral isolated local PostgreSQL cluster for real migration testing."""

    def __init__(self, bin_dir: Path) -> None:
        exe = ".exe" if os.name == "nt" else ""
        self.initdb = str(bin_dir / f"initdb{exe}")
        self.pg_ctl = str(bin_dir / f"pg_ctl{exe}")
        self.psql = str(bin_dir / f"psql{exe}")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="ayd_pg_test_")
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.log_file = Path(self.tmpdir.name) / "postgres.log"
        self.port = _pick_free_port()
        self._started = False

    def start(self) -> None:
        # On Windows, initdb.exe hangs if stdin is NUL (which pytest sets under
        # default capture mode or via stdin=DEVNULL). Passing input="" gives
        # initdb a clean EOF pipe instead of NUL.
        try:
            subprocess.run(
                [
                    self.initdb,
                    "-D", str(self.data_dir),
                    "-U", "postgres",
                    "-A", "trust",
                    "--encoding=UTF8",
                    "--no-locale",
                    "--no-sync",
                ],
                input="",
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"initdb failed (rc={exc.returncode}):\n{exc.stdout}\n{exc.stderr}"
            ) from exc

        pg_opts = (
            f"-p {self.port} -h 127.0.0.1 -F"
            if os.name == "nt"
            else f"-p {self.port} -h 127.0.0.1 -F -k ''"
        )
        # Do NOT use capture_output=True / PIPE for pg_ctl start on Windows:
        # the background postgres.exe daemon inherits pipe handles and causes
        # subprocess.communicate() to wait forever for EOF. Redirect server
        # logs via `-l` to self.log_file instead.
        win_flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt"
            else 0
        )
        try:
            subprocess.run(
                [
                    self.pg_ctl,
                    "-D", str(self.data_dir),
                    "-l", str(self.log_file),
                    "-o", pg_opts,
                    "-t", "15",
                    "-w",
                    "start",
                ],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=win_flags,
                timeout=30,
            )
        except subprocess.CalledProcessError as exc:
            pg_log = (
                self.log_file.read_text(encoding="utf-8", errors="replace")
                if self.log_file.is_file()
                else "(no postgres.log)"
            )
            raise RuntimeError(f"pg_ctl start failed (rc={exc.returncode}):\n{pg_log}") from exc
        self._started = True

    def stop(self) -> None:
        if self._started:
            subprocess.run(
                [self.pg_ctl, "-D", str(self.data_dir), "-m", "immediate", "-w", "stop"],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                timeout=30,
            )
            self._started = False
        self.tmpdir.cleanup()

    def run_sql(
        self,
        sql: str,
        *,
        dbname: str = "postgres",
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                self.psql,
                "-h", "127.0.0.1",
                "-p", str(self.port),
                "-U", "postgres",
                "-d", dbname,
                "-X",
                "-q",
                "-t",
                "-A",
                "-v", "ON_ERROR_STOP=1",
                "-c", sql,
            ],
            check=check,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_script(
        self,
        sql_text: str,
        *,
        dbname: str = "postgres",
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                self.psql,
                "-h", "127.0.0.1",
                "-p", str(self.port),
                "-U", "postgres",
                "-d", dbname,
                "-X",
                "-q",
                "-t",
                "-A",
                "-v", "ON_ERROR_STOP=1",
            ],
            input=sql_text,
            check=check,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_file(
        self,
        path: Path,
        *,
        dbname: str,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                self.psql,
                "-h", "127.0.0.1",
                "-p", str(self.port),
                "-U", "postgres",
                "-d", dbname,
                "-X",
                "-q",
                "-t",
                "-A",
                "-v", "ON_ERROR_STOP=1",
                "-f", str(path),
            ],
            check=check,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def create_supabase_like_db(self) -> str:
        """Create an isolated DB with Supabase auth shim, roles, and migrations 1..5."""
        dbname = f"ayd_{uuid4().hex[:12]}"
        self.run_sql(f"CREATE DATABASE {dbname};")

        # Create Supabase-equivalent roles (cluster-wide, idempotent) + auth schema
        bootstrap_sql = """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                CREATE ROLE anon NOLOGIN NOINHERIT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                CREATE ROLE authenticated NOLOGIN NOINHERIT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                CREATE ROLE service_role NOLOGIN NOINHERIT BYPASSRLS;
            END IF;
        END
        $$;

        CREATE SCHEMA IF NOT EXISTS auth;
        CREATE TABLE IF NOT EXISTS auth.users (
            id uuid primary key,
            email text not null unique
        );
        CREATE OR REPLACE FUNCTION auth.uid()
        RETURNS uuid
        LANGUAGE sql
        STABLE
        AS $$
            SELECT nullif(current_setting('request.jwt.claim.sub', true), '')::uuid;
        $$;

        GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
        GRANT USAGE ON SCHEMA auth TO anon, authenticated, service_role;
        GRANT EXECUTE ON FUNCTION auth.uid() TO anon, authenticated, service_role;
        """
        self.run_script(bootstrap_sql, dbname=dbname)

        # Apply the five historical migrations in exact order
        for mig in MIGRATION_FILES[:5]:
            self.run_file(mig, dbname=dbname)

        # Replicate Supabase's default broad privileges on public tables (AND PUBLIC grant
        # to prove SH-4 revokes both direct and inherited PUBLIC privileges!).
        supabase_defaults_sql = """
        GRANT ALL ON ALL TABLES IN SCHEMA public TO PUBLIC, anon, authenticated, service_role;
        GRANT EXECUTE ON FUNCTION public.is_workspace_member(uuid) TO anon, authenticated, service_role;
        """
        self.run_script(supabase_defaults_sql, dbname=dbname)
        return dbname


@pytest.fixture(scope="module")
def pg_cluster():
    bin_dir = _find_postgres_bin_dir()
    if bin_dir is None:
        pytest.skip("Local PostgreSQL 15+ binaries not installed")
    cluster = LocalPostgresCluster(bin_dir)
    cluster.start()
    try:
        yield cluster
    finally:
        cluster.stop()


def _seed_two_workspace_dataset(pg: LocalPostgresCluster, dbname: str) -> dict[str, str]:
    """Seed two isolated workspaces (ws_a owned by user_a, ws_b owned by user_b) with full data."""
    ids = {
        "user_a": str(uuid4()),
        "user_b": str(uuid4()),
        "ws_a": str(uuid4()),
        "ws_b": str(uuid4()),
        "file_a": str(uuid4()),
        "file_b": str(uuid4()),
        "tbl_a1": str(uuid4()),
        "tbl_a2": str(uuid4()),
        "tbl_b1": str(uuid4()),
        "col_a1": str(uuid4()),
        "col_a2": str(uuid4()),
        "col_b1": str(uuid4()),
        "rel_a": str(uuid4()),
        "qh_a": str(uuid4()),
        "qh_b": str(uuid4()),
        "usage_a_linked": str(uuid4()),
        "usage_a_null": str(uuid4()),
        "usage_b_linked": str(uuid4()),
    }
    hash_a = "a" * 64
    hash_b = "b" * 64
    seed_sql = f"""
    INSERT INTO auth.users (id, email) VALUES
        ('{ids["user_a"]}', 'a@example.com'),
        ('{ids["user_b"]}', 'b@example.com');

    INSERT INTO public.user_api_keys (user_id, groq_api_key_encrypted, groq_model) VALUES
        ('{ids["user_a"]}', decode('deadbeef', 'hex'), 'llama-3.3-70b-versatile'),
        ('{ids["user_b"]}', decode('cafebabe', 'hex'), null);

    INSERT INTO public.workspaces (id, name, created_by) VALUES
        ('{ids["ws_a"]}', 'Workspace A', '{ids["user_a"]}'),
        ('{ids["ws_b"]}', 'Workspace B', '{ids["user_b"]}');

    INSERT INTO public.files (id, workspace_id, filename, storage_path, content_hash, size_bytes, row_count, state, uploaded_by) VALUES
        ('{ids["file_a"]}', '{ids["ws_a"]}', 'orders.csv', '{ids["ws_a"]}/{hash_a}/orders.csv', '{hash_a}', 120, 5, 'READY', '{ids["user_a"]}'),
        ('{ids["file_b"]}', '{ids["ws_b"]}', 'secret.csv', '{ids["ws_b"]}/{hash_b}/secret.csv', '{hash_b}', 120, 5, 'READY', '{ids["user_b"]}');

    INSERT INTO public.catalog_tables (id, workspace_id, file_id, name, row_count, source_sheet) VALUES
        ('{ids["tbl_a1"]}', '{ids["ws_a"]}', '{ids["file_a"]}', 'orders', 5, null),
        ('{ids["tbl_a2"]}', '{ids["ws_a"]}', '{ids["file_a"]}', 'customers', 5, 'Customers'),
        ('{ids["tbl_b1"]}', '{ids["ws_b"]}', '{ids["file_b"]}', 'secret', 5, null);

    INSERT INTO public.catalog_columns (id, workspace_id, table_id, name, data_type, nullable) VALUES
        ('{ids["col_a1"]}', '{ids["ws_a"]}', '{ids["tbl_a1"]}', 'customer_id', 'text', false),
        ('{ids["col_a2"]}', '{ids["ws_a"]}', '{ids["tbl_a2"]}', 'customer_id', 'text', false),
        ('{ids["col_b1"]}', '{ids["ws_b"]}', '{ids["tbl_b1"]}', 'secret_col', 'text', false);

    INSERT INTO public.relationships (id, workspace_id, source_table_id, source_column, target_table_id, target_column, confidence, detection_method, confirmed) VALUES
        ('{ids["rel_a"]}', '{ids["ws_a"]}', '{ids["tbl_a1"]}', 'customer_id', '{ids["tbl_a2"]}', 'customer_id', 0.950, 'name_similarity', false);

    INSERT INTO public.query_history (request_id, workspace_id, user_id, question, status) VALUES
        ('{ids["qh_a"]}', '{ids["ws_a"]}', '{ids["user_a"]}', 'count orders', 'answered'),
        ('{ids["qh_b"]}', '{ids["ws_b"]}', '{ids["user_b"]}', 'count secret', 'answered');

    INSERT INTO public.llm_usage (id, request_id, workspace_id, user_id, provider, model, purpose, input_tokens, output_tokens) VALUES
        ('{ids["usage_a_linked"]}', '{ids["qh_a"]}', '{ids["ws_a"]}', '{ids["user_a"]}', 'groq', 'test-model', 'query_planning', 100, 50),
        ('{ids["usage_a_null"]}', NULL, '{ids["ws_a"]}', '{ids["user_a"]}', 'groq', 'test-model', 'query_planning', 80, 40),
        ('{ids["usage_b_linked"]}', '{ids["qh_b"]}', '{ids["ws_b"]}', '{ids["user_b"]}', 'groq', 'test-model', 'query_planning', 90, 30);
    """
    pg.run_script(seed_sql, dbname=dbname)
    return ids


# =========================================================================
# 1. Migration File Preservation & README Deployment Order
# =========================================================================

class TestMigrationInventoryAndReadme:

    def test_all_six_migrations_exist_and_five_historical_files_preserved(self):
        for path in MIGRATION_FILES:
            assert path.is_file(), f"Missing migration file: {path}"

        # Historical schema-lean.sql still holds its original definitions untouched
        lean_sql = MIGRATION_FILES[0].read_text(encoding="utf-8").lower()
        assert "table_id        uuid not null references catalog_tables(id) on delete cascade" in lean_sql
        assert "request_id           uuid references query_history(request_id) on delete set null" in lean_sql
        assert "create policy user_owns_key on user_api_keys" in lean_sql

    def test_readme_documents_six_step_deployment_order(self):
        readme = README_PATH.read_text(encoding="utf-8")
        expected = [
            "db/schema-lean.sql",
            "db/schema-phase2-delta.sql",
            "db/schema-phase2-catalog-tables-source-sheet.sql",
            "db/schema-phase2-relationships-workspace-fk.sql",
            "db/schema-phase2-catalog-tables-file-workspace-fk.sql",
            "db/schema-phase2-metadata-permissions-and-workspace-fks.sql",
        ]
        positions = [readme.find(item) for item in expected]
        assert all(pos != -1 for pos in positions), f"Missing migration entries in README: {positions}"
        assert positions == sorted(positions)

    def test_migration_uses_no_new_security_definer_functions(self):
        raw_sql = SH4_SH5_MIGRATION_PATH.read_text(encoding="utf-8")
        sql = "\n".join(
            re.sub(r"--.*$", "", line) for line in raw_sql.splitlines()
        ).lower()
        assert "create function" not in sql
        assert "create or replace function" not in sql
        assert "security definer" not in sql


# =========================================================================
# 2. Real Local PostgreSQL Verification (SH-4 + SH-5)
# =========================================================================

class TestRealPostgresSH4AndSH5Migration:

    def test_fresh_install_upgrade_idempotent_rerun_and_permissions_enforced(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = pg_cluster.create_supabase_like_db()
        ids = _seed_two_workspace_dataset(pg_cluster, dbname)

        # Apply migration #6 (upgrade from 5 historical migrations with existing data)
        pg_cluster.run_file(SH4_SH5_MIGRATION_PATH, dbname=dbname)
        # Re-run migration #6 to verify full idempotency
        pg_cluster.run_file(SH4_SH5_MIGRATION_PATH, dbname=dbname)

        # --- Authenticated same-workspace SELECT succeeds & cross-workspace blocked ---
        expected_counts = {
            "files": "1",
            "catalog_tables": "2",
            "catalog_columns": "2",
            "relationships": "1",
            "query_history": "1",
            "llm_usage": "2",
        }
        for tbl, exp_count in expected_counts.items():
            res = pg_cluster.run_script(
                f"""
                BEGIN;
                SET LOCAL ROLE authenticated;
                SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
                SELECT count(*) FROM public.{tbl};
                COMMIT;
                """,
                dbname=dbname,
            )
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            assert lines[-1] == exp_count, f"Unexpected authenticated SELECT count for {tbl}: {lines}"

            # Explicitly query Workspace B as User A -> must return 0 rows
            cross = pg_cluster.run_script(
                f"""
                BEGIN;
                SET LOCAL ROLE authenticated;
                SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
                SELECT count(*) FROM public.{tbl} WHERE workspace_id = '{ids["ws_b"]}';
                COMMIT;
                """,
                dbname=dbname,
            )
            cross_lines = [ln.strip() for ln in cross.stdout.splitlines() if ln.strip()]
            assert cross_lines[-1] == "0", f"Cross-workspace leak on {tbl}: {cross_lines}"

        # --- Authenticated direct INSERT / UPDATE / DELETE denied on all 6 metadata tables ---
        write_attempts = [
            f"INSERT INTO public.files (workspace_id, filename, storage_path, content_hash, size_bytes, uploaded_by) VALUES ('{ids['ws_a']}', 'evil.csv', '{ids['ws_a']}/{'c'*64}/evil.csv', '{'c'*64}', 10, '{ids['user_a']}');",
            f"UPDATE public.files SET filename = 'hacked.csv' WHERE id = '{ids['file_a']}';",
            f"DELETE FROM public.files WHERE id = '{ids['file_a']}';",
            f"INSERT INTO public.catalog_tables (workspace_id, file_id, name) VALUES ('{ids['ws_a']}', '{ids['file_a']}', 'evil_tbl');",
            f"UPDATE public.catalog_tables SET name = 'hacked' WHERE id = '{ids['tbl_a1']}';",
            f"DELETE FROM public.catalog_tables WHERE id = '{ids['tbl_a1']}';",
            f"INSERT INTO public.catalog_columns (workspace_id, table_id, name, data_type) VALUES ('{ids['ws_a']}', '{ids['tbl_a1']}', 'evil_col', 'text');",
            f"UPDATE public.catalog_columns SET name = 'hacked' WHERE id = '{ids['col_a1']}';",
            f"DELETE FROM public.catalog_columns WHERE id = '{ids['col_a1']}';",
            f"INSERT INTO public.relationships (workspace_id, source_table_id, source_column, target_table_id, target_column, confidence, confirmed) VALUES ('{ids['ws_a']}', '{ids['tbl_a1']}', 'customer_id', '{ids['tbl_a2']}', 'customer_id', 1.0, true);",
            f"UPDATE public.relationships SET confirmed = true WHERE id = '{ids['rel_a']}';",
            f"DELETE FROM public.relationships WHERE id = '{ids['rel_a']}';",
            f"INSERT INTO public.query_history (workspace_id, user_id, question, status) VALUES ('{ids['ws_a']}', '{ids['user_a']}', 'forged', 'answered');",
            f"UPDATE public.query_history SET question = 'forged' WHERE request_id = '{ids['qh_a']}';",
            f"DELETE FROM public.query_history WHERE request_id = '{ids['qh_a']}';",
            f"INSERT INTO public.llm_usage (workspace_id, user_id, provider, model, purpose) VALUES ('{ids['ws_a']}', '{ids['user_a']}', 'groq', 'm', 'p');",
            f"UPDATE public.llm_usage SET model = 'hacked' WHERE id = '{ids['usage_a_null']}';",
            f"DELETE FROM public.llm_usage WHERE id = '{ids['usage_a_null']}';",
        ]
        for stmt in write_attempts:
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
            assert proc.returncode != 0, f"Authenticated write unexpectedly succeeded: {stmt}"
            assert "permission denied" in proc.stderr.lower(), f"Expected permission denied, got: {proc.stderr}"

        # --- Direct user_api_keys access denied for authenticated & anon ---
        for role in ("authenticated", "anon"):
            for stmt in (
                "SELECT * FROM public.user_api_keys;",
                f"INSERT INTO public.user_api_keys (user_id, groq_api_key_encrypted) VALUES ('{ids['user_a']}', decode('00', 'hex'));",
                f"UPDATE public.user_api_keys SET groq_model = 'x' WHERE user_id = '{ids['user_a']}';",
                f"DELETE FROM public.user_api_keys WHERE user_id = '{ids['user_a']}';",
            ):
                proc = pg_cluster.run_script(
                    f"""
                    BEGIN;
                    SET LOCAL ROLE {role};
                    SELECT set_config('request.jwt.claim.sub', '{ids["user_a"]}', true);
                    {stmt}
                    COMMIT;
                    """,
                    dbname=dbname,
                    check=False,
                )
                assert proc.returncode != 0, f"{role} unexpectedly accessed user_api_keys: {stmt}"
                assert "permission denied" in proc.stderr.lower()

        # --- anon cannot SELECT any of the 6 metadata tables either ---
        for tbl in expected_counts:
            proc = pg_cluster.run_script(
                f"BEGIN; SET LOCAL ROLE anon; SELECT count(*) FROM public.{tbl}; COMMIT;",
                dbname=dbname,
                check=False,
            )
            assert proc.returncode != 0
            assert "permission denied" in proc.stderr.lower()

        # --- service_role retains full backend CRUD on all 7 tables ---
        svc_proc = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            UPDATE public.user_api_keys SET groq_model = 'updated-model' WHERE user_id = '{ids["user_a"]}';
            UPDATE public.relationships SET confidence = 0.990, detection_method = 'value_overlap' WHERE id = '{ids["rel_a"]}';
            INSERT INTO public.llm_usage (workspace_id, user_id, provider, model, purpose, input_tokens, output_tokens)
                VALUES ('{ids["ws_a"]}', '{ids["user_a"]}', 'groq', 'updated-model', 'query_planning', 12, 8);
            SELECT count(*) FROM public.user_api_keys;
            COMMIT;
            """,
            dbname=dbname,
        )
        assert svc_proc.stdout.strip().splitlines()[-1] == "2"

    def test_composite_fks_reject_cross_workspace_refs_and_preserve_cascade_and_set_null(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = pg_cluster.create_supabase_like_db()
        ids = _seed_two_workspace_dataset(pg_cluster, dbname)
        pg_cluster.run_file(SH4_SH5_MIGRATION_PATH, dbname=dbname)

        # 1. Cross-workspace catalog_columns INSERT rejected by composite FK (even as service_role)
        proc_col_ins = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            INSERT INTO public.catalog_columns (workspace_id, table_id, name, data_type)
            VALUES ('{ids["ws_a"]}', '{ids["tbl_b1"]}', 'stolen_col', 'text');
            COMMIT;
            """,
            dbname=dbname,
            check=False,
        )
        assert proc_col_ins.returncode != 0
        assert "catalog_columns_workspace_table_fkey" in proc_col_ins.stderr

        # 2. Cross-workspace catalog_columns UPDATE rejected
        proc_col_upd = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            UPDATE public.catalog_columns SET table_id = '{ids["tbl_b1"]}' WHERE id = '{ids["col_a1"]}';
            COMMIT;
            """,
            dbname=dbname,
            check=False,
        )
        assert proc_col_upd.returncode != 0
        assert "catalog_columns_workspace_table_fkey" in proc_col_upd.stderr

        # 3. Cross-workspace llm_usage INSERT rejected by composite FK
        proc_usage_ins = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            INSERT INTO public.llm_usage (request_id, workspace_id, user_id, provider, model, purpose)
            VALUES ('{ids["qh_b"]}', '{ids["ws_a"]}', '{ids["user_a"]}', 'groq', 'm', 'query_planning');
            COMMIT;
            """,
            dbname=dbname,
            check=False,
        )
        assert proc_usage_ins.returncode != 0
        assert "llm_usage_workspace_request_fkey" in proc_usage_ins.stderr

        # 4. Cross-workspace llm_usage UPDATE rejected
        proc_usage_upd = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            UPDATE public.llm_usage SET request_id = '{ids["qh_b"]}' WHERE id = '{ids["usage_a_null"]}';
            COMMIT;
            """,
            dbname=dbname,
            check=False,
        )
        assert proc_usage_upd.returncode != 0
        assert "llm_usage_workspace_request_fkey" in proc_usage_upd.stderr

        # 5. Deleting query_history row sets ONLY llm_usage.request_id to NULL (preserves row & workspace_id!)
        res_set_null = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            DELETE FROM public.query_history WHERE request_id = '{ids["qh_a"]}';
            SELECT (request_id IS NULL)::text || '|' || workspace_id::text
            FROM public.llm_usage WHERE id = '{ids["usage_a_linked"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        assert res_set_null.stdout.strip().splitlines()[-1] == f"true|{ids['ws_a']}"

        # 6. Deleting catalog_tables row cascades to its catalog_columns without touching sibling table
        res_cascade_tbl = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            DELETE FROM public.catalog_tables WHERE id = '{ids["tbl_a1"]}';
            SELECT count(*) FROM public.catalog_columns WHERE id = '{ids["col_a1"]}';
            SELECT count(*) FROM public.catalog_columns WHERE id = '{ids["col_a2"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        out_lines = [ln.strip() for ln in res_cascade_tbl.stdout.splitlines() if ln.strip()]
        assert out_lines[-2:] == ["0", "1"]

        # 7. Deleting workspace cascades cleanly across query_history, llm_usage, files, catalog_tables, catalog_columns
        res_cascade_ws = pg_cluster.run_script(
            f"""
            BEGIN;
            SET LOCAL ROLE service_role;
            DELETE FROM public.workspaces WHERE id = '{ids["ws_b"]}';
            SELECT count(*) FROM public.llm_usage WHERE workspace_id = '{ids["ws_b"]}';
            SELECT count(*) FROM public.catalog_columns WHERE workspace_id = '{ids["ws_b"]}';
            SELECT count(*) FROM public.llm_usage WHERE workspace_id = '{ids["ws_a"]}';
            COMMIT;
            """,
            dbname=dbname,
        )
        ws_lines = [ln.strip() for ln in res_cascade_ws.stdout.splitlines() if ln.strip()]
        assert ws_lines[-3:] == ["0", "0", "2"]

    def test_inconsistent_catalog_columns_rolls_back_transaction_without_mutating_data(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = pg_cluster.create_supabase_like_db()
        ids = _seed_two_workspace_dataset(pg_cluster, dbname)

        # Insert cross-workspace catalog_columns row possible BEFORE SH-5
        bad_col_id = str(uuid4())
        pg_cluster.run_sql(
            f"""
            INSERT INTO public.catalog_columns (id, workspace_id, table_id, name, data_type)
            VALUES ('{bad_col_id}', '{ids["ws_a"]}', '{ids["tbl_b1"]}', 'inconsistent_col', 'text');
            """,
            dbname=dbname,
        )

        # Migration #6 must FAIL safely and roll back the entire transaction
        proc = pg_cluster.run_file(SH4_SH5_MIGRATION_PATH, dbname=dbname, check=False)
        assert proc.returncode != 0
        assert "catalog_columns_workspace_table_fkey" in proc.stderr

        # Verify inconsistent row was NOT silently deleted/modified AND SH-4/SH-5 rolled back cleanly
        verify = pg_cluster.run_script(
            f"""
            SELECT count(*) FROM public.catalog_columns WHERE id = '{bad_col_id}';
            SELECT count(*) FROM pg_constraint WHERE conname = 'catalog_columns_workspace_table_fkey';
            SELECT has_table_privilege('authenticated', 'public.user_api_keys', 'SELECT')::text;
            """,
            dbname=dbname,
        )
        lines = [ln.strip() for ln in verify.stdout.splitlines() if ln.strip()]
        assert lines == ["1", "0", "true"]

    def test_inconsistent_llm_usage_rolls_back_transaction_without_mutating_data(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = pg_cluster.create_supabase_like_db()
        ids = _seed_two_workspace_dataset(pg_cluster, dbname)

        bad_usage_id = str(uuid4())
        pg_cluster.run_sql(
            f"""
            INSERT INTO public.llm_usage (id, request_id, workspace_id, user_id, provider, model, purpose)
            VALUES ('{bad_usage_id}', '{ids["qh_b"]}', '{ids["ws_a"]}', '{ids["user_a"]}', 'groq', 'm', 'query_planning');
            """,
            dbname=dbname,
        )

        proc = pg_cluster.run_file(SH4_SH5_MIGRATION_PATH, dbname=dbname, check=False)
        assert proc.returncode != 0
        assert "llm_usage_workspace_request_fkey" in proc.stderr

        verify = pg_cluster.run_script(
            f"""
            SELECT count(*) FROM public.llm_usage WHERE id = '{bad_usage_id}';
            SELECT count(*) FROM pg_constraint WHERE conname = 'llm_usage_workspace_request_fkey';
            SELECT count(*) FROM pg_constraint WHERE conname = 'catalog_columns_workspace_table_fkey';
            """,
            dbname=dbname,
        )
        lines = [ln.strip() for ln in verify.stdout.splitlines() if ln.strip()]
        assert lines == ["1", "0", "0"]

    def test_inherited_role_write_privilege_is_detected_and_fails_verification(
        self, pg_cluster: LocalPostgresCluster
    ):
        dbname = pg_cluster.create_supabase_like_db()
        _seed_two_workspace_dataset(pg_cluster, dbname)

        # Grant INSERT to a parent role and make authenticated inherit from it
        parent_role = f"leaky_parent_{uuid4().hex[:8]}"
        pg_cluster.run_script(
            f"""
            CREATE ROLE {parent_role} NOLOGIN;
            GRANT INSERT ON TABLE public.files TO {parent_role};
            ALTER ROLE authenticated INHERIT;
            GRANT {parent_role} TO authenticated;
            """,
            dbname=dbname,
        )
        try:
            proc = pg_cluster.run_file(SH4_SH5_MIGRATION_PATH, dbname=dbname, check=False)
            assert proc.returncode != 0
            assert "unexpectedly retains effective insert privilege" in proc.stderr.lower()
        finally:
            pg_cluster.run_script(
                f"""
                REVOKE {parent_role} FROM authenticated;
                ALTER ROLE authenticated NOINHERIT;
                REVOKE ALL ON TABLE public.files FROM {parent_role};
                DROP ROLE {parent_role};
                """,
                dbname=dbname,
            )


# =========================================================================
# 3. Backend SH-4 & SH-5 Unit Tests
# =========================================================================

class TestBackendSH4AndSH5:

    def test_persist_relationships_rejects_forged_workspace_or_caller_allowlist_before_service_client(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t_b1, t_b2 = str(uuid4()), str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t_b1, "workspace_id": ws_b, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t_b2, "workspace_id": ws_b, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])
        cand = RelationshipCandidate(
            workspace_id=ws_b,
            source_table_id=t_b1,
            source_column="customer_id",
            target_table_id=t_b2,
            target_column="customer_id",
            confidence=0.95,
        )

        # Caller is authenticated ONLY for ws_a, even if caller passes forged authorized_table_ids for ws_b!
        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()) as spy_svc,
        ):
            with pytest.raises(RelationshipDetectionError, match="unauthorized table"):
                persist_relationships(
                    ws_b,
                    [cand],
                    jwt="jwt-for-a-only",
                    authorized_table_ids=frozenset({t_b1, t_b2}),
                )
            spy_svc.assert_not_called()

        assert store.tables["relationships"] == []

    def test_persist_relationships_unchanged_rerun_never_invokes_service_client(self):
        ws_id = str(uuid4())
        t1, t2 = str(uuid4()), str(uuid4())
        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])
        store.tables["relationships"].append({
            "id": "rel-existing",
            "workspace_id": ws_id,
            "source_table_id": t1,
            "source_column": "customer_id",
            "target_table_id": t2,
            "target_column": "customer_id",
            "confidence": 0.95,
            "detection_method": "name_similarity",
            "confirmed": False,
        })
        cand = RelationshipCandidate(
            workspace_id=ws_id,
            source_table_id=t1,
            source_column="customer_id",
            target_table_id=t2,
            target_column="customer_id",
            confidence=0.95,
        )

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()) as spy_svc,
        ):
            summary = persist_relationships(ws_id, [cand], jwt="jwt-ws")

        assert summary.inserted == 0
        assert summary.updated == 0
        assert summary.skipped_unchanged == 1
        spy_svc.assert_not_called()

    def test_get_table_with_columns_filters_catalog_columns_by_workspace_id(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        tbl_id = str(uuid4())

        mock_client = MagicMock()
        tables_qb = MagicMock()
        cols_qb = MagicMock()

        tables_qb.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
            {"id": tbl_id, "workspace_id": ws_a, "file_id": str(uuid4()), "name": "orders"}
        ]
        # Return both a same-workspace column and a simulated foreign column row to verify defense-in-depth filter
        cols_qb.select.return_value.eq.return_value.eq.return_value.order.return_value.execute.return_value.data = [
            {"id": str(uuid4()), "workspace_id": ws_a, "table_id": tbl_id, "name": "order_id", "data_type": "text"},
            {"id": str(uuid4()), "workspace_id": ws_b, "table_id": tbl_id, "name": "leaked_col", "data_type": "text"},
        ]

        def _table_dispatch(name: str):
            return tables_qb if name == "catalog_tables" else cols_qb

        mock_client.table.side_effect = _table_dispatch

        with patch("app.core.supabase_client.rls_client", return_value=mock_client):
            result = get_table_with_columns(ws_a, tbl_id, jwt="jwt-a")

        assert result is not None
        assert [c["name"] for c in result["columns"]] == ["order_id"]
        # Verify explicit .eq("table_id", ...) AND .eq("workspace_id", ...) were issued
        first_eq = cols_qb.select.return_value.eq
        second_eq = first_eq.return_value.eq
        first_eq.assert_called_once_with("table_id", tbl_id)
        second_eq.assert_called_once_with("workspace_id", ws_a)


# =========================================================================
# 4. Backend SH-6 Storage Integrity Tests
# =========================================================================

class TestSH6StorageIntegrity:

    @pytest.mark.parametrize(
        "filename,expected_mime",
        [
            ("sales.csv", "text/csv"),
            ("REPORT.CSV", "text/csv"),
            ("workbook.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ("MultiSheet.XLSX", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ],
    )
    def test_upload_file_uses_canonical_mime_and_disables_upsert(self, filename: str, expected_mime: str):
        ws_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/{filename}"

        assert get_canonical_mime_type(filename) == expected_mime
        assert EXTENSION_MIME_TYPES[".csv"] == "text/csv"
        assert EXTENSION_MIME_TYPES[".xlsx"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        with patch("app.ingestion.storage.service_client") as mock_svc:
            path = upload_file(ws_id, _SAMPLE_CSV_HASH, filename, _SAMPLE_CSV)

        assert path == expected_path
        mock_svc.return_value.storage.from_.return_value.upload.assert_called_once_with(
            path=expected_path,
            file=_SAMPLE_CSV,
            file_options={"content-type": expected_mime, "upsert": "false"},
        )

    @pytest.mark.parametrize(
        "storage_err",
        [
            StorageApiError("The resource already exists", "Duplicate", 409),
            StorageApiError("The resource already exists", "ResourceAlreadyExists", 409),
            StorageApiError("The resource already exists", "Duplicate", 400),
        ],
    )
    def test_upload_file_maps_collision_to_storage_object_exists_error(self, storage_err: Exception):
        ws_id = str(uuid4())
        with patch("app.ingestion.storage.service_client") as mock_svc:
            mock_svc.return_value.storage.from_.return_value.upload.side_effect = storage_err
            with pytest.raises(StorageObjectExistsError):
                upload_file(ws_id, _SAMPLE_CSV_HASH, "sales.csv", _SAMPLE_CSV)

    def test_upload_file_does_not_misclassify_network_or_500_error_as_collision(self):
        ws_id = str(uuid4())
        with patch("app.ingestion.storage.service_client") as mock_svc:
            mock_svc.return_value.storage.from_.return_value.upload.side_effect = StorageApiError(
                "Internal server error", "InternalError", 500
            )
            with pytest.raises(StorageApiError):
                upload_file(ws_id, _SAMPLE_CSV_HASH, "sales.csv", _SAMPLE_CSV)

    def test_delete_storage_object_enforces_sh1_path_validation_before_service_client(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        with patch("app.ingestion.storage.service_client") as mock_svc:
            with pytest.raises(StoragePathValidationError):
                delete_storage_object(
                    workspace_id=ws_a,
                    content_hash=_SAMPLE_CSV_HASH,
                    filename="sales.csv",
                    storage_path=f"{ws_b}/{_SAMPLE_CSV_HASH}/sales.csv",
                )
            mock_svc.assert_not_called()

    def _make_files_client(self, user_id: str | None = None) -> TestClient:
        app = FastAPI()
        app.include_router(files_router)
        uid = user_id or str(uuid4())
        app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=uid, jwt="jwt-test")
        return TestClient(app, raise_server_exceptions=False)

    def _mock_ws_member_rls(self, ws_id: str) -> MagicMock:
        mock_rls = MagicMock()
        mock_rls.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": ws_id}
        ]
        return mock_rls

    def test_storage_collision_returns_409_and_never_deletes_preexisting_object(self):
        ws_id = str(uuid4())
        mock_svc = MagicMock()
        mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []

        with (
            patch("app.api.files.rls_client", return_value=self._mock_ws_member_rls(ws_id)),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.api.files.upload_file", side_effect=StorageObjectExistsError("already exists")),
            patch("app.api.files.delete_storage_object") as spy_delete,
        ):
            resp = self._make_files_client().post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("sales.csv", _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 409
        spy_delete.assert_not_called()

    def test_definitive_db_insert_failure_cleans_up_newly_created_unreferenced_object(self):
        ws_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv"

        mock_svc = MagicMock()
        # Both duplicate check and post-failure ref_check return [] (unreferenced)
        mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        mock_svc.table.return_value.insert.return_value.execute.side_effect = APIError(
            {"code": "23503", "message": "foreign key violation"}
        )

        with (
            patch("app.api.files.rls_client", return_value=self._mock_ws_member_rls(ws_id)),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.api.files.upload_file", return_value=expected_path),
            patch("app.api.files.delete_storage_object") as spy_delete,
        ):
            resp = self._make_files_client().post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("sales.csv", _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 500
        spy_delete.assert_called_once_with(
            workspace_id=ws_id,
            content_hash=_SAMPLE_CSV_HASH,
            filename="sales.csv",
            storage_path=expected_path,
        )

    def test_concurrent_unique_violation_cleans_up_unreferenced_object_and_returns_409(self):
        ws_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/renamed_copy.csv"

        mock_svc = MagicMock()
        mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        mock_svc.table.return_value.insert.return_value.execute.side_effect = APIError(
            {"code": "23505", "message": "duplicate key value violates unique constraint"}
        )

        with (
            patch("app.api.files.rls_client", return_value=self._mock_ws_member_rls(ws_id)),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.api.files.upload_file", return_value=expected_path),
            patch("app.api.files.delete_storage_object") as spy_delete,
        ):
            resp = self._make_files_client().post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("renamed_copy.csv", _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 409
        spy_delete.assert_called_once()

    def test_definitive_db_failure_never_deletes_object_if_referenced_by_existing_files_row(self):
        ws_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv"

        mock_svc = MagicMock()
        select_exec = mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute
        # 1st call: initial dup_check -> []
        # 2nd call: post-failure ref_check -> existing row references storage_path!
        select_exec.side_effect = [
            MagicMock(data=[]),
            MagicMock(data=[{"id": str(uuid4())}]),
        ]
        mock_svc.table.return_value.insert.return_value.execute.side_effect = APIError(
            {"code": "23505", "message": "duplicate key"}
        )

        with (
            patch("app.api.files.rls_client", return_value=self._mock_ws_member_rls(ws_id)),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.api.files.upload_file", return_value=expected_path),
            patch("app.api.files.delete_storage_object") as spy_delete,
        ):
            resp = self._make_files_client().post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("sales.csv", _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 409
        spy_delete.assert_not_called()

    @pytest.mark.parametrize(
        "ambiguous_err",
        [
            httpx.ReadTimeout("timed out waiting for response"),
            ConnectionError("connection reset by peer"),
            APIError({"code": "PGRST002", "message": "schema cache unavailable"}),
            APIError({"message": "502 bad gateway without SQLSTATE"}),
        ],
    )
    def test_ambiguous_db_insert_failure_preserves_storage_object(self, ambiguous_err: Exception):
        ws_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv"

        mock_svc = MagicMock()
        mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        mock_svc.table.return_value.insert.return_value.execute.side_effect = ambiguous_err

        with (
            patch("app.api.files.rls_client", return_value=self._mock_ws_member_rls(ws_id)),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.api.files.upload_file", return_value=expected_path),
            patch("app.api.files.delete_storage_object") as spy_delete,
        ):
            resp = self._make_files_client().post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("sales.csv", _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 500
        spy_delete.assert_not_called()

    def test_ambiguous_ref_check_failure_preserves_storage_object(self):
        ws_id = str(uuid4())
        expected_path = f"{ws_id}/{_SAMPLE_CSV_HASH}/sales.csv"

        mock_svc = MagicMock()
        select_exec = mock_svc.table.return_value.select.return_value.eq.return_value.eq.return_value.execute
        select_exec.side_effect = [
            MagicMock(data=[]),
            httpx.ReadTimeout("timeout during verification query"),
        ]
        mock_svc.table.return_value.insert.return_value.execute.side_effect = APIError(
            {"code": "23514", "message": "check constraint failed"}
        )

        with (
            patch("app.api.files.rls_client", return_value=self._mock_ws_member_rls(ws_id)),
            patch("app.api.files.service_client", return_value=mock_svc),
            patch("app.api.files.upload_file", return_value=expected_path),
            patch("app.api.files.delete_storage_object") as spy_delete,
        ):
            resp = self._make_files_client().post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("sales.csv", _SAMPLE_CSV, "text/csv")},
            )

        assert resp.status_code == 500
        spy_delete.assert_not_called()


# =========================================================================
# 5. Backend P1-2 Usage Logging Tests
# =========================================================================

class TestP12WorkspaceScopedUsageLogging:

    def _mock_completion(self, content: str):
        usage = MagicMock(prompt_tokens=42, completion_tokens=18)
        msg = MagicMock(content=content)
        choice = MagicMock(message=msg)
        return MagicMock(choices=[choice], usage=usage)

    def test_groq_adapter_logs_workspace_id_when_provided(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        mock_svc = MagicMock()

        with (
            patch("app.llm.adapters.groq_adapter.fetch_key_for_llm", return_value=("gsk_test", None)),
            patch("app.llm.adapters.groq_adapter.OpenAI") as mock_openai,
            patch("app.core.supabase_client.service_client", return_value=mock_svc),
        ):
            mock_openai.return_value.chat.completions.create.return_value = self._mock_completion('{"ok": true}')
            adapter = GroqAdapter()
            out = adapter.generate(
                user_id=user_id,
                purpose="query_planning",
                messages=[{"role": "user", "content": "hi"}],
                workspace_id=ws_id,
            )

        assert out == {"text": '{"ok": true}'}
        mock_svc.table.assert_called_once_with("llm_usage")
        inserted = mock_svc.table.return_value.insert.call_args.args[0]
        assert inserted["workspace_id"] == ws_id
        assert inserted["user_id"] == user_id
        assert inserted["provider"] == "groq"
        assert inserted["purpose"] == "query_planning"
        assert inserted["input_tokens"] == 42
        assert inserted["output_tokens"] == 18

    def test_groq_adapter_skips_db_insert_when_workspace_id_omitted(self):
        user_id = str(uuid4())
        mock_svc = MagicMock()

        with (
            patch("app.llm.adapters.groq_adapter.fetch_key_for_llm", return_value=("gsk_test", None)),
            patch("app.llm.adapters.groq_adapter.OpenAI") as mock_openai,
            patch("app.core.supabase_client.service_client", return_value=mock_svc),
        ):
            mock_openai.return_value.chat.completions.create.return_value = self._mock_completion("hello")
            adapter = GroqAdapter()
            out = adapter.generate(
                user_id=user_id,
                purpose="query_planning",
                messages=[{"role": "user", "content": "hi"}],
            )

        assert out == {"text": "hello"}
        mock_svc.table.assert_not_called()

    def test_planner_and_repair_forward_workspace_id_with_zero_extra_llm_calls(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        good_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "amount", "aggregation": "SUM", "alias": "total"}],
            "confidence": 0.9,
        }

        with patch("app.llm.planner.GroqAdapter") as mock_plan_adapter:
            mock_plan_adapter.return_value.generate.return_value = good_ir
            res = plan_query(
                user_id=user_id,
                question="total amount",
                table_name="sales",
                columns_description="region (text), amount (integer)",
                workspace_id=ws_id,
            )
        assert res == good_ir
        mock_plan_adapter.return_value.generate.assert_called_once()
        assert mock_plan_adapter.return_value.generate.call_args.kwargs["workspace_id"] == ws_id

        with patch("app.llm.repair.GroqAdapter") as mock_repair_adapter:
            mock_repair_adapter.return_value.generate.return_value = good_ir
            repaired = attempt_repair(
                user_id=user_id,
                original_ir=good_ir,
                original_sql='SELECT SUM("wrong") FROM "data"',
                error_message='Binder Error: column "wrong" not found',
                columns_description="region (text), amount (integer)",
                file_bytes=_SAMPLE_CSV,
                workspace_id=ws_id,
            )
        assert repaired["repaired"] is True
        mock_repair_adapter.return_value.generate.assert_called_once()
        assert mock_repair_adapter.return_value.generate.call_args.kwargs["workspace_id"] == ws_id

    def test_query_endpoint_passes_authorized_workspace_id_to_planner(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())

        table_row = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "sales",
            "source_sheet": None,
            "columns": [
                {"id": str(uuid4()), "workspace_id": ws_id, "table_id": table_id, "name": "region", "data_type": "text"},
                {"id": str(uuid4()), "workspace_id": ws_id, "table_id": table_id, "name": "amount", "data_type": "integer"},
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

        mock_rls = MagicMock()
        mock_rls.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data = file_row

        good_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "sales",
            "operation": "aggregation",
            "metrics": [{"column": "amount", "aggregation": "SUM", "alias": "total"}],
            "confidence": 0.95,
        }

        app = FastAPI()
        app.include_router(query_router)
        app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=user_id, jwt="jwt-ws")
        client = TestClient(app)

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.api.query.get_workspace_tables_with_columns", return_value=[table_row]),
            patch("app.api.query.get_workspace_relationships", return_value=[]),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query", return_value=good_ir) as spy_plan,
            patch("app.api.query.fetch_file", return_value=_SAMPLE_CSV),
        ):
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "total amount", "table_id": table_id},
            )

        assert resp.status_code == 200
        assert resp.json()["rows"] == [[350]]
        spy_plan.assert_called_once()
        assert spy_plan.call_args.kwargs["workspace_id"] == ws_id
