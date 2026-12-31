-- Dank Shield: analytics depth (deepening Slice 5, 2026-12-31).
-- Additive, idempotent: the event ledger gains the message author's
-- id (user_id, default 0 = unknown), and a per-member daily
-- aggregate table appears next to the per-channel one. The rollup
-- fills the member table from the ledger exactly like the channel
-- rows. Events recorded before this migration carry user_id 0 and
-- are left out of member totals — member counting starts when this
-- ships; nothing is backfilled or guessed.
-- Apply explicitly via tools/migrate_analytics_depth_postgres.py.
-- Rollback: drop table if exists public.dank_analytics_member_daily;
--           alter table public.dank_analytics_events
--             drop column if exists user_id;
alter table public.dank_analytics_events
  add column if not exists user_id bigint not null default 0;

create table if not exists public.dank_analytics_member_daily (
  guild_id bigint not null,
  day date not null,
  user_id bigint not null,
  messages integer not null default 0,
  updated_at timestamptz not null default now(),
  primary key (guild_id, day, user_id)
);
