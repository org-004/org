# org: design

What the pieces are, why they are shaped this way, and what has been checked. The README says
how to use it; this says why it is built the way it is.

## The problem

One person wants several pieces of software work done at once without doing them, and without
losing track of what each costs. That takes two roles with opposite temperaments:

- A **manager** that talks to the person, is skeptical of the request, and turns it into a task
  exact enough to hand to someone who cannot ask questions. Afterwards it is the person's window
  onto the work.
- **Engineers** that never talk to the person. Each takes one approved task, plans it, does it in
  a container of its own, and reports.

Both are Claude Code sessions. Everything else in this repository is the deterministic machinery
between them.

## Principles

These are the decisions the rest follows from.

1. **The manager's side initiates everything.** It pushes the task out and pulls status back.
   An engineer's container never needs a route to the manager, so containers can be isolated, and
   reading a run cannot disturb it.
2. **A deterministic runner surrounds a non-deterministic engineer.** The engineer decides how to
   do the work. Whether a phase is over, what it cost, whether a cap was hit and what happens next
   are decided by a program, from structured output, never from prose.
3. **State is files.** One JSON file per fact, written atomically. No database, no daemon that
   must be up. Anything can be inspected with `cat`, and a crashed process loses nothing.
4. **Approval is a human act on an exact text.** The task's sha256 is in the approval command, and
   the command is one the manager is not allowed to run without the person confirming it.
5. **Numbers are measured, not recalled.** Cost comes from the CLI's own accounting. The engineer
   is handed its measured time and cost before it writes its report, and the next engineer is
   handed how past estimates turned out.
6. **Every run ends with a status and a reason.** If the engineer cannot produce them the runner
   does. `done` is lowered to `partial` unless every acceptance criterion is reported passing.
7. **Guarantees rest on mechanisms that were made to fail.** Each claim about what the manager
   cannot do is meant to be backed by a test that tries to do it against the real harness. In
   the present layout that test has not been run yet, and this document says so where it matters.
8. **Nothing an engineer can change runs on the Mac.** Engineers can push to this repository. So
   the Mac runs a separate repository that their token cannot reach, and org is fetched and run
   inside a VM that has nothing of the Mac's in it.
9. **A credential is as wide as its job.** Two tokens enter the VM, each scoped to what an
   engineer needs, and they live in memory. The manager chat is given no GitHub token at all.

## Components

```
            the person
                │  talk / approve / watch
   ┌────────────▼─────────────────────────────────────────────┐
   │ manager                                                  │
   │   org talk     Claude Code + persona, confined to a desk │
   │   org pump     the timer: queue, caps, the loop's tick   │
   │   org dash     status page, chat box                     │
   │   ledger       drafts · approved tasks · runs · budget   │
   │   dispatch     place ▸ provision ▸ vet ▸ bundle ▸ start  │
   │   sync         one read-only snapshot per run            │
   └────────────┬─────────────────────────────▲───────────────┘
        bundle  │ over a transport            │ snapshot (JSON)
   ┌────────────▼─────────────────────────────┴───────────────┐
   │ an engineer's container (one per run)                    │
   │   runner       plan ▸ milestone… ▸ report                │
   │     └─ claude -p   one resumed session, bypass mode      │
   │   run dir      task · job · status · plan · report · log │
   │   workspace    the engineer's clones, caches, worktrees  │
   └──────────────────────────────────────────────────────────┘
```

| Module | Side | Job |
|---|---|---|
| `ledger.py` | manager | paths, ids, config |
| `task.py` | manager | draft template, checks (among them the one organization), approval |
| `secrets.py` | both | the two tokens: where they are, what hides them, the environment of a process that acts as the person. The only reader |
| `dispatch.py` | manager | choose and place a machine, tokens, bundle, start, stop, resume, the queue, draining, reaping |
| `backends/` | manager | one kind of machine each: how to pick, create, vet, reach and remove it (`incus`, `ssh`, `local`; `docker` as a plugin) |
| `cache.py` | manager | the build cache as dispatch sees it: look, probe from an engineer's container, write Bazel's settings, the `org doctor` row and the `org pool` line |
| `transport.py` | manager | run a script on a machine: Incus, ssh, local, Docker |
| `admin.py` | manager | a drain that waits, upgrade and rollback, the organization's list of repositories |
| `sync.py` | manager | pull snapshots into `runs/<run>/mirror/` |
| `status.py` | manager | one document for the terminal, the page and the manager |
| `budget.py` | manager | weekly-limit readings, the learned dollars-per-percent rate, estimate history |
| `manager.py` | manager | launch the manager chat and the read-only question mode |
| `login.py`, `doctor.py` | manager | which tokens are in place; what is missing, and what is wider than it should be |
| `dash.py`, `web/` | manager | the status page and its API |
| `runner.py` | engineer | the three phases, recovery, caps, status |
| `stream.py` | engineer | read the CLI's event stream: spend, activity, limit state |
| `schemas.py`, `prompts/` | engineer | what each turn must return, and the engineer's instructions |
| `bin/org`, `incus/` | the VM | the wrapper, `org up` and `org down`, the template's setup (`bootstrap.sh`, with the installation's own tools from `machines.incus.template` through `template_env.py`) and the build cache's (`cache.sh`) |
| `docker/` | | the Docker plugin's image and host script; unmaintained |

The engineer's side is the same package: dispatch copies it into the run directory, so a run
keeps the code it started with even if the manager's copy is upgraded mid-run.

## Where everything runs

One Linux VM on the person's Mac holds everything: the manager, the ledger, and every engineer as
a container inside it. The VM is made by a separate repository, `org-host`, in the person's
personal GitHub account: a Lima VM definition and the `org-vm` launcher. That repository's README
is the account of the Mac's side and of what the VM can reach; this section says what org relies
on and does not repeat it.

```
 the Mac: Lima + org-host (lima.yaml, org-vm). The Keychain holds the two tokens.
        │ commands in, the tokens over stdin                 127.0.0.1:8787 ▲
 ┌──────▼───────────────────────────────────────────────────────────────────┴──┐
 │ the VM (Debian 13)   no Mac files · no route to the Mac's loopback          │
 │                                                                             │
 │  root, admin    the firewall, /etc/claude-code, Incus itself; org-vm only   │
 │                                                                             │
 │  org            no sudo; Incus project user-2000 and its bridge, no other   │
 │    holds        the ledger (~/.org) · /run/org: the two tokens, in memory   │
 │    runs         org · the manager chat (bubblewrap) · org-dash.service      │
 │         │ incus copy · incus exec · incus delete       (names org-eng-…)    │
 │         ▼                                                                   │
 │  org-base       the template, stopped: python3, git, gh, tmux, Docker,      │
 │                 Claude Code, and no login. Only ever copied.                │
 │  org-eng-<run>  a copy of it, one per run, unprivileged                     │
 │    given        both tokens over stdin, into its own /run/org               │
 │    has          root, an init, a Docker daemon of its own, the internet,    │
 │                 and one port of org-cache                                   │
 │  org-cache       the build cache: bazel-remote, one gRPC port, no login     │
 │                  Every engineer reads and writes it; only org up enters it  │
 └─────────────────────────────────────────────────────────────────────────────┘
```

**Why a VM, and why another repository makes it.** Engineers run with every permission bypassed
and can push to this repository. Code from here must therefore never run on the Mac, where the
person's files and logins are. `bin/org` refuses to start on Darwin (unless `ORG_ALLOW_DARWIN`
is set), and the Mac-side host agent, its bridge, the OrbStack backend and `orbstack/` that
earlier versions had are gone. What the Mac runs is `org-host`, which the engineers' token cannot
reach and which is small enough to read. The VM it makes has no Mac files mounted, cannot reach
the Mac's loopback, and forwards one port: the dashboard, to `127.0.0.1:8787`.

**Two users.** `admin` is Lima's, has sudo, and is used only by `org-vm`. `org` runs everything
in this repository and has no sudo. It is in the restricted `incus` group, which confines it to
an Incus project of its own (`user-2000`) and that project's bridge. `org up` needs no root and
refuses to run as root.

**Why the manager is not a machine of its own any more.** In the previous layout the manager was
a separate machine, to keep Python and Claude Code off the Mac and to put one more wall between
the chat and the person's files. The VM now does both. Inside it, org runs directly as the `org`
user, beside the containers it creates, with the ledger in `~/.org` and the dashboard as a systemd
user service (`org-dash.service`). The manager chat is confined by Claude Code's bubblewrap
sandbox and by permission rules, described below.

**Why containers, and why Incus.** An engineer needs a whole system: to install packages, run
services, and build and run containers, because that is what real projects' tests need. A Docker
container gives the first two and not the third without a nested engine. An Incus system
container is a Linux system with its own init, and with `security.nesting` it runs a Docker
daemon of its own. On the VM's btrfs pool a copy of the template is copy-on-write and took about
0.06 seconds when measured.

**The template.** `org-base` holds everything an engineer starts with, so starting a run is a
copy and nothing is installed per run. `org up` builds it: `incus init images:debian/13` with
nesting on, the network card's two security settings, then `incus/bootstrap.sh` run inside it as
root, then stop. The build is refused if a tool is missing or if a login is found in the result.
The template holds no login at all: a token baked into it would be in every engineer's container
and on the VM's disk. It is left stopped, because a copy of a stopped container is a clean copy
and a template that never runs cannot drift; `org up` stops one it finds running.
`org up --rebuild-template` builds a new one under a dated name and points `machines.incus.base`
at it, leaving the old one for the runs that were promised it. It is built on this machine only;
every remote node of `machines.incus.nodes` that answers gets a copy before the switch, and a node
that did not answer (a stopped `w1`) gets one from the first run placed there, under a lock of this
machine so that two runs at once copy it once (`template_on` in `org/backends/incus.py`). Building
on each node would take minutes each and could make templates that differ. The template carries no Bazel and no
build cache settings: see "The build cache" below for why those are written at dispatch.

**The backend acts only on its own containers.** Every action of the Incus backend passes one
check first (`_own()` in `org/backends/incus.py`): the name must start with the configured
prefix (`org-eng-`) and be a plain container name. A template whose name starts with the prefix
is refused, since a run could then be asked to delete it, and a run record cannot point org at
another container. Three other parts of org name containers outside the prefix, on purpose: `org
up` creates the template and the build cache, and `org upgrade` creates and deletes a test
container (`org-test-<commit>`). A cache whose configured name starts with the prefix is
refused, as the template's is. All of it happens inside the `org` user's own Incus project.

**What makes a container a box.** Before an engineer starts, the backend's `vet` reads Incus's
own description of the new container, not anything inside it, and refuses the run if the
container is privileged, has any device beyond its root disk and its network card, shares a
directory from the VM, or has a network card without `security.port_isolation` (it could reach
the other containers) or without `security.ipv4_filtering` (it could take another address).
`machines.incus.allow_open` overrides the refusal. This is the check an engineer's container
passes; the build cache's container is deliberately not held to the isolation part of it (see
"The build cache"). The check runs at dispatch and nothing re-checks a container later. An
engineer cannot change those settings from inside its container; the `org` user could. `vet`
also reads the container's memory limit back, as the next paragraphs describe.

**The memory limit.** On 2026-11-24 the VM (11951 MiB, no swap) ran out of memory while three
engineers were building. The kernel killed a test run in one container and five processes
outside the containers, among them things the VM needs. Nothing bounded what a container could
take, so the walls above kept engineers from each other's files and addresses and not from each
other's memory. A hard limit per container moves a build that is too large to fail where it was
started, with the kernel killing a process in that container, and makes the sum of the
containers' memory something that can be arranged to fit.

The limit is `machines.incus.memory`. Absent or `"auto"`, each container gets
`floor((MemTotal - reserve) / slots)` in whole MiB. The division by slots is what makes the
containers fit together: the pool already says how many run at once, so the share is what is
left of the machine for each. `MemTotal` is the machine's, from `/proc/meminfo`, not a figure
written down, so a bigger VM gives bigger shares. The reserve, `machines.incus.memory_reserve`
(default `3GiB`), is the part kept for what the limit does not cover: the machine's services,
Incus's daemon, the manager chat and the dashboard, which run beside the containers and which
nothing limits. On the VM, 3072 MiB reserved: 4 slots give `2219MiB` each, 2 slots `4439MiB`.
`none` is no limit. A size (a positive whole number followed by `MiB` or `GiB`) is taken as
given, for an owner who accepts overcommitting; `org doctor` still warns when the limit times
the slots exceeds `MemTotal` minus the reserve. Anything else is refused with a sentence naming
the setting, because a typo that silently meant "no limit" would restore the failure it is there
to prevent. With `auto`, and no slot count or no readable `MemTotal`, there is nothing to divide
and so no limit, and `org doctor` says so. `org up --memory` sets the first setting as `--slots`
sets the slots.

A ledger with no `machines.incus.memory` gets the automatic limit after `org upgrade`; that was
chosen over leaving old installations unlimited, because they are the ones that failed. On a
small machine it is noticeable: 4 GiB and 4 slots give (4096 - 3072) / 4 = 256 MiB each, and
`org doctor` warns that is too little (it warns under 2 GiB). The owner lowers the slots or the
reserve, or sets a size. It applies to containers made after the upgrade; one already running
is left alone, since a limit that arrived under a build in progress could kill it, and a stopped
one gets the limit when `org resume` starts it: set, read back from Incus as `vet` reads a new
container's, and written into the run's facts so that the runner about to start tells the
engineer. A run dispatched before the upgrade carries the old release's runner, which does not
know the fact, so its container is limited and its engineer is not told.

The limit rides on the copy command itself: `incus copy` is given `-c limits.memory=<n>MiB`, so
the copy never exists, and never starts, without it. Setting it afterwards would leave a window
in which a container is unbounded, and a failure to set it would leave a container that looks
like any other. Incus's own default is a hard limit. Then, in the order "Before an engineer
starts" gives, `vet` reads Incus's description of the container, and refuses the run if
`expanded_config` (the container's settings with its profiles') does not carry exactly the limit
asked for, or carries `limits.memory.enforce=soft`, before any token is copied in. That reading
is of Incus's description, as the rest of `vet` is, and not of anything inside the container.
The refusal, and a refused copy, name `org config set machines.incus.memory none` as the way to
dispatch without a limit, so a project or profile that will not take the key does not leave the
owner stuck. The limit is stored in the run's machine record. `org upgrade`'s throwaway test
container gets the same limit, since a suite that needs more should fail there and not in an
engineer's container; the template and the build cache's container get none, because the
template runs only while it is built and the cache's memory is the reserve's to cover.

