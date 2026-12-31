-- Dank Shield: historical analytics (G5, 2026-12-30).
-- dank_analytics_events: the raw event ledger — one row per counted
-- event (a message, a join, a leave), keyed by a unique event_key so
-- the same event can never be recorded twice. dank_analytics_daily:
-- one row per (guild, day, channel); channel_id 0 is the guild-level
-- row that carries joins/leaves. dank_analytics_hourly: one row per
-- (guild, day, hour) with that hour's message count. The daily and
-- hourly tables are a rollup of the ledger: re-running a day's rollup
-- recomputes them from the ledger and replaces them with the same
-- absolute values, so a re-run changes nothing twice.
-- Voice minutes are NOT tracked: there is no generic voice-activity
-- hook in the codebase (voice state is owned by toke sessions and
-- live captions), so no parallel voice tracker is built here.
-- Additive only. Apply explicitly via
-- tools/migrate_historical_analytics_postgres.py; the bot treats
-- missing tables as "analytics storage not ready" and counts nothing.
-- Rollback: DROP TABLE public.dank_analytics_hourly;
--           DROP TABLE public.dank_analytics_daily;
--           DROP TABLE public.dank_analytics_events;
create table if not exists public.dank_analytics_events (
  event_key text not null,
  guild_id bigint not null,
  channel_id bigint not null default 0,
  kind text not null,
  day date not null,
  hour smallint not null default 0,
  created_at timestamptz not null default now(),
  primary key (event_key)
);

create index if not exists idx_dank_analytics_events_guild_day
  on public.dank_analytics_events (guild_id, day);

create table if not exists public.dank_analytics_daily (
  guild_id bigint not null,
  day date not null,
  channel_id bigint not null default 0,
  messages integer not null default 0,
  joins integer not null default 0,
  leaves integer not null default 0,
  updated_at timestamptz not null default now(),
  primary key (guild_id, day, channel_id)
);

create table if not exists public.dank_analytics_hourly (
  guild_id bigint not null,
  day date not null,
  hour smallint not null,
  messages integer not null default 0,
  updated_at timestamptz not null default now(),
  primary key (guild_id, day, hour)
);
