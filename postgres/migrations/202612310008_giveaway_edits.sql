-- Dank Shield: giveaway edit-after-publish (remainders R1, 2026-12-31).
-- Additive, idempotent: one JSONB column on dank_giveaways holding the
-- edit history for a giveaway (newest last; each entry names the
-- editor, when the edit happened, and what changed, in plain words).
-- Existing rows take the empty-list default, which reproduces the
-- pre-edit behaviour exactly: no edits recorded, nothing shown.
-- Entries (dank_giveaway_entries) are not touched — an edit never
-- changes who has entered.
-- Apply explicitly via tools/migrate_giveaway_edits_postgres.py.
-- Rollback: alter table public.dank_giveaways
--             drop column if exists edit_history;
alter table public.dank_giveaways
  add column if not exists edit_history jsonb not null default '[]'::jsonb;
