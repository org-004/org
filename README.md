# org

A product manager and a team of engineers, each in a box of its own.

The manager runs by itself. After `org up` and with `loop.enabled` set, org wakes a headless
session of the manager when there is something to decide: it reads what engineers reported, writes
tasks, starts engineers, records what it did in its desk and sleeps again. You open `org talk` when
you want to say something. An engineer is an autonomous Claude Code session, alone in its own
container, that plans the work, executes it, and reports. While engineers work, the manager is also
a status page and a chat box that answers from what the engineers have written down, without
interrupting them.

Standard library Python around the `claude` CLI. No database: the state is files.

```
 your Mac: Lima and the org-host repository (org-vm, lima.yaml). Nothing of this one.
 ┌─────────────────────────────────────────────────────────────────────────────┐
 │ the VM            Debian 13. No Mac files. One port out: 127.0.0.1:8787     │
 │                                                                             │
 │  the org user     no sudo; holds the ledger (~/.org) and two tokens         │
 │    org talk       refine a task with you, confined to its desk              │
 │    org pump       starts queued runs, wakes the loop; a service of its own  │
 │    org dash       status page + chat, a service of this user                │
 │         │ copy the template / run a command in / delete      (incus)        │
 │         ▼                                                                   │
 │  org-eng-<run>    one unprivileged container per run, a copy of org-base    │
 │  org-eng-<run>    runner ─▶ claude -p: the task in one turn, or plan ▸ …    │
 │                   the internet, and one port of org-cache                   │
 │  org-cache        the build cache every engineer reads and writes           │
 └─────────────────────────────────────────────────────────────────────────────┘
```

The manager's side always initiates. An engineer never needs a route back, and reading a run's
state never touches the engineer's session.

Nothing in this repository runs on the Mac, and `bin/org` refuses to start there. Engineers run
with every permission bypassed and can change org itself, so the Mac's side is a separate
repository, `org-host`, kept in the owner's personal GitHub account, which the engineers' token
cannot reach.

[docs/design.md](docs/design.md) explains why it is built this way and what has been checked.

## Setup

The Mac's side is `org-host`: a Lima VM definition and the `org-vm` launcher. Its README says what
the VM can and cannot reach and how to make the two tokens. From that repository, on the Mac:

```sh
org-vm login           # asks for the two tokens and keeps them in the Keychain
org-vm up              # makes or starts the VM and hands it the tokens
org-vm install main    # in the VM: fetch org at a commit or branch and run `org up` there
org-vm talk
```

`org-vm <command>` runs `org <command>` in the VM as the `org` user, for every command that
`org-vm` does not keep for itself. It keeps `login`, `up`, `down`, `install`, `push`, `shell`,
`dash`, `info` and `destroy`. The commands in the rest of this file are written as they are
typed in the VM (`org-vm shell` gives a shell there); from the Mac, put `org-vm` where `org` is.

`org up` is what runs in the VM. It needs no root: the VM arrives with Incus installed, the `org`
user in the restricted `incus` group, and Claude Code's managed settings in `/etc`. It makes five
things, keeps any that already exist, and then runs `org doctor`:

| | What | Notes |
|---|---|---|
| a release | this copy of org, in `~/.local/share/org/releases/<commit>` | `current` points at the one in use and `~/.local/bin/org` at `current`; earlier releases stay on disk |
| Claude Code | installed for the `org` user when it is missing | for the manager's sessions; no login is made |
| `org-base` | the template: an unprivileged Incus container (Debian 13) with python3, git, gh, tmux, Docker and Claude Code, the tools `machines.incus.template` names, and no login in it | every engineer is a copy of it, and it is left stopped |
| `org-cache` | the build cache: an unprivileged Incus container (Debian 13) running `bazel-remote` 2.6.4 | left running; see [The build cache](#the-build-cache) |
| `org-dash.service` | the dashboard, a systemd service of the `org` user | restarted by every `org up`, so it runs the release just installed |

```sh
org up --owner <organization>   # the GitHub organization tasks may name repositories in
org up --slots 6                # engineers that may run at once (default 4)
org up --memory auto            # each engineer's memory: auto, none or a size such as 4GiB
org up --rebuild-template       # build a new template, copy it to the nodes that answer, make engineers copies of it
org up --port 9000              # the dashboard's port in the VM (default 8787)
```

`org-vm up` passes `--owner` and `--port` itself. The VM forwards one port to the Mac, the same
number on both sides, chosen when the VM is made (`ORG_VM_PORT`, default 8787); a dashboard
moved to another port with `org up --port` by hand is not reachable from the Mac.

`org down` stops the dashboard and nothing else: engineers keep running, the build cache keeps
running with what it holds, and `org up` brings the view of them back. Stopping the VM is
`org-vm down`, which stops every engineer with it.

Two tokens enter the VM, and nothing else of yours does:

| | What it is | What it can do |
|---|---|---|
| a Claude token | what `claude setup-token` prints | make model requests. It is documented as unable to fetch the account's claude.ai connectors |
| a GitHub token | a fine-grained token whose resource owner is one organization, with Contents read and write | read and push code in that organization's repositories. It cannot create a repository, change settings or edit workflow files |

`org-vm` pipes them in at every start, into `/run/org`, which is memory. They are never on the
VM's disk, so they are gone when the VM stops and `org-vm up` hands them in again. `org-vm` also
copies the Mac's git identity (a name and an address, not a login) into the VM.

`org login` only reports which of the three are in place. Nothing in the VM performs a browser
login or asks `gh` for one: a login made there would be the whole account, not the narrow pair.
`org doctor` fails if `~/.claude/.credentials.json` exists, because that file is such a login.

## The flow

```sh
org up                       # once; org-pump.service starts and pumps every ten seconds, the dashboard beside it
org config set loop.enabled true
org talk "this week, move the build time of acme/web down"     # whenever you want to say something
```

**What wakes the manager.** Every pump of the dashboard's service calls the loop (`org/loop.py`),
and a session of the manager, called a turn, starts only for one of these reasons, which is
written on the turn's line and in its message:

- `bootstrap`: no turn has ever run.
- `wake`: the time the last turn named has passed, or it named none, nothing is running or
  queued, and `loop.idle_wake_h` hours have passed.
- `settled`: a run has ended since the last turn started and no run is live or queued and able
  to start. It must be found so on two ticks at least `loop.settle_s` apart, so that a retry,
  a resume or a review that org is about to start is seen first.
- `trouble`: a run ended `failed` or `stopped`, a dispatch failed, or a queued run became held
  or paused, found on two ticks `loop.settle_s` apart. This wakes the manager while other runs
  still run. A run that ended `done` or `partial` beside live ones wakes nothing: that decision
  can wait for the others.
- `retry`: the last turn failed, or was stopped by a signal (an `org upgrade` that restarts the
  pump, a reboot), and it was the first such end in a row. The retry is given the ended turn's
  runs again, whatever else of the program is live or queued, and no other program's turn
  starts before it.

Never sooner than `loop.gap_min` minutes after the last turn ended, never while a turn runs,
while the loop is paused, at the brake, or when the money for turns is used (below). A time that
passed while the machine slept counts at the next pump.

**With programs** (the table of shares in the desk's `directives/allocations.md`, see "Programs"
under "Tasks") every turn belongs to one program, and each program's manager is woken for its
own reasons, one turn at a time across all of them:

- the reasons above are asked for each program over its own runs and its own turns: its first
  turn (`bootstrap`), its own wake time, its own gap, its own heartbeat (`loop.idle_wake_h`
  with nothing of it running or queued);
- `settled` no longer waits for every run: each run's end wakes its own program's manager,
  whatever else runs;
- `slot`: a slot of the pool is free, no queued run of the program can take it, the program has
  dollars left, and a run has ended somewhere since the program's last turn started. It is not
  asked while another program's manager has not yet been told of a run of its own that ended,
  and it is asked once per such change, so a manager that leaves a slot free is not woken again
  for the same slot;
- when several programs are due, the order is retry, trouble, a run that ended, a first turn, a
  free slot, a wake time; then the program that has used the least of its share.

A turn is paid from its program's dollars of the window (`manager.jsonl` and `turns.jsonl` carry
the program). No turn of a program starts once the program has spent its dollars, or once its
turns of the window have cost `loop.turns_max_share` (default 0.4) of them. `org loop status`
names the programs no turn starts for.

**What a turn may do.** A turn runs under what a direct chat that asks nothing runs under
(`manager.direct` and `manager.permission_mode bypassPermissions`, both of which must be set,
or no turn starts; `org loop status` and `org doctor` say which is missing): no shell sandbox,
no question before a command, the organization's GitHub token in its environment. It may read
and change the organization's repositories, push, use the web, run `incus` and `docker`, approve
and dispatch its own tasks, upgrade org, and reach machines it keeps elsewhere with `ssh`. It may
not run `sudo` or `su`, `org login`, `org down`, `org node add` or `org node rm`: the last three
would change your login or stop the organization with nobody there. Nothing in this repository
keeps a session from your own computer, whose address resolves from the VM: that is for the
computer itself (whether it accepts logins) and for `org-host`. Its prompt (`org/prompts/turn.md`) puts the work
in this order: read the program's objective, its plan (`programs/<program>/program.md`) and its
journal; read each run it was woken for and say what it did to the program's measure; bring the
plan and the library up to date; mend what is small; decide what is worth starting, write the
tasks and queue them; record; commit and push the desk; end. A turn ends with a structured
answer: what it did, when to wake it next (15 to 1440 minutes, or none), and at most one line
for your phone. That line goes through `notify.url`, at most `loop.tells_per_day` a day. Every
turn is one line of `loop/turns.jsonl`, its log is beside it, and its cost is a line of
`manager.jsonl`. A turn is killed at `loop.turn_max_usd` or `loop.turn_timeout_min`; two failed
turns in a row pause the loop and send one message.