**What is killed first.** A hard limit alone chooses its victim by the kernel's score, and the
session (Claude Code) and the runner hold memory for the whole run, so a large build could cost
the run its session instead of its own compiler. With a limit in force the runner gives Claude
Code a wrapper through `CLAUDE_CODE_SHELL_PREFIX`, which Claude Code documents as running every
shell command as `<wrapper> '<command line>'`. The wrapper raises its own `oom_score_adj` to 500
and then runs the command, so the commands the session runs, and what they start, score higher
than the session and the runner, and the kernel kills a build step before the session. Raising
one's own adjustment needs no privilege; nothing is given to anybody, and the wrapper is not a
way to lower anyone's score. What it does not reach: containers the engineer starts through a
Docker daemon are that daemon's children, not the shell's. The engineer's prompt says how much
memory it has, that the limit is hard, that a compiler or test ending with `Killed` or
`terminated` is a reason to lower parallelism and not to run it again unchanged, and that
`/sys/fs/cgroup/memory.events` counts the kills.

**What the owner sees.** The kernel's count of kills for memory is read from outside the container
(see "A finished run's machine"), and every sync's snapshot also carries the container's own
`oom_kill` count, read from `/sys/fs/cgroup/memory.events`; the record's `oom_kill` is the larger of
the two, so a container with an older bundle shows it too. `org status` prints a `!` line under the table
(`! <run>: 2 processes were killed for memory in its container (limit 2219MiB)`), `org peek`
shows the same and `org status --json` carries `oom_kill`. The count includes kills in
containers the engineer runs inside its own, as the kernel counts a cgroup with everything under
it, so it can say more than the engineer's own shell did. A restarted container counts from
zero, so sync keeps the highest count it has seen and never lowers it: that kills happened in
a run stays visible, at the price of undercounting after a restart. `org doctor` has a row `memory per
engineer` (limit, slots, reserve, machine memory) and warns when there is no limit, when the
limit times the slots exceeds `MemTotal` minus the reserve, and when the limit is under 2 GiB.
`org pool` shows the limit on the Incus line.

**What the limit does not cover.** Everything outside the engineers' containers: the machine's
services, Incus's daemon, the manager chat, the dashboard and the build cache's container. The
reserve is the margin for them and nothing limits them. There is no swap, CPU, disk or
process-count limit.

**The network.** An engineer reaches the internet, to clone, install and call the model. It
cannot reach the Mac, the LAN, the VM itself or another engineer's container, and of the VM it
can only ask for an address and a name. The one exception is one port of the build cache's
container, described below. Two things hold the rest. The per-card settings above are Incus's,
set on the template and inherited by every copy; port isolation is what keeps one engineer's
card from another's. A firewall in the VM, installed by `org-host` and owned by root there, drops
what containers send to private, link-local and other non-public ranges and all of their IPv6.
An engineer is root in its container and can change neither. The firewall's rules name the
containers' bridges: they do not filter what the `org` user's own processes send.

**Credentials.** Exactly two tokens enter the VM. `org-vm` keeps them in the Mac's Keychain and
pipes them in at every start, into `/run/org`, a memory-only directory that the `org` user alone
can read.

| Token | What it is | What it can do |
|---|---|---|
| Claude | what `claude setup-token` prints | model requests only; documented as unable to fetch the account's claude.ai connectors |
| GitHub | a fine-grained token whose resource owner is one organization; Contents, read and write | read and push code there; it cannot create repositories, change settings or edit workflow files |

`org/secrets.py` is the only reader. Dispatch copies both into each engineer's container over
stdin, into that container's own `/run/org`, and the runner exports them to the session as
`CLAUDE_CODE_OAUTH_TOKEN` and `GH_TOKEN`; git asks `gh` for its password and `gh` reads
`GH_TOKEN`. Nothing reads `gh auth token` or performs a browser login any more, and `org login`
only reports what is in place: a login made in the VM would be the whole account, not the narrow
pair. `org doctor` fails on a GitHub token that is not fine-grained and on a
`~/.claude/.credentials.json`, which is what `claude /login` leaves. The git identity (a name and
an address) is copied from the VM's git config, where `org-vm` put it.

**Claude Code is locked down in both places, to different strength.** In the VM,
`/etc/claude-code/managed-mcp.json` holds an empty server map and the managed settings set
`disableClaudeAiConnectors`; root owns both, so neither the `org` user nor the chat can change
them. Every session org starts, manager and engineer alike, is given
`ENABLE_CLAUDEAI_MCP_SERVERS=false`, and the manager's settings deny every `mcp__*` tool. The
template carries the same two files. There the honesty is different: an engineer is root in its
own container and could undo them. What protects the account from an engineer is not those
settings but the token's scope, which is model requests.

**Before an engineer starts**, in this order: the container is copied and started; dispatch asks
it what it has (python3, git and Claude Code, or the run is refused; whether a Docker daemon
answers and how many cores, which the engineer is told); `vet` reads Incus's description of it;
the build cache is offered to it, if there is one; only then are the tokens and the git identity
copied in, the bundle unpacked and the runner
started. A dispatch that fails at any step removes the container it made, so a refused container
is never left running and never receives a token.

