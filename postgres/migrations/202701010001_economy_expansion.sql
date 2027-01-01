-- Dank Shield: economy expansion (2027-01-01).
-- Owner-approved economy completion: in-place panel refresh needs no
-- schema, but Weekly / Work claims and store descriptions / stock do:
-- * dank_economy_balances gains last_weekly_day (one Weekly claim per
--   rolling 7 days) and last_work_at (the Work cooldown), enforced by
--   the same atomic UPDATE ... WHERE guards as daily / pay.
-- * dank_economy_store_items gains description (plain text a manager
--   writes for the item, default '') and stock (NULL = unlimited;
--   a number = that many left, decremented atomically on buy).
-- Additive only, every column nullable or defaulted, so existing rows
-- keep working unchanged. Apply explicitly via
-- tools/migrate_economy_expansion_postgres.py; until it is applied
-- the bot's economy reads fail closed ("economy storage not ready")
-- and no money moves.
-- Rollback: ALTER TABLE public.dank_economy_balances
--             DROP COLUMN IF EXISTS last_weekly_day,
--             DROP COLUMN IF EXISTS last_work_at;
--           ALTER TABLE public.dank_economy_store_items
--             DROP COLUMN IF EXISTS description,
--             DROP COLUMN IF EXISTS stock;
alter table public.dank_economy_balances
  add column if not exists last_weekly_day date,
  add column if not exists last_work_at timestamptz;

alter table public.dank_economy_store_items
  add column if not exists description text not null default '',
  add column if not exists stock bigint;
