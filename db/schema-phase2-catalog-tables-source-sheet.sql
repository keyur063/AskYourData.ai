-- Phase 2 corrective migration — add nullable source_sheet column to
-- public.catalog_tables.
--
-- Apply order for fresh database deployments:
--   1. db/schema-lean.sql
--   2. db/schema-phase2-delta.sql
--   3. db/schema-phase2-catalog-tables-source-sheet.sql  (this file)
--   4. db/schema-phase2-relationships-workspace-fk.sql
--
-- Background:
--   Multi-sheet Excel ingestion and query execution (introduced in P2.1.2 /
--   commit 539eaf4) persist the exact original worksheet name in
--   public.catalog_tables.source_sheet (NULL for CSV tables, exact sheet name
--   for .xlsx tables). The column was applied to the live Supabase database
--   during Phase 2 development but was not yet recorded in db/*.sql.
--
-- Synchronization, verification & idempotency:
--   Verified against the live Supabase schema:
--     - Table: public.catalog_tables
--     - Column: source_sheet
--     - Data type: text (no length limit)
--     - Nullable: YES (attnotnull = false)
--     - Default: none (atthasdef = false, no pg_attrdef entry)
--     - No additional constraints or indexes
--
--   This migration adds source_sheet if absent and then verifies the exact
--   column definition in pg_attribute / pg_attrdef. If an existing
--   source_sheet column has an incompatible data type, is NOT NULL, defines a
--   default expression, or is a generated/identity column, a descriptive
--   exception is raised and the transaction is aborted.
--
--   Preserves all existing rows (both NULL and non-NULL source_sheet values),
--   RLS policies, constraints, and indexes.

BEGIN;

DO $$
DECLARE
    v_data_type    text;
    v_notnull      boolean;
    v_hasdef       boolean;
    v_default_expr text;
    v_is_identity  boolean;
    v_is_generated boolean;
BEGIN
    -- 1. Add source_sheet as nullable text with no explicit default if absent.
    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class t ON t.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'catalog_tables'
          AND a.attname = 'source_sheet'
          AND a.attnum > 0
          AND NOT a.attisdropped
    ) THEN
        ALTER TABLE public.catalog_tables
            ADD COLUMN source_sheet text;
    END IF;

    -- 2. Verify that the existing or newly created column matches the exact
    --    confirmed live Supabase schema definition.
    SELECT
        format_type(a.atttypid, a.atttypmod),
        a.attnotnull,
        (a.atthasdef OR d.oid IS NOT NULL),
        pg_get_expr(d.adbin, d.adrelid),
        (a.attidentity <> ''),
        (a.attgenerated <> '')
    INTO
        v_data_type,
        v_notnull,
        v_hasdef,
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
      AND t.relname = 'catalog_tables'
      AND a.attname = 'source_sheet'
      AND a.attnum > 0
      AND NOT a.attisdropped;

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Expected column public.catalog_tables.source_sheet was not found after creation.';
    END IF;

    IF v_data_type IS DISTINCT FROM 'text'
       OR v_notnull IS DISTINCT FROM FALSE
       OR v_hasdef IS DISTINCT FROM FALSE
       OR v_default_expr IS NOT NULL
       OR v_is_identity IS DISTINCT FROM FALSE
       OR v_is_generated IS DISTINCT FROM FALSE
    THEN
        RAISE EXCEPTION
            'Column public.catalog_tables.source_sheet has an incompatible definition (type=%, notnull=%, has_default=%, default=%, identity=%, generated=%). Expected nullable text with no default.',
            v_data_type, v_notnull, v_hasdef, v_default_expr, v_is_identity, v_is_generated;
    END IF;
END
$$;

COMMIT;
