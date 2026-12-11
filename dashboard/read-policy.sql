-- What anyone on the internet may read of the copy of the ledger (README, "A durable copy"), through
-- the project's publishable key. Applied by hand, as the database's owner; it can be applied again.
--
-- The page is public: it needs no sign-in. Nobody reads the tables themselves. org/store.py makes
-- them with row level security and no policy, and this file takes away any policy and grant an
-- earlier version gave. What is read is the dash_* views below: the columns the page shows and no
-- others (no machine samples, transcript paths, per-model token counts, KPI commands or ledger
-- path), with IPv4 addresses in the written text replaced by "[address]". The views run as their
-- owner, so they see every row; a visitor may only select from them.
--
-- Supabase's default privileges grant anon and authenticated everything on a new relation in
-- public, and a view over one table can be written through. So each view is stripped of every
-- right and given select alone, last, every time this file is applied. Check after applying:
--   begin; set local role anon; update public.dash_runs set state = state; rollback;
-- must fail with "permission denied".
--
-- To go back to the reader list, apply this file as it was at fec8bfc and drop the views.

do $d$
declare t text;
begin
  foreach t in array array['org_runs','org_tasks','org_turns','org_sessions','org_programs','org_samples','org_calls','org_heartbeat','org_kpis','org_kpi_points'] loop
    if to_regclass('public.' || t) is not null then
      execute format('revoke all on public.%I from anon, authenticated', t);
      execute format('drop policy if exists org_read on public.%I', t);
    end if;
  end loop;
end $d$;

-- The heartbeat's `programs` (a list of keys: what `org program` lists, the page's tabs) is made by
-- org/store.py on its first pass after `org upgrade`; added here too, so that this file can be applied
-- first. It is the view's last column: create or replace view may only add columns at the end.
alter table public.org_heartbeat add column if not exists programs jsonb;
-- The same for each program's venture and the repositories its tasks name (the page's top-level tabs
-- and its footer's links), made by org/store.py from schema 5.
alter table public.org_programs add column if not exists venture text;
alter table public.org_programs add column if not exists repos jsonb;

create or replace function public.dash_text(x text) returns text
  language sql immutable set search_path = ''
  as $f$ select regexp_replace(x, '\m\d{1,3}(\.\d{1,3}){3}\M', '[address]', 'g') $f$;

create or replace view public.dash_runs as
  select run_id, spec_id, program, public.dash_text(title) as title, state, created_at, dispatched_at,
         finished_at, cost_usd, cost_cap_usd, expect_usd, expect_hours, elapsed_s, model,
         public.dash_text(result) as result
  from public.org_runs;
create or replace view public.dash_tasks as
  select spec_id, program, public.dash_text(title) as title, status, needs, runs, spent_usd, hours,
         expect_usd, expect_hours, public.dash_text(result) as result, updated_at
  from public.org_tasks;
create or replace view public.dash_turns as
  select turn, program, started_at, ended_at, public.dash_text(why) as why, outcome, cost_usd, model,
         public.dash_text(did) as did, public.dash_text(reason) as reason, updated_at
  from public.org_turns;
create or replace view public.dash_sessions as
  select id, at, kind, program, model, cost_usd, public.dash_text(what) as what
  from public.org_sessions;
create or replace view public.dash_programs as
  select program, name, window_start, window_end, share_usd, usd_share, share_slot_hours, slot_share,
         spent_usd, runs_usd, turns_usd, committed_usd, slot_hours, running, queued, held,
         public.dash_text(measure) as measure, updated_at, venture, repos
  from public.org_programs;
create or replace view public.dash_heartbeat as
  select at, machine, release, public.dash_text(loop) as loop, programs
  from public.org_heartbeat;

do $d$
begin
  if to_regclass('public.org_kpis') is not null then
    create or replace view public.dash_kpis as
      select program, kpi, ord, tier, name, unit, better, public.dash_text(description) as description,
             series, computed, project, definition_commit, updated_at
      from public.org_kpis;
  end if;
  if to_regclass('public.org_kpi_points') is not null then
    create or replace view public.dash_kpi_points as
      select program, kpi, series, at, value, run, commit, public.dash_text(note) as note, project,
             definition_commit, measured_at
      from public.org_kpi_points;
  end if;
end $d$;

do $d$
declare v text;
begin
  foreach v in array array['dash_runs','dash_tasks','dash_turns','dash_sessions','dash_programs','dash_heartbeat','dash_kpis','dash_kpi_points'] loop
    if to_regclass('public.' || v) is not null then
      execute format('revoke all on public.%I from public, anon, authenticated', v);
      execute format('grant select on public.%I to anon, authenticated', v);
    end if;
  end loop;
end $d$;
-- A view's functions are checked against the reader, not the view's owner.
revoke all on function public.dash_text(text) from public;
grant execute on function public.dash_text(text) to anon, authenticated;
