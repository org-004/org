# The page on the internet

A static page that signs in with GitHub through Supabase and reads the copy of the ledger kept
there (README, "A durable copy"). It is view only: it has no button that changes anything, and
the database grants a signed-in reader `select` and nothing else. It is not `org dash`, the local
page that can approve and stop.

- **Where.** GitHub Pages, published from this directory by `.github/workflows/dashboard.yml` on
  every push to `main` that touches it.
- **What it shows.** The budget cycles with what each cost (a click chooses one), then a view
  chosen by tab, kept in the address (`#overview`, `#<program>`). Overview: the chosen cycle's
  spend against each program's share, each program's KPIs as latest values, and runs that name no
  program. A program's view: its spend in the cycle, a graph over time of each of its KPIs with
  the KPI's description below it and its values as a table, its task graph (active chains, those
  with a task planned, queued, held or running, above finished ones) with its table, its runs and
  its manager's turns. It reads again once a minute.
- **KPIs** are read from `org_kpis` (one row a KPI: program, name, unit, which way is better,
  description, series) and `org_kpi_points` (one row a value: when, series, value, run, note).
  Until those tables exist, or a program has no row there, its view says no KPI is computed. Each point shows the commit it measured (short sha) in the tooltip and the table. The platform's own KPIs (slot-hours, idle gap, dollars per done run) are computed by `org` from the ledger, one point a UTC day, and arrive as rows like any other (`computed` = `per_day` draws them as columns).
- **Who sees it.** The page and its script are public; the rows are not. `read-policy.sql` is the
  policy: a GitHub account listed in `public.org_readers`. Anyone else who signs in is told that
  the database returned nothing.
- **`config.js`** names the Supabase project and its publishable key, which is made to be public.
- **The two libraries** (supabase-js, Mermaid) come from jsdelivr at a fixed version and are
  pinned by hash; the page's content security policy lets it talk to the project and to nothing
  else. What the page shows was written by managers and engineers, so it is set as text.

In the Supabase project, the page's address must be among Authentication → URL Configuration →
Redirect URLs, or a sign-in returns to the project's Site URL instead of here.

## Trying a change

Without a browser on the machine, in a container that has Chromium:

    python3 -m http.server 8000 --bind 127.0.0.1 &
    chromium --headless=new --no-sandbox --virtual-time-budget=20000 \
      --screenshot=shot.png "http://127.0.0.1:8000/index.html?fixture=fixture.json"

`?fixture=<file>` is honoured only on localhost: a JSON object with the tables the page reads
(`org_runs`, `org_tasks`, `org_turns`, `org_sessions`, `org_programs`, `org_heartbeat`, and
`org_kpis`, `org_kpi_points` when there are any) stands in for the database, and no sign-in is
asked. A one-file preview may instead set `window.ORG_FIXTURE` to that object in an inline script
before `app.js`; the published page's content security policy runs no inline script, so there it
cannot be set. Do not commit a dump of the real tables.

## Limits

- The newest 1,000 rows of each table are read; older ones are not shown.
- A cycle is seven days counted from the newest window start in `org_programs`. A run is counted
  in the cycle it was dispatched in, whole, even when it ran across the boundary.
- A task has no date of its own: it is shown in the cycle its runs were dispatched in, and in
  the current one while it has no run.
- Shares, slot-hours and what is committed are known only for cycles that had programs.
