-- Dank Shield: voice sweep (deepening Slice 6, 2026-12-31).
-- Additive, idempotent. Three new tables, all filled by the shared
-- voice-activity tracker / earned-XP award paths:
--   dank_analytics_voice_daily  — whole voice minutes per
--     (guild, day, channel, member); the AFK channel never counts.
--   dank_leveling_weekly        — earned XP gains per (guild,
--     Monday week start, member) for the weekly leaderboard; staff
--     XP corrections are never recorded as gains.
--   dank_leveling_weekly_posts  — one claim row per (guild, week)
--     so the weekly winners post happens exactly once.
-- Counting starts when this ships; nothing is backfilled.
-- Apply explicitly via tools/migrate_voice_sweep_postgres.py.
-- Rollback: drop table if exists public.dank_leveling_weekly_posts;
--           drop table if exists public.dank_leveling_weekly;
--           drop table if exists public.dank_analytics_voice_daily;
create table if not exists public.dank_analytics_voice_daily (
  guild_id bigint not null,
  day date not null,
  channel_id bigint not null,
  user_id bigint not null,
  minutes integer not null default 0,
  updated_at timestamptz not null default now(),
  primary key (guild_id, day, channel_id, user_id)
);

create table if not exists public.dank_leveling_weekly (
  guild_id bigint not null,
  week_start date not null,
  user_id bigint not null,
  xp_gained integer not null default 0,
  updated_at timestamptz not null default now(),
  primary key (guild_id, week_start, user_id)
);

create table if not exists public.dank_leveling_weekly_posts (
  guild_id bigint not null,
  week_start date not null,
  posted_at timestamptz not null default now(),
  primary key (guild_id, week_start)
);
