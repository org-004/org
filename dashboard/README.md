# The page on the internet

A static, public page that reads the copy of the ledger kept in Supabase (README, "A durable
copy"), with no sign-in. It is view only: it has no button that changes anything, and the
database grants a visitor `select` on a few views and nothing else. It is not `org dash`, the local
page that can approve and stop.

- **Where.** GitHub Pages, published from this directory by `.github/workflows/dashboard.yml` on
  every push to `main` that touches it.
- **What it shows.** The budget cycles with what each cost (a click chooses one), then a view
  chosen by tab, kept in the address (`#overview`, `#<venture>`, `#<venture>/<program>`). Overview:
  the chosen cycle's spend against each program's share, grouped by venture with each venture's
  total, each program's KPIs as latest values under its venture, and runs that name no program. A
  venture's view: whether it is active or paused, what its programs spent together, a tab for each
  of its programs, and its programs' spend and KPIs. A program's view, under its venture's: its spend in the cycle, a graph over time of each of its KPIs with
  the KPI's description below it and its values as a table, its task graph (active chains, those
  with a task planned, queued, held or running, above finished ones) with its table, its runs and
  its manager's turns. It reads again once a minute.
- **Ventures.** A venture is a group of programs, the owner's division of the work above programs:
  the `Venture` column of the table of shares (`directives/allocations.md`), carried on each
  program's row of `org_programs`. The top-level tabs are Overview and one a venture; the active
  ones come first. A venture whose programs all have a share of 0% is paused, and says so in its
  tab and at the top of its page; a program at 0% inside an active venture is marked paused too. A
  program with no venture is under "Other programs". An address from before ventures
  (`#rover-cell`) opens the program in its venture. The footer links each venture's repositories:
  those its programs' tasks name (`repos` on the same rows), none written into the page. A store
  without the column (before `org upgrade` installs schema 5), or a table without ventures, shows
  one tab a program, as before.
- **Tabs.** One a program `org program` lists (within its venture's tab when there are ventures), and the same for the overview's KPI cards: the `programs` list on the newest heartbeat (`org_heartbeat`, one value a pump pass) that has one. A removed program goes from them within a pass, with its rows kept: its spend line stays in the cycle's table as plain text. A database without the list shows every program any table names.
- **KPIs** are read from `org_kpis` (one row a KPI: program, name, unit, which way is better,
  description, series) and `org_kpi_points` (one row a value: when, series, value, run, note).
  Until those tables exist, or a program has no row there, its view says no KPI is computed. `org` writes both (org/kpi.py): projects' KPIs from the commands in their `kpi/kpis.json`, platform's from its ledger, one value a UTC day (`computed` "day", drawn as columns). A point that is a commit's shows its short sha in the tooltip and the table. A dashed series is a reference such as a floor: it is drawn flat across the chart at its latest value, and its earlier values are in the table only. A KPI of unit `%` is a share kept as a fraction from 0 to 1 and shown as a percentage, its axis ending at 100%; one of unit `of N` ends at N.
- **Who sees it.** Anyone. `read-policy.sql` is what they may read: the `dash_*` views, one a
  table, with the columns the page shows and IPv4 addresses in written text replaced. The tables
  themselves, the per-call and per-sample tables (`org_calls`, `org_samples`) and the transcripts
  bucket are not readable with the public key. Everything a manager or engineer writes into a
  result, a turn's summary or a KPI note is therefore published here: keep hosts, paths and
  anything else not meant for strangers out of them, as secrets already are (C5).
- **Abuse.** Anyone can call the views as often as they like with the public key. The worst they
  can do is load the database and spend its egress; they cannot write. If that happens, the
  project's API settings or a spend cap in Supabase are the brake.
- **`config.js`** names the Supabase project and its publishable key, which is made to be public.
- **The one library** (Mermaid) comes from jsdelivr at a fixed version and is pinned by hash; the
  database is read with `fetch`. The page's content security policy lets it talk to the project
  and to nothing else. What the page shows was written by managers and engineers, so it is set as text.

## Trying a change

Without a browser on the machine, in a container that has Chromium:

    python3 -m http.server 8000 --bind 127.0.0.1 &
    chromium --headless=new --no-sandbox --virtual-time-budget=20000 \
      --screenshot=shot.png "http://127.0.0.1:8000/index.html?fixture=fixture.json"

`?fixture=<file>` is honoured only on localhost: a JSON object with the tables the page reads
(`org_runs`, `org_tasks`, `org_turns`, `org_sessions`, `org_programs`, `org_heartbeat`, and
`org_kpis`, `org_kpi_points` when there are any) stands in for the database. A one-file preview may instead set `window.ORG_FIXTURE` to that object in an inline script
before `app.js`; the published page's content security policy runs no inline script, so there it
cannot be set. Do not commit a dump of the real tables.

`tests/dash_fixture.py` writes an invented fixture with two ventures, one paused
(`python3 tests/dash_fixture.py fixture.json`, `--no-ventures` for a store before them);
`tests/test_dash_page.py` runs the page on it in node.

## Limits

- The newest 1,000 rows of each table are read; older ones are not shown.
- A cycle is seven days counted from the newest window start in `org_programs`. A run is counted
  in the cycle it was dispatched in, whole, even when it ran across the boundary.
- A task has no date of its own: it is shown in the cycle its runs were dispatched in, and in
  the current one while it has no run.
- Shares, slot-hours and what is committed are known only for cycles that had programs.
