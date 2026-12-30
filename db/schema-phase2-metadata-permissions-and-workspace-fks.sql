-- Phase 2 security-hardening corrective migration (SH-4 + SH-5) —
--   1. SH-4: Lock down direct authenticated/anon table privileges and RLS
--      policies on backend-managed metadata tables (SELECT-only for
--      authenticated workspace members) and deny direct authenticated/anon
--      access to public.user_api_keys while preserving service_role access.
--   2. SH-5: Enforce workspace-scoped composite foreign keys on
--      public.catalog_columns -> public.catalog_tables and
--      public.llm_usage -> public.query_history (preserving ON DELETE CASCADE
--      and column-scoped ON DELETE SET NULL (request_id) semantics).
--
-- Required PostgreSQL version: PostgreSQL 15+
--   (Uses column-list `ON DELETE SET NULL (request_id)` introduced in PG 15
--   so deleting a query_history row clears only llm_usage.request_id while
--   preserving llm_usage.workspace_id NOT NULL.)
--
-- Apply order for fresh database deployments:
--   1. db/schema-lean.sql
--   2. db/schema-phase2-delta.sql
--   3. db/schema-phase2-catalog-tables-source-sheet.sql
--   4. db/schema-phase2-relationships-workspace-fk.sql
--   5. db/schema-phase2-catalog-tables-file-workspace-fk.sql
--   6. db/schema-phase2-metadata-permissions-and-workspace-fks.sql  (this file)
--
-- Defensive verification, idempotency & rollback guarantees:
--   - Runs atomically inside a single BEGIN ... COMMIT transaction. Any
--     inconsistent existing data, PostgreSQL version mismatch, missing role,
--     unexpected constraint definition, or leftover write/direct privilege
--     raises an exception and rolls back the entire transaction cleanly.
--   - Never silently deletes or modifies inconsistent existing rows.
--   - Verifies existing constraints in pg_constraint by full definition
--     (schema/table, type, ordered local and referenced columns, delete/update/
--     match actions, confdelsetcols, validated status, non-deferrability)
--     before dropping legacy single-column foreign keys.
--   - Verifies effective privileges (including inherited privileges via PUBLIC
--     or role memberships and column-level privileges) using
--     has_table_privilege() and has_column_privilege(), as well as pg_policy
--     definitions and RLS enablement.
--   - Does not introduce any new SECURITY DEFINER functions and preserves all
--     five historical migration files unchanged.

BEGIN;

DO $$
DECLARE
    v_server_ver     integer;
    v_col_type       text;
    v_col_notnull    boolean;
    v_bad_count      bigint;
    v_contype        text;
    v_validated      boolean;
    v_deferrable     boolean;
    v_deferred       boolean;
    v_deltype        text;
    v_updtype        text;
    v_matchtype      text;
    v_indisvalid     boolean;
    v_local_cols     text[];
    v_ref_schema     text;
    v_ref_table      text;
    v_ref_cols       text[];
    v_del_set_cols   text[];
    v_def            text;
    v_rls_enabled    boolean;
    v_auth_oid       oid;
    v_anon_oid       oid;
    v_pol_count      integer;
    v_pol_cmd        text;
    v_pol_perm       boolean;
    v_pol_roles      oid[];
    v_pol_qual       text;
    v_pol_check      text;
    v_rec            record;
    v_tbl            text;
    v_priv           text;
    v_col_name       text;
    v_metadata_tables constant text[] := ARRAY[
        'files',
        'catalog_tables',
        'catalog_columns',
        'relationships',
        'query_history',
        'llm_usage'
    ];
    v_all_protected_tables constant text[] := ARRAY[
        'files',
        'catalog_tables',
        'catalog_columns',
        'relationships',
        'query_history',
        'llm_usage',
        'user_api_keys'
    ];
