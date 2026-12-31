-- Dank Shield: starboard (G6, 2026-12-30).
-- dank_starboard_posts: one row per (guild, original message) that has
-- been posted to the starboard — the dedupe mapping. The atomic
-- claim-before-post insert is what makes duplicate starboard posts
-- impossible across concurrent reaction events and restarts; the
-- stored starboard_message_id lets later reaction growth EDIT the
-- existing post's count instead of reposting.
-- Per-guild starboard settings (enabled, channel, emoji, threshold)
-- live in the canonical guild config (starboard_settings_v1), not here.
-- Additive only. Apply explicitly via tools/migrate_starboard_postgres.py;
-- the bot treats a missing table as "starboard storage not ready" and
-- posts nothing.
-- Rollback: DROP TABLE public.dank_starboard_posts;
create table if not exists public.dank_starboard_posts (
  guild_id bigint not null,
  original_message_id bigint not null,
  original_channel_id bigint not null default 0,
  starboard_message_id bigint not null default 0,
  star_count integer not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (guild_id, original_message_id)
);