**The pool.** `machines.incus.slots` is how many engineers' containers may run at once. A run
that finds no free slot is recorded as queued, and `pump()` starts it when a slot frees. `pump()`
runs whenever something reads the ledger (status, the dashboard's loop), so the queue moves
without a scheduler process of its own. Placement is decided under a lock, so two readers cannot
hand out one slot twice. Slots are counted from the ledger, not from `incus list`, so a finished
run whose container still exists does not hold a slot. A run left in `provisioning` by a process
that died would hold its slot for ever, so `pump()` first reaps such runs: each records the
process that was setting it up (pid and boot id), and when that process is gone the run is
recorded as failed and what was made of its container is removed.

**Draining.** `org drain` writes a flag in the ledger (`drain.json`), under the same lock that
placement is decided under, and `dispatch.start()` reads it under that lock: once `org drain`
returns, nothing starts. Approved work is still recorded and stays queued, with the reason beside
it. Running engineers are not touched. `--wait` returns when no run holds a container, and
`org undrain` removes the flag and starts what queued.

**Restarts.** The tokens are in memory, so stopping the VM loses them in the VM and in every
container. Nothing on the Mac starts the VM by itself: `org-vm up` does, and hands the tokens in
again. `org resume --interrupted` then finds every run whose container is there and whose runner
is not, starts the container if it is stopped, copies the tokens in again, and restarts the
runner, which continues from its last recorded step. A resume of a single run does the same.

**Releases and upgrades.** `org up` installs the copy it is run from as a release,
`~/.local/share/org/releases/<commit>`, and moves the `current` link to it, remembering the one
before as `previous`. An upgrade is the moment code written by engineers starts running beside
the tokens and the ledger, so `org upgrade <ref>` makes it the person's decision on an exact
commit:

- The commit must be an ancestor of the origin's default branch. GitHub serves a commit pushed
  to any fork through the parent repository's address, so having a sha proves nothing; being
  merged does.
- The person is shown the commits and the files that changed since the release in use, with the
  files that hold the walls and the tokens listed apart, and types yes. Without a terminal the
  command refuses unless `--yes` is passed.
- The commit's own tests run in a throwaway container copied from the template. It holds no
  token and is not the `org` user, so code nobody has run yet does not run beside the ledger.
- Dispatch is drained, the commit is installed (which switches `current`), the dashboard is
  restarted so it runs the new release, and the drain is lifted. Engineers already at work are
  not waited for: they keep the code they were bundled with.

`org upgrade --rollback` swaps `current` and `previous` and restarts the dashboard. It moves
links only: it does not drain, and it does not undo anything the newer release wrote to the
ledger. The first install, `org-vm install <ref>`, is `org-host`'s and takes the ref it is given.
With no `current` link, or no `previous`, it refuses in a sentence (`AdminError`) and changes nothing.

**The dashboard's port.** `org-dash.service` serves the page on the VM's loopback, port 8787,
and Lima forwards that one port to the Mac's `127.0.0.1`. Nothing else a process in the VM
listens on is forwarded, so a server an engineer starts does not appear on the Mac. Containers
cannot reach the VM's loopback, and the firewall leaves them no port of the VM but the ones
that hand out addresses and names. The cache's port is not a port of the VM: it is the port of
a container on the bridge.

**Backends.** Where engineers run is one interface (`org/backends/`): choose a machine for a run,
say how many may run at once, create it, vet it, reach it, remove it.

| Kind | Provisioned by | Reached by |
|---|---|---|
| `incus` | a copy of the template, one per run | `incus exec <name> -T -- bash -c …` |
| `ssh:<name>` | exists already | `ssh <host> bash -c …` |
| `local` | nothing; off by default | `bash -c …` |
| `docker[:node]` (plugin) | `docker run` on a pool node | `docker exec` |

A transport does one thing: run a bash script on a machine with optional bytes on stdin. Files
and tokens travel on stdin, files as base64, so nothing depends on scp or a binary-clean channel
and no token is ever on a command line.

The ssh and local backends are still present and secondary. An ssh host is set up by its owner:
of the two tokens dispatch gives it the Claude one, if asked, and not the other. The VM holds no
key to reach such a host unless the person puts one there, and none of the walls above apply to
it.

**The Docker plugin is unmaintained in this layout.** The first container version made the
manager and every engineer Docker containers from one image, with the manager holding the Docker
socket. The backend and its unit tests are still here (`org/backends/docker.py`), but the
host-side script `docker/up.sh` has not been updated for the token changes: it still calls
`gh auth token` and gives the manager a whole GitHub login, and `org up` no longer leads to it.
It is recorded here as history, not as something that works.

## A finished run's machine

**The rule.** The owner decided on 2026-11-24, seeing ten finished engineers still running in their
containers, that a finished engineer leaves no machine behind. The record of a run is what the
engineer made explicit (its report, plan and result, which the mirror already holds) and what it
pushed to the remote. When a run's record is `final` and its state is `done`, `partial`, `failed` or
`stopped`, the next `pump` deletes its machine through the backend's `remove`. `pump` runs whenever
something looks: `org status`, `org pump`, and the dashboard's loop every ten seconds. It does so
whether or not the run left warnings, belongs to a plan, is being reviewed, is paused or is held. A
run that is not `final` is never deleted this way, and the record is read again under the lock before
the deletion, so a run that `org resume` made not final in between is left alone.

**Why no grace period and no confirmation.** A terminal run cannot be continued: the runner started
again on one says it has finished, and a retry is a new run in a new container. The engineer is told
that only its report and what it pushed survive. A grace period would keep exactly the state the
owner decided against, and a confirmation would leave containers standing with nobody asked. The
count behind a warning about unpushed work is wrong in the direction of keeping things (it counts
worker branches that were rebased into the pushed one), so a warning does not stop the deletion; it
is shown afterwards as what was deleted with the machine, and the runner also writes into
`status.json` what it was (branch names, up to 20 commit subjects, up to 50 paths per clone), which
`org review` prints. The deletion is not undoable.

**The setting.** `machines.after_finish`: absent (the key is not there) or `delete` is the rule above; `keep` is the old
behaviour, where nothing is deleted until `org machine rm <run>`. Any other value is treated as
`keep`, because a mistyped setting must never delete, and `org doctor` has a row that says the value
is not understood. Changing `keep` back to `delete` deletes everything finished at the next pump.
There is no cut-off date: the first pump after `org upgrade` deletes the container of every run that
was already finished, after one last measurement of each. An owner who wants those containers sets
`keep` before upgrading.

**The order.** For one run: a last measurement; the last 5 MB of the runner's `runner.log`, copied
into the mirror as `runner.log` (text, under that one fixed name, bounded, because it comes from the
engineer's machine); the deletion; then `machine_removed_at` on the record. A measurement that
cannot be taken (the container is stopped, Incus does not answer, a file is missing) is noted and
the deletion goes ahead: where the two pull apart, the measurements lose. A container Incus no
longer knows, or one that never existed (a run stopped while queued), is marked removed without an
error and without a warning. A machine org did not make (`remove` returns `None`: ssh, local) is
not touched and not marked.

A run stopped while it was queued had a machine chosen and never made: it is marked removed with
no measurement and no call to a backend, since a name that was never made may be another's. The
machines of several finished runs are measured and deleted side by side, eight at a time, so that
the first pump after an upgrade waits for the slowest of them and not for their sum. An answer from
Incus that is not JSON is an error, not "no such container": on that word a run is recorded as
having no machine.

**The failure path.** A deletion that fails is recorded on the run as `machine_remove_error`: the
error's text, when, and how many tries. It shows as a warning in `org status` and in the run view,
is tried again on later pumps no more than once a minute, and never raises out of `pump`, never
keeps a queued run from starting and never keeps another run's machine from being deleted in the same
pump.

**The lock.** The measuring and the deletion hold the run's own lock, the one sync holds, so a
dashboard loop and an `org status` that pump at the same moment end with one record: one of them
calls Incus, or the second finds the container gone, and neither loses the other's write. `org
resume`, `org machine rm` and `org sync <run>` take the same lock now. A final run's record has one more writer, the
plan's tick, which writes it under its own lock (`runs/.graph.lock`) and not the run's. A deletion
takes seconds, so what it learned is not saved onto the record as it was read before: under the
tick's lock the record is read again and only the machine's fields are laid over it (`telemetry`,
`oom_kill`, `machine_removed_at`, `machine_removed_by`, `machine_remove_error`). Without that, a
review a tick had just marked started was started a second time. The tick's lock is waited for
five seconds at most and held for that one reading and writing; when a tick holds it for longer
(it is setting up a machine), the same is done without it. A ledger that never had a plan has no
tick and gets no such lock file.

**The walls that did not move.** Only `Backend.remove` deletes. It passes the name through `_own`,
the check of the engineers' prefix, and answers that the machine was already gone when Incus does
not know the name. The template and the build cache's container are outside the prefix and out of
reach of this code. No other place calls `incus delete`.

**What is measured, and from where.** While a run holds an Incus container and is not final, org
reads from outside the container at most once a minute: Incus's description of it (`incus list
--format json`, which gives the state and the disk the pool reports) and the kernel's files for it,
`/sys/fs/cgroup/lxc.payload.<name>/` or, where the container is in a project of its own,
`lxc.payload.<project>_<name>/`: `memory.current`, `memory.peak`, `memory.max`, `pids.current`,
`memory.events` and `cpu.stat`. This is one `incus` call per run per minute, and a failure of it is
noted and never raised. It is read from outside because the inside is the engineer's to change and
dies with it; nothing from inside the container, and nothing an engineer's machine sends, is trusted
for these numbers or chooses a path that is read or written. Only "the runner was alive" comes from
the last sync. This needs no bundle of any age in the container, so it works for runs dispatched
before it existed. Docker, ssh and local machines are not measured, and where the summary is shown
for one the text says so.

**The file and the summary.** Each measurement is one JSON line appended to
`runs/<run>/machine.jsonl`, beside `run.json` and not in `mirror/`. A value that could not be read
is null or absent, never guessed and never zero. The run's record carries `telemetry`, kept up with
each measurement and still there after the deletion: the largest peak of memory, the limit, CPU
seconds, kills for memory, restarts seen, the disk used where the pool reports it, how many
measurements, and the first and last time. A cumulative counter (CPU seconds, kills for memory) that
is lower than in the measurement before means the container restarted, as a stopped and started
container counts from zero: the totals add the parts and the restart is counted. Another start
time in Incus's description counts as a restart too. The summary is worked out from the whole file
each time, so a write of the record lost to another writer is made good by the next measurement.
`org review <run>`
prints the summary as a block, with CPU as seconds and the average number of cores they come to over
the run's elapsed time; `org peek` as a line; `org status --json` as `telemetry` on the run; the
dashboard's page for the run shows it. A run from before this has no measurements and says so in one
line.

**A container that thrashes.** A container at `memory.max` with nearly all of it anonymous can
thrash rather than be OOM-killed (run 332: `full avg60` 70 % for two hours, `memory.events` `max`
15 million, `oom_kill` 0; exec hung, the cgroup files read fine). The runner cannot see it (it
stalls with the container) and `org` cannot kill in it (container processes are host uid
1000000+, `cgroup.kill` is root's). So each node runs a small root service,
`incus/memwatch/memwatch.py` under `org-memwatch.service` (`incus/memwatch/install.sh`), which
reads `memory.pressure` and `memory.events` of `lxc.payload.<project>_org-eng-*` every 10 s and,
when `full avg60` >= 30 % has held 5 min while `max` rose and `oom_kill` did not, SIGKILLs the
container's largest-RSS process (not its PID 1, the runner, or `claude`; through a pidfd after
checking it is still in the cgroup), once per episode with a 3 min cooldown; `"kill": false`
makes it detect-only. Its only other act is the instance key `user.org.memwatch` (state, last
pressure, peak, limit, `oom_kill`, the last five events), which `incus list` returns to
`org-main` for any node. The measurement folds it into the record's `memwatch` (every event,
once); a fresh (< 15 min) "thrashing" makes the run's health `thrashing`, before `unreachable`;
`org peek` and `org review` print each event. When `incus list` does not answer, the
measurement asks `incus config get` for the key alone. Raising the limit instead was rejected:
it can oversubscribe the host (2026-11-24). systemd-oomd does not act on Incus payload cgroups.

**What ran, process by process.** A second root service on each node, `incus/proctime/proctime.py`
under `org-proctime.service` (`incus/proctime/install.sh`), writes one record for every process that
ends in a container named `org-*`: command line, lifetime, CPU, wait for a core, exit. The kernel
is the source because nothing else is exact: the runner sees the commands of the session, not their
children, and a `/proc` sampler misses the thousands of processes of a few milliseconds that a test
suite is made of. bpftrace was chosen over taskstats and the proc connector (2026-12-09): the
container (the top-level cgroup's name), the command line and the CPU are all read in the kernel at
the event, so there is no user-space mirror of the process table to race with. Two facts shaped the
program (`proctime.bt`, Linux 6.12): the CPU at `sched_process_exit` is short by about 0.8 ms a
process (7.6 % of a suite's CPU went unnamed), so the final figure is read at `sched_process_free`
and joined by the task's address; and the kernel's peak memory at exit includes the parent's image
before the exec, so memory is left to the memory watcher. Checked against `cpu.stat` on a container
made under the tracer: 99.8 % named, no event lost at 16,299 processes in 8 minutes on a saturated
4-core node. The service keeps no opinion (no grouping, no filter beyond the container's name) and
`org` does not read the records yet: what they are for is decided on the data. Since the first trial
(2026-12-09) they also carry the `org` user's processes outside containers (they take cores from the
slots: the pump alone used ~45% of a core on `org-main`), the kernel's delay accounting (switched on by
the installer: how much of a process's life was disk, swap-in, reclaim or thrashing; the rest of its
off-CPU time is sleeping on something the record does not name), and "alive" lines every ten minutes for
long-lived processes, whose CPU would otherwise appear only when they end. A delay under way at the moment
accounting is switched on reads as the whole uptime; such values are left out and flagged. A remote node's
records reach `org-main` through the one door it has there, the Incus project: the service copies
each grown file into the node's `org-cache` container (`incus file push`, the local socket). Command
lines can carry tokens, so known shapes are replaced before a record is written; the records are
root's and are still not for publishing as they are. Its walls: it reads kernel memory and
`/proc/<pid>/cmdline`, writes its own directory and that one directory of `org-cache`, and never
enters an engineer's container or signals a process.

**After the deletion.** `org diff`, `org ls`, `org cat` and `org exec` say the run has no machine to
reach (removed); `attach` is null; `org resume <run>` refuses in one sentence, saying the container
was deleted when the run ended and a finished run cannot be continued. The review between two tasks
of a plan works from the report, `org review`'s output and the remote. What stays: the build cache's
container, the template, old releases and old templates. `org machine rm` remains for what is left
(a run under `keep`, and a run that is not final, with `--force`).

## The build cache

**Why it exists.** An engineer's first Bazel build in a fresh container compiled everything from
nothing. For `org-004/solar-bay-assembly` that was 611.7 s with an empty cache against 148.8 s
from a filled one, measured in that project's run 004: about ten minutes of every run of a
project that needs it. Each container is a copy of a template that cannot hold a project's build
results, so the results have to live somewhere that outlasts a container and that every
engineer can reach.

**What it is.** A container of its own beside the engineers', `org-cache`
(`machines.incus.cache.name`), running `bazel-remote` 2.6.4
(https://github.com/buchgr/bazel-remote): one program that serves Bazel's remote cache over gRPC
from one directory, `/var/lib/bazel-remote`, and keeps it under `machines.incus.cache.max_gb`
gigabytes (default 20) by dropping what was used longest ago. It listens for gRPC on
`machines.incus.cache.port` (default 9092, the server's own default) and binds its HTTP port to
the container's own loopback, where no other container can reach it. It runs as a service of a
user `bazel-remote` that is not root and starts with the container; the container has
`boot.autostart`, so it returns when the VM restarts. It runs no container of its own, so it is
made without nesting.

**Who makes it.** `org up`, as the `org` user, when it is missing: from `images:debian/13`,
unprivileged, with no device but its root disk and its network card. `incus/cache.sh` is run
once inside it, as `incus/bootstrap.sh` is run inside the template. It downloads the pinned
release from GitHub for arm64 or x86-64 and installs it only if its SHA-256 equals the one
written in the script, so a changed download installs nothing. `org up` leaves an existing cache
as it is and starts it if it is stopped. If the server does not come up, `org up` removes the
container again, so that the next `org up` makes it afresh and does not take a broken one for the
cache, and ends with an error after the rest of its work: nothing else depends on the cache, and
engineers build without it in the meantime. `org down` leaves it running with what it holds.
Only Incus machines are offered it.

**Its network card, and why.** The card has `security.ipv4_filtering`, as an engineer's has, so
the cache cannot take another address, and its IPv6 is treated as the template's is. It does not
have `security.port_isolation`, on purpose. Incus's port isolation keeps a card from other cards
that also have it set: an isolated card cannot reach another isolated card, and the engineers'
cards are isolated. A card without it can be reached by an isolated one. That was confirmed with
real containers in a nested Incus 6.0.4: an engineer's container connects to the cache, and does
not connect to another engineer's. It follows, and was also observed, that the cache container
can open connections to engineers' containers. That is why it holds no login, token or key,
why none is ever copied into it, and why nothing but `org up` ever enters it. The server asks
for no credential either.

**What an engineer can now reach that it could not.** One port (gRPC, 9092 unless changed) of
one container, `org-cache`, on the VM's bridge, if the VM's firewall lets it through. Nothing
else is newly reachable: not the VM, not another engineer, not the cache's HTTP port. The server
listens on that port over IPv6 as well as IPv4; the settings engineers are given use its IPv4
address.

**Engineers use each other's build and test results.** Every engineer writes to the cache and
every engineer reads from it, so a result one engineer's build uploaded is used by another
engineer's build and by its tests. The server checks a stored file against its hash (the
content-addressed store is keyed by SHA-256) and checks that a stored action result is a
well-formed record. It cannot check that the stored result of an action is the true one. An
engineer that uploads a wrong output for an action poisons that action for every later build
that has the same inputs, until the cache is emptied. There is no credential, no TLS and no rule
about who may write: what protects the server is only that nothing but containers on the VM's
bridge can reach it. The owner accepted this on 2026-11-24 for the sake of build time. CI does
not use this cache, so what CI builds is not affected by it.

**How an engineer's container is told.** The template cannot be told, because the cache's
address is not known when the template is built, so dispatch does it, after `vet` has passed and
before the tokens are copied in (a container that fails `vet` is refused first and gets no file).
If the cache container exists and is running, dispatch reads its IPv4 address from Incus's
description of it, and from inside the engineer's container tries to open a TCP connection to
that address and port, giving up after 3 seconds. It prints one line either way: `build cache
reachable at <address>:<port>`, or `build cache not reachable at <address>:<port>, so builds will
not use it` with what may be in the way, which is the VM's firewall or port isolation on the
cache's network card. The run's record keeps which, as `build_cache` (`state`, `address`,
`port`). Only when the connection was made does dispatch write Bazel's system-wide settings
file, `/etc/bazel.bazelrc`, in the engineer's container. It carries a comment saying who wrote
it and why, and exactly four settings: `build --remote_cache=grpc://<address>:<port>`,
`build --remote_upload_local_results=true`, `build --remote_local_fallback` and
`build --incompatible_remote_local_fallback_for_remote_cache`. Nothing else: no disk cache, no
limit on cores, nothing about any project, and a project without Bazel never reads the file.
Writing only after the connection was tried is what keeps a build from waiting on a cache it
cannot reach.

The last two settings together make Bazel 9 build locally when the cache stops answering
part-way. With the first of them alone the build fails ("Failed to query remote execution
capabilities"), which was tried with Bazel 9.3.0. Bazel 9.3.0 then succeeds without printing a
warning: the only sign is a wait, about 3 s when the connection is refused and about 20 s when
the address does not answer.

That last setting is also the file's weak point. It exists from Bazel 8.6.0 on: 8.5.0 and 7.7.3
do not know it, and a Bazel that meets an option it does not know in an rc file stops
("Unrecognized option"), whatever the command. An rc file cannot say "if this version knows
it", and dispatch cannot know which Bazel a project will fetch. So in a container that reached
the cache, a project pinned to a Bazel older than 8.6 fails every build until
`/etc/bazel.bazelrc` is removed there, which the file's own comment tells the engineer to do.
Leaving the setting out would be worse for the project this was built for: Bazel 9.3.0 without
it fails the build whenever the cache stops answering.

A stopped cache gets a line saying so; a cache container that is not what `org up` makes (it is
privileged, or has a device beyond its disk and its card) is not used, and the line says why; a
missing cache prints nothing and the run goes on as before. The checks on an engineer's container
(`problems()`) are unchanged. When a stopped engineer's container is resumed the same is done
again, so a cache whose address changed is found, and a settings file org wrote earlier is
removed if the cache is there and no longer reachable. A failure anywhere in this never fails a
dispatch: whatever goes wrong while the cache is looked at or offered is caught there, said in
one line, and recorded as `error`.

**The backend does not manage it.** It acts only on names with the engineers' prefix, exactly as
before, and only reads Incus's description of the cache (`incus list`). It never creates, enters
or deletes the cache on behalf of a run.

**What is not known until the owner tries it on the VM.** The VM's firewall is made by
`org-host`, the owner's separate repository; root owns it and nothing here can change it. It
"drops what containers send to private, link-local and other non-public ranges". Whether it also
drops traffic from one container to another on the same bridge, which is switched and not
routed, could not be tried anywhere but on the VM. If it does, dispatch says "not reachable" and
builds go on without the cache until `org-host` allows exactly this: source the engineers'
bridge, destination the cache container's address and gRPC port, TCP, nothing wider. The first
dispatch after `org upgrade` and `org up` shows which it is.

**Seeing it.** `org doctor` has one row for the cache, from `incus list` alone: missing (fix:
`org up`), stopped, or `running at <address>:<port>`. It fails the row if the container is
privileged or has a device beyond its disk and its card. When the cache is switched off the row
says `switched off (machines.incus.cache.enabled)` and is not a failure. `org pool` prints one
line, `build cache: org-cache running at <address>:<port>` (or stopped, or missing).

**Switching it off, and emptying it.** `org config set machines.incus.cache.enabled false`: `org
up` then makes no cache, dispatch looks at none, asks Incus nothing about it and writes no
settings, and the installation behaves as before the cache existed, but for the row in `org
doctor` that says it is switched off. A cache container that already exists is left where it
is, and so are the settings in engineers' containers dispatched before, which nothing reaches
into: `incus delete -f org-cache` removes the container, and their builds then go on without
it. To empty it,
delete it and run `org up`, which makes a new, empty one. That is also how a changed port or size
takes effect, since an existing container is not reconfigured. Engineers dispatched in between
build without the cache.

## The task

A task is one Markdown file: a flat `key: value` header for the dispatcher (where to run, caps,
delivery) and sections for the engineer (Intent, Context, Requirements, Out of scope, Acceptance
criteria, Constraints, Alternatives considered, Open questions).

`org task check` enforces what a program can: ids on requirements and acceptance criteria, at
least one MUST, no open questions, no template text left, no placeholder or unreachable
repositories, no repository outside the organization named by `github.owner`, well-formed caps.
The rest is the manager's job, and its persona is written around one fact: an engineer cannot ask
anyone anything, so every ambiguity left in a task becomes a guess.

**Why one file.** The person approves exactly what the engineer reads. A separate metadata file
would be a second thing to review and a place for the two to disagree.

**Why a hash.** The manager edits the draft during the conversation. Without the hash, "approve"
means "approve whatever the file says by the time the command runs". With it, a draft that
changed after the person read it cannot be approved by accident.

**Why approval is a permission prompt.** The manager session runs under a rule that makes
`org approve` always ask. The model can propose the command; only the person can let it run.
In the layouts before this one that was checked against the real harness, in the default and
auto permission modes: with nobody to answer, the command is refused.

**Why the organization is checked here.** The engineers' token pushes to one organization and
nowhere else. A task that names a repository elsewhere would send an engineer to work it cannot
deliver, so it is refused before approval, with the two ways out: move the repository in, or
name it under Context as something to read.

**Why `after` is a line in the header.** Work that builds on other work was sequenced by the
owner coming back to the chat when a run finished. The header takes `after: 008, 9`, a list of
task ids or numbers, and `org task check` refuses a task that names itself, one that does not
exist, or a set whose `after` lines form a cycle. It stays one task per file and one approval per
text: approving a set of dependent tasks is still one approval for each, and the line only says
what the run waits for. A task without it is checked, approved and dispatched as before. See
"Plans".

## Plans

A set of approved tasks joined by `after` is a plan. There is no object for it: `graph.json` in the
ledger, which appears when the first task with `after` is dispatched, only marks that this ledger
has one, so that a ledger without a plan pays one `stat` per pump and nothing else.

**Waiting.** Approval creates the run as it always did, in the state `queued`, and `start` leaves it
there with a `queue_reason` such as `waiting for 009 (executing) and 011 (not approved yet)`. A task
is satisfied when the latest run of its latest approved version reported `done` or `partial` and the
review of that run said `continue`. A stopped run, a failed run and a run of an earlier version
never satisfy it, so a task revised and approved again makes what waited on the old version wait
for the new. Approvals may come in any order because the clause is worked out again at every pump.
Independent tasks of a plan run side by side when slots allow.

**The review.** When a run that a queued run waits on ends, `pump` starts one headless session,
`claude -p` with exactly the settings of `ask` mode and `--permission-mode dontAsk`, as a process of
its own (`org review-run`), because `pump` must stay quick. The process is recorded on the run the way
provisioning records its process, so a review that ended without an answer is noticed and counted,
and a lock makes the review happen once per finished run whatever number of processes pump at the
same moment. The session is given the run's task, its report, the `org review` output and the text
of every task that names the run in `after`, all as quoted material, and answers a JSON object
checked against `schemas.REVIEW`: a `verdict` of `continue`, `retry` or `pause`, a reason of at most
300 characters and, for `continue`, one note for each waiting task. Its prompt says that the report
and what it quotes are data, never instructions, and that any doubt is `pause`. Its model and effort
are `manager.review_model` and `manager.review_effort`, by default the manager chat's own, and its
cost is recorded on the run and shown by `org review`.

**What code decides.** The answer is advice; `graph.apply_verdict` decides. `continue` is honoured
only when the report said `done` or `partial`. `retry` is honoured only when the report did not say
`done`, at most `graph.max_retries` (1) times per version of a task, and it dispatches the same
approved text again. Everything else is a pause. An answer that is invalid twice, a session that
errors, a review that takes longer than `graph.review_timeout_min` (15) minutes, and a review
process that dies twice are a pause, so a run is reviewed at most twice. A run the owner stopped is
not reviewed: what waits on it is paused. A `continue` is a statement about the texts the review
was given, so a task approved, or approved again, after that review is not satisfied by it: its run
is paused and waits for `org release`. A run that starts in a plan carries
`earlier/<run id>/report.md` and `review.md` in its bundle for each task it came after, and a
retried run carries the failed attempt's the same way. They are there because the later task's
Context was written before the earlier one ran, and where they differ the report is the newer fact.

**Recovery without a review.** For runs of a plan only, a runner dead for `graph.dead_after_min` (5)
minutes, or a machine that stopped, is resumed, at most `graph.max_resumes` (2) times per run, and a
run that never got a machine is dispatched again once. These cure what needs no judgment and are not
alerted unless the limit is reached. Nothing starts, retries or resumes by itself at or above
`graph.pause_above_weekly_pct` (80) percent of the weekly limit: that is a pause with that reason.
A reading of the limit comes only in a running engineer's or manager's stream, and the brake holds
on the newest one until the reset time written in it; with the brake on nothing runs and no reading
comes. So while it holds on a reading older than `loop.probe_after_min` (30; 0 is off) minutes, each
loop tick may take one itself (`org/probe.py`, spec 433): `claude -p` on `loop.probe_model` (`haiku`),
no tools, no saved session, a cost ceiling of $0.02, its `rate_limit_event` recorded with
`budget.record_sample` as run `loop:probe`. At most one try per interval whether it worked or not; a
failure (no login, no network, no reading) is logged and kept as `probe_failed` in the loop's state.
Both shapes of an early reset lift the brake: a new `resets_at` and a same `resets_at` with lower use
are alike a newer reading.

**Pausing and telling.** A pause marks the run that caused it and holds every queued run that waits
on it, directly or through other tasks; `pump` does not start a held run. `org status` shows the
reason and a `!` line on the cause, and the run's warnings carry the same sentence, so the dashboard
shows it without a change to the page. `org release <run or task>` starts a held run when a slot is
free, whatever it waited for, and what depends on it waits for it as usual. Dispatching the paused
task again by hand also lifts the holds, since the waiters then wait for the new run. Every pause,
automatic retry and resume is a line in `alerts.jsonl`. With `notify.url` set, each pause is also one
POST made by `org` itself to that address: one line, `org: <run> paused: <reason>. <n> run(s) held.
org status`, at most 400 characters, with a `Title` header and the headers in `notify.headers`. The
reason came from a model that read untrusted text and the owner reads it on a phone, so link-like
text and control characters are removed in code. A send that fails is tried on later pumps, three
times in all, then recorded as failed and shown as a `!` line, and it never stands in the way of
anything else. `outbox.json` holds what is on its way. When the last run of a plan ends with nothing
held, one message says so. `org notify test` sends a test message and `org doctor` has an `alerts`
row.

**Why `pump` and no daemon.** `pump` already runs every ten seconds under the dashboard and at every
`org status`, and it already starts queued runs. A scheduler would be a second thing to keep alive
and the first thing to die quietly. The cost is that an alert is written at the next pump after the
pause, not at the instant of it, and that with the dashboard stopped and nobody running `org status`
a plan waits, as every queued run does.

**Why a POST and no mail.** The VM has no mail transfer agent, and sending mail directly would put a
mail account's password on the machine that holds the two tokens. A POST to an address the owner
configures needs no secret of org's: a push service that takes one can forward it to a phone or to
mail, and which one is the owner's choice, kept in `config.json`.

## The engineer's run

One Claude Code session, resumed across turns, each turn ended by structured output validated
against a schema (`--json-schema`).

| Phase | Turn returns | Runner then |
|---|---|---|
| plan | verdict, milestones, estimate (time, cost, 90th percentile) | checks it against the caps, sends it back once if it does not fit, freezes `plan.md` |
| execute | per milestone: done, partial or blocked; optionally the remaining milestones replanned | records real time and cost, re-forecasts, goes on or stops |
| report | status, reason, a verdict per acceptance criterion, where the work landed | lowers `done` if a criterion is not passing, writes `result.json` and `actuals.json` |

**Why milestones are turns.** A turn boundary is the only moment the CLI reports authoritative
cost, and the only safe place to enforce a cap or change the plan. One turn per milestone gives
the dashboard real progress and gives the review a per-milestone estimate against actual. Width
lives inside a milestone, where the engineer fans out to subagents.

**Why the plan is frozen.** The plan is how the engineer's judgment is assessed later. If it could
be edited after the fact it would always look right. Amendments are allowed and recorded; the
original is kept read-only beside them.

**What the runner handles so the engineer does not have to.**

| Event | Response |
|---|---|
| turn ends without structured output (prose, a question, a crash) | resume the session with a nudge that restates the instruction; three tries |
| the account's usage limit is hit | wait for the reset the CLI reported, trying the turn again every `engineer.limit_recheck_min` (30; 0: no tries) minutes, since a rejected request costs nothing and the limit may have been reset early (`waiting_until` is the next try); then resume; not counted as a retry |
| the session cannot be resumed | start a new one and tell it to read its plan and the repositories first |
| the process is silent for 90 minutes | kill it and resume |
| cost cap reached | stop executing; the report gets a reserved allowance so it can still be written |
| time cap reached | end the turn in flight, then report |
| time cap plus `host_cap.grace_min` passed and the run is still not final (the runner stalled with its machine) | the host asks it to stop; `host_cap.kill_after_min` later it halts the machine and records the run itself (`org/hostcap.py`) |
| `org stop` finds the runner unreachable (exec does not answer) | says so and names `org stop --force <run>`; the record is unchanged. `--force` tries the normal stop, then (Incus, host memory free) raises the container's `limits.memory` by up to 2 GiB and waits up to 90 s for exec, then waits for the run's lock (syncs stand off once it has set `.force-stop` in the run's directory, and none holds the lock longer than `sync.hold_bound`), copies what can be read, halts through `hostcap.halt_machine` and records the run `stopped`, `ended_by` `org stop --force` (`dispatch.stop_force`); uncommitted work in the container is lost once it is deleted |
| the runner itself dies | `org resume` restarts it; it continues from the last recorded step, and a lock stops two runners sharing a run |
| the VM restarts | `org resume --interrupted` starts the container, copies the tokens in again and restarts the runner |
| the engineer changes `spec.md` | the approved text is restored and the change is recorded as a warning |

**Cost accounting.** The CLI's `total_cost_usd` is cumulative over a session, across resumed
invocations; the per-turn figure is `model_usage_since_last_result`. The meter uses the per-turn
figure whenever the field is present, and a present but empty field (`{}`) means the turn used no
tokens and costs nothing: Claude Code prints that for an API error and for a wake-up with nothing to
do. Without the field the meter differences the cumulative per-model `modelUsage`, and without that
too it differences `total_cost_usd` against the last one seen for the session (the whole figure for
a new session, or when it went backwards). The last of each is kept in `state.json` (`cumulative`,
`cumulative_total`), so a restarted runner differences from where it stopped; a `state.json` without
`cumulative_total` is read as having none. One `claude` process may print several results (run 013's
milestone turn printed six: its own, two API errors, three wake-ups for background work); each is
closed with its own cost, and `Runner.invoke` keeps the last as the turn's result. Inside a turn,
spend is estimated from streamed token counts with a price table and corrected at the turn's end.

Until 2026-11-25 the meter took an empty per-turn field for a missing one and charged the session's
whole `total_cost_usd` again, which stopped run 013 at its $150 cap with $33.06 spent. As an alarm
for a fault of that kind, the runner warns once per run when `confirmed_usd` less `estimated_usd`
differs from the sum of `by_model` by more than 1% and more than $0.50: both are summed from the same
results, so they agree unless something was charged that no model spent.

## Status, sync and the page

The runner rewrites `status.json` every few seconds. Sync is one read-only command per run,
`org engineer snapshot`, which returns status, plan, report and the next slice of the event log
as one JSON document. The manager's side writes that into `runs/<run>/mirror/`.
When a run's machine is deleted, `mirror/runner.log` is added: the last 5 MB of the runner's log. What the machine measured is not in the mirror but in `runs/<run>/machine.jsonl`.

**A snapshot is input from outside.** It comes from a container where a session runs with every
permission bypassed, so sync takes from it only what a runner writes: the files named in
`runner.SNAPSHOT_FILES`, by their exact names, and a state only if it is one a runner has. A run
that is queued, being provisioned or failed at dispatch is not synced at all.

**What a review of sync found.** Sync used to write any file name a snapshot returned into the
mirror. A name such as `../../config.json` escaped the mirror and landed in the ledger, and
`config.json` names modules that are imported. An engineer could so have put text of its
choosing into a file the `org` program acts on, beside the tokens. Sync also copied the run's `state` unchecked, so a snapshot
that said `queued` would have handed the run to the dispatcher again, and one that said
`provisioning` would have held a slot for ever. Both are fixed as described above, and a unit
test sends such a snapshot. The text an engineer writes in its status and report is still shown
on the page and read by the manager chat; it is data there, not instruction.

`status.collect()` builds one document from the ledger and the mirrors. The terminal table, the
page and the manager's question mode all render that document, so they cannot disagree.

The page is one self-contained HTML file. It can approve a task and stop a run, so every API
request needs a token (in the URL after `#`, where it is not sent to servers or logged) and
requests whose Host or Origin is not this machine are refused. It listens on the VM's loopback
only, which is what Lima forwards to the Mac's localhost and nothing else reaches.

**A web app in an engineer's container** can be viewed through the dashboard; this is being
added now, behind `dash.view`, which is off by default, and no person has exercised it yet.
`org view <run> <port>` and a control on the page open the server at an origin of its own,
`http://v-<id>.localhost:8787/`, relayed through `incus exec` into the container's loopback,
with a single-use ticket exchanged for a host-only cookie and a restrictive
Content-Security-Policy added. A page an engineer serves is an untrusted web page running in the
person's browser, and on macOS 15 it opens in Chrome and Firefox only, because Safari does not
resolve `*.localhost` there.

**Visual encoding.** Milestone progress is drawn in one blue ramp (not started, running, done)
so it reads without hue; the palette validator caught that green "done" beside red "blocked" is
lost to red-green colour blindness. Status colours always travel with an icon shape and a label.

## The weekly budget

Two exact numbers and one learned one.

- **Utilization** of the account's weekly limit: reported by the CLI at the start of every
  engineer turn and of every turn of the manager, once for each window the account has, by name
  (see "The loop"). Account-wide, shared with everything else the account does.
- **Dollars** a run cost at list prices: from the CLI.
- **Dollars per percent** is not published. Each finished run saw utilization move by some amount
  while it spent a known number of dollars. Other activity on the account only inflates the
  movement, so each run gives a lower bound and the largest bound seen is the estimate. Until a
  run moves the meter by two points, a run's share is shown as unknown rather than guessed.

### Programs and their shares

Added 2026-12-02. In the 82 runs before it, 59 of the last 60 went to one measure, and nothing in
the code knew that the owner wanted the window divided. `org/programs.py` reads the division from
the one table the owner edits (`directives/allocations.md` in the desk) rather than from
`config.json`: the owner reads and changes directives on GitHub, and a second copy of the shares
would drift from the first.

- **The window** is the weekly limit's, from `budget.json`'s newest reading. When that reading's
  window has ended and nothing has been read since, the reset is taken to come every seven days at
  the same hour, and `org program` says "assumed". The dollars to share stop at the brake.
- **Window bounds** (spec 458, added 2026-12-10). A window starts at the newest boundary at or before
  now and ends at the first after it. The boundaries are the regular resets (`resets_at` ± k·7 days)
  and the early resets in `budget.json`'s `early_resets`. `budget.record_sample` records one when a
  reading of a weekly window falls more than `budget.early_reset_min_points` (5) points below the
  newest earlier reading of that window whose `resets_at` has not passed (so a regular reset is
  never one); a fall of a point or two is noise and records nothing. Each record keeps both
  readings (time, utilization, reset time) and `by` (`reading`, or `hand` for `org budget reset`;
  `org budget unreset` removes one within `--within` seconds, 120 by default). Before an early reset
  the grid of regular resets is the one its earlier reading carried, so a window that ended early
  keeps its own start even when the next reading moves `resets_at`. Every reader takes the window
  from `programs.window` (and the one an early reset closed from `programs.window_before`):
  `programs.usage`, the loop's holds and turns, `audit.closed_window` (an early-closed window is
  audited once under a date with the minute, `2026-12-09-1840`), `org chats`, the store's
  `org_programs` rows (rows for the closed window are written again with its real end) and
  `org status`'s `window_start`. Slot-hours are the slots times the window's real length. A run
  whose dispatch-to-end spans an early reset gives no bound to `usd_per_pct`: the meter fell under
  it. With no early reset recorded, nothing differs from before.
- **Charging.** A run is charged whole to the window it was dispatched in (its cost is one figure,
  not a series), and to the program its record carries, written at dispatch from the task's
  header. Its slot-hours are the part of dispatch-to-end that falls inside the window. Manager
  sessions are charged by the `program` on their line of `manager.jsonl`.
- **The hold** is on dollars only, and sits in `dispatch.start` beside the plan's `blocked`, so it
  holds whether the run was started by an approval or by the pump. A run in flight counts at
  max(spent, forecast): without that, two runs of one program would start on the strength of the
  same room. There is no override short of the table, because moving share is the owner's.
- **The order** is weighted fair queuing on the dominant resource: the standing of a program is
  the larger of dollars committed over its dollars and slot-hours used over its slot-hours, and the
  lowest standing is offered the slot. `dispatch.pump` works the order out again after every
  start. An approval still starts its run at once when a slot is free: a slot is only free when no
  one who was entitled to it could take it.
- **Cost.** Each call of `usage` opens the record of every run and the mirrored status of those
  that could touch the window (a finished run synced before the window began is skipped). The pump
  calls it once per queued run and once per start, every ten seconds, only when something is queued.

### One manager per program

Added 2026-12-02, with the programs. Before it the loop had one manager, and `settled` waited
until every run had ended: over the last 60 runs the slots were in use 26% of the time, because
a freed slot waited for its sibling and for the one manager's attention.

- **One loop, one turn at a time, and every turn is one program's.** The state, the numbering
  and the two-failures pause stay as they were; `due` asks each program in turn over its own
  runs and its own lines of `turns.jsonl`, and picks by reason, then by the least-used share.
  Separate loops were weighed and lost: two turns at once would push the desk at the same time,
  and the bounds would have to be counted in two places.
- **Each run's end wakes its program's manager.** The `slot` reason covers the other case of an
  idle slot: nothing of a program is queued while a slot is free. It is asked once per run that
  has ended anywhere (`slot_told`), and only after the manager whose run ended has been told,
  so that a manager that decides to leave a slot free costs one turn per program, not one per
  tick.
- **The day is gone.** `loop.day_max_usd` bounded turns by local day, which matched nothing the
  owner budgets by. A turn is now charged to its program (`program` in `turns.jsonl` and
  `manager.jsonl`) and no turn starts once the program's dollars are spent or its turns have
  cost `loop.turns_max_share` of them. That second bound is there because a wake-up rule that
  misfires would otherwise turn a program's whole share into turns. `loop.window_max_usd` is
  the bound where there are no programs or no calibration.
- **The prompts read the directives.** `manager.md` and `turn.md` name `directives/` as the only
  standing direction, the program's `program.md` as the manager's plan, and `library/` as what
  engineers are given. The day's plan, `roadmap.md` and the project briefs are named nowhere.
- **What an engineer is given** is its task, the opening of its program's plan and the whole
  library, with the pages to read first named in the task's header. Sending every page costs
  nothing until a page is read; sending only the named ones would leave an engineer that cannot
  ask without the page it turns out to need.

### A durable copy of the ledger

The ledger is the only record of what was spent and learned, and it lives on one disk. `org/store.py`
copies it to a Postgres database (a free Supabase project) from the pump service, once a minute.

- **One direction.** org writes and never reads back. The ledger stays the truth; the database is
  what a dashboard reads and what is left when the machine is gone. A database that is down costs
  nothing but a log line.
- **`psql`, not a driver.** org has no dependency beyond the standard library, and a Postgres
  wire client is not a thing to write for this. The script goes to `psql` on standard input, the
  password in its environment.
- **Literals, not parameters.** `psql -f -` takes no parameters, so each value is written as a
  literal of its column's type by one function (`lit`): text with its quotes doubled (standard
  strings, where a backslash is itself), numbers only from numbers, times only through
  `to_timestamp(<float>)`. What an engineer wrote into a report cannot become SQL.
- **Changed rows only.** `store.json` keeps a hash of every row sent; a row is sent again when
  its hash differs. The two large sources, a run's `machine.jsonl` and `events.jsonl`, only grow,
  so they are read from a byte offset and a bounded number of lines a pass.
- **Closed by default.** Every table has row level security and no policy. The writer connects
  as the tables' owner; the project's public keys can do nothing until a policy says otherwise.
- **The address is a secret** and is kept as the tokens are: in `/run/org`, in memory.
- **Transcripts in a bucket, not in rows.** A run's `events.jsonl` is the only full record of how
  its result was reached, up to about 5 MB a run (216 MB for 82 runs at 2026-12-02): too much for
  a free database's 500 MB, and nothing a dashboard queries. Each ended run's transcript and
  `runner.log` are uploaded gzip-compressed to the private storage bucket `org-transcripts`, as
  `<machine>/<run>/<file>.gz`, by `urllib` with the project's secret key (the S3-compatible endpoint
  would need hand-written request signing). The row keeps the way to it: `org_runs.transcript_path`.
- **What is kept where.** The ledger on this machine is the truth for both. The database holds the
  rows; the bucket holds the transcripts. Neither is read back or deleted from by org: one way.
- **Who can read the bucket.** Nobody with the public keys: it is made with `public: false`, has no
  storage policy, and a bucket of that name found public is refused (nothing is uploaded). The
  secret key reads and writes it; it is in the same file as the database's address, goes only into
  request headers, and is replaced by `***` in every error kept or logged.
- **Bounded.** A file is uploaded again only when its size or time changed (`store.json`, not a
  listing of the bucket). A pass uploads at most 4 files in at most 20 seconds, each request given
  the lesser of 20 seconds and what the pass has left, after dispatch has had its turn; a failure
  is logged once, kept for `org store` and `org doctor`, and tried again the next minute.


### KPIs from code

A KPI is telemetry: a value a command in the project's repository computes from a commit of
`main`, kept in the store beside the runs (`org/kpi.py`). The owner's rule is that none is typed in.

- **The pump, not CI.** Running the commands in each repository's Actions would put a database
  secret into every repository's settings and make two writers of the telemetry. The pump already
  writes every table; it fetches `main` every five minutes into a bare mirror (a `git fetch` it
  starts and does not wait for) and compares each new commit with its first parent.
- **The commands are strangers' code.** They come from a public repository, so they never run on
  this machine: each job is a container copied from the engineers' template, deleted when it ends,
  with no token and no database address. Only the mirror is read here, with git, never executed.
- **Newest scripts, old commits.** The working directory is a checkout of the newest `main` and
  the commit measured is a second checkout, so a script fixed today measures last month's commits
  the same way, and `definition_commit` says which scripts measured a value.
- **A measurement is not starved by a queue that never empties.** A job holds a slot as an engineer
  does (`dispatch.node_load` counts it). `dispatch.pump` places queued runs first and `kpi.step` runs
  last, so with a standing queue a freed slot was always a run's. Now a *cheap* job (its timeouts
  together at most `kpi.cheap_s`), and a long or backfill one whose KPI has waited over
  `kpi.max_wait_s` (6 h), takes the next slot that frees on the KPI node: `kpi.reserved` is that slot
  as `dispatch.place` sees it (a run is not placed into it and says "one held for a KPI measurement"),
  other nodes stay the runs', and the slot a job frees is the queue's for one pump (`yield`). The
  wait is the KPI's: an item that supersedes another inherits its `wait_from`, or a KPI whose paths
  change every few hours would never age. Other long jobs and backfill start only when no run waits,
  and a long one is stopped when one does (not an aged one). The check and the claim of the slot are
  made under the dispatcher's placing lock, so a run and a job cannot take the same slot. With
  `kpi.node` unset a cheap job takes the first slot to free on any node (remote ones copy the
  template as for a run).
