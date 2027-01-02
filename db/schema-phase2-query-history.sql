-- Phase 2 corrective migration (Step 17.5.10.2) — persistent query history
-- metadata columns, user-ownership RLS tightening, and chronological index
-- on public.query_history.
--
-- Apply order for fresh database deployments:
--   1. db/schema-lean.sql
--   2. db/schema-phase2-delta.sql
--   3. db/schema-phase2-catalog-tables-source-sheet.sql
--   4. db/schema-phase2-relationships-workspace-fk.sql
--   5. db/schema-phase2-catalog-tables-file-workspace-fk.sql
--   6. db/schema-phase2-metadata-permissions-and-workspace-fks.sql
--   7. db/schema-phase2-query-history.sql  (this file)
--
-- Background:
--   - Migration #6 (SH-4) locked down public.query_history to SELECT-only for
--     `authenticated` with workspace-level RLS (`is_workspace_member(workspace_id)`).
--     Because multiple users may share a workspace, workspace-only RLS allows
--     co-members to SELECT each other's query history via PostgREST. This
--     migration tightens `ws_isolation_query_history` to require BOTH workspace
--     membership AND user ownership (`user_id = auth.uid()`).
--   - Adds five additive metadata columns required to reconstruct saved chat
--     cards (`confidence`, `repaired`, `truncated`, `max_returned_rows`,
--     `result_row_count`) with explicit CHECK constraints, without polluting
--     `query_ir`.
--   - Adds composite chronological index `idx_query_history_workspace_user_created`
--     on `(workspace_id, user_id, created_at DESC, request_id DESC)` to support
--     bounded newest-first retrieval batches.
--
-- Defensive verification, idempotency & rollback guarantees:
--   - Runs atomically inside a single BEGIN ... COMMIT transaction. Any
--     incompatible pre-existing column, constraint, index, privilege, or
--     bypassing RLS policy raises an exception and rolls back cleanly.
--   - Preserves all existing rows, primary key, workspace FK (ON DELETE CASCADE),
--     user FK, UNIQUE (workspace_id, request_id), and `llm_usage` composite FK
--     (ON DELETE SET NULL (request_id)).
--   - Introduces no new SECURITY DEFINER functions and leaves migrations #1-#6
--     untouched.

BEGIN;

DO $$
DECLARE
    v_auth_oid       oid;
    v_anon_oid       oid;
    v_col_type       text;
    v_col_notnull    boolean;
    v_has_def        boolean;
    v_default_expr   text;
    v_is_identity    boolean;
    v_is_generated   boolean;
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
    v_pol_count      integer;
    v_pol_cmd        text;
    v_pol_perm       boolean;
    v_pol_roles      oid[];
    v_pol_qual       text;
    v_pol_check      text;
    v_norm_qual      text;
    v_priv           text;
    v_col_name       text;
    v_idx_def        text;
    v_idx_valid      boolean;
    v_idx_ready      boolean;
    v_rec            record;
