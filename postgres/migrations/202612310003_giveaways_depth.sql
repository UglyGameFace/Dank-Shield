-- Dank Shield: giveaways depth (deepening Slice 4, 2026-12-31).
-- Additive, idempotent columns on dank_giveaways only:
-- ignored roles (members holding one cannot enter), bonus entries by
-- role (JSONB map of role id -> extra entries, applied as draw
-- weights), winner role + winner-DM toggle (applied when winners are
-- drawn), scheduled start (starts_at + the new 'scheduled' status),
-- and a minimum Dank level for entry. Existing rows take the
-- defaults, which reproduce the pre-depth behaviour exactly: no
-- ignored roles, no bonuses, no winner role, winner DMs on, no
-- scheduled start, no level requirement.
-- Apply explicitly via tools/migrate_giveaways_depth_postgres.py.
-- Rollback: alter table public.dank_giveaways
--             drop column if exists ignored_role_ids,
--             drop column if exists bonus_entries,
--             drop column if exists winner_role_id,
--             drop column if exists dm_winners,
--             drop column if exists starts_at,
--             drop column if exists min_level;
alter table public.dank_giveaways
  add column if not exists ignored_role_ids bigint[] not null default '{}',
  add column if not exists bonus_entries jsonb not null default '{}'::jsonb,
  add column if not exists winner_role_id bigint not null default 0,
  add column if not exists dm_winners boolean not null default true,
  add column if not exists starts_at timestamptz,
  add column if not exists min_level integer not null default 0;

create index if not exists idx_dank_giveaways_starts
  on public.dank_giveaways (status, starts_at);
