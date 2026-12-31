-- Dank Shield: starboard depth (deepening Slice 3, 2026-12-31).
-- Additive, idempotent: one new column on dank_starboard_posts only.
-- author_id records who wrote the original starred message so the
-- starboard panel can show per-member star totals. Rows written
-- before this column existed keep the default 0 ("author unknown")
-- and are left out of the per-member totals — no row is rewritten
-- and no author is ever guessed.
-- Per-guild depth settings (channel ignore list, delete-below-
-- threshold toggle) live in the canonical guild config
-- (starboard_settings_v1), not here.
-- Apply explicitly via tools/migrate_starboard_depth_postgres.py.
-- Rollback: alter table public.dank_starboard_posts
--             drop column if exists author_id;
alter table public.dank_starboard_posts
  add column if not exists author_id bigint not null default 0;
