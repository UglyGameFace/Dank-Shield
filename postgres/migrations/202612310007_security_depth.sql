-- Security depth (deepening Slice 8, 2026-12-31).
--
-- Additive + idempotent: one new table holding the roles an AntiNuke
-- containment took from an actor, so staff can hand them back from
-- the incident post's Restore Roles button. Settings for panic
-- automation, acting raid mode and the honeypot live in the guild
-- config (security_depth_v1) — no columns needed anywhere else.
--
-- Rollback: drop table public.dank_quarantine_role_saves;

create table if not exists public.dank_quarantine_role_saves (
    guild_id bigint not null,
    user_id bigint not null,
    role_ids bigint[] not null default '{}',
    reason text not null default '',
    modlog_message_id bigint not null default 0,
    restored_at timestamptz,
    created_at timestamptz not null default now(),
    primary key (guild_id, user_id)
);

create index if not exists dank_quarantine_role_saves_pending_idx
    on public.dank_quarantine_role_saves (restored_at, modlog_message_id);