BEGIN
    -- =========================================================================
    -- 0. Environment, role, relation, and column pre-flight verification
    -- =========================================================================
    v_server_ver := current_setting('server_version_num')::integer;
    IF v_server_ver < 150000 THEN
        RAISE EXCEPTION
            'PostgreSQL 15+ is required for column-scoped ON DELETE SET NULL (request_id) (detected server_version_num=%).',
            v_server_ver;
    END IF;

    FOR v_rec IN
        SELECT unnest(ARRAY['anon', 'authenticated', 'service_role']::text[]) AS role_name
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_rec.role_name) THEN
            RAISE EXCEPTION
                'Expected Supabase database role "%" does not exist.',
                v_rec.role_name;
        END IF;
    END LOOP;

    SELECT oid INTO v_anon_oid FROM pg_roles WHERE rolname = 'anon';
    SELECT oid INTO v_auth_oid FROM pg_roles WHERE rolname = 'authenticated';

    IF NOT EXISTS (
        SELECT 1
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname = 'is_workspace_member'
          AND pg_get_function_identity_arguments(p.oid) = 'target_workspace_id uuid'
    ) THEN
        RAISE EXCEPTION
            'Expected function public.is_workspace_member(uuid) was not found.';
    END IF;

    FOREACH v_tbl IN ARRAY v_all_protected_tables
    LOOP
        IF NOT EXISTS (
            SELECT 1
            FROM pg_class t
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'public'
              AND t.relname = v_tbl
              AND t.relkind = 'r'
        ) THEN
            RAISE EXCEPTION 'Expected base table public.% does not exist.', v_tbl;
        END IF;
    END LOOP;

    FOR v_rec IN
        SELECT *
        FROM (
            VALUES
                ('catalog_tables'::text,  'workspace_id'::text, true),
                ('catalog_tables'::text,  'id'::text,           true),
                ('catalog_columns'::text, 'workspace_id'::text, true),
                ('catalog_columns'::text, 'table_id'::text,     true),
                ('query_history'::text,   'workspace_id'::text, true),
                ('query_history'::text,   'request_id'::text,   true),
                ('llm_usage'::text,       'workspace_id'::text, true),
                ('llm_usage'::text,       'request_id'::text,   false)
        ) AS expected(rel_name, col_name, expected_notnull)
    LOOP
        SELECT
            format_type(a.atttypid, a.atttypmod),
            a.attnotnull
        INTO v_col_type, v_col_notnull
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = v_rec.rel_name
          AND a.attname = v_rec.col_name
          AND a.attnum > 0
          AND NOT a.attisdropped;

        IF NOT FOUND THEN
            RAISE EXCEPTION
                'Expected column public.%.% was not found.',
                v_rec.rel_name, v_rec.col_name;
        END IF;

        IF v_col_type IS DISTINCT FROM 'uuid'
           OR v_col_notnull IS DISTINCT FROM v_rec.expected_notnull
        THEN
            RAISE EXCEPTION
                'Column public.%.% has unexpected definition (type=%, notnull=%). Expected uuid with notnull=%.',
                v_rec.rel_name, v_rec.col_name, v_col_type, v_col_notnull, v_rec.expected_notnull;
        END IF;
    END LOOP;

    -- =========================================================================
    -- 1. SH-5 Data Integrity Pre-checks (fail safely; never mutate/delete data)
    -- =========================================================================
    SELECT count(*)
    INTO v_bad_count
    FROM public.catalog_columns cc
    LEFT JOIN public.catalog_tables ct
      ON ct.id = cc.table_id
     AND ct.workspace_id = cc.workspace_id
    WHERE ct.id IS NULL;

    IF v_bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce catalog_columns_workspace_table_fkey: found % row(s) in public.catalog_columns whose (workspace_id, table_id) does not match public.catalog_tables (workspace_id, id). Inspect and remediate inconsistent records before retrying.',
            v_bad_count;
    END IF;

    SELECT count(*)
    INTO v_bad_count
    FROM public.llm_usage lu
    LEFT JOIN public.query_history qh
      ON qh.request_id = lu.request_id
     AND qh.workspace_id = lu.workspace_id
    WHERE lu.request_id IS NOT NULL
      AND qh.request_id IS NULL;

    IF v_bad_count > 0 THEN
        RAISE EXCEPTION
            'Cannot enforce llm_usage_workspace_request_fkey: found % row(s) in public.llm_usage with non-NULL request_id whose (workspace_id, request_id) does not match public.query_history (workspace_id, request_id). Inspect and remediate inconsistent records before retrying.',
            v_bad_count;
    END IF;

    -- =========================================================================
    -- 2. SH-5 Composite Workspace-Scoped Foreign Keys
    -- =========================================================================

    -- 2a. Verify prerequisite UNIQUE (workspace_id, id) on public.catalog_tables
    --     (created by db/schema-phase2-relationships-workspace-fk.sql).
    SELECT
        c.contype::text,
        c.convalidated,
        c.condeferrable,
        c.condeferred,
        i.indisvalid,
        (
            SELECT array_agg(a.attname::text ORDER BY k.ord)
            FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid
             AND a.attnum = k.attnum
        ),
        pg_get_constraintdef(c.oid)
    INTO
        v_contype,
        v_validated,
        v_deferrable,
        v_deferred,
        v_indisvalid,
        v_local_cols,
        v_def
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_index i ON i.indexrelid = c.conindid
    WHERE n.nspname = 'public'
      AND t.relname = 'catalog_tables'
      AND c.conname = 'catalog_tables_workspace_id_id_key';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Prerequisite constraint public.catalog_tables.catalog_tables_workspace_id_id_key was not found. Apply db/schema-phase2-relationships-workspace-fk.sql first.';
    END IF;

    IF v_contype IS DISTINCT FROM 'u'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deferrable IS DISTINCT FROM FALSE
       OR v_deferred IS DISTINCT FROM FALSE
       OR v_indisvalid IS DISTINCT FROM TRUE
    THEN
        RAISE EXCEPTION
            'Constraint public.catalog_tables.catalog_tables_workspace_id_id_key has an unexpected definition or state (contype=%, local_cols=%, validated=%, deferrable=%, deferred=%, index_valid=%, def=%).',
            v_contype, v_local_cols, v_validated, v_deferrable, v_deferred, v_indisvalid, v_def;
    END IF;

    -- 2b. Ensure and verify catalog_columns_workspace_table_fkey:
    --     FOREIGN KEY (workspace_id, table_id)
    --     REFERENCES public.catalog_tables (workspace_id, id)
    --     ON DELETE CASCADE ON UPDATE NO ACTION
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_columns'
          AND c.conname = 'catalog_columns_workspace_table_fkey'
    ) THEN
        ALTER TABLE public.catalog_columns
            ADD CONSTRAINT catalog_columns_workspace_table_fkey
            FOREIGN KEY (workspace_id, table_id)
            REFERENCES public.catalog_tables (workspace_id, id)
            ON DELETE CASCADE
            ON UPDATE NO ACTION;
    END IF;

    SELECT
        c.contype::text,
        c.convalidated,
        c.condeferrable,
        c.condeferred,
        c.confdeltype::text,
        c.confupdtype::text,
        c.confmatchtype::text,
        (
            SELECT array_agg(a.attname::text ORDER BY k.ord)
            FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid
             AND a.attnum = k.attnum
        ),
        rn.nspname::text,
        rt.relname::text,
        (
            SELECT array_agg(ra.attname::text ORDER BY fk.ord)
            FROM unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord)
            JOIN pg_attribute ra
              ON ra.attrelid = c.confrelid
             AND ra.attnum = fk.attnum
        ),
        pg_get_constraintdef(c.oid)
    INTO
        v_contype,
        v_validated,
        v_deferrable,
        v_deferred,
        v_deltype,
        v_updtype,
        v_matchtype,
        v_local_cols,
        v_ref_schema,
        v_ref_table,
        v_ref_cols,
        v_def
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_class rt ON rt.oid = c.confrelid
    LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'catalog_columns'
      AND c.conname = 'catalog_columns_workspace_table_fkey';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.catalog_columns.catalog_columns_workspace_table_fkey was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'f'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'table_id']::text[]
       OR v_ref_schema IS DISTINCT FROM 'public'
       OR v_ref_table IS DISTINCT FROM 'catalog_tables'
       OR v_ref_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_deltype IS DISTINCT FROM 'c'
       OR v_updtype IS DISTINCT FROM 'a'
       OR v_matchtype IS DISTINCT FROM 's'
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deferrable IS DISTINCT FROM FALSE
       OR v_deferred IS DISTINCT FROM FALSE
    THEN
        RAISE EXCEPTION
            'Constraint public.catalog_columns.catalog_columns_workspace_table_fkey has an unexpected definition or state (contype=%, local_cols=%, ref=%.%(%), deltype=%, updtype=%, matchtype=%, validated=%, deferrable=%, deferred=%, def=%).',
            v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols,
            v_deltype, v_updtype, v_matchtype, v_validated, v_deferrable, v_deferred, v_def;
    END IF;

    -- 2c. Verify legacy catalog_columns_table_id_fkey definition before dropping
    IF EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_columns'
          AND c.conname = 'catalog_columns_table_id_fkey'
    ) THEN
        SELECT
            c.contype::text,
            c.confdeltype::text,
            (
                SELECT array_agg(a.attname::text ORDER BY k.ord)
                FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a
                  ON a.attrelid = c.conrelid
                 AND a.attnum = k.attnum
            ),
            rn.nspname::text,
            rt.relname::text,
            (
                SELECT array_agg(ra.attname::text ORDER BY fk.ord)
                FROM unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord)
                JOIN pg_attribute ra
                  ON ra.attrelid = c.confrelid
                 AND ra.attnum = fk.attnum
            ),
            pg_get_constraintdef(c.oid)
        INTO
            v_contype,
            v_deltype,
            v_local_cols,
            v_ref_schema,
            v_ref_table,
            v_ref_cols,
            v_def
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        LEFT JOIN pg_class rt ON rt.oid = c.confrelid
        LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_columns'
          AND c.conname = 'catalog_columns_table_id_fkey';

        IF v_contype IS DISTINCT FROM 'f'
           OR v_local_cols IS DISTINCT FROM ARRAY['table_id']::text[]
           OR v_ref_schema IS DISTINCT FROM 'public'
           OR v_ref_table IS DISTINCT FROM 'catalog_tables'
           OR v_ref_cols IS DISTINCT FROM ARRAY['id']::text[]
           OR v_deltype IS DISTINCT FROM 'c'
        THEN
            RAISE EXCEPTION
                'Refusing to drop public.catalog_columns.catalog_columns_table_id_fkey because its definition does not match the expected legacy FK (contype=%, local_cols=%, ref=%.%(%), deltype=%, def=%).',
                v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_deltype, v_def;
        END IF;

        ALTER TABLE public.catalog_columns
            DROP CONSTRAINT catalog_columns_table_id_fkey;
    END IF;

    -- 2d. Ensure and verify query_history_workspace_id_request_id_key:
    --     UNIQUE (workspace_id, request_id) on public.query_history
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND c.conname = 'query_history_workspace_id_request_id_key'
    ) THEN
        ALTER TABLE public.query_history
            ADD CONSTRAINT query_history_workspace_id_request_id_key
            UNIQUE (workspace_id, request_id);
    END IF;

    SELECT
        c.contype::text,
        c.convalidated,
        c.condeferrable,
        c.condeferred,
        i.indisvalid,
        (
            SELECT array_agg(a.attname::text ORDER BY k.ord)
            FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid
             AND a.attnum = k.attnum
        ),
        pg_get_constraintdef(c.oid)
    INTO
        v_contype,
        v_validated,
        v_deferrable,
        v_deferred,
        v_indisvalid,
        v_local_cols,
        v_def
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_index i ON i.indexrelid = c.conindid
    WHERE n.nspname = 'public'
      AND t.relname = 'query_history'
      AND c.conname = 'query_history_workspace_id_request_id_key';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.query_history.query_history_workspace_id_request_id_key was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'u'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'request_id']::text[]
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deferrable IS DISTINCT FROM FALSE
       OR v_deferred IS DISTINCT FROM FALSE
       OR v_indisvalid IS DISTINCT FROM TRUE
    THEN
        RAISE EXCEPTION
            'Constraint public.query_history.query_history_workspace_id_request_id_key has an unexpected definition or state (contype=%, local_cols=%, validated=%, deferrable=%, deferred=%, index_valid=%, def=%).',
            v_contype, v_local_cols, v_validated, v_deferrable, v_deferred, v_indisvalid, v_def;
    END IF;

    -- 2e. Ensure and verify llm_usage_workspace_request_fkey:
    --     FOREIGN KEY (workspace_id, request_id)
    --     REFERENCES public.query_history (workspace_id, request_id)
    --     ON DELETE SET NULL (request_id) ON UPDATE NO ACTION
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'llm_usage'
          AND c.conname = 'llm_usage_workspace_request_fkey'
    ) THEN
        ALTER TABLE public.llm_usage
            ADD CONSTRAINT llm_usage_workspace_request_fkey
            FOREIGN KEY (workspace_id, request_id)
            REFERENCES public.query_history (workspace_id, request_id)
            ON DELETE SET NULL (request_id)
            ON UPDATE NO ACTION;
    END IF;

    SELECT
        c.contype::text,
        c.convalidated,
        c.condeferrable,
        c.condeferred,
        c.confdeltype::text,
        c.confupdtype::text,
        c.confmatchtype::text,
        (
            SELECT array_agg(a.attname::text ORDER BY k.ord)
            FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid
             AND a.attnum = k.attnum
        ),
        rn.nspname::text,
        rt.relname::text,
        (
            SELECT array_agg(ra.attname::text ORDER BY fk.ord)
            FROM unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord)
            JOIN pg_attribute ra
              ON ra.attrelid = c.confrelid
             AND ra.attnum = fk.attnum
        ),
        (
            SELECT array_agg(da.attname::text ORDER BY dk.ord)
            FROM unnest(c.confdelsetcols) WITH ORDINALITY AS dk(attnum, ord)
            JOIN pg_attribute da
              ON da.attrelid = c.conrelid
             AND da.attnum = dk.attnum
        ),
        pg_get_constraintdef(c.oid)
    INTO
        v_contype,
        v_validated,
        v_deferrable,
        v_deferred,
        v_deltype,
        v_updtype,
        v_matchtype,
        v_local_cols,
        v_ref_schema,
        v_ref_table,
        v_ref_cols,
        v_del_set_cols,
        v_def
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_class rt ON rt.oid = c.confrelid
    LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'llm_usage'
      AND c.conname = 'llm_usage_workspace_request_fkey';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.llm_usage.llm_usage_workspace_request_fkey was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'f'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'request_id']::text[]
       OR v_ref_schema IS DISTINCT FROM 'public'
       OR v_ref_table IS DISTINCT FROM 'query_history'
       OR v_ref_cols IS DISTINCT FROM ARRAY['workspace_id', 'request_id']::text[]
       OR v_deltype IS DISTINCT FROM 'n'
       OR v_del_set_cols IS DISTINCT FROM ARRAY['request_id']::text[]
       OR v_updtype IS DISTINCT FROM 'a'
       OR v_matchtype IS DISTINCT FROM 's'
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deferrable IS DISTINCT FROM FALSE
       OR v_deferred IS DISTINCT FROM FALSE
    THEN
        RAISE EXCEPTION
            'Constraint public.llm_usage.llm_usage_workspace_request_fkey has an unexpected definition or state (contype=%, local_cols=%, ref=%.%(%), deltype=%, del_set_cols=%, updtype=%, matchtype=%, validated=%, deferrable=%, deferred=%, def=%).',
            v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols,
            v_deltype, v_del_set_cols, v_updtype, v_matchtype, v_validated,
            v_deferrable, v_deferred, v_def;
    END IF;

    -- 2f. Verify legacy llm_usage_request_id_fkey definition before dropping
    IF EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'llm_usage'
          AND c.conname = 'llm_usage_request_id_fkey'
    ) THEN
        SELECT
            c.contype::text,
            c.confdeltype::text,
            (
                SELECT array_agg(a.attname::text ORDER BY k.ord)
                FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a
                  ON a.attrelid = c.conrelid
                 AND a.attnum = k.attnum
            ),
            rn.nspname::text,
            rt.relname::text,
            (
                SELECT array_agg(ra.attname::text ORDER BY fk.ord)
                FROM unnest(c.confkey) WITH ORDINALITY AS fk(attnum, ord)
                JOIN pg_attribute ra
                  ON ra.attrelid = c.confrelid
                 AND ra.attnum = fk.attnum
            ),
            pg_get_constraintdef(c.oid)
        INTO
            v_contype,
            v_deltype,
            v_local_cols,
            v_ref_schema,
            v_ref_table,
            v_ref_cols,
            v_def
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        LEFT JOIN pg_class rt ON rt.oid = c.confrelid
        LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'llm_usage'
          AND c.conname = 'llm_usage_request_id_fkey';

        IF v_contype IS DISTINCT FROM 'f'
           OR v_local_cols IS DISTINCT FROM ARRAY['request_id']::text[]
           OR v_ref_schema IS DISTINCT FROM 'public'
           OR v_ref_table IS DISTINCT FROM 'query_history'
           OR v_ref_cols IS DISTINCT FROM ARRAY['request_id']::text[]
           OR v_deltype IS DISTINCT FROM 'n'
        THEN
            RAISE EXCEPTION
                'Refusing to drop public.llm_usage.llm_usage_request_id_fkey because its definition does not match the expected legacy FK (contype=%, local_cols=%, ref=%.%(%), deltype=%, def=%).',
                v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_deltype, v_def;
        END IF;

        ALTER TABLE public.llm_usage
            DROP CONSTRAINT llm_usage_request_id_fkey;
    END IF;

    -- =========================================================================
    -- 3. SH-4 Table Privilege Revocation & RLS Policy Lockdown
    -- =========================================================================

    -- 3a. Six backend-managed metadata tables:
    --     - Revoke all table privileges from PUBLIC, anon, authenticated
    --     - Grant SELECT only to authenticated
    --     - Preserve full table access for service_role
    --     - Replace ALL-command RLS policy with explicit FOR SELECT TO authenticated
    FOREACH v_tbl IN ARRAY v_metadata_tables
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', v_tbl);
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated', v_tbl);
        EXECUTE format('GRANT SELECT ON TABLE public.%I TO authenticated', v_tbl);
        EXECUTE format('GRANT ALL ON TABLE public.%I TO service_role', v_tbl);

        EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', 'ws_isolation_' || v_tbl, v_tbl);
        EXECUTE format(
            'CREATE POLICY %I ON public.%I FOR SELECT TO authenticated USING (public.is_workspace_member(workspace_id))',
            'ws_isolation_' || v_tbl,
            v_tbl
        );
    END LOOP;

    -- 3b. public.user_api_keys:
    --     - Deny all direct access for PUBLIC, anon, authenticated (revoked grants + zero policies)
    --     - Preserve full backend key management via service_role
    ALTER TABLE public.user_api_keys ENABLE ROW LEVEL SECURITY;
    REVOKE ALL ON TABLE public.user_api_keys FROM PUBLIC, anon, authenticated;
    GRANT ALL ON TABLE public.user_api_keys TO service_role;
    DROP POLICY IF EXISTS user_owns_key ON public.user_api_keys;

    -- =========================================================================
    -- 4. Post-DDL Effective Grants, Column Privileges & RLS Policy Verification
    -- =========================================================================

    -- 4a. Verify all six backend-managed metadata tables
    FOREACH v_tbl IN ARRAY v_metadata_tables
    LOOP
        SELECT t.relrowsecurity
        INTO v_rls_enabled
        FROM pg_class t
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = v_tbl;

        IF v_rls_enabled IS DISTINCT FROM TRUE THEN
            RAISE EXCEPTION 'RLS must remain enabled on public.%.', v_tbl;
        END IF;

        -- anon must have zero effective table privileges (including inherited via PUBLIC)
        FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
        LOOP
            IF has_table_privilege('anon', format('public.%I', v_tbl), v_priv) THEN
                RAISE EXCEPTION
                    'Role "anon" unexpectedly retains effective % privilege on public.% (check PUBLIC or inherited grants).',
                    v_priv, v_tbl;
            END IF;
        END LOOP;

        -- authenticated must have SELECT only (no write/DDL/reference privileges)
        IF NOT has_table_privilege('authenticated', format('public.%I', v_tbl), 'SELECT') THEN
            RAISE EXCEPTION
                'Role "authenticated" is missing required SELECT privilege on public.%.',
                v_tbl;
        END IF;

        FOREACH v_priv IN ARRAY ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
        LOOP
            IF has_table_privilege('authenticated', format('public.%I', v_tbl), v_priv) THEN
                RAISE EXCEPTION
                    'Role "authenticated" unexpectedly retains effective % privilege on public.% (check PUBLIC or inherited grants).',
                    v_priv, v_tbl;
            END IF;
        END LOOP;

        -- Verify no stray column-level write/reference grants for anon or authenticated
        FOR v_col_name IN
            SELECT a.attname
            FROM pg_attribute a
            JOIN pg_class t ON t.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'public'
              AND t.relname = v_tbl
              AND a.attnum > 0
              AND NOT a.attisdropped
        LOOP
            FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']
            LOOP
                IF has_column_privilege('anon', format('public.%I', v_tbl), v_col_name, v_priv) THEN
                    RAISE EXCEPTION
                        'Role "anon" unexpectedly retains effective column % privilege on public.%.%.',
                        v_priv, v_tbl, v_col_name;
                END IF;
            END LOOP;

            FOREACH v_priv IN ARRAY ARRAY['INSERT', 'UPDATE', 'REFERENCES']
            LOOP
                IF has_column_privilege('authenticated', format('public.%I', v_tbl), v_col_name, v_priv) THEN
                    RAISE EXCEPTION
                        'Role "authenticated" unexpectedly retains effective column % privilege on public.%.%.',
                        v_priv, v_tbl, v_col_name;
                END IF;
            END LOOP;
        END LOOP;

        -- service_role must retain full CRUD table access
        FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']
        LOOP
            IF NOT has_table_privilege('service_role', format('public.%I', v_tbl), v_priv) THEN
                RAISE EXCEPTION
                    'Role "service_role" is missing required % privilege on public.%.',
                    v_priv, v_tbl;
            END IF;
        END LOOP;

        -- Verify ws_isolation_<tbl> is exact SELECT-only policy scoped to authenticated
        SELECT
            p.polcmd::text,
            p.polpermissive,
            p.polroles,
            pg_get_expr(p.polqual, p.polrelid),
            pg_get_expr(p.polwithcheck, p.polrelid)
        INTO
            v_pol_cmd,
            v_pol_perm,
            v_pol_roles,
            v_pol_qual,
            v_pol_check
        FROM pg_policy p
        JOIN pg_class t ON t.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = v_tbl
          AND p.polname = 'ws_isolation_' || v_tbl;

        IF NOT FOUND THEN
            RAISE EXCEPTION
                'Expected policy ws_isolation_% was not found on public.%.',
                v_tbl, v_tbl;
        END IF;

        IF v_pol_cmd IS DISTINCT FROM 'r'
           OR v_pol_perm IS DISTINCT FROM TRUE
           OR v_pol_roles IS DISTINCT FROM ARRAY[v_auth_oid]::oid[]
           OR v_pol_check IS NOT NULL
           OR v_pol_qual NOT IN (
               'public.is_workspace_member(workspace_id)',
               'is_workspace_member(workspace_id)'
           )
        THEN
            RAISE EXCEPTION
                'Policy ws_isolation_% on public.% has unexpected definition (cmd=%, permissive=%, roles=%, qual=%, check=%).',
                v_tbl, v_tbl, v_pol_cmd, v_pol_perm, v_pol_roles, v_pol_qual, v_pol_check;
        END IF;

        -- Verify no other policy grants non-SELECT commands or applies to anon/PUBLIC
        SELECT count(*)
        INTO v_pol_count
        FROM pg_policy p
        JOIN pg_class t ON t.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = v_tbl
          AND (
              p.polcmd <> 'r'
              OR p.polroles @> ARRAY[0::oid]
              OR p.polroles @> ARRAY[v_anon_oid]
          );

        IF v_pol_count > 0 THEN
            RAISE EXCEPTION
                'Unexpected write or anon/PUBLIC RLS policy detected on public.% (count=%).',
                v_tbl, v_pol_count;
        END IF;
    END LOOP;

    -- 4b. Verify public.user_api_keys is fully locked down for anon and authenticated
    SELECT t.relrowsecurity
    INTO v_rls_enabled
    FROM pg_class t
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'user_api_keys';

    IF v_rls_enabled IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'RLS must remain enabled on public.user_api_keys.';
    END IF;

    FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
    LOOP
        IF has_table_privilege('anon', 'public.user_api_keys', v_priv) THEN
            RAISE EXCEPTION
                'Role "anon" unexpectedly retains effective % privilege on public.user_api_keys.',
                v_priv;
        END IF;
        IF has_table_privilege('authenticated', 'public.user_api_keys', v_priv) THEN
            RAISE EXCEPTION
                'Role "authenticated" unexpectedly retains effective % privilege on public.user_api_keys.',
                v_priv;
        END IF;
    END LOOP;

    FOR v_col_name IN
        SELECT a.attname
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'user_api_keys'
          AND a.attnum > 0
          AND NOT a.attisdropped
    LOOP
        FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']
        LOOP
            IF has_column_privilege('anon', 'public.user_api_keys', v_col_name, v_priv) THEN
                RAISE EXCEPTION
                    'Role "anon" unexpectedly retains effective column % privilege on public.user_api_keys.%.',
                    v_priv, v_col_name;
            END IF;
            IF has_column_privilege('authenticated', 'public.user_api_keys', v_col_name, v_priv) THEN
                RAISE EXCEPTION
                    'Role "authenticated" unexpectedly retains effective column % privilege on public.user_api_keys.%.',
                    v_priv, v_col_name;
            END IF;
        END LOOP;
    END LOOP;

    FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']
    LOOP
        IF NOT has_table_privilege('service_role', 'public.user_api_keys', v_priv) THEN
            RAISE EXCEPTION
                'Role "service_role" is missing required % privilege on public.user_api_keys.',
                v_priv;
        END IF;
    END LOOP;

    SELECT count(*)
    INTO v_pol_count
    FROM pg_policy p
    JOIN pg_class t ON t.oid = p.polrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'user_api_keys'
      AND (
          p.polroles @> ARRAY[0::oid]
          OR p.polroles @> ARRAY[v_anon_oid]
          OR p.polroles @> ARRAY[v_auth_oid]
      );

    IF v_pol_count > 0 THEN
        RAISE EXCEPTION
            'Unexpected RLS policy for PUBLIC/anon/authenticated remains on public.user_api_keys (count=%).',
            v_pol_count;
    END IF;
END
$$;

COMMIT;
