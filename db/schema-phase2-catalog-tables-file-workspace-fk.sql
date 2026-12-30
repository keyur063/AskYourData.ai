-- Phase 2 security-hardening corrective migration (SH-3) — enforce
-- workspace-scoped composite foreign key from public.catalog_tables to
-- public.files.
--
-- Apply order for fresh database deployments:
--   1. db/schema-lean.sql
--   2. db/schema-phase2-delta.sql
--   3. db/schema-phase2-catalog-tables-source-sheet.sql
--   4. db/schema-phase2-relationships-workspace-fk.sql
--   5. db/schema-phase2-catalog-tables-file-workspace-fk.sql  (this file)
--
-- Background:
--   In db/schema-lean.sql, public.catalog_tables.file_id referenced
--   public.files(id) alone. Because PostgreSQL foreign key checks execute
--   internally bypassing Row-Level Security, an authenticated member of
--   workspace A could satisfy ws_isolation_catalog_tables with
--   catalog_tables.workspace_id = workspace A while referencing a files.id
--   belonging to workspace B.
--
--   Adding UNIQUE (workspace_id, id) on public.files and replacing the legacy
--   single-column catalog_tables_file_id_fkey with the composite foreign key
--   (workspace_id, file_id) REFERENCES public.files (workspace_id, id)
--   ON DELETE CASCADE ON UPDATE NO ACTION enforces same-workspace catalog-to-
--   file integrity at the database constraint layer.
--
-- Defensive verification, idempotency & rollback guarantees:
--   - Runs atomically inside a single BEGIN ... COMMIT transaction. Any data
--     violation or unexpected existing definition aborts and rolls back all
--     changes before the legacy constraint is dropped.
--   - Verifies participating columns (public.files.workspace_id,
--     public.files.id, public.catalog_tables.workspace_id,
--     public.catalog_tables.file_id) are non-dropped uuid NOT NULL columns
--     both before and after DDL.
--   - Existing constraints are NEVER trusted by name alone: both
--     files_workspace_id_id_key and catalog_tables_workspace_file_fkey are
--     verified in pg_constraint for exact schema/table identity, constraint
--     type, ordered local columns, ordered referenced schema/table/columns,
--     validated status (convalidated = true), ON DELETE CASCADE
--     (confdeltype = 'c'), ON UPDATE NO ACTION (confupdtype = 'a'), MATCH
--     SIMPLE (confmatchtype = 's'), and non-deferrable status
--     (condeferrable = false, condeferred = false).
--   - If legacy catalog_tables_file_id_fkey is present, its exact single-
--     column FK definition (file_id -> public.files(id) ON DELETE CASCADE) is
--     verified before it is dropped; an incompatible constraint bearing that
--     name raises an exception and aborts the transaction.
--
-- Preserved schema guarantees (untouched by this migration):
--   - Existing primary keys (files_pkey, catalog_tables_pkey)
--   - Workspace FKs (files_workspace_id_fkey, catalog_tables_workspace_id_fkey)
--   - Existing unique constraints (files_workspace_id_content_hash_key,
--     catalog_tables_workspace_id_name_key, catalog_tables_workspace_id_id_key)
--   - Uploader FK (files_uploaded_by_fkey)
--   - Relationship composite FKs (relationships_source_workspace_fkey,
--     relationships_target_workspace_fkey)
--   - Existing RLS enablement and policies (ws_isolation_files,
--     ws_isolation_catalog_tables)
--   - File and workspace ON DELETE CASCADE semantics

BEGIN;

DO $$
DECLARE
    v_col_type       text;
    v_col_notnull    boolean;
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
    v_def            text;
    v_files_rls      boolean;
    v_catalog_rls    boolean;
    v_rec            record;
