-- Dank Shield: giveaways (G7, 2026-12-30).
-- dank_giveaways: one row per giveaway (prize, channel/message of the
-- entry post, host, winner count, optional required role, end time,
-- status, drawn winners). dank_giveaway_entries: one row per member
-- entry; the primary key (giveaway_id, user_id) is what makes a second
-- entry by the same member impossible, across restarts and races.
-- Giveaways and entries live in Postgres (not guild config) because
-- they are written concurrently by button presses, must survive
-- restarts, and a giveaway whose end time passed while the bot was
-- down must still be drawn on startup — the runtime reconciles from
-- these rows.
-- Additive only. Apply explicitly via tools/migrate_giveaways_postgres.py;
-- the bot treats missing tables as "giveaway storage not ready" and
-- refuses to create or enter giveaways in that case (fail closed).
-- Rollback: DROP TABLE public.dank_giveaway_entries;
--           DROP TABLE public.dank_giveaways;
create table if not exists public.dank_giveaways (
  giveaway_id bigint generated always as identity primary key,
  guild_id bigint not null,
  channel_id bigint not null default 0,
  message_id bigint not null default 0,
  host_id bigint not null default 0,
  prize text not null,
  winner_count integer not null default 1,
  required_role_id bigint not null default 0,
  ends_at timestamptz not null,
  status text not null default 'active',
  winners bigint[] not null default '{}',
  created_at timestamptz not null default now(),
  ended_at timestamptz
);

create index if not exists idx_dank_giveaways_guild_status
  on public.dank_giveaways (guild_id, status);

create index if not exists idx_dank_giveaways_due
  on public.dank_giveaways (status, ends_at);

create table if not exists public.dank_giveaway_entries (
  giveaway_id bigint not null references public.dank_giveaways (giveaway_id) on delete cascade,
  guild_id bigint not null,
  user_id bigint not null,
  entered_at timestamptz not null default now(),
  primary key (giveaway_id, user_id)
);

create index if not exists idx_dank_giveaway_entries_guild
  on public.dank_giveaway_entries (guild_id, giveaway_id);
