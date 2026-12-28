-- Phase 2 corrective migration (P2.2.1) — enforce workspace-scoped foreign keys
-- on public.relationships.
--
-- Apply order for fresh database deployments:
--   1. db/schema-lean.sql
--   2. db/schema-phase2-delta.sql
--   3. db/schema-phase2-relationships-workspace-fk.sql  (this file)
--
-- Background:
--   In db/schema-phase2-delta.sql, relationships.source_table_id and
--   relationships.target_table_id referenced catalog_tables(id) alone. Because
--   PostgreSQL foreign key checks bypass RLS, a user authenticated to
--   workspace A could satisfy ws_isolation_relationships with
--   relationships.workspace_id = workspace A while referencing a
--   catalog_tables.id belonging to workspace B.
--
--   Replacing the single-column foreign keys with composite foreign keys
--   (workspace_id, source_table_id) and (workspace_id, target_table_id)
--   referencing public.catalog_tables (workspace_id, id) ON DELETE CASCADE
--   enforces cross-workspace relationship integrity at the database constraint
--   layer.
--
-- Synchronization, verification & idempotency:
--   The underlying DDL was already applied and regression-tested against the
--   live Supabase database during P2.2.1 manual security validation. This file
--   records the authoritative corrective migration without rewriting previously
--   applied migrations.
--
--   Existing constraints are NEVER accepted solely by name: every required
--   constraint (whether pre-existing or newly created) is verified against
--   pg_constraint for exact constraint type, local columns and column order,
--   referenced table and columns (for foreign keys), ON DELETE CASCADE action
--   (confdeltype = 'c'), and validated status (convalidated = true). Any
--   mismatch or unvalidated constraint raises an exception and aborts the
--   transaction before legacy single-column foreign keys are dropped.
--
-- Preserved schema guarantees (untouched by this migration):
--   - Existing RLS enablement and policies (ws_isolation_catalog_tables,
--     ws_isolation_relationships)
--   - Primary keys on public.catalog_tables and public.relationships
--   - Confidence bounds check: check (confidence >= 0 and confidence <= 1)
--   - Directional uniqueness: unique (source_table_id, source_column,
--     target_table_id, target_column)
--   - Workspace FK on relationships(workspace_id) ON DELETE CASCADE
--   - Cascading deletion when referenced catalog_tables rows are deleted

BEGIN;

DO $$
DECLARE
    v_contype     text;
    v_validated   boolean;
    v_deltype     text;
    v_local_cols  text[];
    v_ref_schema  text;
    v_ref_table   text;
    v_ref_cols    text[];
    v_def         text;
