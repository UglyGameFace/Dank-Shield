-- Dank Shield: social / stream alerts (G3, 2026-12-30).
-- dank_social_follows: one row per (guild, creator/feed a guild follows),
-- with the poll schedule, per-feed failure backoff state, and the newest
-- item id seen. dank_social_seen_items: the dedupe ledger — one row per
-- item ever claimed for a follow; the atomic claim-before-post insert is
-- what makes duplicate alerts impossible across restarts and re-polls.
-- Additive only. Apply explicitly via tools/migrate_social_alerts_postgres.py;
-- the bot treats missing tables as "social alert storage not ready" and
-- polls nothing.
-- Rollback: DROP TABLE public.dank_social_seen_items;
--           DROP TABLE public.dank_social_follows;
create table if not exists public.dank_social_follows (
  guild_id bigint not null,
  source_type text not null,
  source_key text not null,
  feed_url text not null default '',
  display_name text not null default '',
  created_by bigint not null default 0,
  last_seen_item_id text,
  last_polled_at timestamptz,
  next_poll_after timestamptz,
  consecutive_failures integer not null default 0,
  last_error text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (guild_id, source_type, source_key)
);

create index if not exists idx_dank_social_follows_due
  on public.dank_social_follows (next_poll_after);

create table if not exists public.dank_social_seen_items (
  guild_id bigint not null,
  source_type text not null,
  source_key text not null,
  item_id text not null,
  delivered boolean not null default false,
  claimed_at timestamptz not null default now(),
  primary key (guild_id, source_type, source_key, item_id)
);