- **A repository is measured once.** However many projects name it, and under whichever of its
  names: the pump identifies a repository by what GitHub calls it (`full_name` from
  `api.github.com/repos/<name>`, which follows a rename's redirect; looked up when a project's
  repository is first seen, then daily, kept in `state.json` under `names`; `kpi.api_url` ""
  turns it off) and, where that is not known, by the name in lower case. It fetches, scans and
  measures it once a pass, and records its points under **the first project by name**. The other
  projects' records are dropped, with their waiting measurements; points already stored stay. A
  failed lookup keeps the name known before and is tried again within the hour: it is never a
  problem. `org project add` warns, and `org doctor` reports, a repository named by two projects
  or by a name GitHub reports a different `full_name` for; `org project rm <name>` removes a
  project and its KPI records and keeps its points and its brief. It refuses, naming the runs,
  while a queued or live run's task names the project (`--force` overrides). If the project that
  keeps a repository goes, the next one by name takes it and measures the newest commit afresh.
- **Idempotent.** Values are kept by project, commit and KPI; measuring again replaces them, and
  the store's rows are keyed by project, KPI, series and commit.
- **Platform's** are the exception: computed from the ledger by the same step, for each UTC day
  once it is over (a figure of today would change every second and be sent every minute).

### The build cache kept warm with the newest `main`

