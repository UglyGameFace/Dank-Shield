-- Dank Shield: member leveling / XP ledger (G1, 2026-12-30).
-- One row per (guild, member): total XP, last award time (anti-farm
-- cooldown), and a member opt-out flag. Additive only: creates one new
-- table plus its leaderboard index. Apply explicitly via
-- tools/migrate_leveling_postgres.py; the bot treats a missing table as
-- "leveling storage not ready" and awards nothing.
-- Rollback: DROP TABLE public.dank_member_levels.
create table if not exists public.dank_member_levels (
  guild_id bigint not null,
  user_id bigint not null,
  xp bigint not null default 0,
  last_award_at timestamptz,
  opted_out boolean not null default false,
  updated_at timestamptz not null default now(),
  primary key (guild_id, user_id)
);

create index if not exists idx_dank_member_levels_guild_xp
  on public.dank_member_levels (guild_id, xp desc, user_id asc);