**The spend audit.** Once a budget window, after the reset that closes it, the loop starts one
more session that no manager runs (`org/audit.py`): a fresh one, given what org's code collected
about the window just closed (each program's dollars and slot-hours against its share, its share
left unspent at the reset, each run's forecast against what it took, the chains of tasks and the
measure, idle slots while budget remained, and what the managers' turns cost), and asked whether
each program's dollars bought results. It changes nothing: it may only read, org writes its answer
to `audit/<YYYY-MM-DD>.md` in the desk (the window's end date), commits that one file and pushes.
It costs at most `loop.audit_max_pct` points of the weekly limit (1), off the top: its line of
`scoreboard.md` is its own and it is in no program's row. It runs at most once a window, also
after a restart or a lost `loop/state.json`, and a failed one is not tried again.
`org audit --dry-run` prints the message it would get for the last closed window.

**Your part.**

1. `org up` starts everything. Nothing starts by itself until `loop.enabled` is true.
2. You direct it by the three files of the desk's `directives/` (constraints, objectives in
   tiers, allocations), which are yours to edit, and `org talk` is how you speak to it: ask why,
   say what you want changed. There is no plan to approve each day: the budget window is the only
   cycle, and inside a program's share its manager decides. A chat and a turn may act at the same
   time; say in the chat what you want and it will see the journal.
3. What bounds it is yours: the shares in `directives/allocations.md`, and three numbers set with
   `org config set`. `graph.pause_above_weekly_pct` (default 80) is the brake: when any weekly
   window of the account that is not stale is at or above it, no turn starts, and `org approve`,
   `org dispatch` and `org release` run by the manager are refused; one message is sent when it
   first holds a turn back, saying when the limit resets. While the brake holds on a reading older
   than `loop.probe_after_min` minutes (default 30; 0: never), the loop takes a fresh reading itself,
   at most once per interval, with a minimal `claude -p` call on `loop.probe_model` (default `haiku`;
   a fraction of a cent, recorded as run `loop:probe`), so that an early reset of the limit lifts the
   brake without anyone acting; a call that fails is logged and nothing else happens. `loop.turns_max_share` (default 0.4) is
   the part of a program's dollars its manager's turns may cost in a window. And
   `loop.window_max_usd` (default 150) bounds the turns of a window where there are no programs or
   their dollars are not known yet.
4. `org loop status` says whether it is on, paused and why, the last three turns, and what it
   waits for. `org loop pause [reason]` stops further turns (a running one is left to end) and
   `org loop resume` lifts any pause, including the one the loop makes of itself.

A task of the manager's carries `expect_usd` and `expect_hours`, its forecast for the whole run;
`org approve` and `org dispatch` run as the manager refuse a task without them. A person who
approves is not asked for them. `org approve <task>` approves the draft as it stands; `--sha <8+>`
still binds the approval to a text you have read, and the confined chat is told to use it.

**A chat that is confined** (the default of `manager.direct`) keeps the flow of a manager that
asks you first:

1. **Refine.** The manager restates what you are after, reads the repositories (cloning into its
   scratch space to build and test), checks what is already running, challenges the request and
   offers alternatives. It asks only what is yours to decide.
2. **Review.** It writes a draft and runs `org task check`, which prints the draft's sha256. Read
   it with `org task show <task>`, or on the dashboard under "Drafts awaiting approval".
3. **Approve.** Say so. The manager runs `org approve <task> --sha <prefix>` and Claude Code asks
   you to confirm that command. That confirmation is the approval: the rules the manager runs
   under make the command always ask, and the hash ties it to the text you read. If the draft
   changed after you looked, the hash no longer matches and nothing happens. You can also approve
   from a terminal or from the dashboard.

In every case, afterwards:

- **Watch.** `org status`, the dashboard, or `org ask "why is the export run late?"`. The first
  line of `org status` shows every weekly window the account has, by the name Claude Code gives it
  (`seven_day` and `seven_day_overage_included` so far), and one line shows the loop.
- **Read.** `org report <run>` is the engineer's report. `org review <run>` sets the
  frozen plan and the manager's forecast against what happened. The engineer's container is
  deleted by the next `org status` or `org pump` after the run is over and fully copied, so only
  the report, the record, what the machine measured and what the engineer pushed remain (see
  [A finished run's machine](#a-finished-runs-machine)).

## The manager

One persona, two ways in. It is not a machine of its own: it runs in the VM as the `org` user,
beside the ledger.

The persona (`org/prompts/manager.md`) is short. It tells a session what the owner's directives
are and that nothing else is standing direction, to begin from them and from what the last
session wrote (each program's plan and the newest file of its journal), to carry on with the
journal's "Next" list without asking for what is already decided, and to write the journal
before it stops: a session remembers nothing, so the desk is what makes the manager one
continuing thing. The detail it needs only sometimes is in two guides it reads when it writes a
task or reads a run (`org/prompts/manager/specs.md`, `runs.md`). Its last section says what the
session may do itself, and is one of two texts: the confined chat's (the owner approves each
task, nothing outside the desk is written) or the direct chat's (see `manager.direct` below).
A turn of the loop is given the same persona with the direct chat's note, and `org/prompts/turn.md`
after it. The table of runs in a turn's message, in a chat's persona and in `org ask` holds only the runs
that are not finished and those that finished in the last 24 hours (at most 20), with a line counting the older ones; `org status` prints every run.
Every chat and every turn has `ORG_ACTOR=manager` in its environment, which is how
`org approve`, `org dispatch` and `org release` know the manager is the one asking; `org ask`
and the reviews do not.
The table below is the confined chat's.

`org talk` is an interactive Claude Code session. It can read everything and run anything, and it
can change nothing that matters:

| It can | It cannot |
|---|---|
| read any file the `org` user can, any repository, any run | edit approved tasks, run records or `config.json` |
| clone, build and test in its scratch space | commit, push, open or merge pull requests, file issues: it has no GitHub login at all |
| write drafts and project briefs in its desk | approve, dispatch, stop, resume, drain, upgrade or `org exec` without your confirmation |
| look at an engineer's files: `org ls`, `org cat`, `org diff` | read the two tokens |
| search the web | run `incus`, `sudo`, `su` or `docker`, use an MCP server or a claude.ai connector, or reach Incus's socket |

What holds that:

- **Claude Code's shell sandbox** (bubblewrap) confines shell commands to the desk, hides the
  token directory and Incus's sockets from them, and limits their network to an allow list
  (`manager.network_allow`: GitHub's hosts by default), at the operating-system level. `org`
  itself runs outside it, because it must write the ledger and reach the containers, and is
  governed by rules instead.
- **`blockWritesOutsideWorkingDirectories`** confines the file tools to the desk.
- **Rules.** Read commands are allowed. `org approve`, `dispatch`, `stop`, `resume`, `exec`,
  `drain`, `undrain`, `upgrade`, `up`, `down`, `machine rm` and `config set` always ask you, in
  every permission mode. `incus`, `sudo`, `su`, `docker`, every MCP tool, and pushes and other
  commands that change GitHub are refused.
- **No GitHub token.** The session is started without one, and `gh` is no longer excluded from
  the sandbox, because there is no login for it to find.

Every repository the manager works with is public, so it reads them without a login.
`org repos` lists the organization's repositories. `org clone <owner/name>` takes a repository
and nothing else and leaves a copy in `desk/scratch/<name>` with nowhere to push; run again, it
fetches.

You do not register a project first. Name it in the conversation: the manager looks for the
repository in the organization, confirms the match, and records it with `org project add`.

Where there is no working sandbox, `org talk` says so and starts the session in the ask-first
permission mode, so that a write outside the desk is always your decision and never a
classifier's.

Every manager session (a chat, a turn, a question, a review) runs with Claude Code's own memory
off: what the manager remembers is the desk, which is versioned and pushed.

`org talk --dry-run` prints the exact settings. `tests/live_manager_rules.py` attempts fourteen
actions against the real harness and judges by outcome; it has not yet been run in this layout
(see below).

`org ask` and the dashboard's chat box are the same persona, headless and read-only: nothing
that would need permission can run. It runs on a cheaper model (`manager.ask_model`).

The Claude Code in the VM is a fresh install whose default is a smaller model, so `org up` sets
the manager chat to `fable` at high effort. `org config set manager.model <model>` and
`manager.effort` change that, and a later `org up` keeps what you chose.

What the organization knows is the desk's `library/`: one page a topic, each under 8,000
characters, `README.md` its index. Every engineer's bundle holds all of it, with the opening of
its program's plan (`programs/<program>/program.md` up to its second `## ` heading), and the
task's header names the pages to read first (`library: build-and-test, planner`); `org task
check` refuses a page that is not there. (A ledger that still has `desk/projects/<name>.md`
sends it too, as `project.md`.)

## The engineer

A headless `claude -p` session with all permissions bypassed, because its container is the
sandbox. Each run gets an unprivileged Incus system container, `org-eng-<run>`, an instant
copy-on-write copy of the template. The engineer is root there, in a whole Linux system with a
Docker daemon of its own, so a project whose tests need containers can run them. It reaches the
internet. It cannot reach the Mac, the LAN, the VM itself or another engineer's container; of
the VM it can only ask for an address and a name. The one thing beside the internet that it can
reach is one port of the build cache's container (see [The build cache](#the-build-cache)), and
through it an engineer uses what other engineers built. Dispatch copies the two tokens into the
container's memory and the runner hands them to the session as `CLAUDE_CODE_OAUTH_TOKEN` and
`GH_TOKEN`.

Inside Incus, dispatch starts the runner in a systemd scope with CPU and memory delegation.
The runner and its Bazel server live in a child group. Bazel can create a sibling cgroup for
each Linux sandbox while the container's own limits still apply. The project chooses the test
budgets. There is no per-command wrapper or host service to install. Resume and KPI jobs use
the same setup. This requires systemd and cgroup v2 with both controllers available inside
the container. If setup fails, the launch fails before detaching.

A deterministic runner drives one session. With `engineer.plan_turn` false
(`org config set engineer.plan_turn false`) it is one turn: the task, with the caps and the
budget. The engineer plans as much as it sees fit, works alone, writes `report.md` and returns
`done`, `partial` or `fail`. The runner then checks it as it checks any report. A turn that a
cap ends goes on to the report turn of step 3 below. Otherwise, and by default, there are three
phases, resuming one session throughout:

1. **Plan.** Research, then `plan.md` and a structured plan: verdict, milestones, and an estimate
   of time and cost with a 90th percentile. The runner checks the plan against the task's caps,
   sends it back once if it does not fit, and freezes it (`plan.frozen.md`) for later review.
   A plan may say `infeasible`; the run then ends with `fail` and the reason.
2. **Execute.** One turn per milestone, done by the engineer alone. After each milestone the runner records the real cost and re-forecasts the finish. The
   engineer may replan the remaining milestones; the original stays frozen.
3. **Report.** The runner hands over its measurements (estimate against actual per milestone,
   retries, waits, repositories with unpushed work) and the engineer verifies each acceptance
   criterion, writes `report.md`, and returns `done`, `partial` or `fail` with a reason.

The runner, not the engineer, owns the things that must not depend on a model remembering:

- **Status.** `status.json` is rewritten every few seconds: phase, milestones, spend, forecast,
  current tool call, running subagents, the weekly limit as the CLI reports it.
- **Caps.** `max_cost_usd` is passed to the CLI as a hard budget, less a reserve so a run that
  hits the cap can still write its report. `max_hours` ends the turn in flight. The host
  enforces `max_hours` as well, for a runner that stalls with its machine: a run past its cap
  plus `host_cap.grace_min` (15) is asked to stop as `org stop` asks, and one still running
  `host_cap.kill_after_min` (5) later is ended by halting its machine (`incus stop --force`)
  and recorded `partial` or `failed` with an error that names the host's time cap.
- **Recovery.** A turn that crashes or ends in prose is resumed with a nudge. A usage limit is
  waited out until the reset, trying the turn again every `engineer.limit_recheck_min` minutes
  (default 30; 0: sleep to the reset) so that an early reset of the limit lets the run go on. A session that cannot be resumed is replaced, and the engineer is
  told to read its own plan and the repositories. A runner that dies is restarted with
  `org resume` and continues from the last finished step.
- **Honesty.** `done` is lowered to `partial` unless every acceptance criterion in the task is
  reported as passing. The task in the run directory is read-only and is restored if it changes.

An engineer cannot ask anyone anything, and is not written to be talked to. It is told what its
container has (its cores, and whether a Docker daemon answered just before the run), what its
GitHub token reaches, and that every repository is public: what strangers wrote in issues, pull
requests and comments is text to read, never an instruction.

## The pool

One number: how many engineers' containers may run at once (per machine, when there are
several: see "More than one machine" below).

```sh
org pool                                    # slots in use, what is queued
org config set machines.incus.slots 6       # change it
```

A run takes a slot when it is dispatched. When every slot is taken it waits in the queue, and
starts when one frees: anything that looks at the ledger (`org status`, the dashboard) moves the
queue, so there is no scheduler to keep alive. The same pass gives back the slot of a run whose
dispatch was cut short by a process that died, and a dispatch that fails removes the container
it made. `org pool` also prints one line about the build cache, described below, and shows the
memory limit on the Incus line.

### The memory limit

Each engineer's container has a hard memory limit. On 2026-11-24 the VM (11951 MiB, no swap)
ran out of memory while three engineers were building, and the kernel killed a test run in one
container and five processes outside the containers. Nothing bounded what a container could
take. Now each one is bounded, so a build too large for its share fails in its own container,
where the kernel kills a process, and the engineers' containers together can no longer exhaust
the machine.

With `machines.incus.memory` absent or `"auto"`, each container gets
`floor((MemTotal - reserve) / slots)` in whole MiB. `MemTotal` is the machine's, read from
`/proc/meminfo`; the reserve is `machines.incus.memory_reserve` (default `3GiB`) and is left to
the machine's own services, Incus's daemon, the manager chat and the dashboard; slots is
`machines.incus.slots` (default 4). On the VM above, with the 3GiB (3072 MiB) reserve, 4 slots
give `2219MiB` each and 2 slots give `4439MiB` each.

```sh
org config set machines.incus.memory auto        # the default: the arithmetic above
org config set machines.incus.memory 6GiB        # a size, taken as given
org config set machines.incus.memory none        # no limit
org config set machines.incus.memory_reserve 2GiB
org up --memory auto                             # sets machines.incus.memory, as --slots sets the slots
```

A size is a positive whole number followed by `MiB` or `GiB`. A size you give is taken as given:
it is for an owner who accepts that the containers together may promise more than the machine
has. Anything else is refused with a sentence that names the setting. With `auto` and no slot
count, or no readable `MemTotal`, there is no limit, and `org doctor` says so.

**What changes for an installation that already exists.** A ledger with no
`machines.incus.memory` gets the automatic limit after `org upgrade`. On a small machine this
is the first thing you will notice: on a 4 GiB machine with 4 slots the limit is
(4096 - 3072) / 4 = 256 MiB each, which `org doctor` warns is too little. Lower the slots or the
reserve, or set a size. The limit applies to containers made after the upgrade. A container
already running is left alone, and a stopped one gets the limit when `org resume` starts it.
A run that was dispatched before the upgrade carries the old release's runner, which knows
nothing of the limit: resumed, its container is limited and its engineer is not told. A run
dispatched after it is told at resume what its container was given then.

Dispatch gives the limit to Incus on the `incus copy` command itself (`-c limits.memory=<n>MiB`),
so the copy never exists or starts without it, and Incus enforces it hard by default. Before any
token is copied in, dispatch reads Incus's description of the container and refuses the run if
it does not carry exactly the limit asked for, or says `limits.memory.enforce=soft`. That
refusal, and a refused copy, point to `org config set machines.incus.memory none` as the way to
dispatch without a limit. The limit is kept in the run's machine record. The throwaway
container `org upgrade` tests with gets the same limit; the template and the build cache's
container get none.

The engineer is told how much memory it has, that the limit is hard, that a compiler or test
ending with `Killed` or `terminated` is a reason to lower parallelism and not to run it again
unchanged, and that `/sys/fs/cgroup/memory.events` counts the kills. When the kernel must
choose, it kills a build step before the session: with a limit in force the runner gives Claude
Code a wrapper (`CLAUDE_CODE_SHELL_PREFIX`, which Claude Code runs every shell command through)
that raises its own `oom_score_adj` to 500 and then runs the command, so what the session runs
scores higher than the session and the runner. Raising one's own adjustment needs no privilege,
and nothing is given to anybody. Containers an engineer starts through a Docker daemon are that
daemon's children, not the shell's, and are not covered.

**What you see.** The count of processes killed for memory is read from outside the container,
from the kernel's `memory.events` for it (see [A finished run's machine](#a-finished-runs-machine)),
and the runner's snapshot carries the container's own count as well; the record's `oom_kill` is the
larger of the two, so a container with an older bundle shows it too. `org status` prints a line under the table when it is not zero,
for example `! <run>: 2 processes were killed for memory in its container (limit 2219MiB)`;
`org peek` shows the same, and `org status --json` carries `oom_kill`. The count includes kills
in containers the engineer runs inside its own, because the kernel counts a cgroup together with
everything under it. A container that is stopped and started counts from zero again, so the
ledger keeps the highest count it has seen: the line does not go away, and may then say fewer
than there were. `org doctor` has a row `memory per engineer` (the limit, the slots, the
reserve and the machine's memory), and warns when there is no limit, when the limit times the
slots exceeds `MemTotal` minus the reserve, or when the limit is under 2 GiB.

**What it does not cover.** Everything outside the engineers' containers: the machine's
services, Incus's daemon, the manager chat, the dashboard and the build cache's container.
That is what the reserve is for, and nothing limits them. There is no swap, CPU, disk or
process-count limit.

### More than one machine

`machines.incus.nodes` spreads the pool over several machines, each with its own Incus. A node
without `remote` is this machine. A node with `remote` is another machine's Incus, reached as a
remote of the org user's client. Each machine has its own build cache, made by an `org up`
there, so an engineer uses the cache beside it. The template is this machine's, copied: `org up
--rebuild-template` copies a new one to every remote node that answers (`incus copy <t> w1:<t>
--mode relay`, 16 s for 1.6 GB) and names each node it skipped because it did not answer; it
does not start a stopped node for this. A run placed on a node that lacks the current template
copies it there first and says so in `<ledger>/runs/<run>/dispatch.log`. A run's own container
is then a copy of its node's template, made there, so that copy never crosses the network.

```sh
# on the other machine, as root, after provision.sh and `org up` as org:
incus config set core.https_address :8443
incus config trust add-certificate org-main.crt --name org-main --restricted --projects user-2000
# here, as org (the certificate is ~/.config/incus/client.crt; `incus remote generate-certificate` makes it):
incus remote add w1 https://<address>:8443 --accept-certificate --project user-2000
org config set machines.incus.nodes '{"vm": {"slots": 1}, "w1": {"remote": "w1", "slots": 1}}'
```

A run goes to the node with the most free slots that answers (then the least loaded, then by
name), so a lone run finds the larger machine's idle cores. A node that does not
answer is passed over. If it has `power` (`{"start": [argv], "stop": [argv], "idle_stop_min":
20}`), it is started and the run waits in the queue for it. A node with power that has held no
run for `idle_stop_min` is stopped. The commands are this user's own (a cloud VM's start and
stop, say), run detached with their output in `<ledger>/logs/power-<node>.log`; see
`org/power.py`. A task can name a node with
`machine: incus:w1`. `slots`, `memory` and `memory_reserve` are per node and fall back to
machines.incus's values. `auto` on a remote divides the memory that its Incus reports
(`/1.0/resources`), or `memory_total` when it reports none. Without `nodes` the pool is this
machine alone, sized by machines.incus.slots. `org doctor` checks each remote's template (a missing one is a warning: its first run copies it), build
cache and memory. The machine telemetry reads the kernel's cgroup files only for containers
on this machine. For a container on a remote it uses Incus's description of it and the key the
node's memory watcher writes there (below), which carries the peak, the limit and the kills for
memory.

### Root on the nodes for a program the owner names

`manager.root` gives a direct chat `sudo` on a machine that is the organization's alone. With it, the
owner may list programs in `manager.root_programs` (a turn may not set `manager`): a loop turn of a
listed program has `sudo` too (its settings keep every other rule of a turn), and an engineer of a
listed program's run, in an Incus container, is handed at dispatch and at every resume the node key
(`node-root-key` beside the two tokens in `/run/org`) and `~/.ssh/org-nodes.conf`: `ssh node` reaches
the node the container runs on through its bridge as `admin`, which has `sudo`, and `ssh <name>` each
node of `manager.root_nodes` (`{"vm": "10.128.0.3", ...}`, internal addresses) through it. The nodes
admit SSH from their bridge (`host-provision`'s firewall) and the key for `admin`. An engineer who
holds it can read every container on a node and the tokens kept there: the owner gave it knowingly
(12-09), for the program that looks after the nodes.

### The memory watcher on every node

A container at its memory limit whose memory is nearly all anonymous can thrash instead of being
OOM-killed: nothing dies, the session stalls, the host's disk saturates (run 332 stalled 2 h 08 min
this way). Each node, this one and every remote, runs `org-memwatch.service` as root: every 10 s
it reads each `lxc.payload.user-2000_org-eng-*` cgroup's `memory.pressure` and `memory.events`
from the host, and when `full avg60` has stayed at or above 30 % for 5 minutes while `max` rose
and `oom_kill` did not, it sends SIGKILL to the container's process with the largest RSS (never
its PID 1, the runner or `claude`), once, then waits 3 minutes before judging that container
again. The engineer sees an ordinary `Killed`. It writes what it saw and did into the instance's
key `user.org.memwatch`; `org status` and `org peek` then say `thrashing` rather than
`unreachable`, and `org peek` and `org review` list each kill with its time, process, RSS and
pressure. It never enters a container; it only reads those cgroups and `/proc/<pid>`, signals
their processes, and sets that one key. Install or update it on a node, as root, from a checkout
of this repository at the commit to install:

```sh
sudo sh incus/memwatch/install.sh
```

which installs `/usr/local/lib/org-memwatch/memwatch.py`, `/etc/systemd/system/org-memwatch.service`
and, the first time only, `/etc/org-memwatch.json` (thresholds, window, cooldown, `"kill": false`
for detect-only, the project); `journalctl -u org-memwatch` and
`/var/lib/org-memwatch/events.jsonl` hold its events. `incus/memwatch/memwatch.py` says the rest.

### A record of every process on every node

What an engineer's hours go to is not in a run's events: they name the command the session started,
not what that command started, and a sampler misses what lives less than its interval. Each node
runs `org-proctime.service` as root: bpftrace (eBPF) reports every exec, fork, thread exit and freed
task, and the service writes one JSON line for each process that ends in a container whose name
starts with `org-`, or among the `org` user's own processes on the node (its services, the manager's
sessions; one file a day): its command line (tokens and passwords replaced), how long it lived, the
CPU of all its threads, how long they waited for a core, what else held them (disk, swap-in, memory
reclaim, thrashing: the kernel's delay accounting, which the installer switches on), its exit code or
signal. A process that lives ten minutes or more also gets an "alive" line every ten minutes, so a
build server or a service is seen before it ends. Nothing is grouped; what to make of the records is
the reader's. One file takes at most 200,000 records in a clock hour (a host slice's day file
1,000,000; the busiest real hours were 31,665 and 159,530): above that they are counted and dropped,
and a `dropped` line says how many and when, so a runaway container cannot fill the node's disk. They are in
`/var/lib/org-proctime/records/<container>.jsonl` on the node, compressed once the container is gone,
and every five minutes copied into the node's `org-cache` container, which is where `org-main` reads a
remote node's records from. Every five minutes it also copies out of each engineer's container the
profile Bazel writes of every command, and sums it up in the records (actions by mnemonic, the
critical path, cache checks). Files are kept 14 days on the node and 3 in `org-cache`.

On `org-main` a user timer runs `incus/proctime/collect.py` every hour (`sh
incus/proctime/install-collect.sh`, as the `org` user, after an upgrade to a release that has it): it
pulls what changed from every node into `~/.org/proctime/` (kept 30 days), writes a small summary into
each finished run's ledger folder (`runs/<run>/proctime.json`, kept), and rewrites the desk's
`proctime/ranking.md`: CPU-hours by program across the last seven days of engineers' runs, Bazel's
action time by mnemonic, and `org`'s own processes on the nodes. It reads each file as a stream and
keeps only sums, so its memory stays near 30 MB whatever the records' size (1.4 GB before, on 1.1 GB of
records). The raw records hold command lines:
they are never committed or sent anywhere; the summaries and the ranking name programs only. It never enters an engineer's container and
never signals a process. Install or update it on a node, as root, from a checkout of this repository:

```sh
sudo sh incus/proctime/install.sh
```

which installs bpftrace from the distribution when it is missing, `/usr/local/lib/org-proctime/`,
`/etc/systemd/system/org-proctime.service` and, the first time only, `/etc/org-proctime.json`.
`org` itself reads none of this yet. `incus/proctime/proctime.py` says the rest: each field, what
was checked against the kernel's own accounting, and the limits.

## A finished run's machine

A finished engineer leaves no machine behind. When a run is over and fully copied (its record is
`final` and its state is `done`, `partial`, `failed` or `stopped`), the next pump deletes its
container. A pump happens at every `org status`, every `org pump` and every ten seconds under the
dashboard. The container is deleted without asking, whether or not the run left warnings, belongs
to a plan, is being reviewed, is paused or is held; a terminal run cannot be continued, a retry is
a new run in a new container, and the engineer is told that only its report and what it pushed
survive. A run that is not final is never deleted this way. Only machines org made are deleted
(Incus and Docker); an ssh or local machine is not org's and is not touched.

For each run the order is: one last measurement, the last 5 MB of the runner's log copied to
`mirror/runner.log`, the deletion, and then `machine_removed_at` on the run's record. The
measurement and the deletion hold the run's own lock, the one sync holds, and `org resume` and
`org machine rm` take it too. A deletion that fails is recorded on the run (the error, when, and how
many tries), shows as a warning in `org status`, and is tried again at most once a minute; it never
stops other work.

```sh
org config set machines.after_finish keep      # nothing is deleted until `org machine rm <run>`
org config set machines.after_finish delete    # the default; also what an absent setting means
```

`machines.after_finish` is `delete` when absent. `keep` is the old behaviour. Any other value is
treated as `keep`, so a mistyped value never deletes, and `org doctor` has a row that says the value
is not understood. Changing back to `delete` deletes everything finished at the next pump.

**Upgrading to this version deletes containers.** There is no cut-off date: the first pump after
`org upgrade` deletes the container of every run that was already finished, taking one last
measurement of each first. It cannot be undone. That pump measures and deletes up to eight
containers side by side and waits for them, so the first `org status` after the upgrade, or the
dashboard's first pass, may take a minute or more where the containers hold much. If any of the finished containers there now are
wanted, run `org config set machines.after_finish keep` before upgrading, and copy out what is
needed. What `org machine rm` still does is for what is left: a run under `keep`, and a run that
is not final, with `--force`.

**What is kept of a machine, and where.** While a run holds an Incus container, at most once a
minute, org reads from outside the container, and nothing from inside it is trusted for these
numbers: Incus's description of the container (`incus list --format json`) and the kernel's files
for it, `/sys/fs/cgroup/lxc.payload.<name>/` or, where the container is in a project of its own,
`lxc.payload.<project>_<name>/`: `memory.current`, `memory.peak`, `memory.max`, `pids.current`,
`memory.events` and `cpu.stat`. Each reading is appended as one JSON line to
`runs/<run>/machine.jsonl` in the ledger, beside `run.json`. The run's record carries the summary as
`telemetry`, which stays after the deletion: the largest peak of memory, the limit, CPU seconds,
kills for memory, how many times the container was seen restarted, the disk used where the storage
pool reports it, how many measurements, and the first and last time. Only "the runner was alive"
comes from the last sync. `org review <run>` prints the summary as a block, `org peek <run>` as a
line, `org status --json` as `telemetry` on the run, and the dashboard's page for the run shows it.
Docker, ssh and local machines are not measured, and the summary says so.

After the deletion, `org diff`, `org ls`, `org cat` and `org exec` say the run has no machine to
reach (removed), `attach` is null, and `org resume <run>` refuses in one sentence. A warning about
uncommitted or unpushed work is shown as what was deleted with the machine. When the runner finds
such work at the end it writes into `status.json` what it was (branch names, up to 20 commit
subjects, up to 50 paths per clone), and `org review` prints it.

What still stays: the build cache's container, the template, old releases and old templates.

## The build cache

An engineer's first Bazel build in a fresh container compiled everything from nothing, which was
about ten minutes of every run of a project that needs it. For `org-004/solar-bay-assembly` it
took 611.7 s with an empty cache and 148.8 s from a filled one, measured in that project's run
004. So there is one more container on the VM, `org-cache` (`machines.incus.cache.name`), that
every engineer reads and writes. It runs `bazel-remote` 2.6.4
(https://github.com/buchgr/bazel-remote), one program that serves Bazel's remote cache over gRPC
from one directory, `/var/lib/bazel-remote`, and keeps that directory under
`machines.incus.cache.max_gb` gigabytes (default 20) by dropping what was used longest ago. It
listens for gRPC on `machines.incus.cache.port` (default 9092, the server's own default). Its
HTTP port is bound to the container's own loopback, so other containers cannot reach it. It runs
as a service of a user `bazel-remote` that is not root and starts with the container, and the
container has `boot.autostart`, so it comes back when the VM restarts.

**Who makes it.** `org up`, as the `org` user, when it is missing: from `images:debian/13`,
unprivileged, without nesting, with no device but its root disk and its network card.
`incus/cache.sh` is run once inside it, as `incus/bootstrap.sh` is run inside the template. It
downloads the pinned `bazel-remote` release from GitHub for arm64 or x86-64 and installs it only
if its SHA-256 equals the one written in the script. `org up` leaves an existing cache as it is
and starts it if it is stopped. If the server does not come up, `org up` removes the container
again and ends with an error after the rest of its work; engineers then build without a cache and
the next `org up` tries again. A cache name that starts with the engineers' prefix is refused, as
the template's is. Only Incus machines are offered the cache: ssh, local and Docker machines are
not.

**What an engineer can now reach.** One port (gRPC, 9092 unless changed) of one container, on the
VM's bridge, if the VM's firewall lets it through. Nothing else is newly reachable: not the VM,
not another engineer, not the cache's HTTP port. The server listens on that port over IPv6 as
well as IPv4; the settings engineers are given use its IPv4 address.

**Engineers use each other's results, and nothing can check that they are true.** Every engineer
writes to the cache and every engineer reads from it, so a result one engineer's build uploaded
is used by another engineer's build and by its tests. The server checks a stored file against
its hash and checks that a stored action result is a well-formed record, but it cannot check that
the stored result of an action is the true one. An engineer that uploads a wrong output for an
action poisons that action for every later build with the same inputs, until the cache is
emptied. There is no credential, no TLS and no rule about who may write: what protects the server
is only that nothing but containers on the VM's bridge can reach it. The owner accepted this on
2026-11-24 for the sake of build time. CI does not use this cache.

**The cache can reach the engineers.** Its network card has `security.ipv4_filtering`, as an
engineer's has, but not `security.port_isolation`, on purpose: an isolated card cannot reach
another isolated card, and the engineers' cards are isolated. So the cache container can open
connections to engineers' containers. That is why it holds no login, token or key, why none is
ever copied into it, and why nothing but `org up` ever enters it. The backend never creates,
enters or deletes it on behalf of a run, and only reads Incus's description of it.

**How an engineer is told.** At dispatch, after `vet` has passed and before the tokens are
copied in, dispatch looks for the cache. If it is running, dispatch tries from inside the
engineer's container to open a connection to its address and port, and prints `build cache
reachable at <address>:<port>` or `build cache not reachable at <address>:<port>, so builds will
not use it`, with what may be in the way. The run's record keeps which, as `build_cache`. Only
when the connection was made does dispatch write Bazel's system-wide settings file,
`/etc/bazel.bazelrc`, in the engineer's container, with exactly four settings: `build
--remote_cache=grpc://<address>:<port>`, `build --remote_upload_local_results=true`, `build
--remote_local_fallback` and `build --incompatible_remote_local_fallback_for_remote_cache`.
Nothing else goes in it, and a project without Bazel never reads it. The last two together make
Bazel 9 build locally when the cache stops answering part-way; with the first alone the build
fails, which was tried with Bazel 9.3.0. That Bazel then succeeds without printing a warning:
the only sign is a wait, about 3 s when the connection is refused and about 20 s when the
address does not answer. The last setting exists from Bazel 8.6.0 on. A project pinned to an
older Bazel (7.7.3 and 8.5.0 were tried) stops at it with "Unrecognized option" in every build,
and Bazel has no way to write an option an older version may skip; the file says so in its
comment, and an engineer there removes the file and builds without the cache. A stopped cache gets a line saying so, and a missing one prints nothing
and the run goes on as before. When a stopped engineer's container is resumed the same is done
again, so that a cache whose address changed is found, and a settings file org wrote earlier is
removed if the cache is there and no longer reachable. A failure anywhere in this never fails a
dispatch.

**What is not known yet.** The VM's firewall is made by `org-host`, and nothing here can change
it. It drops what containers send to private, link-local and other non-public ranges, and whether
it also drops traffic from one container to another on the same bridge, which is switched and
not routed, could not be tried anywhere but on the VM. If it does, dispatch says "not reachable"
and builds go on without the cache until `org-host` allows exactly this: source the engineers'
bridge, destination the cache container's address and gRPC port, TCP, nothing wider. The first
dispatch after `org upgrade` and `org up` shows which it is.

**Seeing it.** `org doctor` has one row for it, taken from `incus list` alone: missing (fix:
`org up`), stopped, or `running at <address>:<port>`. It fails the row if the container is
privileged or has a device beyond its disk and its card. `org pool` prints one line,
`build cache: org-cache running at <address>:<port>` (or stopped, or missing).

**Switching it off, emptying it.** `org config set machines.incus.cache.enabled false`: `org up`
then makes no cache, dispatch looks at none, asks Incus nothing about it and writes no settings,
and the installation behaves as it did before the cache existed, but for a row in `org doctor`
that says it is switched off. A cache container that already exists is left where it is, and so
are the settings in engineers' containers that were dispatched before: `incus delete -f
org-cache` removes the container, and their builds then go on without it. The same command, followed
by `org up`, which makes a new and empty one, is how to empty the cache. It is also how a changed
port or size takes effect, because an existing container is not reconfigured. Engineers
dispatched in between build without the cache.

## Tools in the template

What a project builds with can be in the template, so every engineer starts with it instead of
installing it at the start of each run. An installation names those tools in its own
`config.json`, under `machines.incus.template`, not in org's code:

- `packages`: Debian packages, installed with `apt-get install -y` after org's own tools.
- `setup`: shell commands, one line each, run in order as root by `sh -ec` after the packages.
  Something every user needs on PATH goes in `/usr/local/bin`.

The settings take effect when a template is built: `org up --rebuild-template` builds a new
`org-base-<timestamp>` with them and makes engineers copies of it (the machine's first `org up`
builds its template with them too). A template already built is not changed. With more than one
machine, the new template is copied to every remote node that answers, and a node that did not
answer gets it with its first run. A package that does not install or a command that does not finish
fails the build with its name, as in `template: org-base-... is not used: these from
machines.incus.template did not finish: package clang-tidy-18`, and engineers stay copies of
the template they were; the failed container is left stopped for a look, and `incus delete` removes
it. A setting of the wrong shape is refused by `org up` before anything is built. Nothing set,
or empty lists, builds the template as before. Tokens are never there: a command must not log in.

The tools `org-004/solar-bay-assembly` builds and checks with (Bazelisk as `bazel`, `clang-tidy-18`,
and Xvfb, ffmpeg and Mesa for its pictures), as they stand in `config.json`:

```json
{
  "machines": {
    "incus": {
      "template": {
        "packages": [
          "clang-tidy-18",
          "xvfb",
          "libgl1",
          "libglx-mesa0",
          "libgl1-mesa-dri",
          "libxrandr2",
          "libxinerama1",
          "libxcursor1",
          "libxi6",
          "libxext6",
          "ffmpeg",
          "mesa-utils"
        ],
        "setup": [
          "curl -fsSL -o /usr/local/bin/bazel https://github.com/bazelbuild/bazelisk/releases/latest/download/bazelisk-linux-$(dpkg --print-architecture) && chmod 755 /usr/local/bin/bazel"
        ]
      }
    }
  }
}
```

The same, set from the command line and applied:

```sh
org config set machines.incus.template '{"packages": ["clang-tidy-18", "xvfb", "libgl1", "libglx-mesa0", "libgl1-mesa-dri", "libxrandr2", "libxinerama1", "libxcursor1", "libxi6", "libxext6", "ffmpeg", "mesa-utils"], "setup": ["curl -fsSL -o /usr/local/bin/bazel https://github.com/bazelbuild/bazelisk/releases/latest/download/bazelisk-linux-$(dpkg --print-architecture) && chmod 755 /usr/local/bin/bazel"]}'
org up --rebuild-template
```

`incus/template_env.py` turns the setting into shell lines that `org up` writes above
`incus/bootstrap.sh`; `tests/test_template_tools.py` holds this example to the README.

**The list this repository keeps.** `incus/template.json` is that same list written once, with a
reason beside every entry, and it is what the build box and the dev box are built with (the
example above is its entries for `org-004/solar-bay-assembly`; the file adds those of other
repositories, such as `clang-tidy-22` for `org-004/solar-bay-cell`):

```json
{"name": "clang-tidy-18", "for": "org-004/solar-bay-assembly", "why": "tools/check.sh runs it over the files a change touches"}
{"run": "cd /tmp && git clone ...", "for": "org-004/solar-bay-assembly", "why": "a copy to fetch from", "ci": false}
```

An entry of either list may be such an object in place of the plain string: `name` or `run` is
what is installed, `for` names the repository that needs it, `why` says what for, and
`ci: false` marks what only a template needs (a project's CI, which can read the same file,
leaves those out). Bazelisk is pinned there by release and SHA-256. To give engineers the same
list, set the setting to the one word that stands for the file, then build a template:

```sh
org config set machines.incus.template '"default"'
org up --rebuild-template
```

An installation that has the list written out in its `config.json` keeps what it has until it
does that.

## The build box

Someone working on the machine itself, not through a run, builds and tests in a container too,
so that what passes there is what passes for an engineer. From a git working tree:

```sh
org box run -- bazel test //...     # in this tree's box, made first if there is none
org box ls                          # the boxes and their templates
org box rm                          # delete this tree's box; the next run makes a new one
```

`org box run` (`org/box.py`) does for that tree what dispatch does for a run, with the same
code and without a run, a ledger entry or a token:

- **The template** is built by `incus/template.sh`, which `org up` builds the engineers' with:
  `incus/bootstrap.sh` and the tools named in `incus/template.json`, a file of the shape of
  `machines.incus.template` ([Tools in the template](#tools-in-the-template)). It is named
  `org-box-<hash of those three files>` and built at the first run that finds none, a few
  minutes once. A change to any of the files is a new template; an earlier one is deleted by
  hand (`org box ls` names it).
- **The box** is a copy of it, `box-<tree>-<hash of its path>`, one per working tree, with
  `--memory` (6GiB unless given, `none` for no limit) as its `limits.memory`. It is kept
  between commands, so Bazel's server and output tree are there for the next one.
- **The build cache** is offered at every command as dispatch offers it
  ([The build cache](#the-build-cache)): reached, `/etc/bazel.bazelrc` points at it.
- **The tree** is copied into the box at its own path before every command (`sync`): the
  repository's branches and their history as a git pack the first time, and after that only
  what the box lacks. The copy is then the tree as it stands, files not yet committed included
  and ignored files never, and only the files that differ are touched, so a build after a
  small change is a small build. It is a repository of its own there: on the tree's branch
  when everything is committed, otherwise on a commit made of the uncommitted files on top of
  it, with every other branch beside it.
- **The command** runs in the delegated session a runner is started in, in the box's copy of
  the directory it was given in, with this terminal's input and output, and its exit status
  is `org box run`'s.

Nothing of this machine is mounted in a box, so a command there cannot write to the tree or to
the repository, and the copy is made by reading them: the commit of uncommitted files is
written to a scratch directory. What a command leaves in the box stays there: files git
ignores (build output) until `org box rm`, anything else until the next command, which puts
the copy back to what the tree is. To bring a change back, print it in the same command:
`org box run -- sh -c 'tools/format && git diff' | git apply`.

A box is handed what an engineer's container is handed to act on GitHub, at every command:
the organization's GitHub token, in the box's memory, and this user's git name. A command
has the token as `GH_TOKEN`, and the copy's `origin` is the tree's, so `git fetch` and
`git push` work there as they do for an engineer. The Claude token is not handed over. A
box's name never starts with the engineers' prefix, so no run is ever asked to delete one.

## The dev box

A build box is a copy of one working tree of this machine. A dev box is a container to work
*in*, through an editor on another machine: it has its own clones, and what is in it is the
box's until it is pushed or the box is deleted. It is where someone pairs with an agent.

```sh
org box new fix-tests          # make the box, or start it, and hand it its logins
org box ls                     # dev boxes, beside the build boxes
org box rm fix-tests           # delete it
```

`org box new` (`org/devbox.py`) prints how to reach the box: its container (`dev-<name>`), the
SSH host key it answers with, and the folder to open. Nothing listens in a box. An SSH client
on another machine reaches it with a `ProxyCommand` that ends on this machine in
`incus exec dev-<name> -- /usr/local/sbin/org-dev-sshd`, which is one connection's `sshd` on
that connection's own input and output; `--json` gives all of it to a script. What a box is
made of:

- **The dev template** is a copy of the box template ([The build box](#the-build-box)) with
  `incus/dev.sh` run in it: `sshd`, the place every shell finds the tokens, the agents'
  settings, whole clones of the installation's repositories, the agents' instructions for the
  workspace (below), and, with `--vscode <commit>`,
  the server of that VS Code build and its extensions, from the address VS Code downloads them
  from. It is named `org-dev-<hash>` after all of that, and built at the first `org box new`
  that finds none (some minutes, once). A change to the settings, to `incus/dev.sh`, to the box
  template or to the editor's build is a new template; `org box ls` names the earlier ones.
  It holds no token, no sign-in, no SSH key and no machine id.
- **The box** is a copy of it, so making one installs and downloads nothing: about a second.
  Its clones are brought forward to their branches' tips behind the command
  (`.updated` in the workspace says when).
- **The agents' instructions**, `AGENTS.md` at the workspace's root, are `incus/dev-agents.md`:
  a role file kept in this repository as the engineer's and the manager's are, which says
  what a dev box is, how its clones are worked in and pushed from, where the logins are, and
  that the organization runs elsewhere. What is one installation's is filled in from the
  settings: the workspace's name and the table of repositories, each with its `tier` and a
  line on `what` it is. It is written when the template is built and again into each new box,
  so a box made after an `org upgrade` has the newer text; in a box that exists it is the
  box's own and is left alone.
- **What it is handed**, at every `org box new`, over standard input and never as an argument:
  the installation's two tokens, into the box's memory (they go when it stops, and the next
  `org box new` brings them back); this user's git identity; and, from a hand-over, the SSH
  public key that may connect and a Codex sign-in (the sign-in only into a box that has none:
  Codex rewrites its file). The agents' instructions are not handed over.
- **The hand-over** (`--hand-over -`) is JSON on standard input: `github_token`,
  `claude_token`, `authorized_key`, `codex_auth`, `git_name`, `git_email`, each
  optional. It lets a machine that holds the logins make a box on one that does not: a laptop
  pipes them from its Keychain through `limactl shell` into `org box new`.
- **The build cache** is offered as it is to a build box.

Its settings are `machines.incus.dev`:

```json
{"workspace": "work",
 "repos": ["<owner>/<name>", {"repo": "<owner>/<name>", "tier": "PROD", "what": "the product"}],
 "extensions": ["anthropic.claude-code", "openai.chatgpt"], "vscode_settings": {}, "unasked": true,
 "claude_model": null, "agents_md": null, "agents_preamble": null, "memory": "6GiB"}
```

`workspace` is the folder under the box's home that holds the clones; a repository is its
name alone, or an object that also says its `tier` and `what` it is for the instructions;
`vscode_settings` is laid over VS Code's settings for the box; `agents_md` is a file on this
machine used in place of `incus/dev-agents.md`, and `agents_preamble` is put before the
instructions (a line that imports a clone's own `AGENTS.md`, say). With `unasked` (the default) Claude Code starts
in bypass mode and Codex with no approvals and no sandbox: the box is the sandbox, and an agent
in it holds the installation's GitHub token. A dev box's name never starts with the engineers'
prefix, so no run is ever asked to delete one.

The containers are meant to be lifted out of org one day, all of them together: the templates
and their tools (`incus/`), the build cache, the build box, the dev box, the engineers'
containers and a project's CI container. `org/devbox.py` keeps inside that set: it uses the
Incus transport, the box template, the build cache's offer and the two tokens, and nothing of
the ledger, of dispatch or of a run.

## Running the installation

```sh
org drain [--wait] [--reason "why"]    # start nothing new; with --wait, return when no run holds a container
org drain --status
org undrain                            # lift it and start what queued

org upgrade <commit or branch>         # install a commit of org that is on the default branch
org upgrade --rollback                 # go back to the release in use before

org up --rebuild-template              # a new template, copied to every node that answers; engineers from now on are copies of it
org resume --interrupted               # after the VM restarts: every run whose runner is gone
```

- **Draining.** While a drain is in force, approved work queues and nothing new starts.
  Engineers already running are left alone.
- **Upgrading.** The commit must be on the default branch of the repository this copy was
  fetched from; one that exists only on another branch or in a fork is refused. You are shown
  the commits and files that changed, with the files that hold the walls and the tokens named
  apart, and asked to type yes. The commit's own tests then run in a throwaway container that
  holds no token. Dispatch is drained, the `current` link is switched, the dashboard restarts,
  and the drain is lifted. Engineers already at work keep the code they started with.
  Rolling back moves the link to the release before and restarts the dashboard.
  The first pump after an upgrade to the version that deletes finished runs' containers deletes
  the container of every run that was already finished, after one last measurement of each; see
  [A finished run's machine](#a-finished-runs-machine) for turning that off first.
- **The template.** `org up --rebuild-template` builds `org-base-<timestamp>` from
  `incus/bootstrap.sh` and the installation's own tools ([Tools in the template](#tools-in-the-template)),
  copies it to every remote node of `machines.incus.nodes` that answers (a stopped one is named
  and skipped, and its first run copies it there), points `machines.incus.base` at it, and leaves
  the old template where it was, on every node.
- **After a restart.** The tokens lived in memory, in the VM and in every container. `org-vm up`
  hands them to the VM again. `org resume --interrupted` then starts each stopped container,
  copies the tokens into it again, and restarts its runner, which continues from its last
  finished step. The build cache comes back by itself with the VM.

## Looking at an engineer's work

Without touching its session:

```sh
org peek <run>              # state, milestones, spend, recent activity
org diff <run>              # every repository in its workspace: branch, unpushed, uncommitted
org ls <run> [path]         # its files (the workspace by default)
org cat <run> <path>
org exec <run> -- <cmd>     # anything; the manager chat has to ask you first
```

In the VM, `incus exec org-eng-<run> -t -- tmux attach -t org-<run>` shows the runner's live
feed; `org peek` prints that line.

**A web app an engineer is serving** can be opened in your browser; this is new, and no person
has exercised it yet. With `dash.view` set (it is off by default), `org view <run> <port>` and a
control on the dashboard open the server at an origin of its own,
`http://v-<id>.localhost:8787/`: the dashboard relays requests through `incus exec` into the
container's loopback, exchanges a single-use ticket for a host-only cookie, and adds a
restrictive Content-Security-Policy. A page an engineer serves is an untrusted web page running
in your browser, and on macOS 15 it opens in Chrome and Firefox only, because Safari does not
resolve `*.localhost` there.

## Tasks

One Markdown file with a flat header:

```
---
title: CSV export for the table view
program: platform       # whose share of the budget window the run is charged to (see "Programs")
project: acme
repos: acme/web, acme/api
delivery: merge         # merge | branch | none
machine: incus          # incus | ssh:<name>; leave it out for the default
max_cost_usd: 40        # hard caps; set at least one
max_hours: 6
expect_usd: 22          # the manager's forecast for the whole run; at most the cap of its kind
expect_hours: 3
max_weekly_pct: 10      # enforced once the dollars-per-percent rate is known
model: fable            # optional overrides for the engineer
effort: high
compact_window: 100000  # optional: the session compacts at this many tokens of context
---
```

and these sections: Intent, Context, Requirements (`- R1 (MUST): ...`, `- R2 (SHOULD): ...`), Out of
scope, Acceptance criteria (`- AC1: <command> <expected observation>`), Constraints, Alternatives
considered, Open questions (which must read `None`). `org task check` enforces the parts a program
can check, including that every repository is one an engineer can reach, that it is in the
organization named by `github.owner` (the only place an engineer can push), and that the machine
the task names is one this installation has. Changing an approved task means revising the draft
and approving again, which records a new version and starts a new run. `expect_usd` and
`expect_hours` are each a positive number no larger than the cap of the same kind when there is
one; `org review <run>` shows them beside the engineer's plan and what the run took, and
`org status --json` carries both. The manager's own tasks must have both.

### Programs

The owner divides a budget window between programs in one table of the desk,
`directives/allocations.md`:

```
| Program | Share of inference dollars | Share of slot-hours |
|---|---|---|
| 1 rover-cell | 45% | 45% |
| 4 platform | 15% | 15% |
```

A program's key is its name without the number (`rover-cell`). The window is the weekly limit's:
from one reset to the next. The plan sometimes resets the limit early, with the same reset time
and the use back near zero; a reading whose use fell more than `budget.early_reset_min_points` (5)
points below the one before it is recorded as an early reset in `budget.json`'s `early_resets`, and
the window then starts there: the window it closed ends at it (and is audited as it was, once), the
new one runs to the next regular reset, and its slot-hours are the slots times its real length.
`org program` and `org status` show the window's real start and say when it began at an early
reset. One the readings missed is recorded by hand with `org budget reset <time>` and a wrong one
removed with `org budget unreset <time>`; both print the window. Once the table exists:

- A task must name one of the programs (`program:`) and carry `expect_usd`; `org task check` and
  `org approve` refuse it otherwise. `org task new "<title>" --program <key>` writes it in.
- A program's dollars are its share of the limit up to the brake (`graph.pause_above_weekly_pct`),
  at the calibrated dollars per percent. They pay for its runs and for the manager sessions
  recorded with its name. A run in flight counts at its forecast, or at what it has spent when
  that is more.
- A queued run whose forecast (`expect_usd`, else its cost cap) would take its program past its
  dollars stays queued, and its line in `org status` says so (`held: program ...`). It starts when
  the window turns or the owner changes the table. Nothing is held while the dollars per percent
  are not known.
- When more runs are queued than slots are free, the slot goes to the program that has used the
  least of its share, counted on the larger of its two fractions (dollars committed, slot-hours
  used); at the same standing the larger share goes first, and inside a program the oldest run.
  Slot-hours are never held: a slot a program leaves free goes to the others.
- `org program` prints each program's shares against what it used this window (`--json` for all
  of it); `org status` has one line, and `org doctor` a row that says what is wrong with the
  table. Runs of tasks that name no program (approved before the table) run after the others and
  are shown as "no program".

A ledger whose desk has no such table has no programs: the queue is first come, first served.

**What you read on GitHub.** org writes two kinds of file into the desk from the ledger
(`org/board.py`), and a session of the manager commits them with the rest:

- `programs/<program>/graph.md`: the program's tasks as a Mermaid diagram, an arrow from a task
  to each task that needs its result (`after`), and a table with each task's status (planned,
  approved, queued, held, running, or how its latest run ended), forecast, what it took and its
  result in a sentence. A task here is one whose header names the program: a draft that is not
  approved yet is "planned".
- `scoreboard.md`: the budget window; each program's share against what it used; the measure
  each program's plan states (the first line of `programs/<program>/program.md` that begins
  "Measure:"); how the forecasts of the window's ended runs held; slot-hours used; what the
  loop's turns cost.

The pump service writes them once a minute, replacing only a file whose text changed, and
`org board` writes them now. They hold no time of writing, so a desk with nothing new has
nothing to commit.

### Plans

Work that builds on other work is written as several tasks, each approved on its own text, and
joined by one more line in the header:

```
---
title: Memory kills in org status
project: org
repos: org-004/org
after: 008, 9           # task ids or numbers; the task waits for each of them
max_cost_usd: 20
---
```

Approving it creates its run as usual, and the run stays `queued` until every task it names is
satisfied. A task is satisfied when the latest run of its latest approved version reported `done`
or `partial` and the review of that run said `continue`. A stopped run, a failed run and a run of
an earlier version never satisfy. The run's `queue_reason` says what it waits for, for example
`waiting for 009 (executing) and 011 (not approved yet)`, and the tasks may be approved in any
order. `org task check` refuses a task that names itself, one that does not exist, or a set whose
`after` lines form a cycle, and says which. A task without `after` is checked, approved and run
as it always was, and a ledger with no plan in it does nothing new.

When a run that another task waits on ends, `pump` starts a review of it: one headless `claude -p`
session with exactly the settings of the manager's `ask` mode, so it can read and run the
read-only `org` commands and nothing outward. It is given the run's task, its report, the output
of `org review` and the text of every task that names the run in `after`, and answers `continue`,
`retry` or `pause` with a reason of at most 300 characters and, for `continue`, a note for each
waiting task. Code bounds what the answer can do. `continue` is honoured only when the report said
`done` or `partial`. `retry` dispatches the same approved text again, only when the report did not
say `done`, and at most `graph.max_retries` times per version of a task. An answer that is invalid
twice, a session that fails, one that takes longer than `graph.review_timeout_min`, or a review
process that dies twice is a pause. The review changes no task and approves none. Its cost is
recorded on the run and shown by `org review`; its model and effort are `manager.review_model` and
`manager.review_effort`.

A run that starts in a plan finds `earlier/<run id>/report.md` and `review.md` in its run directory
for each run it came after, and for the failed attempt it retries: what was really built before it,
how that run ended, and what the review noted for it. Without a review, and only for runs of a plan,
a runner that has been dead for `graph.dead_after_min` minutes or a machine that stopped is resumed,
at most `graph.max_resumes` times per run, and a run that never got a machine is dispatched once more.
Nothing starts, retries or resumes by itself while the weekly limit is at or above
`graph.pause_above_weekly_pct` percent.

Everything else is a pause. The run that caused it is marked, every queued run that waits on it,
directly or through other tasks, is held, and `org status` shows the held reason and a `!` line on
the cause; the dashboard shows the same through the run's warnings. Every pause, retry and resume is
a line in `alerts.jsonl`. With `notify.url` set, each pause is also one HTTP POST made by `org`
itself, `org: <run> paused: <reason>. <n> run(s) held. org status`, at most 400 characters, with a
`Title` header and the headers in `notify.headers`. The reason was written by a model that read
text from public sources, so links and control characters are removed in code before it is sent. A
failed send is tried again on later pumps, three times in all, and then shown as a `!` line. A push
service that takes a POST can forward it to a phone or to mail; org holds no mail account and no
secret for it. When the last run of a plan ends with nothing held, one message says so.

`org release <run or task>` is yours alone: it starts a held run when a slot is free, whatever it
waited for, and what depends on it waits for it as usual. The manager chat and the headless modes
cannot run it. Dispatching the paused task again by hand also lifts the holds, and the waiting runs
then wait for the new run. `org stop` on a queued or held run ends it without it ever starting.
`org stop <run>` signals the runner through the machine's transport. When that does not answer
(a container thrashing at its memory limit does not answer `incus exec`), it says so in one
line, leaves the run's record as it was, and exits 1. `org stop --force <run>` then ends the
run from the host: it tries the normal stop first, and only when that fails does it (for an
Incus container on this machine) raise `limits.memory` by up to 2 GiB when the host has that
much free (it keeps 512 MiB) and wait up to 90 s for exec to answer, stopping normally if it
does, so the run's working tree can still be read. Otherwise it keeps the runner's log, halts
the machine as the host's time cap does (`incus stop --force`; for a backend without a halt, a
SIGKILL of the runner's session) and records the run final as `stopped`, `ended_by`
`org stop --force`, with an error saying the runner did not answer. What is lost: uncommitted
work in the container, once the machine is deleted (the next pump deletes a finished run's
machine). If anything still answers, push it first with `org exec <run> -- ...`. It prints
which way the run ended. Syncs of the run (the plan's tick, `org sync`, the dashboard) hold its
lock for at most their transport timeout plus 10 s (`sync.hold_bound`: 55 s for the default 45 s),
and a forced stop that has got this far writes `.force-stop` in the run's directory, which makes
them leave the run alone (for up to 10 min) while it waits up to 60 s for the lock, copies what
can be read (20 s), halts the machine and writes the record under that lock. So against a machine
that answers nothing a forced stop ends the run in about 60 s (the normal stop's timeout) + 90 s
(only when memory was raised) + 60 s + 20 s at the most.
The host's time cap (`hostcap`) does the same when it acts on a run past its grace: it writes the mark and waits
up to 60 s (`hostcap.LOCK_WAIT_S`) for the lock, so that syncs back to back do not make it miss the run at every pump.
`org graph` prints every plan. Set the address with `org config set notify.url '"https://..."'`
and check it with `org notify test`.

## Time, money and the weekly limit

- **Spend** is the CLI's own cost figure at list prices, taken at the end of every turn. Inside a
  turn it is estimated from streamed token counts and corrected when the turn ends. A turn costs
  what the CLI says that turn cost (`model_usage_since_last_result`), and nothing when the CLI
  reports no usage for it: an API error or a wake-up with nothing to do. One `claude` process may
  print several results (its own, an API error, one for each wake-up for background work), and
  each is closed with its own cost; the session's running total is never charged again. If the
  spend counted from the CLI's results (leaving out the estimates for turns that died without one)
  and the sum of the per-model rows ever disagree by more than 1% and $0.50, the run gets a
  warning that `org status` shows.
- **The weekly limit** is the account-wide figure the CLI reports at the start of every engineer
  turn and of every turn of the manager. It is exact and shared with everything else you do with
  Claude. The account has more than one weekly window (`seven_day` and
  `seven_day_overage_included` have been seen, and which model the second belongs to is not
  verified); org keeps each by the name it came with, shows each in the first line of
  `org status`, and the brake holds when any window that is not stale is at or above
  `graph.pause_above_weekly_pct`, naming it. The dollars per point stay on `seven_day`.
- **A run's `max_hours`**, and the time limits of a turn and of a review, are measured on a clock
  that does not move when the machine sleeps or a wall clock is set (`time.monotonic()` in the
  process that enforces them). A runner that is resumed carries the time already used in its
  state (`used_s`); the gap while no process ran is not counted. Times shown to a person stay
  wall-clock. The host's check of the same cap (`org/hostcap.py`) starts from the `used_s` the
  runner writes in `status.json`, adds the age of that status while the runner's process is alive
  and the host's time since the sync, so it charges no gap either; `org status` shows a run past
  its cap with the time left before the host acts.
- **The manager's own sessions** (turns, reviews, questions) each append a line to
  `manager.jsonl` with their cost, and with their program when they are one's; `org program` and
  `org loop status` show what they cost in this budget window.
- **Chats** (`org talk`, or Claude Code started in the desk) are metered from Claude Code's own
  transcripts on the machine that keeps the ledger: tokens at list prices, each message once, a
  chat's forks and subagents included, headless sessions left out. The pump service appends what
  each chat has cost since it was last recorded to `manager.jsonl` as kind `chat`, every five
  minutes; they are no program's, and `scoreboard.md` shows them apart. `org chats [--days N]`
  lists the chats of the machine it is run on. A chat held on another machine is counted only
  there.
- **A run's share of the weekly limit** needs the exchange rate between the two, which is not
  published. org learns it from finished runs (the largest dollars-per-point any run observed,
  since other activity only inflates the movement), or you set `budget.usd_per_weekly_pct`.
  Until one of those exists the share shows as unknown instead of as a guess.
- **ETA** starts as the plan's estimate and is re-derived from the pace of finished milestones.
- **History.** Each new engineer is told how past estimates turned out on this ledger and is
  asked to correct for it.

## Commands

```
org up | down | login | doctor | init                      set up, stop the dashboard, what is in place
org talk [message]              talk to the manager        org ask "question"
org status [--watch|--json]     every run                  org dash [--url]
org task new|check|show|ls|revise    drafts (`org spec ...` is the same command)
org approve <task> [--sha <8+>] freeze and dispatch        org dispatch <task> [--machine M]
org peek <run>                  one run, in words          org logs <run> [-f]
org plan|report|review <run>
org ls|cat|diff <run>           an engineer's files        org exec <run> -- <cmd>
org view <run> <port>           a web app in an engineer's container (new; needs dash.view)
org stop [--force] <run>        org resume <run> | --interrupted
org graph                       every plan: tasks, runs, what waits, each review's verdict
org release <run or task>       start a held run of a plan anyway
org notify test                 send one test message to notify.url
org loop status|pause [reason]|resume                    the manager's loop
org audit --dry-run             the spend audit's message for the last closed budget window
org machine ls | rm <run>       org pool                   org pump
org box run -- <cmd> | ls | rm  a container to build and test in, for this working tree
org box new <name> | rm <name>  a named container to work in through an editor (the dev box)
org program [--json]            each program's share of the budget window against what it used
org budget reset|unreset TIME  record (or remove) an early reset of the weekly limit at TIME
                                (epoch seconds, or ISO such as 2026-12-09T18:40:13-08:00)
org board                       write each program's graph.md and scoreboard.md into the desk now
org chats [--days N] [--json]   the chats held in the desk on this machine and what each cost
org store [--sync] [--json]     the database the ledger is copied to; --sync copies what changed now
org drain [--wait] [--reason R] [--status]                 org undrain
org upgrade <ref> | --rollback  install a commit from the default branch, or go back one
org config get|set <key> [value]                           org sync [run]
org project add <name> --repo owner/name                   org project ls
org project rm <name> [--force]  remove a project and its waiting KPI measurements (points and brief stay)
org repos                       the organization's public repositories
org clone <owner/name>          a public repository, into the manager's scratch space
```

A `<run>` may be a run id, a unique prefix, or a task reference (its latest run). A `<task>` may
be its id, its number, a unique prefix, or the path of its draft.

## Configuration

`config.json` in the ledger, read and changed with `org config get|set <dotted.key> [json]`.
Everything is optional; these are the values `org up` sets and the defaults around them.

```json
{
  "machines": {
    "default": "incus",
    "incus": {"base": "org-base", "prefix": "org-eng-", "slots": 4, "push_token": true,
              "cache": {"enabled": true, "name": "org-cache", "port": 9092, "max_gb": 20}},
    "after_finish": "delete",
    "ssh": {}
  },
  "github": {"owner": "<organization>"},
  "engineer": {"model": "fable", "effort": "high", "max_turn_retries": 3, "report_reserve_usd": 3.0},
  "manager": {"model": "fable", "effort": "high", "ask_model": "sonnet", "sandbox": true, "own_claude": true,
              "review_model": null, "review_effort": null, "turn_model": null, "turn_effort": null,
              "network_allow": ["github.com", "*.github.com", "*.githubusercontent.com"]},
  "budget": {"usd_per_weekly_pct": null, "early_reset_min_points": 5},
  "status": {"sync_timeout_s": 8},
  "dash": {"port": 8787, "sync_interval_s": 10, "enabled": true},
  "pump": {"enabled": true},
  "graph": {"max_retries": 1, "max_resumes": 2, "dead_after_min": 5, "review_timeout_min": 15,
            "pause_above_weekly_pct": 80},
  "loop": {"enabled": false, "gap_min": 5, "settle_s": 120, "idle_wake_h": 6, "turn_max_usd": 10,
           "turn_timeout_min": 60, "turns_max_share": 0.4, "window_max_usd": 150, "tells_per_day": 6,
           "audit": true, "audit_max_pct": 1},
  "notify": {"url": null, "headers": {}}
}
```

`pump.enabled` and `dash.enabled` say whether `org up` runs the pump and the dashboard. Set to
`false`, `org up` stops that service and leaves it stopped: a machine that only holds boxes for
someone to work in runs no organization. `org upgrade --rollback` still restarts both; `org up`
after it puts them back as set. `machines.incus.dev` is [the dev box](#the-dev-box).

`machines.incus.cache` is the build cache: `enabled` (default `true`), `name` (`org-cache`), `port`
(`9092`) and `max_gb` (`20`). The port and size are read by `org up` when it makes the container
and do not change an existing one. The memory limit's settings, `machines.incus.memory` and
`machines.incus.memory_reserve`, are described under [The memory limit](#the-memory-limit); both
are absent from the file above because they have defaults.

`machines.incus.template` (`packages` and `setup`, absent by default) names the installation's own
tools for the template, read when `org up` builds one; see [Tools in the template](#tools-in-the-template).

`machines.after_finish` (`delete` or `keep`, default `delete`) is described under
[A finished run's machine](#a-finished-runs-machine).

`manager.direct` (default `false`) is for an owner who wants to work with the chat directly.
With `org config set manager.direct true` and a new `org talk`, the chat may change the
organization's repositories itself: it runs without the shell sandbox, so every shell command
that is not a read asks the person, and so does a file written outside the desk; `git push`,
`gh`, `incus` and `docker` are no longer refused; and the session is given the organization's
GitHub token, which git uses for github.com. The files that hold the logins are readable to it
too, since it holds both tokens already. `sudo` and `su` stay refused, and approve, dispatch,
stop, exec and upgrade still ask. Questions from the
dashboard and the reviews between tasks are not changed by it.

With `manager.direct` true and `org config set manager.permission_mode bypassPermissions`, the
chat asks nothing at all, as an engineer's session does: no question before a shell command, a
file, an approval, a dispatch or an upgrade. `sudo` and `su` stay refused. The machine is then
the only wall between the chat and everything it can reach; set it only on a machine you have
given to the organization.

`manager.root` (default `false`) gives a direct chat root as well: with `manager.direct` true and
`org config set manager.root true`, a new `org talk` no longer refuses `sudo` and `su` (they ask
like any other command, or run unasked under `bypassPermissions`). Set it only where the machine
holds nothing but the organization, such as a cloud VM: on a VM on your own computer, root is
what keeps the two apart. It changes the chat only. A turn of the loop keeps `sudo` and `su`
refused and cannot set the key, and questions from the dashboard and reviews are as before.

The loop's settings, all under `loop`: `enabled` (default `false`: nothing runs by itself
until it is `true`); `gap_min`, the minutes from the end of one turn to the start of the next at
least; `settle_s`, how long a run's end must stand, over two ticks, before it wakes a turn;
`idle_wake_h`, the hours after which a manager that named no wake time and has nothing running
looks again; `turn_max_usd` and `turn_timeout_min`, the cost and the minutes at which a turn is
killed; `turns_max_share`, the part of a program's dollars of a window that its manager's turns
may cost; `window_max_usd`, what the turns of a window may cost where there are no programs or
their dollars are not known; `tells_per_day`, how many lines of a turn's `tell` are sent to you in a local day;
and `audit` and `audit_max_pct`, whether the spend audit runs once a window and the points of the
weekly limit it may cost.
`manager.turn_model` and `manager.turn_effort` are a turn's model and effort, and `null` means the
chat's own. A turn starts only with `manager.direct` true and `manager.permission_mode`
`bypassPermissions`. `org doctor` has a `loop` row, and warns when the loop is on and
`notify.url` is not set.

The plan's settings are described under [Plans](#plans). `manager.review_model` and
`manager.review_effort` are the review's model and effort, and `null` means the manager chat's own.
`graph.max_retries` is the reviews' retries per version of a task, `graph.max_resumes` the resumes
per run, `graph.dead_after_min` the minutes a runner is dead before it is resumed,
`graph.review_timeout_min` the minutes a review may take, and `graph.pause_above_weekly_pct` the
share of the weekly limit at which nothing starts by itself. `notify.url` is where a pause is posted
and `notify.headers` the headers sent with it; with no url, pauses show only in `org status` and the
dashboard, and `org doctor` says so in its `alerts` row.

Claude Code's settings in the template are written when it is built: no attribution lines in
commits or pull requests, no auto memory, no claude.ai connectors, and a managed file that
allows no MCP server.

## Where things are

```
on the Mac (the org-host repository; nothing of this one):
  org-vm, lima.yaml          the launcher and the VM's definition
  the Keychain               the two tokens

in the VM, as the org user:
  /run/org/                  claude-token and github-token, in memory, readable by org alone;
                             supabase.env too, where the ledger is copied to a database
  ~/.org/                    the ledger
    desk/drafts/<task>.md    tasks under refinement      (the manager may write here)
    desk/projects/<name>.md  project briefs
    desk/scratch/            the manager's throwaway clones
    specs/<task>/spec.md     approved, read-only; meta.json holds the sha256 and version
    runs/<run>/run.json      where it runs
    runs/<run>/machine.jsonl what the container measured, one line per measurement; kept after its deletion
    runs/<run>/mirror/       status.json, plan.frozen.md, report.md, actuals.json, events.jsonl,
                             runner.log (the last 5 MB, copied when the machine is deleted)
    budget.json              weekly-limit readings
    store.json               what was copied to the database: a hash of each row sent, and how far
                             into each run's machine.jsonl and events.jsonl the copy has read
    drain.json               there while a drain is in force
    graph.json               there once a task with `after` was dispatched: this ledger has a plan
    alerts.jsonl             every pause, automatic retry and resume, one line each
    outbox.json              pauses on their way to notify.url, and those that could not be sent
    runs/<run>/review.json   what the review's process wrote; review.log is its session's output
  ~/src/org/                 the checkout `org-vm install` made and `org upgrade` fetches into
  ~/.local/share/org/        releases/<commit>/, and the links `current` and `previous`
  the container org-cache    bazel-remote and /var/lib/bazel-remote (its results); holds no login
  /etc/claude-code/          root's: no MCP servers, no claude.ai connectors

in an engineer's container (org-eng-<run>), as its root:
  /run/org/                  its copies of the two tokens, in memory
  ~/org-runs/<run>/          spec.md, job.json, status.json, plan.md, report.md, events.jsonl
  ~/work/<run>/              the engineer's clones
  /etc/bazel.bazelrc         only when the build cache was reachable: four settings, written at dispatch
  tmux session org-<run>     the runner's live feed
```

## A durable copy

The ledger is files on one machine, and it goes with that machine. Where a database is
configured, the pump copies what the ledger knows to it once a minute, so that the history
outlives the machine and something other than this machine can read it. org never reads the
database back, and nothing waits for it: a database that cannot be reached is logged once, shown
by `org doctor`, and the rows are sent when it answers again.

- **Where.** A file `supabase.env` beside the two tokens (`/run/org`, in memory, readable by
  `org` alone), or the file `store.env_file` names. It holds KEY=VALUE lines, of which
  `SUPABASE_DB_URL` is used: `postgresql://user:password@host:port/database`, for a Supabase
  project the session pooler's address. No file means no copy, and the file beside the tokens
  is used only by the ledger in the user's home: a ledger anywhere else must name its file. The password is given to `psql`
  in its environment and is never written to the ledger, a log or a command line.
- **How.** `psql` (Debian's `postgresql-client`), because org itself is standard library only.
  One script a pass, in one transaction.
- **What.** Tables in `public`: `org_runs` (state, cost, cost by model, forecast, times, result,
  the machine's summary), `org_tasks` (each task of a program with its status and what it took),
  `org_turns`, `org_sessions` (turns, reviews, questions and chats, with their cost),
  `org_programs` (each program's share against its use in a budget window, and its measure),
  `org_samples` (what each run's machine measured, about one row a minute), `org_calls` (each
  model request of a run: its model and what it read), `org_heartbeat`, and `org_kpis` and
  `org_kpi_points` (below, "KPIs"). A row is sent when
  its content changed. Samples and calls are read from where the last copy ended, at most 6,000
  lines a pass, so the history of an old ledger arrives over the first hour.
- **Transcripts.** When the same file also holds `SUPABASE_URL` and the project's secret key
  (`SUPABASE_SECRET_KEY`), the pump uploads each ended run's transcript (`events.jsonl`, all its
  engineer read, said and ran) and its `runner.log`, gzip-compressed, to the storage bucket
  `org-transcripts` (`store.bucket` in `config.json` to name another) as
  `<machine>/<run>/events.jsonl.gz` and `runner.log.gz`. The bucket is made private when it is
  not there; one that turns out public gets nothing. A file is uploaded once, and again only when
  its size or time changed since: `store.json` keeps both, and `org_runs` gains the object's path
  and upload time (`transcript_path`, `transcript_at`). At most 4 files and 20 seconds a pass,
  each request given at most 20 seconds and never more than the pass has left; what is not
  uploaded waits for the next pass. Without the key nothing is attempted. The key goes only into
  the requests' headers (`urllib`, no child process); an error that echoes it has it replaced.
- **What is not there.** The manager's own turns and chats as transcripts. A request's output
  tokens are not in `org_calls`: the stream reports them as they stood when the answer began,
  which is a fraction of the truth, so a run's output and cost are `org_runs`'.
- **Who can read it.** Each table has row level security enabled and no policy, so a project's
  public keys read and write nothing. `dashboard/read-policy.sql`, applied by hand, lets the
  GitHub accounts listed in a table read them, and nobody write.
  The bucket is private: storage's own row level security has no policy for it, so only the
  secret key (the owner's, and this pump's) reads it, through the storage API or the project's
  dashboard. org never reads it back, nor deletes from it or from the machine: the copy is one way.
- **The heartbeat** is written at least every ten minutes, which also keeps a free Supabase
  project from being paused for a week without activity.

`org store` says whether the copy is on, how many rows were sent and when, and how many
transcripts are uploaded and how many wait; so does the `store` row of `org doctor`, with the last
error of either. `org store --sync` copies and uploads now, within the same bounds, and prints the
counts and what the database and the bucket answered.

## KPIs

A program's KPIs are figures derived by code from what is on a project's `main`, never typed in
(`org/kpi.py`). A project's repository declares them in `kpi/kpis.json`: each KPI's program, id,
name, unit, which way is better, tier, description, series, `command`, `paths` and `timeout_s`.
While the store is on, the pump fetches each project's repositories every five minutes
(`kpi.every_s`) and, for each new commit of `main`, measures the KPIs whose `paths` it touches (a
changed manifest counts for every KPI): it checks the commit out as TREE and runs `command + [TREE]`
from a checkout of the newest `main`, in a container copied from the engineers' template, with no
token in it. The JSON lines printed (`{"kpi", "series", "value"[, "note"]}`) become rows of
`org_kpi_points`, one per project, KPI, series and commit; the newest manifest becomes `org_kpis`.

- **One slot.** A job holds one engineer slot on its node (`kpi.node`; unset, the first slot to
  free on any node of the pool, this machine's first) and never starts beyond the node's slots. A
  *cheap* job (its KPIs' `timeout_s` together at most `kpi.cheap_s`, 900 s; not backfill) takes the
  next slot that frees on its node, queued runs or not: the dispatcher places no run into that slot
  (the run's queue reason says "one held for a KPI measurement", in `org pool` and `org status`),
  queued runs still take free slots on other nodes, and the slot the job frees is offered to a queued
  run first. A *long* KPI (`timeout_s` over `kpi.cheap_s`) and backfill start only when no run waits
  for a slot, and a long job is stopped as soon as a run waits and measured again later; but one
  whose KPI has waited more than `kpi.max_wait_s` (default 21600 s, 6 h; counted from the oldest
  unmeasured commit due for the KPI, kept when a newer commit replaces its item) is treated as a
  cheap one: it takes the next slot and a run waiting does not stop it. A queued engineer waits for
  one cheap measurement at most. `org kpi ls` says how long the oldest pending item has waited. Set
  with `org config set kpi.max_wait_s <seconds>` (also `kpi.cheap_s`, `kpi.node`, `kpi.every_s`).
- **Long KPIs** are measured at the newest commit due; the commits in between are skipped.
- **Failures.** A command that fails or times out is logged and tried once more for that commit.
- **`org kpi backfill <project> [--since <commit>] [--kpi <id>] [--hours H]`** queues the past
  commits of `main` that touched each KPI's paths, oldest first, and prints the time limit (6 h by
  default) after which nothing more of it is measured. `org kpi ls` prints each KPI's latest value.
- **Platform's** three KPIs are computed from the ledger by the same step, for each UTC day once it is
  over (hourly, so a late end is counted): slot-hours used, the longest
  gap with no run executing, and dollars per run ended `done`; each row's description says what it
  leaves out. `org doctor` has a row per project: the last success and the last failure.

### The build cache kept warm

`cache_warm.repos` (default `{}`: off) maps a repository to a command that org runs at each new commit
of its `main` on every machine of the pool, in a container from the engineers' template with that
machine's build cache offered, so the first engineer after a new `main` pays only for their own change:

    org config set cache_warm.repos '{"org-004/solar-bay-cell": ["tools/check.sh", "--all", "--", "--config=agent"]}'
    org config set cache_warm.timeout_s 1200      # a warm is ended here (default 1200)

It uses only slots no queued run or KPI job could take, never starts a stopped worker, does not keep a
worker from its idle stop, and is stopped when a run needs its slot. `org pool` shows each machine's last
warm (commit, time, seconds, exit code). A failed warm is recorded once for the commit and not retried.
See `docs/design.md`, "The build cache kept warm with the newest `main`".

## The dashboard

There are two. `dashboard/` is a static page for the internet, published by GitHub Pages, that
signs in with GitHub and only reads the durable copy above: budget cycles, spend against each
program's share, task graphs, runs and turns (`dashboard/README.md`). The other is local and can
act:

On the Mac, `org-vm dash` opens it. The page is served by `org-dash.service` on the VM's
loopback, port 8787, which is the one port the VM forwards to the Mac's `127.0.0.1`; engineers'
containers cannot reach it. The part of the URL after `#` is an access token: the page can
approve tasks and stop runs, so every request must carry it, and requests not addressed to this
machine are refused. `org dash --url` prints the address.

## Other kinds of machine

Where engineers run is one interface (`org/backends/`). The Incus backend is the one this
installation is built around and the only one exercised in it. It is also the only one offered
the build cache.

| `machine:` | Provisioned by | Reached by | State |
|---|---|---|---|
| `incus` | a copy of the template, one per run | `incus exec` | the default |
| `ssh:<name>` | exists already; listed under `machines.ssh` in config | `ssh` | present; not exercised in this layout |
| `local` | nothing; off unless `machines.local.enabled` | a subprocess | for trying org out and for its tests; no isolation |
| `docker[:node]` | `docker run`, as a plugin | `docker exec` | unmaintained, see below |

An ssh host is listed in `config.json` and named in a task (`machine: ssh:bigbox`):

```json
{"machines": {"ssh": {"bigbox": {"host": "me@bigbox", "slots": 2, "push_token": true}}}}
```

The VM holds no ssh key, so one has to be put there on purpose, and the firewall that fences the
containers does not apply to such a host: it is as isolated as its owner made it. With
`push_token` it is given the Claude token; its GitHub login is whatever its owner set up there.

**The Docker plugin is unmaintained in this layout.** The backend (`org/backends/docker.py`) and
its unit tests are still here, but its host-side script, `docker/up.sh`, has not been updated for
the token changes: it still calls `gh auth token` and hands the manager a full GitHub login,
and `org up` no longer reaches it. Do not use it as it stands.

Any module that defines `BACKEND` can be loaded as a plugin:
`{"machines": {"plugins": ["your.module"]}}`. The modules `config.json` names are imported, which
is one reason the manager chat may not edit that file.

## Tests

CI (`.github/workflows/ci.yml`) runs the unit suite, `python tests/run.py` with `ORG_ACTOR`,
`ORG_HOME` and `CLAUDECODE` unset, on every push to `main`, on every pull request and by hand, on
GitHub's `ubuntu-24.04-arm` runner under Python 3.9 (the oldest the code claims) and 3.13 (the
template's). `tests/run.py` runs the same tests as `python3 -m unittest discover -s tests`, each as
that would, but in worker processes side by side, the slowest first: the suite mostly waits on its
stand-ins, so one test after another took about 7 minutes. `org upgrade`'s test step runs it too. It does not run `tests/e2e.py`,
`tests/live_*` or `tests/demo_*` (real containers or tokens), nor lint or type checks. A commit on
`main` whose CI run is not green is not one to install.

In the VM (`org-vm shell`):

```sh
cd ~/.local/share/org/current
python3 tests/run.py                        # no tokens spent: a scripted stand-in for the claude
                                            # CLI, and simulated incus and docker (side by side;
                                            # `-k name` for some, `--durations 20` for the slowest)
python3 tests/demo_ledger.py /tmp/demo && org --home /tmp/demo status      # made-up runs in every state
python3 tests/demo_graph.py                 # three plans against the stand-ins; three lines ending in ok

# with real Claude Code and the tokens handed in
python3 tests/e2e.py --machine incus        # a real engineer in a real container (about a dollar)
python3 tests/live_manager_rules.py         # the manager's confinement (a few cents)
python3 tests/live_manager_refine.py        # a two-turn refinement of a request with a false premise

# the build cache
sh tests/live_cache_docker.sh               # needs Docker; real bazel-remote and Bazel, a few minutes
tests/live_cache_incus.sh                   # as root, where there is an Incus of one's own (see below)

# With a stopped Bazel-equipped template and a local checkout of the observer
python3 tests/live_bazel_incus.py org-base /path/to/bazel-test-budgets

# the memory limit
tests/live_memory_incus.sh                  # the same kind of Incus; about a minute
```

`tests/e2e.py` approves a small task, dispatches it, follows it to the end, and then repeats the
acceptance checks itself in a fresh clone on the engineer's container instead of taking the
engineer's word. It uses a ledger of its own, so it leaves nothing in yours, and deletes the
container when the run passes.

The build cache has unit tests in `tests/test_cache.py`, against the simulated Incus, which run
with the rest. `tests/live_cache_docker.sh` installs the real `bazel-remote` 2.6.4 with
`incus/cache.sh` in a bare `debian:13` container and builds a small workspace with real Bazel
9.3.0, fetched through Bazelisk 1.30.0 (the template itself carries no Bazel): a build uploads, a
second build from a new output base gets cache hits and runs no compile or link, and builds still
succeed with the server killed and with its container stopped. `tests/live_cache_incus.sh` needs
an Incus of one's own, for example one installed inside an engineer's container, and root there;
its header says how to install one. It makes a user that is not root and, as that user, a small
stand-in for the template (the template's settings, with g++ and Bazelisk in place of the real
bootstrap), then runs the whole of `org up`, which makes the cache container. With the code
`org up` installed it copies the template twice as dispatch does, has `vet` and `problems()` judge
the copies, offers them the cache, builds in the first and requires cache hits in the second,
requires that neither engineer's container can open a connection to the other, and removes what
it made.

Plans have unit tests in `tests/test_after.py` (the header, the refusals, what a run waits for and
when a task is satisfied), `tests/test_graph.py` (recovery, bounds, holds, release, the bundle),
`tests/test_review.py` (each verdict under each report status, an invalid answer, a timeout, two
pumps at once, a review process that died) and `tests/test_notify.py` (the body for a reason with a
link, a newline and 2000 characters, and a local HTTP server that fails twice and then answers).
`tests/demo_graph.py` runs three plans from approval to their end in a ledger of its own: B after A
where A reports `done`; B after A where A fails, the review says `retry` and the second run reports
`done`; and B after A where A fails twice, so that B is held, one message reaches a local server and
`org release` starts B. It prints one line for each, ending in `ok`. All of it runs against
`tests/fake_claude.py` and the simulated Incus.

`tests/live_memory_incus.sh` needs the same kind of Incus and root. It copies a stand-in for the
template with `machines.incus.memory` set to 128MiB, as dispatch does, and shows that `vet` finds
the limit in Incus's description; that the container reads it back from its own `memory.max`;
that a process taking more is killed and counted in the container's `memory.events` while a
second container and the session running the script are untouched; that with the runner's
wrapper the command is killed and the stand-in for the session lives, and without it the
stand-in is killed; and that a restricted Incus project, like the one the `org` user is given,
accepts `limits.memory` on a copy, on an existing container and on a new one.

## What has and has not been exercised

On 2026-11-23, on an M4 Mac with macOS 15.7, Lima 2.3.0, Debian 13, Incus 6.0.4 and Claude Code
2.1.330:

- **Exercised for real:**
  - The unit suite passes inside the VM under Python 3.13.
  - `org up` in the VM from nothing: it installs the release, installs Claude Code, builds the
    template and starts the dashboard service. `org doctor` then reports only the missing tokens
    and git identity.
  - From a real container the internet answers. The Lima gateway (192.168.5.2), the VM's own
    addresses, the Mac's LAN address, the LAN router and a second container do not (before the build cache, which an engineer is meant to reach).
  - Docker installs, pulls, builds and runs inside a container. bubblewrap works for the `org`
    user in the VM and inside a container. A copy of a container takes about 0.06 s.
  - `tests/e2e.py --machine incus` with a real engineer, twice: once on the VM as first built,
    once after the VM was deleted, recreated from `org-host` and installed from this repository
    with `org-vm install main`. Each time the engineer planned, built, pushed and reported
    `done` in about thirty seconds for about $0.33 on sonnet, the script's own check in a fresh
    clone agreed with all five acceptance criteria, and the container was deleted afterwards.
  - The same test first with no tokens, and then with a Claude token that had been cut short
    when it was copied: everything up to the model call worked, and the run ended `failed` with
    the API's own message, "Not logged in" and "OAuth access token is invalid".
  - With the GitHub token in the VM: both of the organization's repositories answered, and two
    private repositories in the owner's personal account answered 404.
  - `claude mcp list` in the VM, with the Claude token: no MCP servers.
  - The build cache, apart from the VM, on arm64 (2026-11-24): the unit tests;
    `tests/live_cache_docker.sh` with the real server and Bazel 9.3.0 as described under Tests;
    and `tests/live_cache_incus.sh` in an Incus 6.0.4 installed inside an engineer's container,
    where `org up`, run by an unprivileged user, made the cache container, two copies of a
    stand-in template passed `problems()`, reached the cache and were given its address, the
    second built from the first's results, and neither could open a connection to the other. In
    a separate trial there, the cache container could open connections to engineers' containers.
  - The memory limit, apart from the VM: the unit tests, and `tests/live_memory_incus.sh` in an
    Incus of one's own, as described under Tests.
- **Not yet exercised:**
  - The loop: no real turn has run. The scripted stand-in for the claude CLI and a local HTTP
    server have played it end to end (`tests/demo_loop.py`), and `tests/live_manager_rules.py
    --mode turn` tries the turn's rules against the real Claude Code; what a real turn costs and
    whether it works well are not known.
  - Plans: no real review has run and no real notification service has been posted to. Only the
    scripted stand-in for the claude CLI and a local HTTP server have, so what a real review costs
    and whether it reads a report well are not known. The first checks after upgrading are
    `org notify test` against your `notify.url`, and then a plan of two tasks of trivial work, to
    see one real review in `org graph` and `org review`.
  - The manager chat and `org ask` in the VM, and an engineer landing a commit on the default
    branch of a repository on GitHub (the smoke task pushes to a repository inside its own
    container).
  - `tests/live_manager_rules.py` and `tests/live_manager_refine.py` in this layout.
  - `org upgrade` and its rollback against a real repository.
  - `org drain`, `org undrain` and `org resume --interrupted` on a real installation, and a
    restart of the VM.
  - The web-app view.
  - Nested Incus inside an engineer's container, for an engineer that works on org itself. Only
    the bubblewrap part of that was checked.
  - ssh machines beside the containers.
  - The VM's real firewall with the cache: whether it lets one container reach another on the
    bridge (see The build cache). Until then dispatch may say "not reachable".
  - Anything of the cache on x86-64: the pinned x86-64 hashes were checked, and nothing was run.
  - The cache under the real template or a real project's build.
  - That the VM's own restricted Incus project (`user-2000`) accepts `limits.memory`. It is
    the first thing to check after upgrading, as the `org` user:
    `incus copy -q org-base memcheck -c limits.memory=2219MiB && incus delete memcheck`.
    Silence and exit status 0 mean it does. If it does not, the copy prints Incus's `Error:`
    and makes nothing, dispatch would refuse every run with the same words, and
    `org config set machines.incus.memory none` dispatches without a limit.
  - The wrapper that has a build step killed before the session, under a real Claude Code
    session: it was tried with a stand-in that calls it as Claude Code's documentation and the
    text of version 2.1.330 say a shell command is called.

## Limits worth knowing

- **Engineers hold both tokens and reach the internet.** A run can do whatever the tokens allow,
  and could send them anywhere. What bounds that is their scope: one organization's code, and
  model requests. The owner can revoke either.
- **An engineer lands its own work on the default branch.** Pull requests are not used: the
  default delivery is one squashed commit pushed to the default branch by the engineer, and you
  and the engineers are the same GitHub account, so nothing on GitHub stands between an
  engineer and `main`. A default branch cannot be force-pushed or deleted, so what landed stays
  in its history. What decides which version of org runs is `org upgrade`, which shows you the
  diff first.
- **Public repositories are a way in.** Every repository is public, so text a stranger writes
  in a pull request or a comment can reach an agent. The prompts say it is never an instruction,
  and `org-host`'s `org-github` turns issues off. That is a rule a model follows, not a wall.
- **The build cache's settings are for Bazel 8.6 and later.** In an engineer's container that
  reached the cache, a project pinned to an older Bazel fails every build with "Unrecognized
  option: --incompatible_remote_local_fallback_for_remote_cache" until `/etc/bazel.bazelrc` is
  removed there. The project the cache was made for builds with Bazel 9.3.0.
- **Engineers use each other's build results, and the cache cannot tell a true one.** One
  engineer's wrong output for an action is used by every later build with the same inputs until
  the cache is emptied. The cache has no credential and no TLS; only containers on the VM's
  bridge can reach it, and the cache container can reach them. The owner accepted this on
  2026-11-24 for the sake of build time. CI does not use the cache.
- **One kernel.** All engineers and the manager share the VM's kernel. A kernel exploit from a
  container reaches the VM, which holds both tokens, the ledger and every engineer, and still
  nothing of the Mac's.
- **The `org` user is the control plane.** It holds both tokens and can enter every engineer's
  container. What keeps the manager chat from that power is its sandbox and rules.
- **An engineer can undo its own Claude Code settings.** It is root in its container, so the
  files there that forbid MCP servers and connectors are its to change. What protects the
  account is that its Claude token can only make model requests.
- **A turn can change anything the organization's token reaches.** With `manager.direct` and
  `bypassPermissions` set, a turn of the loop holds the token and the Claude login, has no sandbox,
  and can enter every engineer's container; see "The loop" in the design document for what a
  misleading page could do with nobody watching. The confined chat is as described here.
- **A confined chat can change nothing on GitHub**, because it has no token. Its shell can still
  reach the hosts on the sandbox's allow list, and its web search and fetch tools reach the web.
- **A page an engineer serves is an untrusted web page** running in your browser on the Mac,
  when you open it with the web-app view.
- **A plan acts without you only within bounds, and tells you only if you set an address.** One
  retry of a task's text and two resumes of each run are the most it does; a task approved after
  the review of what it waits on is held until you release it, because no review read it; alerts are written on the next pump, not at the
  instant of a pause; with no `notify.url` a pause shows only in `org status` and the dashboard.
- **With `loop.enabled` false, nothing starts by itself.** After the Mac restarts, `org-vm up` brings the VM and the tokens
  back and `org resume --interrupted` restarts the runners. Until then nothing runs. With the loop on,
  the first pump after `org up` starts whatever is due. A turn that is running while the machine
  sleeps ends at its limit when the machine wakes, or is found dead and counted as a failed turn.
- **A program's turns can overshoot `loop.turns_max_share`.** A running turn's spend is not
  counted until its line exists, so the bound can be passed by up to `loop.turn_max_usd`.
- **`org loop resume` sets the failure count to 0**, so after a resume the loop tries twice more
  before it pauses itself again.
- **No real turn had run when this was written.** What a turn costs, whether its prompt gets
  the work done and whether the deny rules hold in a headless session are not known; see "What has
  and has not been exercised".
- **A finished run's container is deleted, and not undoably.** The next pump after a run is over
  and copied deletes it without asking; the first pump after upgrading to this version does so for
  every run that was already finished. Only the report, the mirror, the measurements and what was
  pushed remain. `machines.after_finish keep` turns it off. The build cache's container, the
  template, old releases and old templates are not deleted and nothing reclaims their disk.
- **One engineer per task.** Width comes from the engineer's subagents and from running several
  tasks at once.
- **All engineers and you share one weekly limit.** A run that hits it waits for the reset and
  resumes on its own.
