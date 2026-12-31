-- Dank Shield: backups depth (deepening Slice 7, 2026-12-31).
-- Additive, idempotent:
--   * dank_server_backups gains `pinned` (default false). Pinned
--     backups are never deleted by the per-guild rotation and do
--     not count toward its 10-backup cap.
--   * dank_member_role_snapshots stores the role ids a member held
--     when they left a guild, so the recovery runtime can hand them
--     back if the member rejoins and the guild's re-apply toggle
--     (member_recovery_settings_v1) is on.
-- Apply explicitly via tools/migrate_backups_depth_postgres.py.
-- Rollback: drop table if exists public.dank_member_role_snapshots;
--           alter table public.dank_server_backups
--             drop column if exists pinned;
alter table public.dank_server_backups
  add column if not exists pinned boolean not null default false;

create table if not exists public.dank_member_role_snapshots (
  guild_id bigint not null,
  user_id bigint not null,
  role_ids bigint[] not null default '{}',
  updated_at timestamptz not null default now(),
  primary key (guild_id, user_id)
);