BEGIN
    -- =========================================================================
    -- 0. Pre-flight environment, role, relation, and prerequisite verification
    -- =========================================================================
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

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class t
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND t.relkind = 'r'
    ) THEN
        RAISE EXCEPTION 'Expected base table public.query_history does not exist.';
    END IF;

    FOR v_rec IN
        SELECT *
        FROM (
            VALUES
                ('request_id'::text,   'uuid'::text,                     true),
                ('workspace_id'::text, 'uuid'::text,                     true),
                ('user_id'::text,      'uuid'::text,                     true),
                ('created_at'::text,   'timestamp with time zone'::text, true)
        ) AS expected(col_name, expected_type, expected_notnull)
    LOOP
        SELECT
            format_type(a.atttypid, a.atttypmod),
            a.attnotnull
        INTO v_col_type, v_col_notnull
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = v_rec.col_name
          AND a.attnum > 0
          AND NOT a.attisdropped;

        IF NOT FOUND THEN
            RAISE EXCEPTION
                'Expected column public.query_history.% was not found.',
                v_rec.col_name;
        END IF;

        IF v_col_type IS DISTINCT FROM v_rec.expected_type
           OR v_col_notnull IS DISTINCT FROM v_rec.expected_notnull
        THEN
            RAISE EXCEPTION
                'Column public.query_history.% has unexpected definition (type=%, notnull=%). Expected % with notnull=%.',
                v_rec.col_name, v_col_type, v_col_notnull, v_rec.expected_type, v_rec.expected_notnull;
        END IF;
    END LOOP;

    -- Verify prerequisite unique constraint from migration #6 exists and is valid.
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
            'Prerequisite constraint public.query_history.query_history_workspace_id_request_id_key was not found. Apply db/schema-phase2-metadata-permissions-and-workspace-fks.sql first.';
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

    -- =========================================================================
    -- 1. Add and verify the five additive metadata columns
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = 'confidence'
          AND a.attnum > 0
          AND NOT a.attisdropped
    ) THEN
        ALTER TABLE public.query_history
            ADD COLUMN confidence double precision;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = 'repaired'
          AND a.attnum > 0
          AND NOT a.attisdropped
    ) THEN
        ALTER TABLE public.query_history
            ADD COLUMN repaired boolean NOT NULL DEFAULT false;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = 'truncated'
          AND a.attnum > 0
          AND NOT a.attisdropped
    ) THEN
        ALTER TABLE public.query_history
            ADD COLUMN truncated boolean NOT NULL DEFAULT false;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = 'max_returned_rows'
          AND a.attnum > 0
          AND NOT a.attisdropped
    ) THEN
        ALTER TABLE public.query_history
            ADD COLUMN max_returned_rows integer;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = 'result_row_count'
          AND a.attnum > 0
          AND NOT a.attisdropped
    ) THEN
        ALTER TABLE public.query_history
            ADD COLUMN result_row_count integer;
    END IF;

    -- Verify exact definitions of all five columns in pg_attribute / pg_attrdef.
    FOR v_rec IN
        SELECT *
        FROM (
            VALUES
                ('confidence'::text,        'double precision'::text, false, false, NULL::text),
                ('repaired'::text,          'boolean'::text,          true,  true,  'false'::text),
                ('truncated'::text,         'boolean'::text,          true,  true,  'false'::text),
                ('max_returned_rows'::text, 'integer'::text,          false, false, NULL::text),
                ('result_row_count'::text,  'integer'::text,          false, false, NULL::text)
        ) AS expected(col_name, expected_type, expected_notnull, expected_hasdef, expected_default)
    LOOP
        SELECT
            format_type(a.atttypid, a.atttypmod),
            a.attnotnull,
            (a.atthasdef OR d.oid IS NOT NULL),
            pg_get_expr(d.adbin, d.adrelid),
            (a.attidentity <> ''),
            (a.attgenerated <> '')
        INTO
            v_col_type,
            v_col_notnull,
            v_has_def,
            v_default_expr,
            v_is_identity,
            v_is_generated
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        LEFT JOIN pg_attrdef d
          ON d.adrelid = a.attrelid
         AND d.adnum = a.attnum
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attname = v_rec.col_name
          AND a.attnum > 0
          AND NOT a.attisdropped;

        IF NOT FOUND THEN
            RAISE EXCEPTION
                'Expected column public.query_history.% was not found after creation.',
                v_rec.col_name;
        END IF;

        IF v_col_type IS DISTINCT FROM v_rec.expected_type
           OR v_col_notnull IS DISTINCT FROM v_rec.expected_notnull
           OR v_has_def IS DISTINCT FROM v_rec.expected_hasdef
           OR v_default_expr IS DISTINCT FROM v_rec.expected_default
           OR v_is_identity IS DISTINCT FROM FALSE
           OR v_is_generated IS DISTINCT FROM FALSE
        THEN
            RAISE EXCEPTION
                'Column public.query_history.% has an incompatible definition (type=%, notnull=%, has_default=%, default=%, identity=%, generated=%). Expected type=%, notnull=%, has_default=%, default=%.',
                v_rec.col_name, v_col_type, v_col_notnull, v_has_def, v_default_expr,
                v_is_identity, v_is_generated, v_rec.expected_type,
                v_rec.expected_notnull, v_rec.expected_hasdef, v_rec.expected_default;
        END IF;
    END LOOP;

    -- =========================================================================
    -- 2. Add and verify CHECK constraints on metadata columns
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND c.conname = 'query_history_confidence_check'
    ) THEN
        ALTER TABLE public.query_history
            ADD CONSTRAINT query_history_confidence_check
            CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1));
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND c.conname = 'query_history_max_returned_rows_check'
    ) THEN
        ALTER TABLE public.query_history
            ADD CONSTRAINT query_history_max_returned_rows_check
            CHECK (max_returned_rows IS NULL OR max_returned_rows >= 1);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND c.conname = 'query_history_result_row_count_check'
    ) THEN
        ALTER TABLE public.query_history
            ADD CONSTRAINT query_history_result_row_count_check
            CHECK (result_row_count IS NULL OR result_row_count >= 0);
    END IF;

    -- Verify all three CHECK constraints by definition, columns, and validated state.
    FOR v_rec IN
        SELECT *
        FROM (
            VALUES
                ('query_history_confidence_check'::text,        ARRAY['confidence']::text[]),
                ('query_history_max_returned_rows_check'::text, ARRAY['max_returned_rows']::text[]),
                ('query_history_result_row_count_check'::text,  ARRAY['result_row_count']::text[])
        ) AS expected(con_name, expected_cols)
    LOOP
        SELECT
            c.contype::text,
            c.convalidated,
            (
                SELECT array_agg(a.attname::text ORDER BY k.ord)
                FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute a
                  ON a.attrelid = c.conrelid
                 AND a.attnum = k.attnum
            ),
            pg_get_constraintdef(c.oid)
        INTO v_contype, v_validated, v_local_cols, v_def
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND c.conname = v_rec.con_name;

        IF NOT FOUND THEN
            RAISE EXCEPTION
                'Expected CHECK constraint public.query_history.% was not found.',
                v_rec.con_name;
        END IF;

        IF v_contype IS DISTINCT FROM 'c'
           OR v_validated IS DISTINCT FROM TRUE
           OR v_local_cols IS DISTINCT FROM v_rec.expected_cols
        THEN
            RAISE EXCEPTION
                'Constraint public.query_history.% has unexpected definition or state (contype=%, validated=%, cols=%, def=%).',
                v_rec.con_name, v_contype, v_validated, v_local_cols, v_def;
        END IF;

        IF v_rec.con_name = 'query_history_confidence_check'
           AND (
               lower(v_def) NOT LIKE '%confidence is null%'
               OR lower(v_def) NOT LIKE '%confidence >= (0%'
               OR lower(v_def) NOT LIKE '%confidence <= (1%'
           )
           AND (
               lower(v_def) NOT LIKE '%confidence is null%'
               OR lower(v_def) NOT LIKE '%confidence >= 0%'
               OR lower(v_def) NOT LIKE '%confidence <= 1%'
           )
        THEN
            RAISE EXCEPTION
                'Constraint public.query_history.query_history_confidence_check has unexpected expression: %',
                v_def;
        END IF;

        IF v_rec.con_name = 'query_history_max_returned_rows_check'
           AND (
               lower(v_def) NOT LIKE '%max_returned_rows is null%'
               OR lower(v_def) NOT LIKE '%max_returned_rows >= 1%'
           )
        THEN
            RAISE EXCEPTION
                'Constraint public.query_history.query_history_max_returned_rows_check has unexpected expression: %',
                v_def;
        END IF;

        IF v_rec.con_name = 'query_history_result_row_count_check'
           AND (
               lower(v_def) NOT LIKE '%result_row_count is null%'
               OR lower(v_def) NOT LIKE '%result_row_count >= 0%'
           )
        THEN
            RAISE EXCEPTION
                'Constraint public.query_history.query_history_result_row_count_check has unexpected expression: %',
                v_def;
        END IF;
    END LOOP;

    -- =========================================================================
    -- 3. Create and verify composite chronological index
    -- =========================================================================
    CREATE INDEX IF NOT EXISTS idx_query_history_workspace_user_created
        ON public.query_history (workspace_id, user_id, created_at DESC, request_id DESC);

    SELECT
        pg_get_indexdef(i.indexrelid),
        i.indisvalid,
        i.indisready
    INTO v_idx_def, v_idx_valid, v_idx_ready
    FROM pg_index i
    JOIN pg_class idx ON idx.oid = i.indexrelid
    JOIN pg_class tbl ON tbl.oid = i.indrelid
    JOIN pg_namespace n ON n.oid = tbl.relnamespace
    WHERE n.nspname = 'public'
      AND tbl.relname = 'query_history'
      AND idx.relname = 'idx_query_history_workspace_user_created';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected index public.idx_query_history_workspace_user_created was not found after creation.';
    END IF;

    IF v_idx_valid IS DISTINCT FROM TRUE
       OR v_idx_ready IS DISTINCT FROM TRUE
       OR lower(v_idx_def) NOT LIKE '%using btree (workspace_id, user_id, created_at desc, request_id desc)%'
    THEN
        RAISE EXCEPTION
            'Index public.idx_query_history_workspace_user_created has unexpected definition or state (valid=%, ready=%, def=%).',
            v_idx_valid, v_idx_ready, v_idx_def;
    END IF;

    -- =========================================================================
    -- 4. Tighten RLS SELECT policy & re-assert table privileges on query_history
    -- =========================================================================
    ALTER TABLE public.query_history ENABLE ROW LEVEL SECURITY;
    REVOKE ALL ON TABLE public.query_history FROM PUBLIC, anon, authenticated;
    GRANT SELECT ON TABLE public.query_history TO authenticated;
    GRANT ALL ON TABLE public.query_history TO service_role;

    DROP POLICY IF EXISTS ws_isolation_query_history ON public.query_history;
    CREATE POLICY ws_isolation_query_history ON public.query_history
        FOR SELECT TO authenticated
        USING (public.is_workspace_member(workspace_id) AND user_id = auth.uid());

    -- =========================================================================
    -- 5. Post-DDL verification: grants, column privileges, RLS & preserved FKs
    -- =========================================================================
    SELECT t.relrowsecurity
    INTO v_rls_enabled
    FROM pg_class t
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'query_history';

    IF v_rls_enabled IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'RLS must remain enabled on public.query_history.';
    END IF;

    -- anon must have zero effective table privileges.
    FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
    LOOP
        IF has_table_privilege('anon', 'public.query_history', v_priv) THEN
            RAISE EXCEPTION
                'Role "anon" unexpectedly retains effective % privilege on public.query_history.',
                v_priv;
        END IF;
    END LOOP;

    -- authenticated must have SELECT only (no write/DDL/reference privileges).
    IF NOT has_table_privilege('authenticated', 'public.query_history', 'SELECT') THEN
        RAISE EXCEPTION
            'Role "authenticated" is missing required SELECT privilege on public.query_history.';
    END IF;

    FOREACH v_priv IN ARRAY ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']
    LOOP
        IF has_table_privilege('authenticated', 'public.query_history', v_priv) THEN
            RAISE EXCEPTION
                'Role "authenticated" unexpectedly retains effective % privilege on public.query_history.',
                v_priv;
        END IF;
    END LOOP;

    -- Verify column-level privileges across all non-dropped columns (including new ones).
    FOR v_col_name IN
        SELECT a.attname
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND a.attnum > 0
          AND NOT a.attisdropped
    LOOP
        FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']
        LOOP
            IF has_column_privilege('anon', 'public.query_history', v_col_name, v_priv) THEN
                RAISE EXCEPTION
                    'Role "anon" unexpectedly retains effective column % privilege on public.query_history.%.',
                    v_priv, v_col_name;
            END IF;
        END LOOP;

        FOREACH v_priv IN ARRAY ARRAY['INSERT', 'UPDATE', 'REFERENCES']
        LOOP
            IF has_column_privilege('authenticated', 'public.query_history', v_col_name, v_priv) THEN
                RAISE EXCEPTION
                    'Role "authenticated" unexpectedly retains effective column % privilege on public.query_history.%.',
                    v_priv, v_col_name;
            END IF;
        END LOOP;
    END LOOP;

    -- service_role must retain full CRUD table access.
    FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']
    LOOP
        IF NOT has_table_privilege('service_role', 'public.query_history', v_priv) THEN
            RAISE EXCEPTION
                'Role "service_role" is missing required % privilege on public.query_history.',
                v_priv;
        END IF;
    END LOOP;

    -- Verify ws_isolation_query_history requires BOTH workspace membership AND user ownership.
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
      AND t.relname = 'query_history'
      AND p.polname = 'ws_isolation_query_history';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected policy ws_isolation_query_history was not found on public.query_history.';
    END IF;

    v_norm_qual := regexp_replace(lower(coalesce(v_pol_qual, '')), '\s+', ' ', 'g');

    IF v_pol_cmd IS DISTINCT FROM 'r'
       OR v_pol_perm IS DISTINCT FROM TRUE
       OR v_pol_roles IS DISTINCT FROM ARRAY[v_auth_oid]::oid[]
       OR v_pol_check IS NOT NULL
       OR v_norm_qual NOT IN (
           '(public.is_workspace_member(workspace_id) and (user_id = auth.uid()))',
           '(is_workspace_member(workspace_id) and (user_id = auth.uid()))'
       )
    THEN
        RAISE EXCEPTION
            'Policy ws_isolation_query_history has unexpected definition (cmd=%, permissive=%, roles=%, qual=%, check=%).',
            v_pol_cmd, v_pol_perm, v_pol_roles, v_pol_qual, v_pol_check;
    END IF;

    -- Verify NO other permissive policy exists on public.query_history that could
    -- widen access (bypassing ownership/membership, granting writes, or targeting anon/PUBLIC).
    SELECT count(*)
    INTO v_pol_count
    FROM pg_policy p
    JOIN pg_class t ON t.oid = p.polrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'query_history'
      AND (
          p.polname <> 'ws_isolation_query_history'
          AND p.polpermissive = TRUE
      );

    IF v_pol_count > 0 THEN
        RAISE EXCEPTION
            'Unexpected additional permissive RLS policy detected on public.query_history (count=%), which could bypass user ownership isolation.',
            v_pol_count;
    END IF;

    SELECT count(*)
    INTO v_pol_count
    FROM pg_policy p
    JOIN pg_class t ON t.oid = p.polrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'query_history'
      AND (
          p.polcmd <> 'r'
          OR p.polroles @> ARRAY[0::oid]
          OR p.polroles @> ARRAY[v_anon_oid]
      );

    IF v_pol_count > 0 THEN
        RAISE EXCEPTION
            'Unexpected non-SELECT or anon/PUBLIC RLS policy detected on public.query_history (count=%).',
            v_pol_count;
    END IF;

    -- Verify preserved FKs: query_history -> workspaces (CASCADE), query_history -> users,
    -- and llm_usage -> query_history (ON DELETE SET NULL (request_id)).
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_class rt ON rt.oid = c.confrelid
        JOIN pg_namespace rn ON rn.oid = rt.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'query_history'
          AND c.contype = 'f'
          AND c.convalidated = TRUE
          AND c.confdeltype = 'c'
          AND rn.nspname = 'public'
          AND rt.relname = 'workspaces'
    ) THEN
        RAISE EXCEPTION
            'Expected ON DELETE CASCADE foreign key from public.query_history to public.workspaces is missing or invalid.';
    END IF;

    SELECT
        c.contype::text,
        c.convalidated,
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
        )
    INTO
        v_contype,
        v_validated,
        v_deltype,
        v_updtype,
        v_matchtype,
        v_local_cols,
        v_ref_schema,
        v_ref_table,
        v_ref_cols,
        v_del_set_cols
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_class rt ON rt.oid = c.confrelid
    LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'llm_usage'
      AND c.conname = 'llm_usage_workspace_request_fkey';

    IF NOT FOUND
       OR v_contype IS DISTINCT FROM 'f'
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deltype IS DISTINCT FROM 'n'
       OR v_updtype IS DISTINCT FROM 'a'
       OR v_matchtype IS DISTINCT FROM 's'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'request_id']::text[]
       OR v_ref_schema IS DISTINCT FROM 'public'
       OR v_ref_table IS DISTINCT FROM 'query_history'
       OR v_ref_cols IS DISTINCT FROM ARRAY['workspace_id', 'request_id']::text[]
       OR v_del_set_cols IS DISTINCT FROM ARRAY['request_id']::text[]
    THEN
        RAISE EXCEPTION
            'Expected composite FK public.llm_usage.llm_usage_workspace_request_fkey is missing or modified.';
    END IF;
END
$$;

COMMIT;
