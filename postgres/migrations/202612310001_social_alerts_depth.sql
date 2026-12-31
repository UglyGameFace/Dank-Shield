-- Dank Shield: social alerts depth (Slice 2, 2026-12-31).
-- Additive, idempotent columns on dank_social_follows only:
-- per-follow alert message template, ping role, keyword include-list,
-- Twitch end-of-stream mode, and the tracked live-alert message state
-- used to live-update a Twitch alert and edit it into an ended summary
-- when the stream ends. No existing column or row is changed.
-- Apply explicitly via tools/migrate_social_alerts_depth_postgres.py;
-- the bot treats missing storage as "social alert storage not ready".
-- Rollback: alter table public.dank_social_follows
--             drop column if exists alert_template,
--             drop column if exists ping_role_id,
--             drop column if exists keywords,
--             drop column if exists twitch_end_mode,
--             drop column if exists live_message_id,
--             drop column if exists live_channel_id,
--             drop column if exists live_stream_id,
--             drop column if exists live_title;
alter table public.dank_social_follows
  add column if not exists alert_template text not null default '',
  add column if not exists ping_role_id bigint not null default 0,
  add column if not exists keywords text not null default '',
  add column if not exists twitch_end_mode text not null default 'summary',
  add column if not exists live_message_id bigint,
  add column if not exists live_channel_id bigint,
  add column if not exists live_stream_id text,
  add column if not exists live_title text not null default '';
