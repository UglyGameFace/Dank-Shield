-- Dank Shield: economy / store (G8, 2026-12-30).
-- dank_economy_balances: one row per (guild, member): the balance
-- (never negative — enforced by a CHECK plus atomic
-- UPDATE ... WHERE balance >= amount debits), the last pay time
-- (pay cooldown), and the last daily-claim day (the UTC server day,
-- the same day definition the analytics rollup uses).
-- dank_economy_store_items: one row per store item a server manager
-- created (name, price, optional role granted on buy).
-- dank_economy_audit: one row per recorded money movement a person
-- caused on purpose — staff balance adjusts (who, whom, how much,
-- when), pays, daily claims, and store buys.
-- Balances are written concurrently by button presses, so they live
-- in Postgres (not guild config) and must survive restarts, exactly
-- like the leveling / giveaway ledgers. Per-guild settings (currency
-- name, amounts, caps) live in guild config under economy_settings_v1.
-- Additive only. Apply explicitly via tools/migrate_economy_postgres.py;
-- the bot treats missing tables as "economy storage not ready" and
-- moves no money in that case (fail closed).
-- Rollback: DROP TABLE public.dank_economy_audit;
--           DROP TABLE public.dank_economy_store_items;
--           DROP TABLE public.dank_economy_balances;
create table if not exists public.dank_economy_balances (
  guild_id bigint not null,
  user_id bigint not null,
  balance bigint not null default 0 check (balance >= 0),
  last_pay_at timestamptz,
  last_daily_day date,
  updated_at timestamptz not null default now(),
  primary key (guild_id, user_id)
);

create table if not exists public.dank_economy_store_items (
  item_id bigint generated always as identity primary key,
  guild_id bigint not null,
  name text not null,
  price bigint not null check (price > 0),
  role_id bigint not null default 0,
  created_by bigint not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists idx_dank_economy_items_guild
  on public.dank_economy_store_items (guild_id, item_id);

create table if not exists public.dank_economy_audit (
  audit_id bigint generated always as identity primary key,
  guild_id bigint not null,
  actor_id bigint not null,
  target_id bigint not null,
  amount bigint not null,
  kind text not null,
  created_at timestamptz not null default now()
);

create index if not exists idx_dank_economy_audit_guild
  on public.dank_economy_audit (guild_id, created_at desc);
