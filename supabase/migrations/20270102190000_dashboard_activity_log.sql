-- Dashboard-change audit log (second-wave Slice 3, 2027-01-02).
--
-- One row per mutating dashboard command the bot-command worker
-- completes or fails: who (actor_id = the queue row's requested_by),
-- what (action), the requested change (changes jsonb — the settings
-- patch / params the dashboard sent), the read-back after-state for
-- settings saves (after jsonb), and the outcome. The worker writes
-- best-effort; until this migration is applied the fetch action falls
-- back to deriving the same entries from bot_commands history, so
-- nothing breaks pre-migration.
--
-- Applying migrations is owner-dispatched ("Deploy Supabase
-- migrations" workflow); this file is inert until that runs.

create table if not exists public.dashboard_activity_log (
    id uuid primary key default gen_random_uuid(),
    guild_id text not null,
    actor_id text,
    action text not null,
    status text not null default 'completed',
    changes jsonb not null default '{}'::jsonb,
    after jsonb,
    error text,
    created_at timestamptz not null default now(),
    constraint dashboard_activity_log_status_check
        check (status in ('completed', 'failed'))
);

create index if not exists dashboard_activity_log_guild_created_idx
    on public.dashboard_activity_log (guild_id, created_at desc);

alter table public.dashboard_activity_log enable row level security;
revoke all on table public.dashboard_activity_log
    from public, anon, authenticated, service_role;
grant select, insert, update, delete
    on table public.dashboard_activity_log to service_role;

comment on table public.dashboard_activity_log is
    'Dashboard-change audit log: one row per mutating bot_commands action, written by the bot-command worker.';
