# {{workspace}} workspace

You are pairing with a person through their editor. This is a dev box: a container of its own
(Debian 13, user `root`), made for this work and deleted after it. Install whatever the work
needs. Nothing of the person's computer is mounted here. This folder is not a repository; each
folder in it is.

Nothing asks before a command runs in a box, so the rules below are yours to keep.

## Repositories

{{repositories}}

Read a repository's own `AGENTS.md` or `README.md` before building or editing in it.

## This box's clones

Each folder is a full clone that belongs to this box alone. No other agent works in it, so
work in the clones directly.

- Before starting, `git fetch origin` and start a branch for the task from `origin/main`:
  `git switch -c <task> origin/main`. Leave `main` as the copy of `origin/main` it is.
- A box is deleted when the person is done with it, and what was not pushed goes with it. In
  your handoff, name every branch you worked on and say whether it is pushed.
- Changes or commits you did not make are the person's or an earlier session's. Leave them
  intact and report them. Never reset, clean or stash them away.

How a repository is pushed to depends on its tier in the table above:

- **DEV** — Push from the task branch with `git push origin HEAD:main` without asking or
  opening a PR. If main advances, fetch and rebase your unpublished commits onto
  `origin/main` before retrying. Never force-push main.
- **PROD**, or no tier — Ask before pushing to `main`.

Other people and other agents push to these repositories all day. Expect `main` to move.

## Builds and tests

Build and test here, in the box. It is the image the organization's engineers work in, with
the projects' tools, and Docker works in it.

- Bazel is connected to this machine's build cache (`/etc/bazel.bazelrc`), which every box
  reads and writes: a first build downloads what an earlier one built.
- Other boxes share this machine's cores, and this box has a memory limit
  (`cat /sys/fs/cgroup/memory.max`). Where a repository's own instructions name a way to
  build beside others, use it.

## GitHub, Claude and Codex

`git` over https and `gh` use the organization's GitHub token (`/run/org/github-token`, in
memory; `$GH_TOKEN` in a shell). It can push to every repository it was made for.

Claude Code runs on the person's subscription through a token that is in memory too
(`$CLAUDE_CODE_OAUTH_TOKEN`), and Codex on their sign-in (`~/.codex/auth.json`).

- The two tokens are gone when the box restarts, until the person connects to it again. If
  `git` or `gh` is refused, say so; do not look for another login.
- Never write any of the three into a file, a commit or a log.

## The organization

The organization itself, a manager and a team of engineers that org runs, is on another
machine, not here, and its engineers push to the repositories above. This box holds no key
for that machine. What the organization has done is read from the repositories. To ask it
something, or to start, stop or change anything there, ask the person: it is live and spends
money.
