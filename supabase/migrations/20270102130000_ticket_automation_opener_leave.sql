-- Dank Shield ticket automation: optional auto-close when the ticket
-- opener leaves the server (Slice 2 of the second-wave competitor-gaps
-- programme, 2027-01-02). Opt-in per guild, default off: existing guilds
-- keep exactly their current behaviour until staff turn it on.

alter table public.ticket_automation_settings
    add column if not exists close_on_opener_leave_enabled boolean not null default false;