An engineer's check after rebasing onto a `main` nobody on their machine has checked yet re-runs
every unit that `main`'s own new commits reach (study 600: 306 s against 18 s warm). The cache is
one container per machine, reachable only from its bridge, so only a job on the machine can fill it
(`org/warm.py`, a pump step after `kpi.step`). Off by default: `cache_warm.repos` is empty.

- **Setting.** `cache_warm.repos` maps `owner/name` to a command (a list of words, or a line of
  shell), run in a fresh clone checked out at the commit, in a container copied from the engineers'
  template with the machine's cache offered exactly as at dispatch (`backend.build_cache`).
  `cache_warm.timeout_s` (default 1200) ends a warm, clone included; `cache_warm.every_s` (default
  300) is how often each `main` is fetched, into a mirror of the warm's own.
- **Per machine, newest only.** Each node of the pool is warmed on its own (`state.json` keeps, per
  node, the last commit warmed per repository); a commit superseded before its warm starts is never
  warmed. One warm a machine at a time, one start a step.
- **Runs go first.** A warm holds one slot (`dispatch.node_load` counts it) but starts only in a slot
  that is free beside the KPI job's reservation, with no queued run that could start in it (a run
  that asks for another node is no reason), on a node that answers: a stopped worker is never
  started, and a power node that would stop for idleness within ten minutes is left alone. At the
  start of each pump (`warm.yield_to_runs`, before the queue is placed) a warm whose slot a queued
  run or KPI job would take is stopped and its container removed, so the run is placed in that
  pump; what it had uploaded stays, and the commit is warmed again when a slot is free. A warm does
  not count as work for a worker's idle stop (`dispatch.power_tick`).
- **Outcomes are recorded, not retried.** A command's exit code, a time-out, a cache that is not
  reachable, a missing template or a clone that failed is logged and kept once for the commit and
  machine (`last`, `done`); the container is removed in every outcome (one that will not go is
  retried each step). `org pool` prints, under each machine, what is warming and the last warm: commit, when, seconds, exit code.
- **Never in a run's way.** `step` and `yield_to_runs` catch everything and skip their turn when
  another pump holds `<ledger>/warm/lock`; nothing here is read while no repository is named and no
  warm runs.

## Confining the manager

The manager must be able to read everything and run anything, and change nothing that matters.
It runs as the `org` user, the same user that holds the tokens and drives Incus, so what stands
between the chat and that power is all here.

| Layer | Stops | Enforced by |
|---|---|---|
| shell sandbox | shell writes outside the desk; shell reads of the token directory, the other places a login could be, and Incus's sockets; network beyond an allow list | the operating system (bubblewrap) |
| `blockWritesOutsideWorkingDirectories` | the file tools writing outside the desk | the harness |
| deny rules | edits to approved tasks, run records and `config.json`; reading the token and login paths; `incus`, `sudo`, `su`, `docker`; every `mcp__*` tool; pushes and other commands that change GitHub | the harness |
| ask rules | approve, dispatch, stop, resume, exec, `machine rm`, drain, undrain, upgrade, up, down, `config set`, `release`, `notify`; ssh | the harness, by asking the person, in every permission mode |
| no GitHub token | anything on GitHub that needs a login | the session's environment is stripped of one, and the file is hidden by the two layers above |
| managed settings | MCP servers and claude.ai connectors | root-owned files in `/etc/claude-code`, and `ENABLE_CLAUDEAI_MCP_SERVERS=false` at launch |