BEGIN
    -- =========================================================================
    -- 0. Verify target relations and participating uuid NOT NULL columns
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_class t
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'files'
          AND t.relkind = 'r'
    ) THEN
        RAISE EXCEPTION 'Expected base table public.files does not exist.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class t
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_tables'
          AND t.relkind = 'r'
    ) THEN
        RAISE EXCEPTION 'Expected base table public.catalog_tables does not exist.';
    END IF;

    FOR v_rec IN
        SELECT *
        FROM (
            VALUES
                ('files'::text,          'workspace_id'::text),
                ('files'::text,          'id'::text),
                ('catalog_tables'::text, 'workspace_id'::text),
                ('catalog_tables'::text, 'file_id'::text)
        ) AS expected(rel_name, col_name)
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
           OR v_col_notnull IS DISTINCT FROM TRUE
        THEN
            RAISE EXCEPTION
                'Column public.%.% must be uuid NOT NULL (got type=%, notnull=%).',
                v_rec.rel_name, v_rec.col_name, v_col_type, v_col_notnull;
        END IF;
    END LOOP;

    -- =========================================================================
    -- 1. Ensure and verify files_workspace_id_id_key:
    --    UNIQUE (workspace_id, id) on public.files (validated, non-deferrable)
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'files'
          AND c.conname = 'files_workspace_id_id_key'
    ) THEN
        ALTER TABLE public.files
            ADD CONSTRAINT files_workspace_id_id_key
            UNIQUE (workspace_id, id);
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
      AND t.relname = 'files'
      AND c.conname = 'files_workspace_id_id_key';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.files.files_workspace_id_id_key was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'u'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deferrable IS DISTINCT FROM FALSE
       OR v_deferred IS DISTINCT FROM FALSE
       OR v_indisvalid IS DISTINCT FROM TRUE
    THEN
        RAISE EXCEPTION
            'Constraint public.files.files_workspace_id_id_key has an unexpected definition or state (contype=%, local_cols=%, validated=%, deferrable=%, deferred=%, index_valid=%, def=%). Expected validated non-deferrable UNIQUE (workspace_id, id).',
            v_contype, v_local_cols, v_validated, v_deferrable, v_deferred, v_indisvalid, v_def;
    END IF;

    -- =========================================================================
    -- 2. Ensure and verify catalog_tables_workspace_file_fkey:
    --    FOREIGN KEY (workspace_id, file_id)
    --    REFERENCES public.files (workspace_id, id)
    --    ON DELETE CASCADE ON UPDATE NO ACTION (validated, MATCH SIMPLE,
    --    non-deferrable)
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_tables'
          AND c.conname = 'catalog_tables_workspace_file_fkey'
    ) THEN
        ALTER TABLE public.catalog_tables
            ADD CONSTRAINT catalog_tables_workspace_file_fkey
            FOREIGN KEY (workspace_id, file_id)
            REFERENCES public.files (workspace_id, id)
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
      AND t.relname = 'catalog_tables'
      AND c.conname = 'catalog_tables_workspace_file_fkey';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.catalog_tables.catalog_tables_workspace_file_fkey was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'f'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'file_id']::text[]
       OR v_ref_schema IS DISTINCT FROM 'public'
       OR v_ref_table IS DISTINCT FROM 'files'
       OR v_ref_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_deltype IS DISTINCT FROM 'c'
       OR v_updtype IS DISTINCT FROM 'a'
       OR v_matchtype IS DISTINCT FROM 's'
       OR v_validated IS DISTINCT FROM TRUE
       OR v_deferrable IS DISTINCT FROM FALSE
       OR v_deferred IS DISTINCT FROM FALSE
    THEN
        RAISE EXCEPTION
            'Constraint public.catalog_tables.catalog_tables_workspace_file_fkey has an unexpected definition or state (contype=%, local_cols=%, ref=%.%(%), deltype=%, updtype=%, matchtype=%, validated=%, deferrable=%, deferred=%, def=%). Expected validated non-deferrable FOREIGN KEY (workspace_id, file_id) REFERENCES public.files (workspace_id, id) ON DELETE CASCADE ON UPDATE NO ACTION.',
            v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols,
            v_deltype, v_updtype, v_matchtype, v_validated, v_deferrable, v_deferred, v_def;
    END IF;

    -- =========================================================================
    -- 3. Verify legacy single-column catalog_tables_file_id_fkey definition
    --    BEFORE dropping it (if present)
    -- =========================================================================
    IF EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_tables'
          AND c.conname = 'catalog_tables_file_id_fkey'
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
          AND t.relname = 'catalog_tables'
          AND c.conname = 'catalog_tables_file_id_fkey';

        IF v_contype IS DISTINCT FROM 'f'
           OR v_local_cols IS DISTINCT FROM ARRAY['file_id']::text[]
           OR v_ref_schema IS DISTINCT FROM 'public'
           OR v_ref_table IS DISTINCT FROM 'files'
           OR v_ref_cols IS DISTINCT FROM ARRAY['id']::text[]
           OR v_deltype IS DISTINCT FROM 'c'
        THEN
            RAISE EXCEPTION
                'Refusing to drop public.catalog_tables.catalog_tables_file_id_fkey because its definition does not match the expected legacy FK (contype=%, local_cols=%, ref=%.%(%), deltype=%, def=%).',
                v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_deltype, v_def;
        END IF;

        ALTER TABLE public.catalog_tables
            DROP CONSTRAINT catalog_tables_file_id_fkey;
    END IF;

    -- =========================================================================
    -- 4. Post-DDL sanity verification: participating columns remain NOT NULL
    --    and RLS remains enabled on public.files and public.catalog_tables
    -- =========================================================================
    FOR v_rec IN
        SELECT *
        FROM (
            VALUES
                ('files'::text,          'workspace_id'::text),
                ('files'::text,          'id'::text),
                ('catalog_tables'::text, 'workspace_id'::text),
                ('catalog_tables'::text, 'file_id'::text)
        ) AS expected(rel_name, col_name)
    LOOP
        SELECT a.attnotnull
        INTO v_col_notnull
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = v_rec.rel_name
          AND a.attname = v_rec.col_name
          AND a.attnum > 0
          AND NOT a.attisdropped;

        IF v_col_notnull IS DISTINCT FROM TRUE THEN
            RAISE EXCEPTION
                'Column public.%.% unexpectedly lost NOT NULL constraint after migration.',
                v_rec.rel_name, v_rec.col_name;
        END IF;
    END LOOP;

    SELECT t.relrowsecurity
    INTO v_files_rls
    FROM pg_class t
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'files';

    SELECT t.relrowsecurity
    INTO v_catalog_rls
    FROM pg_class t
    JOIN pg_namespace n ON n.oid = t.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'catalog_tables';

    IF v_files_rls IS DISTINCT FROM TRUE OR v_catalog_rls IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION
            'Row-Level Security must remain enabled on public.files (%) and public.catalog_tables (%).',
            v_files_rls, v_catalog_rls;
    END IF;
END
$$;

COMMIT;
