-- It's 4:20 Somewhere: personal reminder lead time.
-- Members may choose a personal DM 0, 5, 10 or 15 minutes before 4:20.
-- Apply BEFORE deploying code that saves reminder_minutes: PostgREST upserts
-- naming a missing column fail, which would break personal saves.
-- Safe to rerun; never touches /toke sessions or the role heads-up waves
-- (dank_420_claim_role_waves keeps its fixed 5-minute heads-up).
alter table public.dank_somewhere_420_schedules
    add column if not exists reminder_minutes smallint not null default 0;

do $$
begin
    if not exists (
        select 1 from pg_constraint
         where conname = 'dank_420_reminder_minutes_check'
           and conrelid = 'public.dank_somewhere_420_schedules'::regclass
    ) then
        alter table public.dank_somewhere_420_schedules
            add constraint dank_420_reminder_minutes_check
            check (reminder_minutes in (0, 5, 10, 15));
    end if;
end;
$$;

-- Once-only reservation, before any Discord send. Identical to the live
-- definition in 20261022182000_dank_somewhere_420_schedules.sql except both
-- next_fire_at recomputations subtract the row's reminder_minutes, so a
-- claimed personal reminder re-arms for the same lead time the next day.
-- Guild rows always store reminder_minutes = 0, so daily announcements
-- still fire at 4:20 sharp.
create or replace function public.dank_420_claim_due(p_limit integer default 16)
returns setof public.dank_somewhere_420_schedules
language plpgsql security invoker set search_path = public
as $$
begin
    if p_limit < 1 or p_limit > 25 then
        raise exception 'Invalid 4:20 claim batch size';
    end if;

    -- Skip late messages rather than waking people hours after the event.
    -- This also heals old downtime; any skipped day is explicitly consumed.
    update public.dank_somewhere_420_schedules s
       set last_local_date = (s.next_fire_at at time zone s.timezone)::date,
           next_fire_at = (((s.next_fire_at at time zone s.timezone)::date
                            + 1 + time '16:20') at time zone s.timezone)
                          - make_interval(mins => s.reminder_minutes),
           updated_at = now()
     where s.enabled and s.next_fire_at < now() - interval '3 minutes';

    return query
    with eligible as (
        select s.id from public.dank_somewhere_420_schedules s
         where s.enabled
           and s.next_fire_at <= now()
           and s.next_fire_at >= now() - interval '3 minutes'
           and s.last_local_date is distinct from
               (s.next_fire_at at time zone s.timezone)::date
         order by s.next_fire_at, s.id
         for update skip locked
         limit p_limit
    )
    update public.dank_somewhere_420_schedules s
       set last_local_date = (s.next_fire_at at time zone s.timezone)::date,
           next_fire_at = (((s.next_fire_at at time zone s.timezone)::date
                            + 1 + time '16:20') at time zone s.timezone)
                          - make_interval(mins => s.reminder_minutes),
           last_claimed_at = now(), updated_at = now()
      from eligible e where s.id = e.id
    returning s.*;
end;
$$;
revoke all on function public.dank_420_claim_due(integer) from public, anon, authenticated;
grant execute on function public.dank_420_claim_due(integer) to service_role;

comment on column public.dank_somewhere_420_schedules.reminder_minutes is
  'Personal DM lead time in minutes before 4:20: one of 0, 5, 10, 15. Guild rows always store 0.';