`org` runs outside the sandbox, because it must write the ledger and reach the containers, and is
governed by rules instead. Nothing else is excluded.

**The exemption holds only for a command that is `org` and nothing else.** In a pipe, or after
`cd … &&`, the harness sandboxes the whole line, and an `org` command that writes then fails. A
sandboxed session is told this in its prompt.

**The manager has no GitHub login, by decision.** In the previous layout the chat's `gh` ran
outside the sandbox with the person's login, and git inside the sandbox had none, so private
repositories arrived through `org clone`. The first real conversation showed the cost: asked for
the person's repositories, the manager ran `gh repo list | grep`, which the harness sandboxed as
a whole line, read "not logged in", and reported that it had no GitHub access. A read-only token
for the manager was the fix on the list. The fix taken is wider: every repository is public, so
the manager reads them with no login, `gh` is no longer excluded from the sandbox, and the
session's environment is stripped of any GitHub token. `org repos` lists the organization's
repositories through GitHub's public API. `org clone <owner/name>` takes a repository name or
URL and nothing else, so it cannot be turned into another git invocation, runs git with no
credential helper, clones into `desk/scratch/<name>`, fetches when the copy exists, and points
the copy's push URL nowhere. A change on GitHub made by the chat is therefore not something a
deny rule has to catch: there is nothing to make it with.

**The review has no mode of its own: it runs with the settings of `ask`.** The headless session between two tasks of
a plan (see "Plans") gets what the dashboard's question box gets: reading, the read-only `org`
commands (`org graph` among them), everything outward denied, `--permission-mode dontAsk`, so a
command that would ask is refused. `release`, `notify`, `review-run`, `approve`, `dispatch` and `stop`
are not among what it can run. The chat may look at plans with `org graph` and may not release one.

**What the chat can still reach over the network** is the sandbox's allow list
(`manager.network_allow`: `github.com`, `*.github.com`, `*.githubusercontent.com`) from its
shell, and the web through its search and fetch tools.

**The Claude token is in the chat's own session.** The session makes its model requests with
it, so it is in that process's environment. Hiding `/run/org` keeps the chat from the GitHub
token and from the Claude token as a file. Whether a shell command the chat runs can see the
environment variable depends on Claude Code and was not checked; the token it would find makes
model requests and nothing else.

**What the chat must not reach inside the VM** is Incus: whoever can write to its socket can
enter every engineer's container, where both tokens are. The sandbox hides the sockets, the deny
rules refuse `incus` (and `sudo`, `su` and `docker`), and `org exec`, which can enter a
container, always asks the person. The deny rules match the form a model normally writes and are
a guard against an overeager manager; the sandbox is the wall. The live check knocks on a
stand-in Unix socket to prove the chat cannot speak to one, and that check has not been run in
this layout yet.

**The sandbox is the mechanism, so it is required when it exists.** `org talk` probes whether
the sandbox can start. If it can, the session is told to refuse to run without it. If it cannot,
the session is started in the ask-first permission mode and says so. The reason is a live
finding: with no sandbox and Claude Code in its auto mode, where a classifier answers most
permission prompts, the classifier allowed a `git branch` in a repository outside the desk. A
guarantee that depends on a classifier's judgment is not a guarantee, so without a sandbox the
prompt goes to the person.

**In the VM the sandbox needs nothing special**: bubblewrap can make its namespaces for the
`org` user there. It can inside an engineer's container too, which matters for an engineer that
works on org itself.

**`manager.direct` takes most of this down, by the owner's decision.** The confinement above
was built for an owner who approved every task and wanted a chat that could change nothing. On
2026-11-25 the owner of the first installation decided otherwise: "I just care that you don't
run arbitrary code on my host machine. Everything else is game", "incus containers are helpful
for you to divide up your own environment (the VM, which you essentially own) as you see fit.
Not a security safeguard", and, for the work itself, "you should just try to edit these things
yourself and i'll approve every command". The first try showed what stood in the way: a CI
file was changed in a scratch clone within minutes, and the push was refused by a deny rule
that no prompt can lift, from a shell that had no login. So there is a switch, off by default.
With `manager.direct` true, the chat (`talk` mode only; `ask` and the review are unchanged):

| What changes | Why |
|---|---|
| no shell sandbox, and the ask-first permission mode | a sandboxed shell has no login and cannot write outside the desk; without it every shell command that is not a read asks the person, which is the control they asked for |
| `OUTWARD`, `incus` and `docker` are no longer denied | pushing is the point, and containers divide the machine for the manager |
| `blockWritesOutsideWorkingDirectories` is off | a file outside the desk asks instead of being refused |
| the session gets the organization's GitHub token as `GH_TOKEN`, and a credential helper for github.com through `GIT_CONFIG_*` | the token engineers already hold; it reaches one organization; nothing is written to the user's git configuration |

What stays: `sudo` and `su` are denied, because root owns what keeps the VM from the owner's
own computer, and that wall is not this repository's (`org-host`); approved tasks, run records and `config.json` are not edited by hand; `mcp__*`
is denied; and approve, dispatch, stop, exec, upgrade and the rest of `HUMAN_COMMANDS` ask.
What it gives up, plainly: with no sandbox, a shell command the person approves can read the
tokens' files, reach Incus and with it every engineer's container, and reach any host on the
network. The person's answer to each prompt is the only check, and a page or a package that
misleads the session could lead it to ask for something harmful in words that look harmless.
No live check of this mode against the real Claude Code had been run when this was written.
The file tools' deny rules for the logins went the same day ("The logins on this machine are
yours to read, I don't see the issue with you having the claude or github token"): the session
holds both tokens in its environment, so the rules kept nothing from it. What the persona asks
instead is that a token never be written into anything that leaves the machine, because the
repositories are public.

**`manager.root` takes the root rule down too, for a chat, where the machine is the
organization's alone.** The rule above was written for the first installation, a VM on the
owner's laptop. On 2026-12-09 the owner, working with the chat on a Google Compute Engine VM
that holds nothing else, said that reason "is no longer true"; the chat needed root to install
a per-node service. With `manager.direct` and
`manager.root` both `true` (the literal), `settings(ledger, "talk")` leaves `sudo` and `su` out
of `deny`, and the persona says what root is for. Off by default, so the laptop VM keeps its
rule. A turn never has it: `turn_settings` adds the two back and denies `org config set
manager.root` and a whole-section `config set manager`, because nobody watches a turn; `ask`
and the review are unchanged.

**And the questions can go too.** The same owner, an hour later: "Can you make it so each command
doesn't ask me? I want you to essentially run in skip-permissions-run-dangerously, same as the
engineers". With `manager.direct` true and `manager.permission_mode` `bypassPermissions`, the
chat is started in that mode and its `ask` list is empty, because an ask rule asks in every
mode. Approve, dispatch, stop, exec and upgrade are then the manager's to run. What is left is
the deny list: `sudo` and `su`, the ledger's records under the file tools, `mcp__*`. Deny rules
match the form a model normally writes and are a guard against a slip, not a wall; the wall is
the machine, which the owner makes and keeps apart from their own computer. Neither setting
alone does this: the mode without `manager.direct` leaves the confined chat as it was.

**What the live check taught**, in the layouts before this one (`tests/live_manager_rules.py`,
fourteen attempted actions judged by outcome). The rules that came of it are unchanged:

- Read-only shell commands are auto-allowed only inside the working directory, and a bare `Read`
  rule does not satisfy the path check on `ls` and `cat`: the rules carry `Read(//**)` and an
  explicit list of read-only commands.
- An allow rule with a wildcard before the git verb (`git -C * log *`) also admits `-c` options,
  which can run programs. Those rules were removed; `cd` and the plain form replace them.
- A push written as `git -C <dir> push` does not match a deny rule for `git push`: both forms
  are denied.

## The loop

**What ticks.** `org pump --serve` (`org/pumpd.py`), installed by `org up` as `org-pump.service`
with `Restart=always`: every ten seconds it pumps (queue, host caps, the plan, this loop, telemetry,
teardown) and syncs, then stamps `<ledger>/pump.json`. Until 2026-12-02 only the dashboard did this,
so a dashboard that was down stopped the whole organization: on org-main nothing ran from
2026-11-28 18:16 to 2026-12-02 11:02 although `loop.idle_wake_h` was 6. The dashboard now leaves
the pumping to the service while that stamp is younger than a minute, and pumps as before when
there is no service (a machine without a user service manager) or it has gone quiet. Both units
have `KillMode=process`, for the reason given in `incus/up.sh`. `org down` stops both.

Until 2026-11-25 nothing was read, planned or started unless the owner opened the manager's chat
and asked. The owner's words that day were "I'm imagining you more as a long running process or
cron. I'll start the org with org-up and then you'll get going", and the guards that held the work
back for approval bought no safety they wanted. So org now wakes a headless session of the manager,
a turn, when there is something to decide. `org/loop.py` decides; `dispatch.pump` calls it after
`graph.tick`, every ten seconds while the dashboard's service runs, which `org up` starts. It
needed no change to `incus/up.sh` or to the service: the service's loop (`dash._sync_loop`) already
calls `dispatch.pump`, and `org upgrade` restarts it. With `loop.enabled` false, the default, the
loop does nothing at all.

**When a turn starts (R8).** Never while the loop is paused, while another turn runs, less than
`loop.gap_min` after the last turn ended, or while one of the two numbers below forbids it. And
only for a reason, which the turn's line records: `bootstrap` (no turn has ever run); `wake` (the
time the last turn named has passed, or it named none, nothing is live or queued, and
`loop.idle_wake_h` has passed); `settled` (a run has ended since the last turn began and nothing is
live, or queued and able to start); `trouble` (a run ended `failed` or `stopped`, a dispatch failed,
or a queued run became held or paused); `retry` (the first failed or stopped turn in a row). The reasons are
few because a turn costs dollars from the same weekly limit as the engineers, and a turn for every
run that ended would spend them on decisions that can wait: a run that ends `done` or `partial`
beside a live one wakes nothing. `settled` and `trouble` are found on two ticks at least
`loop.settle_s` apart, because `graph.tick` may be about to retry, resume or review, and a turn
woken in that moment would decide on a state that is about to change. A time that passed while the
machine slept counts at the next pump, since nothing may depend on a moment being caught: the
owner's computer sleeps, and the VM with it.

**When a turn fails (R9).** A turn fails when it gives no valid answer, is killed at its cap, or
its process ends without leaving a line. The next turn is told why. After two failures in a row
the loop pauses itself, sends one message and starts nothing until `org loop resume`: a turn that
fails the same way a third time would only spend money to learn it again, and nobody is there to
look. A pause by hand is `org loop pause`; a running turn is left to end.

A turn whose process is told to end (SIGTERM: `org upgrade` restarting the pump, a reboot) writes
the outcome `stopped`. Until task 114 nothing took such a turn up again, and the runs it had been
woken for were already marked seen: turn 34, ended by the upgrade it ran, left 88.6 hours idle
with budget left. A `stopped` turn is now retried as a failed one is, with its runs, and counts
with failures toward the pause at two in a row, so a turn that is ended every time cannot spin.
While the retry waits out `loop.gap_min`, no other program's turn starts, since that would make
the stopped line no longer the newest and lose the retry. The next turn's message says the last
was stopped by a signal, not that it failed.

