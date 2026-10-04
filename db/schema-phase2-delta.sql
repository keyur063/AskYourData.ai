-- Phase 2 schema delta — relationships table.
-- Applied to Supabase in P2.1.1 (before P2.1.2 development started).
-- This file is kept in the repo as the authoritative migration record.
--
-- Purpose: stores detected and manually-confirmed relationships between
-- catalog tables within a workspace. Used by:
--   - P2.2.x (relationship detection)
--   - P2.3.x (join compiler + planner context)
--   - P2.4.x (adversarial join fixtures)

create table if not exists relationships (
    id                  uuid primary key default gen_random_uuid(),
    workspace_id        uuid not null references workspaces(id) on delete cascade,

    -- Source side of the relationship
    source_table_id     uuid not null references catalog_tables(id) on delete cascade,
    source_column       text not null,

    -- Target side of the relationship
    target_table_id     uuid not null references catalog_tables(id) on delete cascade,
    target_column       text not null,

    -- Detection metadata
    confidence          numeric(4, 3) not null check (confidence >= 0 and confidence <= 1),
    detection_method    text not null default 'name_similarity',
                        -- 'name_similarity' | 'value_overlap' | 'manual'
    confirmed           boolean not null default false,

    created_at          timestamptz not null default now(),

    -- No duplicate relationships between the same column pair
    unique (source_table_id, source_column, target_table_id, target_column)
);

-- RLS: workspace isolation — same pattern as every other table.
alter table relationships enable row level security;

create policy ws_isolation_relationships on relationships
    using (public.is_workspace_member(workspace_id));
