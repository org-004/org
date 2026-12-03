-- Who may read the copy of the ledger through the project's public key (README, "A durable copy").
-- Applied once by hand, as the database's owner; it can be applied again. org/store.py makes the
-- tables with row level security and no policy, so until this is applied nobody reads anything.
--
-- A signed-in user reads the ten tables when the GitHub account they signed in with is in
-- public.org_readers, and nobody can write through the public key. A reader is added with
--   insert into public.org_readers (github_id, login) values ('<the account's numeric id>', '<its login>');
-- The id, not the login, is what is checked: a login can be renamed and taken by someone else.
create table if not exists public.org_readers (github_id text primary key, login text not null, note text, added_at timestamptz not null default now());
alter table public.org_readers enable row level security;
revoke all on public.org_readers from anon, authenticated;
create or replace function public.org_can_read() returns boolean
  language sql stable security definer set search_path = ''
  as $f$ select exists (select 1 from auth.identities i join public.org_readers r on r.github_id = i.provider_id
                        where i.user_id = (select auth.uid()) and i.provider = 'github') $f$;
revoke all on function public.org_can_read() from public, anon;
grant execute on function public.org_can_read() to authenticated;
do $d$
declare t text;
begin
  foreach t in array array['org_runs','org_tasks','org_turns','org_sessions','org_programs','org_samples','org_calls','org_heartbeat','org_kpis','org_kpi_points'] loop
    execute format('revoke all on public.%I from anon, authenticated', t);
    execute format('grant select on public.%I to authenticated', t);
    execute format('drop policy if exists org_read on public.%I', t);
    execute format('create policy org_read on public.%I for select to authenticated using ((select public.org_can_read()))', t);
  end loop;
end $d$;