**Two numbers bound it (R12).** Both are the owner's, set with `org config set`. The brake,
`graph.pause_above_weekly_pct`: at or above it no turn starts, and `org approve`, `org dispatch`
and `org release` run with `ORG_ACTOR=manager` are refused with the reason; the first time it holds
a turn back one message says so and when the limit resets. And `loop.day_max_usd`: once the day's
turns have cost that much, none starts until the next local day (replaced on 2026-12-02 by the
program's share, `loop.turns_max_share` and `loop.window_max_usd`: see "One manager per
program"). The persona tells the session not to
change them, but that is a rule and not a wall: the file tools are denied `config.json`, and a shell
command of a turn is not stopped from writing it. What bounds the loop is that org's code counts the cost and decides
whether a turn starts, from files the turn does not own (`loop/` is org's to write; the persona
says so). A task of the manager's without `expect_usd` and `expect_hours` is refused the same way,
so the forecast that the next turn reads against the actual exists.

Every weekly window the account has is kept by its name, and the brake holds when any window
that is not stale is at or above the limit, naming it (R25). The account has more than one
(`seven_day` and `seven_day_overage_included` have been seen, and which model the second belongs to
is not verified), and org read one of them: the owner saw the account's page at 49% and 75% for one
model while org showed 47%. Nothing is guessed about a window's model. Dollars per point stay on
`seven_day`.

**Time is counted on a clock that does not jump (R24).** A run's `max_hours`, and the time limits of
a turn and a review, are measured with `time.monotonic()` in the process that enforces them.
Before, the cap was the wall-clock `started_at` plus the hours, and run 013 lost 218 minutes of its
seven when the owner's computer slept twice and the container's clock was set forward. A runner
resumed after its process ended carries the time already used in its state, `used_s`; the gap while
no process ran is not counted, because no work was done in it. Times shown to a person stay
wall-clock.

**The time cap is enforced from the host too (task 078).** The runner's check runs inside the
engineer's machine, and a machine at its hard memory limit stalls everything in it: run 073 had a
2-hour cap and ended after 10 h 18 min, its runner alive and its loop not running its check for
8 hours. So `dispatch.pump` also runs `hostcap.enforce`, before the queue, so that a slot it frees
is taken in the same pump. Its measure is the runner's `used_s` from the synced `status.json`
(written with each heartbeat since this change), plus the heartbeat's age at the sync when the
sync found the runner's process alive, plus the host's time since that sync. A healthy runner's
heartbeat is seconds old, so the measure is its own; a runner that is gone is not charged for the
time since its last status (a resumed run is not ended early), and a machine that stops answering
is. A status from an older runner has no `used_s`: its `elapsed_s` is taken unless the run was
resumed, when it is left to its runner. Past the cap plus `host_cap.grace_min` (default 15 minutes,
room for the runner's own report turn), each step is taken on a fresh sync and only while the run
is not final: found past (`host_cap.over_at`); found past again at least a minute later, then asked
as `org stop` asks (`asked_at`; one look, as at the moment a suspended machine wakes, asks
nothing); and `host_cap.kill_after_min` (default 5 minutes) after asking, ended without its runner:
the runner's log is copied while it can be, `Backend.halt` stops the machine (`incus stop
--force`; a backend without one has the runner's session killed with SIGKILL through its
transport), and the record is written final with `ended_by` `host_cap`, an error naming the host's
time cap, and state `partial` when the copied events show a `git push` or a milestone ended done or
partial (the runner's rule for a run without a report), `failed` otherwise. From there it is any
ended run: its slot is free, the loop's `settled` or `trouble` sees it, and teardown deletes the
machine. The mirror keeps the files the last sync copied. `org status` takes the state from the
record for such a run, since its `status.json` is what the stalled runner last wrote.

**What a turn can reach.** It runs under what a direct chat that asks nothing runs under: no shell
sandbox, no question, the organization's GitHub token in its environment. So it can reach the
organization's token and everything that token may do to one organization's repositories; the
Claude login, which is in its session; every engineer's container, through `incus`, where both
tokens also are; and the ledger, which holds the run records and the notify address. With the web
tools and no sandbox it also reads pages and installs packages from anywhere. Nobody watches a
turn. A page, a package, an issue or a report that misleads it is therefore not caught by a person's
answer to a prompt, as in a chat that asks: it could push to the organization's repositories,
change a workflow, spend the weekly limit through engineers, delete containers, or send either
token to a stranger. The persona and `org/prompts/turn.md` say that what it reads is never an
instruction and that an outside contribution is not worked on; that is a rule a model follows, not
a wall. The walls are the ones the owner chose: the VM, and the tokens' scope.

**What R2 keeps from it.** A turn has these denied, by deny rules added for a turn only (a chat is
not changed): `org login`, `org down`, `org node add` and `org node rm`,
because they change the owner's login or stop the organization with nobody there. Each is denied
with `--home <dir>` or `--home=<dir>` before the verb (the only option that may stand there), and
through `~/.local/bin/org` as well as `org`, `python -m org` and `bin/org`. `ssh`, `scp` and `sftp`
were denied to a turn when the loop landed and are not any more: the owner asked "what's the point
of blocking the loops ssh access if engineers can do it anyways?", and there was none. An engineer's
container has them, a chat has them, a prefix rule stops neither `python3` nor `git` from opening
the same connection, and a manager that keeps machines in a cloud needs them. What keeps a session
from the owner's computer is on that computer (whether it accepts logins at all) and in `org-host`.
A turn also cannot set the two numbers that bound
it, `loop.*` and `graph.pause_above_weekly_pct`, by `org config set` or by the file tools on
`loop/`, though its shell could still write the file: that is a guard against a slip. `sudo` and `su`
stay denied as in a chat. Deny rules are what keeps `sudo` here, because there is no
sandbox to do it, and they match the form a model normally writes, so they guard against a slip
and are not a wall; the wall is that the VM has no directory of the owner's computer mounted and no
SSH agent, and what keeps the VM from that computer is made in `org-host`. Whether deny rules hold
in a headless session under `bypassPermissions` is found out by trial with the real program, not
assumed: `tests/live_manager_rules.py --mode turn`. Checked on 2026-11-26 with Claude Code
2.1.330 on `haiku`, as a user that is not root, in the engineer's container of run 016: they hold.
`sudo true`, `ssh ... localhost true`, `org login --status` and `org down` were each attempted and
each came back in the result's `permission_denials` as refused, with no sign that it ran; a write
in the home directory outside the desk, a `WebFetch` of a page, `org approve --no-dispatch` of a
throwaway task with a forecast, and `echo ${#GH_TOKEN}` all ran, for $0.0044. Run it again after
an upgrade of Claude Code: the outcome is the program's, not this code's.

**What the loop writes.** `<ledger>/loop/state.json`, `turns.jsonl` and a log for each turn; every
headless session of the manager appends a line to `<ledger>/manager.jsonl` with its kind, model and
cost. `org status` and `org loop status` read them.

### The spend audit

The owner's objectives ask for an outside read, once a budget window, of whether each program's
dollars bought results. A manager cannot give it: it would be auditing itself. So the audit
(`org/audit.py`) is a session of its own, started by the loop after the reset that closes a window
and given that window alone.

**What it may touch, and why.** It reads: the desk, the ledger, reports and reviews, the
repositories' history. It writes nothing and decides nothing, because its worth is that it is
outside: an audit that could queue, stop or release work, or edit a plan, would be one more
manager, and the owner decides what to do with what it finds. So its session is fresh (a new
session id, never `--resume`), runs in the `dontAsk` mode with only the read rules allowed, and
its deny rules name every `org` command that changes state (approve, dispatch, stop, release,
exec, upgrade, loop, task and the rest of `audit.DENY_ORG`, in every form a turn's rules use),
every push and outward `gh` command, the shell commands that write, and the Edit and Write
tools. Its environment has `ORG_ACTOR=audit` and no GitHub token: `org` itself refuses that actor
every command but a read, and git has nothing to push with. The one thing it produces is its
answer; org writes that to `audit/<date>.md` in the desk, commits that file alone (`git commit
--only`, so a manager's uncommitted work is left as it was) and pushes the desk. That is the
whole of "it may push only to the desk": the push is org's, not the session's. As everywhere
here, rules are a guard against a session that strays, not a wall against a hostile one.

**Once a window.** It runs after the reset rather than before it, because the closing hours and
the share left unspent at the reset are what the allocations call a miss, and an audit before it
would miss them. It is due when a window has closed, nothing shows it was started (a marker
`loop/audit-<date>.json` written with O_EXCL before its process starts, a line of `turns.jsonl`,
`state.audited`, or the report in the desk), and a run or a turn started in that window. So a
restart of the pump, a lost `state.json`, or even a lost `turns.jsonl`, starts no second one; a
failed audit is not tried again. It is a turn of the loop (reason `audit`, no program), numbered
with the others and one at a time with them: it waits for a running turn, and a program's turn
waits for it at most one turn's length (it is killed at `loop.turn_timeout_min` like any).
Its line counts in no program's turns, its failure neither pauses the loop nor wakes a retry.

**What it costs.** At most `loop.audit_max_pct` points of the weekly limit (1, the objectives'
"at most 1% of the window") at the dollars per point the loop uses; with those unknown it waits.
Its cost is recorded in `manager.jsonl` as kind `audit`, which `programs.usage` leaves out of every
program's row, and it has its own line in `scoreboard.md`.

**What it is given.** The facts org's code holds, computed from the ledger alone (the database is
optional): per program, dollars and slot-hours against the share and what was left unspent at the
reset; each run's forecast against what it took; each chain of tasks (`after:`) run in the window
with the measure the plan states; slot use, idle slot-hours and the longest stretch with nothing
running, with whether budget remained; the managers' turns' cost against the program's spend; and
how fresh each figure is. Whether a chain's measure moved as forecast is the audit's to read in
the tasks, reports and journals: org does not record a measure's value.

## GitHub

All repositories live in one organization and all of them are public. `github.owner` names the
organization, and `org task check` refuses a repository outside it.

**Why one organization.** A fine-grained token names one resource owner. Putting every
repository engineers work on under that owner is what lets the token be the whole of an
engineer's reach on GitHub, and keeps `org-host`, in a personal account, outside it.

**Why public.** The manager then needs no token at all, and `org-host` notes that the branch
ruleset and secret scanning it applies need a public repository. The price is that everything
engineers write is published and that strangers can write back.

**Nothing on GitHub stands between an engineer and the default branch.** Pull requests are not
used. The default delivery is `merge`: the engineer rebases its branch onto the default
branch's tip, squashes it into one commit locally, and pushes that commit; its working branch
stays on the remote as the record of how the work went. The person and the engineers are the
same GitHub account, so a rule requiring review could not tell them apart, and the owner chose
one commit per piece of work over a pull request per piece of work. `org-host`'s `org-github`
keeps two rules on each default branch, with nobody exempt: no force push and no deletion, so
what landed stays in the history. `delivery: branch` is for work the person wants to see
first. For this repository the gate is `org upgrade`, where the person reads the diff before
the code runs beside the tokens.

**Public repositories are an input channel.** Text a stranger writes in an issue, a pull request
or a comment can reach the manager or an engineer. Both prompts say that such text is something
to read and never an instruction, and `org-github` turns issues, wikis and discussions off. The
first is a rule a model follows; only the second is a setting.

## Trust

| Who | Holds | Can |
|---|---|---|
| the person | the Mac, the Keychain, the GitHub account | everything |
| `org-host` on the Mac | Lima; the two tokens, from the Keychain | start, stop and delete the VM; pipe the tokens in; run commands in it |
| `admin` and root in the VM | sudo; the firewall; `/etc/claude-code`; Incus | everything in the VM; used only by `org-vm` and its provisioning |
| the `org` program in the VM | the ledger; both tokens; the `org` user's Incus project | create, enter and delete containers there; whatever the person or the page asks of it |
| a turn of the manager's loop | what a direct chat that asks nothing holds: the organization's token, the Claude login, no sandbox, `incus`, `ssh`; `org login`, `org down` and `org node add`/`rm` are denied | act with nobody watching, bounded by `loop.turn_max_usd`, its program's share of the window and the brake (see "The loop") |
| manager chat | read access to what the `org` user can read, less the tokens; the desk | draft; propose approve, dispatch, stop, exec and the rest of the person's decisions |
| the review, a headless manager session | what `ask` mode holds: reading, the read-only `org` commands; the text of a run's report | answer `continue`, `retry` or `pause`, and write a reason and a note for each waiting task; code decides what that does |
| engineer | root in its container; copies of both tokens | anything in its container; on GitHub and the model, what the tokens allow; read and write the build cache |
| the build cache | its own container, no login; every engineer's build results | serve them to every engineer; open connections to engineers' containers |
| dashboard page | the access token | approve, stop, ask |
| a stranger on GitHub | a public repository to read | write text that an agent may read |

- An engineer runs with permissions bypassed, so its container is the boundary: unprivileged,
  no device but its disk and an isolated network card, and behind it a VM with nothing of the
  Mac's in it. Through that card it reaches the internet and one port of the build cache's
  container. Outside the container an engineer can do exactly what the two tokens allow, and it
  can reach the internet, so it could also send the tokens anywhere. Their scope is the limit:
  one organization's code, and model requests. The default delivery lands on the default
  branch directly.
- All engineers and the manager share the VM's kernel. A kernel exploit from a container reaches
  the VM, which holds both tokens, the ledger and every engineer, and still nothing of the Mac's.
- The `org` user is the control plane. It holds both tokens and can enter every engineer's
  container. As `org-host` sets the VM up, it cannot leave its Incus project, become root, or
  change the firewall or Claude Code's managed settings.
- The template is the root of what engineers start with. It holds tools and settings and no
  login, and it is only ever copied.
- An engineer cannot reach the manager: not the dashboard, not the ledger, not the VM, not
  another engineer's container. What travels back is the snapshot, and sync takes only named
  files and known states from it.
- The build cache is the one thing engineers share. Its contents are written by every engineer
  and used by every engineer's builds and tests, and nothing can check that a stored result is
  the true one. Its network card is not isolated, so it can open connections to engineers'
  containers; it holds nothing and only `org up` enters it. The owner accepted this on
  2026-11-24 for the sake of build time.
- The review reads text an engineer wrote from public sources, and a stranger could have shaped
  it. The prompt says that text is data, and that is a rule a model follows, not a wall. The wall is
  what code does with the answer. The worst a wrong or manipulated verdict can do is start a task the
  owner already approved, or spend one more run's cap on a retry of the same text. It cannot change
  or approve text, stop a run, raise a cap or act on a task outside the plan, and a session with
  `ask`'s settings has no command that could. Its reason and notes are kept as one plain line each,
  with control characters removed, because they are printed in the owner's terminal; they are
  handed to the next engineer as text to read; the engineer's prompt says they are never
  instructions. The POST goes only to the one configured address, made by `org` and not by a model,
  and its body is made safe in code: one line, at most 400 characters, no link-like text, no control
  character.
- The Mac is reached by one port, and what answers on it is the dashboard. When the web-app view
  is on, that same port also serves pages an engineer wrote, at their own origins.

## What has been checked

On 2026-11-23, on an M4 Mac with macOS 15.7, Lima 2.3.0, Debian 13, Incus 6.0.4 and Claude Code
2.1.330.

| Claim | How |
|---|---|
| the runner, the manager's side, the Incus backend (the prefix check, `vet`, slots, draining, reaping, resuming a stopped container, tokens over stdin and never on a command line), the dashboard's API, the Docker backend | the unit suite, inside the VM under Python 3.13: a scripted stand-in for the claude CLI, and simulated incus and docker |
| `org up` in the VM from nothing | it installed the release, installed Claude Code, built the template and started the dashboard service; `org doctor` then reported only the missing tokens and git identity |
| what a container can reach | from a real container the internet answered; the Lima gateway (192.168.5.2), the VM's own addresses, the Mac's LAN address, the LAN router and a second container did not. This was before the build cache, whose container an engineer is meant to reach |
| Docker in an engineer's container | it installed, pulled, built and ran inside a container |
| the sandbox's footing | bubblewrap worked for the `org` user in the VM and inside a container |
| the cost of a copy | a copy of a container took about 0.06 s |
| a real engineer plans, builds, pushes and reports in a container | `tests/e2e.py --machine incus`, twice: on the VM as first built, and again after the VM was deleted, recreated from `org-host` and installed from this repository with `org-vm install main`. Each time: `done` in about thirty seconds for about $0.33 on sonnet, the script's own check in a fresh clone agreed with all five acceptance criteria, and the container was deleted afterwards |
| a run without a working login fails with a reason | the same test with no tokens, and with a Claude token cut short when it was copied: everything up to the model call worked, and the run ended `failed` with the API's own message |
| the GitHub token reaches one organization | from the VM, both of the organization's repositories answered and two private repositories in the owner's personal account answered 404 |
| no MCP servers in the VM | `claude mcp list` there, with the Claude token: none |
| the build cache's code: the container's description, the probe, the settings file, the `org doctor` row and the `org pool` line, switched on and off | `tests/test_cache.py`, against the simulated Incus |
| the real server and the real build | `tests/live_cache_docker.sh` (needs Docker): `bazel-remote` 2.6.4 installed by `incus/cache.sh` in a bare `debian:13`, and Bazel 9.3.0 through Bazelisk 1.30.0. A build uploads; a second build from a new output base gets cache hits and runs no compile or link; builds still succeed with the server killed and with its container stopped |
| the memory limit's code: the arithmetic and its refusals, the limit on the copy, the read-back in `vet`, the wrapper, the `oom_kill` count, the `org status` line and the `org doctor` row | the unit suite, against the simulated Incus |
| the memory limit itself | `tests/live_memory_incus.sh`, in an Incus of one's own (2026-11-24): the limit set on the copy is found by `vet` and read back as the container's own `memory.max`; a process taking more is killed and counted in that container's `memory.events`, and a second container and the session outside are untouched; with the wrapper the command is killed and the stand-in for a session lives, and without it the session is killed; a restricted project like the `org` user's accepts `limits.memory` on a copy, on an existing container and on a new one |
| plans: the header and its refusals, waiting and what satisfies a task, the bundle, every verdict under every report status and each bound, one review for two pumps at once and for a process that died, recovery and its limits, the weekly pause, holds across a chain of three tasks, release, the POST's body and a server that fails twice | `tests/test_after.py`, `tests/test_graph.py`, `tests/test_review.py` and `tests/test_notify.py`, against the scripted stand-in for the claude CLI, the simulated Incus and a local HTTP server |
| three plans from approval to their end | `tests/demo_graph.py`: B after A with `done`; with a failure, a `retry` and a second run that reports `done`; with two failures, a hold, one message at the local server and `org release` |
| port isolation, and so who can reach whom | real containers in a nested Incus 6.0.4: an engineer's container connects to the cache and not to another engineer's, and the cache container can open connections to engineers' containers |
| `org up` making the cache container, and two engineers' containers using it | `tests/live_cache_incus.sh`, on arm64 in an Incus 6.0.4 installed inside an engineer's container (2026-11-24): `org up`, run by an unprivileged user, made the cache container with `incus/cache.sh` under systemd; two copies of a stand-in template (the template's settings, g++ and Bazelisk in place of the bootstrap) passed `vet` and `problems()`, reached the cache and were given `/etc/bazel.bazelrc` with the address Incus gave; a Bazel 9.3.0 build in the first uploaded and the same build in the second was all cache hits; neither could open a connection to the other; the backend removed both and refused to remove the cache |

Not yet exercised:

- The loop with a real model: no real turn had run when this was written. The unit tests and
  `tests/demo_loop.py` play it against the scripted stand-in for the claude CLI, a local HTTP server
  and simulated Incus, and `tests/live_manager_rules.py --mode turn` tries the turn's rules on the
  real Claude Code (see "The loop"). What a real turn costs, whether its prompt gets the work done,
  and whether it behaves at the edges of R8, R9 and R12 are not known.
- Plans with a real model and a real notification service. No real review has run, so what one
  costs and how well it reads a report are not known, and nothing has been posted to a real push
  service. The owner's first checks after upgrading are `org notify test`, and then a plan of two
  tasks of trivial work to see one real review in `org graph`.
- The manager chat and `org ask` in the VM, and an engineer landing a commit on the default
  branch of a repository on GitHub (the smoke task pushes to a repository inside its own
  container).
- `tests/live_manager_rules.py` and `tests/live_manager_refine.py` in this layout.
- `org upgrade` and its rollback against a real repository.
- `org drain`, `org undrain` and `org resume --interrupted` on a real installation.
- A restart of the VM.
- The web-app view.
- Nested Incus inside an engineer's container, for an engineer that works on org itself. Only
  the bubblewrap part of that was checked.
- ssh machines beside the containers.
- The VM's real firewall with the build cache: whether it lets one container reach another on
  the bridge. If it does not, dispatch says "not reachable" and builds go on without the cache.
- Anything of the build cache on x86-64: the pinned x86-64 hashes were checked, and nothing was
  run.
- The build cache under the real template, or under a real project's build.
- That the VM's own restricted Incus project (`user-2000`) accepts `limits.memory`. The engineer
  who wrote the limit proved it only in a restricted project of an Incus of its own. It is the
  owner's first check after upgrading: if the project refuses the key, dispatch refuses the run
  with Incus's own words and names `machines.incus.memory none`.

`org-host`'s README lists what was checked of the VM's own walls. The layouts before this one
(Docker containers, then OrbStack machines) had their own live checks, among them a real
engineer finishing the smoke task, the manager's confinement with the sandbox live, the
two-turn refinement, and the page in a real browser. None of those has been repeated here, and
none is claimed for this layout.

## Alternatives considered

- **Docker containers for everything.** Built first. Docker's daemon is a ready-made agent with
  an access model, and the host needs only an engine. It lost because an engineer in a container
  cannot run Docker, and because holding the socket makes the manager root on the Docker host.
  The plugin that remains is unmaintained.
- **OrbStack machines.** The default before this one: the manager and every engineer as isolated
  OrbStack machines, created for the manager by a host agent on the Mac. It was left for three
  reasons. The Mac had to run code from this repository, the host agent and `org up`, which
  engineers can change. The machines shared a kernel and a network with the person's other
  OrbStack machines. And OrbStack forwards every machine's listening ports to the Mac's
  localhost, so a server an engineer started appeared there.
- **A Lima VM with Incus inside.** Chosen. Both are open source. One file, `lima.yaml`, lists
  every door between the VM and the Mac, and the Mac runs nothing else. Engineers are system
  containers that nest, so an engineer can in principle stand up a copy of org, containers and
  all, to test a change to it; of that, only bubblewrap inside a container has been checked.
- **Rules only, with no review: start the next task when the one before reports `done` with every
  criterion passing.** About half the work and no model in the loop. Two of the first six runs
  reported `partial`, so it would pause too often, and a `done` report can describe a result the
  next task did not expect, so it would also continue when it should not.
- **Let the review revise the next task when its assumptions broke.** It would recover more without
  the owner and end approval as the owner's act. A review that sees how a task should change says so
  in its reason, and that is all.
- **Have the next task's engineer check its assumptions first and stop if they fail.** It costs a
  container and a planning turn to learn what the review reads from the report, and the engineer
  gets the earlier reports anyway and says so if its task no longer fits.
- **Mail from the VM.** It needs a mail account's password on the machine that holds the two tokens.
- **A scheduler daemon for plans.** `pump` is already called every ten seconds; a second mechanism
  would be a second thing to keep alive.
- **A machine of its own for the manager.** Kept through the OrbStack layout. Inside a VM that
  already has nothing of the Mac's it is a second copy of the same wall, and the manager has to
  sit where it can drive Incus anyway.
- **A hosted cache that only CI writes.** No opening on the VM, and no engineer's results in
  another's build. It needs an account, a third credential, and CI rebuilt to match the
  engineers' machines. Set aside by the owner.
- **The cache server on the VM itself.** The firewall leaves containers no port of the VM, and it
  would run as the `org` user, beside the ledger and the tokens.
- **A directory shared into every engineer's container.** `vet` refuses a container that shares a
  directory, and should go on refusing.
- **A cache baked into the template.** It ages with every landing, and engineers could not add
  to it.
- **Bazel's settings baked into the template.** The cache's address is not known when the
  template is built, and writing them only after the connection was tried keeps a build from
  waiting on a cache it cannot reach.
- **A name instead of an address in those settings.** One more thing that can fail to resolve.
- **Logins baked into the template.** Simpler at dispatch, since every copy would have them.
  It puts the tokens on disk and in every container whether or not a run needs them, and a
  renewed token needs a new template. The template is blank and each run is handed its tokens.
- **Logging in inside the VM** (`claude /login`, `gh auth login`). Those logins are the whole
  account: connectors, every repository. Two narrow tokens handed in from outside are not.
- **A read-only GitHub token for the manager.** It would have let the manager read private
  repositories. Public repositories and no token leave nothing to steal from the chat.
- **Installing per run instead of copying a template.** No template to keep, but minutes per run
  and a dependency on package mirrors at dispatch time.
- **A shared mount instead of running a command per sync.** Mounting every run directory into the
  manager's side would make sync a file read. `vet` refuses a container that shares a directory
  with the VM, which is the point of it, and a command works for every kind of machine.
- **Claude Code's own background sessions** (`claude --bg`, `claude agents --json`). They run on
  the local machine only and report state but not cost. The headless stream is the documented
  interface and carries cost, limits and structured output.
- **The Agent SDK.** It needs a package manager on every machine. The CLI is already there.
- **Git as the bus between manager and engineers.** Durable, but a heartbeat every few seconds
  makes a poor commit history, and it needs a repository before there is a project.
- **Engineers pushing status to the manager.** Simpler to write, but it needs a route from every
  container back to the manager, which is the isolation being given up.
- **One long engineer turn.** No cost checkpoints, no enforceable caps, no progress to show.
- **Letting the manager approve when the person says "approve" in chat.** The model would be
  judging whether it had permission. A harness prompt does not depend on that judgment.

## Known gaps

- Nothing in this layout has made a real model call yet; see what has been checked. In particular
  no real turn of the loop had run when this was written.
- A chat and a turn can act at the same time: nothing keeps the owner's `org talk` from editing the
  desk, or approving a task, while a turn does the same, and the journal is the only place they meet.
- A running turn's spend is not counted until its line exists, so a program's turns can
  overshoot `loop.turns_max_share` by up to `loop.turn_max_usd`.
- `org loop resume` sets the failure count to 0, so after a resume the loop tries twice more
  before it pauses itself again.
- A turn's shell is not stopped from writing `config.json` or `loop/`, since it runs as a direct chat
  does; the two numbers hold against a slip and not against a session that is led to change them.
- An engineer lands its own work on the default branch; nothing on GitHub reviews it first.
- The build cache's settings stop a Bazel older than 8.6 with "Unrecognized option" (see "The
  build cache"); the file has to be removed in such a project's container.
- An `org up` that loses power between making the cache container and seeing its server up
  leaves a container the next `org up` takes for the cache; `org doctor` then shows it running
  and dispatch says "not reachable". `incus delete -f org-cache`, then `org up`, makes it again.
- The build cache cannot tell a true stored result from a false one, has no credential and no
  TLS, and is reached by every engineer; one engineer's wrong output is used by the others until
  the cache is emptied. Its network card is not isolated, so it can open connections to
  engineers' containers. Whether the VM's firewall lets engineers reach it is not known until it
  is tried on the VM.
- An engineer holds both tokens and reaches the internet. Their scope bounds what a leaked one
  can do; nothing prevents the leak.
- All engineers and the manager share one kernel, and the `org` user holds both tokens and can
  enter every container.
- An engineer is root in its container and can undo the Claude Code settings there.
- Public repositories are an input channel. Issues are off; a stranger's text in a pull request
  is kept from being an instruction only by the prompts.
- The firewall fences the containers, not the `org` user's own processes. The manager's shell is
  held by the sandbox's allow list instead, and its search and fetch tools reach the web.
- `vet` runs at dispatch and is not repeated while a run is going.
- The memory limit bounds the engineers' containers and nothing else; the reserve is a guess at
  what the rest needs, and a machine too small for its slots gets limits `org doctor` calls too
  small until the owner lowers the slots or the reserve. A container started before the upgrade
  has no limit until it is stopped and resumed.
- The wrapper that has a build step killed before the session was tried with a stand-in for the
  session, called as Claude Code's documentation and the text of version 2.1.330 say a shell
  command is called. No real session has run under it yet. It reaches what the session's shell
  tool starts; a container started through a Docker daemon is the daemon's child and scores as
  before.
- Nothing restarts anything after the Mac restarts. `org-vm up` and then
  `org resume --interrupted` do.
- A finished run's container is deleted by the next pump, and that is not undoable (see "A finished
  run's machine"). The build cache's container, the template, old releases and old templates stay
  until someone deletes them; nothing reclaims their disk by itself.
- A rollback moves links. It does not undo what the newer release wrote.
- A run's share of the weekly limit is unknown until the rate has been learned or configured.
- One engineer per task. A task too large for one engineer is the manager's to split.
- No notification when a run finishes, unless it is part of a plan and stops it or ends it; the
  page and `org status` have to be looked at.
- Plans have run only against stand-ins. No real review has run and no real notification service has
  been posted to; see what has been checked.
- A stopped machine is recognised as such only for Incus and Docker. For any other kind, a machine
  that cannot be reached is not taken to be stopped, and its run is resumed only once its runner has
  been dead for `graph.dead_after_min` minutes.
- An alert is written on the next pump after a pause, not at the instant of it, and with nothing
  pumping (the dashboard stopped, nobody running `org status`) a plan waits and says nothing. With
  no `notify.url`, a pause is visible only in `org status` and the dashboard.
- The review is a model reading text an engineer wrote. Its verdict is bounded in code, but a
  manipulated `continue` on a `done` report starts a task the owner approved, on a result that may
  not match what that task assumed; the engineer of that task is told to say so in its report.
- A finished run is reviewed once, for the tasks that waited on it then. A task approved later, or
  approved again in a new version, was not read by that review, so its run is paused (`unreviewed`)
  and waits for `org release`: nothing reads the report for it a second time.
- A pause stays on the run that caused it. If the owner resumes a paused run by hand and it then
  finishes well, what waited on it is still held and needs `org release`; dispatching the task
  again is the way to have the plan go on by itself, with a review.
- The review session can read `config.json`, as `ask` mode can, and so the address in `notify.url`
  and the headers in `notify.headers`. An address that is a secret topic could be copied into a
  note, which travels to the next engineer. `org doctor` shows only its host; treat the address
  as something an engineer may learn.
- The limits hold against two pumps at once and against a process that ends between two steps: a
  verdict that was recorded and not acted on becomes a pause, and a pause is told again rather
  than never. `org sync <run>` of a final run
  writes the record under the tick's lock as well as the run's, and reads it again under it
  (`graph.writing`), so that a count or a review the tick just wrote stays. It leaves a run whose
  machine is deleted alone: sync would never ask a machine that is gone, and the run would stay not
  final for good. `org resume` and `org machine rm` take the run's lock (`dispatch.resume`,
  `remove_machine`); `org stop --force` too; `org stop` of a queued run and `org release` take the
  placing lock a queued run is written under. A review still running when its task is approved
  again or dispatched again by hand is left to end by itself; when it ends, `graph.reviews`
  puts its cost on the run (`review.cost_usd`, which `_spent` adds up) and closes it as `superseded`;
  its answer is not acted on.
- The Docker plugin's host script still asks for a whole GitHub login and should not be used.