BEGIN
    -- =========================================================================
    -- 1. Ensure and verify catalog_tables_workspace_id_id_key:
    --    UNIQUE (workspace_id, id) on public.catalog_tables (validated)
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_tables'
          AND c.conname = 'catalog_tables_workspace_id_id_key'
    ) THEN
        ALTER TABLE public.catalog_tables
            ADD CONSTRAINT catalog_tables_workspace_id_id_key
            UNIQUE (workspace_id, id);
    END IF;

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
      AND t.relname = 'catalog_tables'
      AND c.conname = 'catalog_tables_workspace_id_id_key';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.catalog_tables.catalog_tables_workspace_id_id_key was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'u'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_validated IS DISTINCT FROM TRUE
    THEN
        RAISE EXCEPTION
            'Constraint public.catalog_tables.catalog_tables_workspace_id_id_key has an unexpected definition or is not validated (contype=%, local_cols=%, validated=%, def=%). Expected validated UNIQUE (workspace_id, id).',
            v_contype, v_local_cols, v_validated, v_def;
    END IF;

    -- =========================================================================
    -- 2. Ensure and verify relationships_source_workspace_fkey:
    --    FOREIGN KEY (workspace_id, source_table_id)
    --    REFERENCES public.catalog_tables (workspace_id, id)
    --    ON DELETE CASCADE (validated)
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'relationships'
          AND c.conname = 'relationships_source_workspace_fkey'
    ) THEN
        ALTER TABLE public.relationships
            ADD CONSTRAINT relationships_source_workspace_fkey
            FOREIGN KEY (workspace_id, source_table_id)
            REFERENCES public.catalog_tables (workspace_id, id)
            ON DELETE CASCADE;
    END IF;

    SELECT
        c.contype::text,
        c.convalidated,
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
    INTO v_contype, v_validated, v_deltype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_def
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_class rt ON rt.oid = c.confrelid
    LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'relationships'
      AND c.conname = 'relationships_source_workspace_fkey';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.relationships.relationships_source_workspace_fkey was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'f'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'source_table_id']::text[]
       OR v_ref_schema IS DISTINCT FROM 'public'
       OR v_ref_table IS DISTINCT FROM 'catalog_tables'
       OR v_ref_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_deltype IS DISTINCT FROM 'c'
       OR v_validated IS DISTINCT FROM TRUE
    THEN
        RAISE EXCEPTION
            'Constraint public.relationships.relationships_source_workspace_fkey has an unexpected definition or is not validated (contype=%, local_cols=%, ref=%.%(%), deltype=%, validated=%, def=%). Expected validated FOREIGN KEY (workspace_id, source_table_id) REFERENCES public.catalog_tables (workspace_id, id) ON DELETE CASCADE.',
            v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_deltype, v_validated, v_def;
    END IF;

    -- =========================================================================
    -- 3. Ensure and verify relationships_target_workspace_fkey:
    --    FOREIGN KEY (workspace_id, target_table_id)
    --    REFERENCES public.catalog_tables (workspace_id, id)
    --    ON DELETE CASCADE (validated)
    -- =========================================================================
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'relationships'
          AND c.conname = 'relationships_target_workspace_fkey'
    ) THEN
        ALTER TABLE public.relationships
            ADD CONSTRAINT relationships_target_workspace_fkey
            FOREIGN KEY (workspace_id, target_table_id)
            REFERENCES public.catalog_tables (workspace_id, id)
            ON DELETE CASCADE;
    END IF;

    SELECT
        c.contype::text,
        c.convalidated,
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
    INTO v_contype, v_validated, v_deltype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_def
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_class rt ON rt.oid = c.confrelid
    LEFT JOIN pg_namespace rn ON rn.oid = rt.relnamespace
    WHERE n.nspname = 'public'
      AND t.relname = 'relationships'
      AND c.conname = 'relationships_target_workspace_fkey';

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected constraint public.relationships.relationships_target_workspace_fkey was not found after creation.';
    END IF;

    IF v_contype IS DISTINCT FROM 'f'
       OR v_local_cols IS DISTINCT FROM ARRAY['workspace_id', 'target_table_id']::text[]
       OR v_ref_schema IS DISTINCT FROM 'public'
       OR v_ref_table IS DISTINCT FROM 'catalog_tables'
       OR v_ref_cols IS DISTINCT FROM ARRAY['workspace_id', 'id']::text[]
       OR v_deltype IS DISTINCT FROM 'c'
       OR v_validated IS DISTINCT FROM TRUE
    THEN
        RAISE EXCEPTION
            'Constraint public.relationships.relationships_target_workspace_fkey has an unexpected definition or is not validated (contype=%, local_cols=%, ref=%.%(%), deltype=%, validated=%, def=%). Expected validated FOREIGN KEY (workspace_id, target_table_id) REFERENCES public.catalog_tables (workspace_id, id) ON DELETE CASCADE.',
            v_contype, v_local_cols, v_ref_schema, v_ref_table, v_ref_cols, v_deltype, v_validated, v_def;
    END IF;

    -- =========================================================================
    -- 4. Drop legacy single-column foreign keys ONLY after all three
    --    replacement constraints have been verified.
    -- =========================================================================
    ALTER TABLE public.relationships
        DROP CONSTRAINT IF EXISTS relationships_source_table_id_fkey,
        DROP CONSTRAINT IF EXISTS relationships_target_table_id_fkey;
END
$$;

COMMIT;
