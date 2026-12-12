"""KPIs: figures derived by code from what is on a project's `main`, kept with the telemetry.

The owner's rule: a KPI is never typed in. It is a metric that a command in the project's own
repository computes from a commit of its `main`, repeatably, and it is telemetry, so it goes to
the durable store (org/store.py: `org_kpis`, `org_kpi_points`) beside the runs. Platform's own
KPIs are the exception that proves it: they are computed here, from the ledger (`platform_points`;
platform-health's, `org/health.py`).

The interface in a project's repository:

  kpi/kpis.json   {"kpis": [{program, id, name, unit, better, tier, description,
                             series: [{id, name[, dashed]}], command: [argv], paths: [...], timeout_s}]}
  measuring C     C is checked out into a directory TREE; `command + [TREE]` runs with its working
                  directory at a checkout of the newest `main` (its definition commit), so the newest
                  scripts measure old commits too. It prints JSON lines {"kpi", "series", "value"[,
                  "note"]}; nothing for a KPI means no value at C; exit 0 unless it failed.

What this module does with it, as a step of the pump (`step`, guarded at the end of
`dispatch.pump`; nothing here runs while the store is off):

  watching   every `kpi.every_s` (300 s) each repository of each project (projects.json) is fetched
             into a bare mirror of this machine (`<ledger>/kpi/repos/`), by a `git fetch` the pump
             starts and does not wait for. Each commit new on `main` since the last look (first
             parent, oldest first) is compared with its first parent: a KPI is due at it when it
             touches one of the KPI's `paths` (the path itself, anything under it, or an fnmatch
             pattern), and every KPI is when it touches the manifest. The manifest is always the
             newest `main`'s. A repository seen for the first time is due at its newest commit only:
             its history is `org kpi backfill`'s.
  skipping   a KPI is long when its `timeout_s` is over `kpi.cheap_s` (900 s). Of the commits a long
             KPI is due at and not yet measured, only the newest is kept: the older ones are dropped
             when a newer one arrives, and said so in the log. Cheap KPIs are measured at every one.
  measuring  one job at a time: one commit of one repository and the KPIs due there, in a container
             made from the engineers' template (`machines.incus.base`) on `kpi.node` (default this
             machine's node), with an engineer's memory limit, no token and no database address. It
             clones the repository from its public address, checks C out as TREE and the newest
             `main` as the definition, runs each command under `timeout`, and writes what it
             printed to files the pump reads back. The container is deleted when the job ends.
  sharing    a job holds one engineer slot of its node (`dispatch.node_load` counts it), so no
             engineer is placed beside it beyond the node's slots and its node is not stopped under
             it. `kpi.node` names the node; unset, a cheap job takes the first slot to free on any
             node of the pool (this machine's first; a remote node copies the engineers' template as
             for a run). Which job takes a slot when, by what `priority_of` says of it:
               cheap    its KPIs together at most `kpi.cheap_s` (a commit's long KPIs are a job of
                        their own), not backfill: the next slot that frees on the node goes to it, a
                        queued run or not. `reserved` is that slot as the dispatcher sees it: it
                        places no run into it (the run's queue reason says "one held for a KPI
                        measurement"), and queued runs may still take free slots on other nodes. The
                        job ends in minutes, and the slot it frees is offered to a queued run first.
               aged     a long or backfill item whose KPI has waited more than `kpi.max_wait_s`
                        (21600 s): treated as a cheap one, and a job started so is not stopped for a
                        queued run (its own timeout holds). The wait is the KPI's, from when the
                        oldest unmeasured commit due for it was added (`wait_from`): the item that
                        supersedes another inherits it, and one whose job was stopped keeps it. So a
                        long job takes at most one slot per wait period.
               other    a long job (its timeouts together over `kpi.cheap_s`) or backfill, younger
                        than that: only when no run waits for a slot; a long job is stopped as soon
                        as a run waits, and its KPIs wait for the next free moment without a try
                        counted. A cheap job is left to finish: a queued engineer waits for one
                        cheap measurement at most. `org kpi ls` says how long the oldest pending
                        item has waited.
  trying     a command that exits other than 0, times out, or whose job cannot be set up is logged;
             the commit is tried once more, and after a second failure it is left (`failed`).
  lines      each printed line is checked: a JSON object, `kpi` the one measured, `series` one of
             its series (or "" when it has none), `value` a finite number, `note` text if there.
             A line that is not is refused, logged, and kept out; the good lines stand.
  interval   a KPI with `least_interval_s` is not due at commits: at the newest `main`, once that many seconds have
             passed since its last measurement (its `paths` are ignored), for a figure made elsewhere that the
             command only reads (a count a scheduled CI run makes; it must be cheap). Its lines may carry
             `"commit"`, the full commit of `main` the value is of: the point is kept under that commit, at its
             time, so a figure read twice is one row, and the pump's commit is only where the command ran.
  keeping    the values of one commit and KPI replace whatever was kept for them before
             (`<ledger>/kpi/points.json`, keyed by project, commit and KPI), so measuring a commit
             twice leaves one set of rows. `store.rows` turns them into the tables' rows.

Platform's three KPIs are worked out by the same step from the ledger, for each UTC day that has
ended (`platform_due`, at most hourly, kept in `<ledger>/kpi/platform.json`), and platform-health's
(`health.step`: a sample of the pool every 5 minutes, the figures once a day, kept in `health.json`).

`org kpi backfill <project>` adds past commits of `main` that touched each KPI's paths, oldest
first, with a time limit (`--hours`, default 6) after which nothing more is measured and what is
left is dropped; the pump measures them, after new commits, under the same rules. `org kpi ls`
says each KPI's latest value.

  state.json  {"repos": {"<project> <owner/name>": {project, repo, head, definition, kpis, problems,
                         checked_at, pending: [{commit, kpi, at, tries, seq, added_at, wait_from, until?}], failed: {...},
                         last_ok_at, last_error, last_fail}},
               "job": null | {id, key, commit, kpis, definition, machine, started_at, deadline, long[, aged]}, "jobs": n, "seq": n,
               "yield": true while a queued run is offered the slot the last job freed,
               "names": {"<owner/name, lower case>": {full_name, tried_at, ok}}}   what GitHub calls each repository
"""
from __future__ import annotations

import fcntl
import json
import math
import re
import shlex
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import health
from .ledger import Ledger
from .util import now, read_json, write_json

MANIFEST = "kpi/kpis.json"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
DEFAULTS = {"enabled": True, "every_s": 300, "cheap_s": 900, "max_wait_s": 21600, "node": None, "branch": "main",
            "clone_url": "https://github.com/{repo}.git", "backfill_hours": 6.0,
            "api_url": "https://api.github.com/repos/{repo}"}  # "" turns the lookup of a repository's canonical name off
TRIES = 2  # a failed or timed-out measurement is tried once more, and no more
SETUP_S = 900  # what a job may take beyond its commands: the clone and the two checkouts
POLL_S = 20  # a running job is asked whether it has ended at most this often
GIT_S = 60  # a git command on the mirror (not the fetch, which runs on its own)
FETCH_S = 1800  # a fetch still running after this is stopped and started again
NAMES_S = 86400  # a repository's canonical name is looked up again after this long
NAMES_RETRY_S = 3600  # ... or this long after a lookup that failed
LOOKUP_S = 5  # one lookup's time
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
OUT_BYTES = 1_000_000  # what is read back of a command's output
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
JOB_DIR = "$HOME/kpi-job"

_fetching: Dict[str, Tuple[subprocess.Popen, float]] = {}  # repo key -> the fetch running, and since when
_said: Dict[str, str] = {}  # what was last logged of each thing, so a failure is said once


class KpiError(Exception):
    pass


def settings(cfg: dict) -> dict:
    return dict(DEFAULTS, **((cfg or {}).get("kpi") or {}))


def root(ledger: Ledger) -> Path:
    return ledger.root / "kpi"


def state_path(ledger: Ledger) -> Path:
    return root(ledger) / "state.json"


def points_path(ledger: Ledger) -> Path:
    return root(ledger) / "points.json"


def platform_path(ledger: Ledger) -> Path:
    return root(ledger) / "platform.json"


def load_state(ledger: Ledger) -> dict:
    st = read_json(state_path(ledger), {}) or {}
    st.setdefault("repos", {})
    st.setdefault("job", None)
    st.setdefault("jobs", 0)
    return st


def load_points(ledger: Ledger) -> Dict[str, dict]:
    got = read_json(points_path(ledger), {}) or {}
    return got if isinstance(got, dict) else {}


@contextmanager
def locked(ledger: Ledger, wait: bool = True):
    """This ledger's KPI lock: the pump's step and `org kpi backfill` write the state under it.
    Yields False when `wait` is off and another process holds it."""
    root(ledger).mkdir(parents=True, exist_ok=True)
    with open(root(ledger) / "lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _say(log, key: str, words: Optional[str]) -> None:
    """Log `words` under `key` once, until they change; None clears it."""
    if words is None:
        _said.pop(key, None)
        return
    if _said.get(key) != words:
        _said[key] = words
        log("kpi: " + words)


# ---------------------------------------------------------------- the manifest


def parse_manifest(text: str) -> Tuple[List[dict], List[str]]:
    """The KPIs of a kpi/kpis.json, each checked, and why each one that is not well formed was
    left out (with the whole file when it is not JSON)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        return [], ["%s is not JSON: %s" % (MANIFEST, e)]
    items = data.get("kpis") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], ["%s has no list `kpis`" % MANIFEST]
    out, problems, seen = [], [], set()
    for i, k in enumerate(items):
        why = _kpi_problem(k)
        if why is None and (k["program"], k["id"]) in seen:
            why = "a second KPI %s of program %s" % (k["id"], k["program"])
        if why:
            problems.append("kpis[%d]: %s" % (i, why))
            continue
        seen.add((k["program"], k["id"]))
        series = [{"id": str(s["id"]), "name": str(s.get("name") or s["id"]), **({"dashed": True} if s.get("dashed") else {})}
                  for s in k.get("series") or []]
        out.append({"program": k["program"], "id": k["id"], "name": str(k.get("name") or k["id"]), "unit": str(k.get("unit") or ""),
                    "better": k.get("better") if k.get("better") in ("higher", "lower") else None, "tier": str(k.get("tier") or ""),
                    "description": str(k.get("description") or ""), "series": series, "command": [str(a) for a in k["command"]],
                    "paths": [str(p) for p in k["paths"]], "timeout_s": float(k["timeout_s"]), "ord": i,
                    **({"least_interval_s": float(k["least_interval_s"])} if k.get("least_interval_s") else {})})
    return out, problems


def _kpi_problem(k) -> Optional[str]:
    if not isinstance(k, dict):
        return "not an object"
    for key in ("program", "id"):
        if not isinstance(k.get(key), str) or not ID_RE.fullmatch(k[key]):
            return "%s must be a plain name" % key
    cmd = k.get("command")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) and a for a in cmd):
        return "%s: command must be a list of words" % k["id"]
    paths = k.get("paths")
    if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip("/") for p in paths):
        return "%s: paths must be a list of paths" % k["id"]
    t = k.get("timeout_s")
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not (0 < t < 7 * 86400):
        return "%s: timeout_s must be a number of seconds" % k["id"]
    li = k.get("least_interval_s")
    if li is not None and (isinstance(li, bool) or not isinstance(li, (int, float)) or not (0 < li < 365 * 86400)):
        return "%s: least_interval_s must be a number of seconds" % k["id"]
    series = k.get("series", [])
    if not isinstance(series, list) or not all(isinstance(s, dict) and isinstance(s.get("id"), str) for s in series):
        return "%s: series must be a list of {id, name}" % k["id"]
    if len({s["id"] for s in series}) != len(series):
        return "%s: two series share an id" % k["id"]
    return None


def touches(kpi: dict, changed: List[str]) -> bool:
    if kpi.get("least_interval_s"):
        return False  # due by the clock, not by a commit
    """Whether a commit that changed these files can change this KPI's value: it changed the
    manifest, or one of the KPI's paths, something under one, or something one matches."""
    for f in changed:
        if f == MANIFEST:
            return True
        for p in kpi["paths"]:
            p = p.strip("/")
            if f == p or f.startswith(p + "/") or fnmatch(f, p):
                return True
    return False


def is_long(kpi: dict, cheap_s: float) -> bool:
    return float(kpi["timeout_s"]) > float(cheap_s)


# ---------------------------------------------------------------- what a command prints


def parse_lines(text: str, kpi: dict) -> Tuple[List[dict], List[str]]:
    """The values a command printed for `kpi`, one per series (the last line of a series stands),
    and each line refused with the reason."""
    ids = {s["id"] for s in kpi.get("series") or []} or {""}
    got: Dict[str, dict] = {}
    refused: List[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        why = None
        try:
            obj = json.loads(line)
        except ValueError:
            obj, why = None, "not JSON"
        if why is None and not isinstance(obj, dict):
            why = "not an object"
        elif why is None:
            value, series, note = obj.get("value"), obj.get("series", ""), obj.get("note")
            if obj.get("kpi") != kpi["id"]:
                why = "kpi is %r, not %r" % (obj.get("kpi"), kpi["id"])
            elif not isinstance(series, str) or series not in ids:
                why = "series %r is not one of %s" % (series, sorted(ids))
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                why = "value %r is not a finite number" % (value,)
            elif note is not None and not isinstance(note, str):
                why = "note is not text"
            elif obj.get("commit") is not None and not (isinstance(obj["commit"], str) and FULL_SHA.fullmatch(obj["commit"])):
                why = "commit is not a full commit id"
            else:
                got[series] = {"series": series, "value": float(value), "note": note[:500] if note else None}
                if obj.get("commit"):
                    got[series]["commit"] = obj["commit"]
        if why:
            refused.append("line %d: %s: %s" % (n, why, line[:120]))
    return list(got.values()), refused


# ---------------------------------------------------------------- the mirror of a repository


def repo_key(project: str, repo: str) -> str:
    return "%s %s" % (project, repo)


def mirror_path(ledger: Ledger, repo: str) -> Path:
    return root(ledger) / "repos" / (repo.replace("/", "__") + ".git")


def clone_url(cfg: dict, repo: str) -> str:
    return str(settings(cfg)["clone_url"]).format(repo=repo)


def _git(mirror: Path, args: List[str], timeout: float = GIT_S, check: bool = True) -> str:
    try:
        p = subprocess.run(["git", "-C", str(mirror)] + args, capture_output=True, timeout=timeout,
                           env=_git_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise KpiError("git %s: %s" % (args[0], type(e).__name__))
    if check and p.returncode != 0:
        raise KpiError("git %s: %s" % (args[0], p.stderr.decode("utf-8", "replace").strip()[-300:]))
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else ""


def _git_env() -> dict:
    import os

    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true")


def _fetch_argv(ledger: Ledger, repo: str, branch: str, mirror: Optional[Path] = None) -> List[str]:
    path = mirror or mirror_path(ledger, repo)
    url = clone_url(ledger.config(), repo)
    if not (path / "HEAD").exists():
        return ["git", "clone", "--bare", "--quiet", url, str(path)]
    return ["git", "-C", str(path), "fetch", "--quiet", "--force", url, "+refs/heads/%s:refs/heads/%s" % (branch, branch)]


def fetch(ledger: Ledger, repo: str, branch: str, wait: bool = False, mirror: Optional[Path] = None) -> Optional[str]:
    """Bring the mirror of `repo` up to its remote. Without `wait`, starts a fetch and returns
    "running" until it has ended; then "ok", or what went wrong. `mirror` names another mirror
    (the cache warm keeps its own, org/warm.py): its fetch is its own, whatever this one is doing."""
    key = repo if mirror is None else "%s %s" % (repo, mirror)
    held = _fetching.get(key)
    if held is None:
        (mirror or mirror_path(ledger, repo)).parent.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(_fetch_argv(ledger, repo, branch, mirror), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, env=_git_env())
        except OSError as e:
            return "git could not start: %s" % e
        held = _fetching[key] = (proc, time.monotonic())
    proc, since = held
    try:
        proc.wait(timeout=FETCH_S if wait else 0)
    except subprocess.TimeoutExpired:
        if time.monotonic() - since < FETCH_S:
            return "running"
        proc.kill()
        proc.wait()
    _fetching.pop(key, None)
    err = proc.stderr.read().decode("utf-8", "replace").strip() if proc.stderr else ""
    if proc.stderr:
        proc.stderr.close()
    return "ok" if proc.returncode == 0 else "git fetch of %s failed: %s" % (repo, err[-300:] or "exit %s" % proc.returncode)


def head_of(mirror: Path, branch: str) -> str:
    sha = _git(mirror, ["rev-parse", "--verify", "refs/heads/%s^{commit}" % branch]).strip()
    if not SHA_RE.fullmatch(sha):
        raise KpiError("no branch %s" % branch)
    return sha


def first_parent_line(mirror: Path, head: str, since: Optional[str] = None) -> List[str]:
    """Commits of `head`'s first-parent line after `since` (excluded), oldest first."""
    rng = [head] if not since else ["%s..%s" % (since, head)]
    return [c for c in _git(mirror, ["rev-list", "--reverse", "--first-parent"] + rng).split() if SHA_RE.fullmatch(c)]


def is_ancestor(mirror: Path, a: str, b: str) -> bool:
    try:
        subprocess.run(["git", "-C", str(mirror), "merge-base", "--is-ancestor", a, b], check=True, capture_output=True, timeout=GIT_S)
        return True
    except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired):
        return False


def changed_files(mirror: Path, commit: str) -> List[str]:
    """What a commit changed against its first parent (everything, for a root commit)."""
    parents = _git(mirror, ["rev-list", "--parents", "-n", "1", commit]).split()[1:]
    if parents:
        out = _git(mirror, ["diff", "--name-only", "--no-renames", parents[0], commit])
    else:
        out = _git(mirror, ["diff-tree", "-r", "--root", "--no-commit-id", "--name-only", commit])
    return [line for line in out.splitlines() if line]


def commit_time(mirror: Path, commit: str) -> Optional[float]:
    try:
        return float(_git(mirror, ["show", "-s", "--format=%ct", commit]).strip())
    except (KpiError, ValueError):
        return None


def manifest_at(mirror: Path, commit: str) -> Optional[str]:
    """The manifest's text at a commit, or None when it has none."""
    text = _git(mirror, ["show", "%s:%s" % (commit, MANIFEST)], check=False)
    return text or None


# ---------------------------------------------------------------- watching main


def _repo_rec(st: dict, project: str, repo: str) -> dict:
    rec = st["repos"].setdefault(repo_key(project, repo), {})
    rec.update(project=project, repo=repo)
    for k, v in (("pending", []), ("failed", {}), ("kpis", []), ("problems", [])):
        rec.setdefault(k, v)
    return rec


def _kpi(rec: dict, kpi_id: str) -> Optional[dict]:
    return next((k for k in rec.get("kpis") or [] if k["id"] == kpi_id), None)


def _measured(points: Dict[str, dict], project: str, commit: str, kpi_id: str) -> bool:
    return point_key(project, commit, kpi_id) in points


def scan(ledger: Ledger, st: dict, project: str, repo: str, log, t: float) -> List[Tuple[str, List[str]]]:
    """Read the mirror of one repository: take the newest manifest, and add what each new commit
    of `main` makes due. Returns [(commit, [kpi ids])] added."""
    cfg = settings(ledger.config())
    mirror = mirror_path(ledger, repo)
    head = head_of(mirror, cfg["branch"])
    rec = _repo_rec(st, project, repo)
    rec["checked_at"] = t
    if rec.get("head") == head:
        return _by_interval(st, rec, head, mirror, t, log)
    text = manifest_at(mirror, head)
    kpis, problems = parse_manifest(text) if text is not None else ([], [])
    for why in problems:
        _say(log, "manifest %s %s" % (repo, why), "%s: %s at %s left out: %s" % (project, MANIFEST, head[:7], why))
    rec.update(definition=head, kpis=kpis, problems=problems)
    before = rec.get("head")
    commits = first_parent_line(mirror, head, before) if before and is_ancestor(mirror, before, head) else [head]
    rec["head"] = head
    added = []
    for c in commits:
        changed = changed_files(mirror, c) if before else [MANIFEST]  # first sight: every KPI at the newest commit
        due = [k["id"] for k in kpis if touches(k, changed)]
        if not due:
            continue
        at = commit_time(mirror, c)
        for kid in due:
            if not any(p["commit"] == c and p["kpi"] == kid and not p.get("until") for p in rec["pending"]):
                rec["pending"].append({"commit": c, "kpi": kid, "at": at, "tries": 0, "added_at": t, "wait_from": t, "seq": _seq(st)})
        added.append((c, due))
    _supersede(rec, float(cfg["cheap_s"]), log)
    return added + _by_interval(st, rec, head, mirror, t, log)


def _by_interval(st: dict, rec: dict, head: str, mirror: Path, t: float, log) -> List[Tuple[str, List[str]]]:
    """Add the newest `main` for each KPI with a `least_interval_s` whose last measurement is older
    than that and that has nothing waiting; a measurement that failed twice counts as one."""
    due = []
    for k in rec.get("kpis") or []:
        every = k.get("least_interval_s")
        if not every or any(p["kpi"] == k["id"] for p in rec["pending"]):
            continue
        last = (rec.get("ran") or {}).get(k["id"])
        if last is not None and 0 <= t - float(last) < float(every):
            continue
        rec["pending"].append({"commit": head, "kpi": k["id"], "at": commit_time(mirror, head), "tries": 0, "added_at": t,
                               "wait_from": t, "seq": _seq(st)})
        due.append(k["id"])
    return [(head, due)] if due else []


def _seq(st: dict) -> int:
    """The next number in the order work was added: a repository's commits are added oldest first."""
    st["seq"] = int(st.get("seq") or 0) + 1
    return st["seq"]


def _wait_from(p: dict) -> float:
    """When the wait of this item's KPI began: the oldest unmeasured commit due for it was added."""
    return float(p.get("wait_from") or p.get("added_at") or 0)


def _supersede(rec: dict, cheap_s: float, log) -> None:
    """Of the new commits a long KPI is due at, keep the newest."""
    keep: List[dict] = []
    newest: Dict[str, dict] = {}
    for p in rec["pending"]:
        k = _kpi(rec, p["kpi"])
        if k is None:
            log("kpi: %s: %s is no longer in the manifest; %s is not measured for it" % (rec["project"], p["kpi"], p["commit"][:7]))
            continue
        if p.get("until") or not is_long(k, cheap_s):
            keep.append(p)
            continue
        old = newest.get(p["kpi"])
        if old is not None:
            log("kpi: %s: %s skipped at %s: a long KPI is measured at the newest commit due, %s" % (
                rec["project"], p["kpi"], old["commit"][:7], p["commit"][:7]))
            keep.remove(old)
            # The wait is the KPI's, not the commit's: the newest keeps the start of the oldest's.
            p["wait_from"] = min(_wait_from(old), _wait_from(p))
        newest[p["kpi"]] = p
        keep.append(p)
    rec["pending"] = keep


def projects_repos(ledger: Ledger) -> List[Tuple[str, str]]:
    """Every (project, repository) the ledger names, by project name: a repository named by two
    projects, or twice, is listed each time. What the pump measures is `measured_repos`."""
    out = []
    for name, p in sorted((ledger.projects() or {}).items()):
        for repo in (p or {}).get("repos") or []:
            if isinstance(repo, str) and REPO_RE.fullmatch(repo):
                out.append((name, repo))
    return out


def lookup_full_name(repo: str, url: str = DEFAULTS["api_url"]) -> Optional[str]:
    """What GitHub calls `repo` now (`full_name`, after following a rename's redirect), or None
    when it cannot be found out: no address configured, no network, a rate limit, a repository
    that is not public. Never raises."""
    if not url:
        return None
    import urllib.request

    try:
        req = urllib.request.Request(url.format(repo=repo), headers={"Accept": "application/vnd.github+json", "User-Agent": "org"})
        with urllib.request.urlopen(req, timeout=LOOKUP_S) as r:
            name = json.loads(r.read(1_000_000).decode("utf-8", "replace")).get("full_name")
    except Exception:  # noqa: BLE001  a failed lookup is not a problem
        return None
    return name if isinstance(name, str) and REPO_RE.fullmatch(name) else None


def refresh_names(ledger: Ledger, st: dict, t: float) -> None:
    """Look up what GitHub calls each repository the projects name, when the last look is old. A
    lookup that fails keeps the name known before, and is tried again in `NAMES_RETRY_S`."""
    url = settings(ledger.config())["api_url"]
    names = st.setdefault("names", {})
    wanted = {repo.lower() for _, repo in projects_repos(ledger)}
    for gone in [k for k in names if k not in wanted]:
        del names[gone]
    for low in sorted(wanted):
        rec = names.setdefault(low, {})
        if 0 <= t - float(rec.get("tried_at") or 0) < (NAMES_S if rec.get("ok") else NAMES_RETRY_S):
            continue
        got = lookup_full_name(low, url)
        rec.update(tried_at=t, ok=got is not None)
        if got is not None:
            rec["full_name"] = got


def canonical(names: dict, repo: str) -> str:
    """The name that identifies a repository whichever of its names a project uses: what GitHub
    last called it where known, else the name as written, in lower case."""
    return str(((names or {}).get(repo.lower()) or {}).get("full_name") or repo).lower()


def measured_repos(ledger: Ledger, names: Optional[dict] = None) -> List[Tuple[str, str]]:
    """The (project, repository) pairs the pump measures: each repository once, however many
    projects name it and under whichever names (`canonical`). The first project by name keeps
    it, and its spelling of the name is the one fetched; the others are left out."""
    seen = set()
    out = []
    for project, repo in projects_repos(ledger):
        c = canonical(names or {}, repo)
        if c not in seen:
            seen.add(c)
            out.append((project, repo))
    return out


def overlaps(ledger: Ledger, only: Optional[str] = None, lookup=None) -> List[str]:
    """What is wrong with the repositories the projects name: one named by two projects, or named
    by a name GitHub reports a different `full_name` for. Looks each up once, live; a lookup that
    fails says nothing. With `only`, just what involves that project."""
    lookup = lookup or lookup_full_name
    url = settings(ledger.config())["api_url"]
    pairs = projects_repos(ledger)
    found: Dict[str, Optional[str]] = {}
    for _, repo in pairs:
        if repo.lower() not in found:
            found[repo.lower()] = lookup(repo, url)
    out = []
    for project, repo in pairs:
        now_name = found[repo.lower()]
        if now_name and now_name.lower() != repo.lower() and only in (None, project):
            out.append("project %s names %s, which GitHub now calls %s (renamed): name it %s" % (project, repo, now_name, now_name))
    owners: Dict[str, List[Tuple[str, str]]] = {}
    for project, repo in pairs:
        owners.setdefault(canonical({repo.lower(): {"full_name": found[repo.lower()]}}, repo), []).append((project, repo))
    for c, who in sorted(owners.items()):
        projects = sorted({p for p, _ in who})
        if len(projects) < 2 or (only is not None and only not in projects):
            continue
        out.append("projects %s name the same repository %s (%s): it is measured once, under %s" % (
            " and ".join(projects), c, " and ".join(sorted({r for _, r in who})), projects[0]))
    return out


def drop_project(st: dict, project: str) -> int:
    """Forget a project's records in the KPI state, and with them its pending measurements. Returns
    how many pending measurements went. A job running for it is dropped by the next `poll`."""
    n = 0
    for key in [k for k, r in st["repos"].items() if r.get("project") == project]:
        n += len(st["repos"][key].get("pending") or [])
        del st["repos"][key]
    return n


def watch(ledger: Ledger, st: dict, log, t: float, wait: bool = False) -> None:
    """Fetch each repository whose last look is older than `every_s`, and scan it once fetched.
    A repository is looked at once however many projects name it (`measured_repos`); the records
    of a project that no longer names it, or that no longer exists, are dropped."""
    cfg = settings(ledger.config())
    refresh_names(ledger, st, t)
    pairs = measured_repos(ledger, st.get("names"))
    if projects_repos(ledger):
        wanted = {repo_key(p, r) for p, r in pairs}
        for key in [k for k in st["repos"] if k not in wanted]:
            rec = st["repos"].pop(key)
            log("kpi: %s is no longer measured under %s: dropped its %d waiting measurement(s)" % (
                rec.get("repo"), rec.get("project"), len(rec.get("pending") or [])))
    for project, repo in pairs:
        rec = _repo_rec(st, project, repo)
        # A look dated after now (the clock was set back) does not hold the next one back.
        if repo not in _fetching and 0 <= t - float(rec.get("checked_at") or 0) < float(cfg["every_s"]):
            continue
        said = fetch(ledger, repo, cfg["branch"], wait=wait)
        if said == "running":
            continue
        try:
            if said != "ok":
                raise KpiError(said)
            for c, due in scan(ledger, st, project, repo, log, t):
                log("kpi: %s: %s due at %s" % (project, ", ".join(due), c[:7]))
            rec["last_ok_at"] = t
            _say(log, "watch " + repo, None)
        except KpiError as e:
            rec["checked_at"] = t
            rec["last_error"] = {"at": t, "what": str(e)[:300]}
            _say(log, "watch " + repo, "%s: %s" % (project, e))


# ---------------------------------------------------------------- choosing and running a job


def queued(ledger: Ledger) -> List[str]:
    """Runs queued for a slot: those a free slot would start. A run held by its plan, its program's
    share or a drain waits for something a KPI job does not take, and does not hold KPIs back."""
    out = []
    for r in ledger.run_ids():
        rec = ledger.run(r)
        why = str(rec.get("queue_reason") or "")
        if rec.get("state") == "queued" and (not why or why.startswith("no free slot")):
            out.append(r)
    return out


def node_of(cfg: dict) -> Tuple[str, Optional[str], Optional[int]]:
    """The node jobs run on: (name, remote, slots); slots None when the backend keeps no pool."""
    from .backends.incus import node_entries

    nodes = node_entries(cfg)
    want = settings(cfg)["node"]
    if want:
        if want not in nodes:
            raise KpiError("kpi.node %r is not a node of machines.incus.nodes" % want)
        name = want
    else:
        local = [n for n, e in sorted(nodes.items()) if not e.get("remote")]
        name = local[0] if local else (sorted(nodes)[0] if nodes else "vm")
    entry = nodes.get(name) or {}
    return name, entry.get("remote"), entry.get("slots")


def held(ledger: Ledger) -> Dict[Tuple[str, str], int]:
    """The slot a running job holds, as `dispatch.node_load` counts engineers': {(kind, node): 1}."""
    job = (read_json(state_path(ledger), {}) or {}).get("job")
    node = ((job or {}).get("machine") or {}).get("node") if isinstance(job, dict) else None
    return {("incus", node): 1} if node else {}


def candidates(cfg: dict) -> List[Tuple[str, Optional[int]]]:
    """The nodes a job may take a slot on, [(node, slots)], in the order tried: `kpi.node` alone when
    it is set (or when the backend keeps no pool); otherwise every node of the pool, this machine's
    first, so that the first slot to free anywhere goes to a cheap job (a remote node copies the
    engineers' template on first use, as it does for a run)."""
    from .backends.incus import node_entries

    node, _, slots = node_of(cfg)
    if settings(cfg)["node"] or slots is None:
        return [(node, slots)]
    nodes = node_entries(cfg)
    order = sorted(nodes, key=lambda n: (bool(nodes[n].get("remote")), n))
    return [(n, int(nodes[n]["slots"])) for n in order]


def _free_slot(ledger: Ledger, cfg: dict, only: Optional[str] = None) -> Optional[str]:
    """The node a job may start on now, or None: the least loaded of `candidates` with a free slot
    (a remote node that does not answer is passed over). `only` asks about that node alone."""
    from . import dispatch

    load = dispatch.node_load(ledger)
    cands = [(n, k) for n, k in candidates(cfg) if only is None or n == only]
    free = sorted((load.get(("incus", n), 0), i, n) for i, (n, k) in enumerate(cands) if k is None or load.get(("incus", n), 0) < int(k))
    nodes = _nodes(cfg)
    for _, _, n in free:
        remote = (nodes.get(n) or {}).get("remote")
        if remote and not _backend(cfg).ready(cfg, n):
            continue
        return n
    return None


def reserved(ledger: Ledger, t: Optional[float] = None) -> Dict[Tuple[str, str], int]:
    """The slot the next job is about to take, as `dispatch.node_load` counts a held one:
    {(kind, node): 1}, so that the dispatcher places no run into it. Only while a job that takes a
    slot at once (`priority_of`) is pending, none runs, and the step could start it: the node it
    would take, or, with every candidate full, each of them (the first to free is taken). Never
    raises: a reservation that cannot be worked out is no reservation."""
    from . import dispatch, store

    try:
        cfg = ledger.config()
        if not settings(cfg).get("enabled") or not store.on(ledger):
            return {}
        st = load_state(ledger)
        if st.get("job") or st.get("yield"):
            return {}
        t = now() if t is None else t
        if next_work(st, t, lambda message: None, cfg, priority_only=True) is None:
            return {}
        cands = candidates(cfg)
        if not cands or cands[0][1] is None:
            return {}
        load = dispatch.node_load(ledger)
        free = [n for n, k in cands if load.get(("incus", n), 0) < int(k)]
        return {("incus", n): 1 for n in (free[:1] or [n for n, _ in cands])}
    except Exception:  # noqa: BLE001
        return {}


def _group_s(rec: dict, items: List[dict]) -> float:
    """The timeouts of a job's KPIs together."""
    return sum(float(k["timeout_s"]) for k in (_kpi(rec, p["kpi"]) for p in items) if k)


def priority_of(rec: dict, items: List[dict], cfg: dict, t: float) -> Optional[str]:
    """Why a job takes the next slot that frees on its node, queued runs or not: "cheap" (its KPIs
    together at most `kpi.cheap_s`, not backfill), "aged" (an item of it has waited over
    `kpi.max_wait_s`), or None: it starts only when no run waits."""
    s = settings(cfg)
    backfill = any(p.get("until") for p in items)
    if not backfill and _group_s(rec, items) <= float(s["cheap_s"]):
        return "cheap"
    if any(t - _wait_from(p) > float(s["max_wait_s"]) for p in items if _wait_from(p)):
        return "aged"
    return None


def next_work(st: dict, t: float, log, cfg: Optional[dict] = None, priority_only: bool = False,
              ) -> Optional[Tuple[str, str, List[dict], Optional[str]]]:
    """The next commit to measure, its pending items and why it takes a slot at once (`priority_of`;
    None when it waits for a moment with no run queued). Jobs that take a slot at once come first,
    then the rest: new commits first, oldest first, then the backfill, oldest commit first. Backfill
    items past their limit are dropped (not when `priority_only`, which changes nothing)."""
    cfg = cfg if cfg is not None else {}
    best = None
    for key, rec in sorted(st["repos"].items()):
        ids = {k["id"] for k in rec.get("kpis") or []}
        late = lambda p: bool(p.get("until")) and t > float(p["until"])  # noqa: E731
        left = [p for p in rec["pending"] if p["kpi"] in ids and not late(p)]
        if not priority_only:
            dropped = sum(1 for p in rec["pending"] if late(p))
            if dropped:
                log("kpi: %s: backfill stopped at its time limit; %d measurement(s) left unmeasured" % (rec["project"], dropped))
            rec["pending"] = left
        cheap_s = float(settings(cfg)["cheap_s"])
        # A commit's long KPIs are a job of their own, so that they do not hold its cheap ones back.
        of = lambda q: (q["commit"], bool(q.get("until")), is_long(_kpi(rec, q["kpi"]), cheap_s))  # noqa: E731
        seen = set()
        for p in left:
            group = of(p)
            if group in seen:
                continue
            seen.add(group)
            items = [q for q in left if of(q) == group]
            why = priority_of(rec, items, cfg, t)
            first = min(int(q.get("seq") or 0) for q in items)
            rank = (0 if why else 1, 1 if group[1] else 0, first)
            if best is None or rank < best[0]:
                best = (rank, key, p["commit"], items, why)
    if best is None or (priority_only and best[4] is None):
        return None
    _, key, commit, items, why = best
    return key, commit, items, why


def job_script(url: str, definition: str, commit: str, kpis: List[dict]) -> str:
    """The job, as the container's bash runs it: clone, check out C as TREE and the definition,
    run each command under `timeout` from the definition with TREE as its last word."""
    q = shlex.quote
    lines = ['set -u', 'DIR="%s"; OUT="$DIR/out"; rm -rf "$DIR"; mkdir -p "$OUT"' % JOB_DIR,
             'export GIT_TERMINAL_PROMPT=0',
             '{ git clone -q --no-checkout %s "$DIR/defn" && git -C "$DIR/defn" checkout -q --detach %s && '
             'git clone -q --no-checkout "$DIR/defn" "$DIR/tree" && git -C "$DIR/tree" checkout -q --detach %s; } '
             '> "$OUT/setup.log" 2>&1; echo $? > "$OUT/setup.rc"' % (q(url), q(definition), q(commit)),
             'if [ "$(cat "$OUT/setup.rc")" = 0 ]; then', '  cd "$DIR/defn"']
    for i, k in enumerate(kpis):
        argv = " ".join(q(a) for a in k["command"])
        lines.append('  timeout -k 30 %d %s "$DIR/tree" > "$OUT/%d.out" 2> "$OUT/%d.err" < /dev/null; echo $? > "$OUT/%d.rc"'
                     % (int(math.ceil(float(k["timeout_s"]))), argv, i, i, i))
    lines += ['fi', 'touch "$OUT/done"']
    return "\n".join(lines) + "\n"


# Reads a job's results back as one JSON object: {"done", "setup": {rc, log}, "kpis": {i: {rc, out, err}}}.
_COLLECT = r'''python3 - CAP N <<'PY'
import json, os, sys
out = os.path.join(os.path.expanduser("~/kpi-job"), "out")
n, cap = int(sys.argv[2]), int(sys.argv[1])
def read(name, size=cap):
    try:
        with open(os.path.join(out, name), "rb") as f:
            return f.read(size).decode("utf-8", "replace")
    except OSError:
        return None
rc = lambda name: (read(name) or "").strip() or None
print(json.dumps({"done": os.path.exists(os.path.join(out, "done")), "setup": {"rc": rc("setup.rc"), "log": (read("setup.log") or "")[-600:]},
                  "kpis": {str(i): {"rc": rc("%d.rc" % i), "out": read("%d.out" % i), "err": (read("%d.err" % i) or "")[-600:]} for i in range(n)}}))
PY'''


def _backend(cfg: dict):
    from . import backends

    return backends.get(cfg, "incus")


def start_job(ledger: Ledger, st: dict, key: str, commit: str, items: List[dict], node: str, log, t: float,
              aged: bool = False) -> Optional[dict]:
    """Make the container and start the job in it, detached. Raises KpiError; leaves no container
    behind when it does. None when the slot was taken since `node` was chosen (nothing is changed)."""
    from . import dispatch

    cfg = ledger.config()
    rec = st["repos"][key]
    kpis = [k for k in (_kpi(rec, p["kpi"]) for p in items) if k]
    s = settings(cfg)
    st["jobs"] = int(st.get("jobs") or 0) + 1
    job_id = "kpi-%d" % st["jobs"]
    backend = _backend(cfg)
    pool = _nodes(cfg)
    machine = backend.choose(cfg, "incus:%s" % node if node in pool else "incus", job_id)
    if node in pool:
        backend.assign(cfg, machine, node)
    else:
        machine["node"] = node
    total = sum(float(k["timeout_s"]) for k in kpis)
    job = {"id": job_id, "key": key, "commit": commit, "kpis": [k["id"] for k in kpis], "definition": rec["definition"],
           "machine": machine, "started_at": t, "deadline": t + SETUP_S + total + 60 * len(kpis),
           "long": total > float(s["cheap_s"]), "backfill": any(p.get("until") for p in items)}
    if aged:
        job["aged"] = True  # started for the wait it has had: a queued run does not stop it
    until = [float(p["until"]) for p in items if p.get("until")]
    if until:
        job["until"] = min(until)
        job["deadline"] = min(job["deadline"], job["until"])
    with dispatch._placing(ledger):  # the dispatcher places runs under this lock: the slot is taken by one of us
        if _free_slot(ledger, cfg, only=node) is None:
            st["jobs"] -= 1
            return None
        st["job"] = job  # before the container is made: a pump that dies here leaves a record of it to delete
        st.pop("yield", None)
        write_json(state_path(ledger), st)
    try:
        tr = backend.provision(machine, job_id, cfg, log)
        backend.vet(machine, {}, cfg)
        tr.run('cat > "$HOME/kpi-job.sh"', input=job_script(
            clone_url(cfg, rec["repo"]), rec["definition"], commit, kpis).encode(), timeout=60)
        tr.run('cd "$HOME" || exit 1; nohup setsid bash "$HOME/kpi-job.sh" > "$HOME/kpi-job.log" 2>&1 < /dev/null &', timeout=60, build_session=True)
    except Exception as e:  # noqa: BLE001  whatever went wrong, the container goes and the try is counted
        _remove(cfg, machine, log)
        st["job"] = None
        raise KpiError("the job for %s at %s could not start: %s" % (rec["project"], commit[:7], str(e)[:300]))
    log("kpi: %s: measuring %s at %s in %s (%s)" % (rec["project"], ", ".join(job["kpis"]), commit[:7], machine["name"],
                                                       ("long, aged" if aged else "long") if job["long"] else "cheap"))
    return job


def _nodes(cfg: dict) -> dict:
    from .backends.incus import node_entries

    return node_entries(cfg)


def _remove(cfg: dict, machine: dict, log) -> None:
    try:
        _backend(cfg).remove(machine, cfg)
    except Exception as e:  # noqa: BLE001  said, and tried again with the next job's record gone
        log("kpi: %s could not be deleted: %s" % (machine.get("name"), str(e)[:300]))


def _transport(cfg: dict, job: dict):
    return _backend(cfg).transport(job["machine"], cfg)


def poll(ledger: Ledger, st: dict, log, t: float, wait_s: float = POLL_S) -> Optional[str]:
    """Look at the running job: read it back when it has ended or run out of time, stop it when it
    is long and a run waits. Returns what became of it, or None while it runs."""
    cfg = ledger.config()
    job = st["job"]
    rec = st["repos"].get(job["key"])
    if rec is None:
        _remove(cfg, job["machine"], log)
        st["job"] = None
        return "dropped"
    if job["long"] and not job.get("aged") and queued(ledger):
        _remove(cfg, job["machine"], log)
        st["job"] = None
        st["yield"] = True
        log("kpi: %s: the long job %s at %s stopped for a queued run; it is measured again later" % (
            rec["project"], job["id"], job["commit"][:7]))
        return "preempted"
    if t - float(job.get("polled_at") or 0) < wait_s and t < float(job["deadline"]):
        return None
    job["polled_at"] = t
    try:
        script = _COLLECT.replace("CAP N", "%d %d" % (OUT_BYTES, len(job["kpis"])), 1)
        got = json.loads(_transport(cfg, job).run(script, timeout=60).stdout.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        job["errors"] = int(job.get("errors") or 0) + 1
        if job["errors"] < 5 and t < float(job["deadline"]):
            return None
        got = {"done": False, "setup": {"rc": None, "log": "the job's container could not be read: %s" % str(e)[:200]}, "kpis": {}}
    if not got.get("done") and t < float(job["deadline"]):
        return None
    timed_out = not got.get("done")
    _remove(cfg, job["machine"], log)
    st["job"] = None
    st["yield"] = True  # the dispatcher places a queued run into the slot before the next job takes it
    if timed_out and job.get("until") and t >= float(job["until"]):
        log("kpi: %s: backfill stopped at its time limit during %s" % (rec["project"], job["commit"][:7]))
        rec["pending"] = [p for p in rec["pending"] if not (p.get("until") and p["commit"] == job["commit"])]
        return "stopped"
    record(ledger, st, job, got, timed_out, log, t)
    return "ended"


def record(ledger: Ledger, st: dict, job: dict, got: dict, timed_out: bool, log, t: float) -> None:
    """Keep the values a job's commands printed, and count a try against each that failed."""
    rec = st["repos"][job["key"]]
    mirror = mirror_path(ledger, rec["repo"])
    at = commit_time(mirror, job["commit"])
    points = load_points(ledger)
    setup = got.get("setup") or {}
    for i, kid in enumerate(job["kpis"]):
        kpi = _kpi(rec, kid)
        one = (got.get("kpis") or {}).get(str(i)) or {}
        rc = one.get("rc")
        if setup.get("rc") not in ("0", None) or (setup.get("rc") is None and not timed_out):
            why = "the job could not be set up: %s" % (setup.get("log") or "").strip()[-300:]
        elif rc is None:
            why = "timed out (the job's %.0f s ran out)" % (float(job["deadline"]) - float(job["started_at"]))
        elif rc in ("124", "137"):
            why = "timed out after %.0f s" % float(kpi["timeout_s"] if kpi else 0)
        elif rc != "0":
            why = "exited %s: %s" % (rc, (one.get("err") or "").strip()[-300:])
        else:
            why = None
        if why is None and kpi is not None:
            values, refused = parse_lines(one.get("out") or "", kpi)
            for r in refused:
                log("kpi: %s: %s at %s: refused %s" % (rec["project"], kid, job["commit"][:7], r))
            by_commit: Dict[str, list] = {}
            for v in values:
                by_commit.setdefault(v.pop("commit", None) or job["commit"], []).append(v)
            for c in by_commit or {job["commit"]: []}:
                points[point_key(rec["project"], c, kid)] = {
                    "project": rec["project"], "repo": rec["repo"], "program": kpi["program"], "kpi": kid, "commit": c,
                    "at": at if c == job["commit"] else (commit_time(mirror, c) or at), "definition_commit": job["definition"],
                    "measured_at": t, "values": by_commit.get(c, []), "refused": len(refused)}
            rec.setdefault("ran", {})[kid] = t
            rec["pending"] = [p for p in rec["pending"] if not (p["commit"] == job["commit"] and p["kpi"] == kid)]
            rec["failed"].pop("%s %s" % (job["commit"], kid), None)
            rec["last_ok_at"] = t
            log("kpi: %s: %s at %s: %s" % (rec["project"], kid, job["commit"][:7],
                                            ", ".join("%s=%g" % (v["series"] or "value", v["value"]) for v in values) or "no value"))
            continue
        why = why or "no longer in the manifest"
        rec.setdefault("ran", {})[kid] = t
        rec["last_fail"] = {"at": t, "what": "%s at %s: %s" % (kid, job["commit"][:7], why[:300])}
        left = []
        for p in rec["pending"]:
            if p["commit"] == job["commit"] and p["kpi"] == kid:
                p["tries"] = int(p.get("tries") or 0) + 1
                if p["tries"] >= TRIES or kpi is None:
                    rec["failed"]["%s %s" % (job["commit"], kid)] = {"at": t, "why": why[:300], "tries": p["tries"]}
                    log("kpi: %s: %s at %s failed (%d tries), left: %s" % (rec["project"], kid, job["commit"][:7], p["tries"], why[:300]))
                    continue
                log("kpi: %s: %s at %s failed, to be tried once more: %s" % (rec["project"], kid, job["commit"][:7], why[:300]))
            left.append(p)
        rec["pending"] = left
    write_json(points_path(ledger), points)


def point_key(project: str, commit: str, kpi_id: str) -> str:
    return "%s|%s|%s" % (project, commit, kpi_id)


# ---------------------------------------------------------------- the pump's step


def step(ledger: Ledger, log=lambda message: None, t: Optional[float] = None, wait: bool = False) -> Optional[str]:
    """One look: read the running job back, fetch what is due, start the next job. Does nothing
    while the store is off or `kpi.enabled` is false; never raises (the pump guards it too)."""
    from . import store

    try:
        if not settings(ledger.config()).get("enabled") or not store.on(ledger):
            return None
        t = now() if t is None else t
        with locked(ledger, wait=False) as got:
            if not got:
                return None
            st = load_state(ledger)
            said, fresh = None, False
            if st.get("job"):
                said = poll(ledger, st, log, t)
                fresh = said is not None
            watch(ledger, st, log, t, wait=wait)
            platform_due(ledger, t)
            health.step(ledger, t, log)
            if not st.get("job"):
                said = _start_next(ledger, st, log, t, fresh) or said
            write_json(state_path(ledger), st)
            return said
    except Exception as e:  # noqa: BLE001
        _say(log, "step", "%s: %s" % (type(e).__name__, e))
        return None


def _start_next(ledger: Ledger, st: dict, log, t: float, fresh: bool = False) -> Optional[str]:
    """Start the next job when its rule allows (`priority_of`): at the next slot that frees on the
    node when it is cheap or aged, queued runs or not; else only with no run queued. `fresh`: a job
    ended in this step, and a queued run is offered the slot it freed before the next job takes it."""
    cfg = ledger.config()
    if st.get("yield") and not fresh:
        st.pop("yield")  # the dispatcher has had its pump since the last job ended
    work = next_work(st, t, log, cfg)
    if work is None:
        return None
    key, commit, items, why = work
    if st.get("yield") and queued(ledger):
        return None
    if why is None and queued(ledger):
        return None
    node = _free_slot(ledger, cfg)
    if node is None:
        return None
    try:
        if start_job(ledger, st, key, commit, items, node, log, t, aged=(why == "aged")) is None:
            return None
        return "started"
    except KpiError as e:
        rec = st["repos"][key]
        record(ledger, st, {"key": key, "commit": commit, "kpis": [p["kpi"] for p in items], "definition": rec.get("definition"),
                            "started_at": t, "deadline": t}, {"setup": {"rc": "1", "log": str(e)}}, False, log, t)
        return "failed to start"


# ---------------------------------------------------------------- backfill and ls


def backfill(ledger: Ledger, project: str, since: Optional[str] = None, kpi_id: Optional[str] = None,
             hours: Optional[float] = None, log=print) -> dict:
    """Add the past commits of `main` that touched each KPI's paths, oldest first, to be measured
    by the pump until `hours` from now. Already measured commits are left out."""
    cfg = settings(ledger.config())
    hours = float(cfg["backfill_hours"] if hours is None else hours)
    t = now()
    until = t + hours * 3600
    repos = [r for p, r in measured_repos(ledger, load_state(ledger).get("names")) if p == project]
    if not repos:
        if any(p == project for p, _ in projects_repos(ledger)):
            raise KpiError("%s's repositories are measured under another project (`org doctor` says which): backfill that one" % project)
        raise KpiError("no project %s with a repository (org project ls)" % project)
    added, found = 0, 0
    points = load_points(ledger)
    with locked(ledger) as _:
        st = load_state(ledger)
        for repo in repos:
            said = fetch(ledger, repo, cfg["branch"], wait=True)
            if said != "ok":
                raise KpiError(said or "fetch failed")
            scan(ledger, st, project, repo, log, t)
            rec = _repo_rec(st, project, repo)
            mirror = mirror_path(ledger, repo)
            if since and not SHA_RE.fullmatch(since):
                since_sha = _git(mirror, ["rev-parse", "--verify", since + "^{commit}"]).strip()
            else:
                since_sha = since
            kpis = [k for k in rec["kpis"] if not kpi_id or k["id"] == kpi_id]
            if kpi_id and not kpis:
                raise KpiError("%s has no KPI %s in %s" % (repo, kpi_id, MANIFEST))
            line = first_parent_line(mirror, rec["head"], since_sha)
            for c in line:
                changed = changed_files(mirror, c)
                due = [k for k in kpis if touches(k, changed) and not _measured(points, project, c, k["id"])]
                if not due:
                    continue
                found += 1
                at = commit_time(mirror, c)
                for k in due:
                    if any(p["commit"] == c and p["kpi"] == k["id"] for p in rec["pending"]):
                        continue
                    rec["pending"].append({"commit": c, "kpi": k["id"], "at": at, "tries": 0, "added_at": t, "until": until,
                                           "seq": _seq(st)})
                    added += 1
        write_json(state_path(ledger), st)
    return {"commits": found, "added": added, "until": until, "hours": hours}


def oldest_wait(ledger: Ledger, t: float) -> Optional[Tuple[float, str, str]]:
    """The longest wait of a pending measurement, from the KPI's own start of it (`_wait_from`):
    (seconds, project, kpi id), or None when nothing is pending."""
    best = None
    for rec in (load_state(ledger).get("repos") or {}).values():
        ids = {k["id"] for k in rec.get("kpis") or []}
        for p in rec.get("pending") or []:
            if p["kpi"] in ids and _wait_from(p) and not (p.get("until") and t > float(p["until"])):
                wait = t - _wait_from(p)
                if best is None or wait > best[0]:
                    best = (wait, rec["project"], p["kpi"])
    return best


def latest(ledger: Ledger) -> List[dict]:
    """Each KPI of each project's newest manifest, with its newest measured commit's values (newest
    on main's first-parent line; by commit time where the mirror cannot say)."""
    st, points = load_state(ledger), load_points(ledger)
    out = []
    for key, rec in sorted(st["repos"].items()):
        try:
            line = first_parent_line(mirror_path(ledger, rec["repo"]), rec["head"]) if rec.get("head") else []
        except KpiError:
            line = []
        order = {c: i for i, c in enumerate(line)}
        for k in rec.get("kpis") or []:
            mine = [p for p in points.values() if p.get("project") == rec["project"] and p.get("kpi") == k["id"] and p.get("repo") == rec["repo"]]
            best = max(mine, key=lambda p: (order.get(p["commit"], -1), float(p.get("at") or 0), float(p.get("measured_at") or 0)), default=None)
            out.append({"project": rec["project"], "repo": rec["repo"], "program": k["program"], "kpi": k["id"], "name": k["name"],
                        "unit": k["unit"], "long": is_long(k, float(settings(ledger.config())["cheap_s"])),
                        "pending": sum(1 for p in rec["pending"] if p["kpi"] == k["id"]),
                        "commit": best and best["commit"], "at": best and best.get("at"), "measured_at": best and best.get("measured_at"),
                        "values": best["values"] if best else []})
    return out


def doctor_rows(ledger: Ledger) -> List[Tuple[bool, str, str]]:
    """(ok, name, found) for each project's KPI step: its last success and its last failure."""
    from .util import fmt_clock

    st = load_state(ledger)
    out = []
    for key, rec in sorted(st["repos"].items()):
        bits = ["last ok %s" % (fmt_clock(rec["last_ok_at"]) if rec.get("last_ok_at") else "never")]
        bad = False
        for name in ("last_error", "last_fail"):
            e = rec.get(name)
            if isinstance(e, dict):
                bits.append("%s %s: %s" % ("last fetch error" if name == "last_error" else "last failure", fmt_clock(e.get("at")), e.get("what")))
                bad = bad or float(e.get("at") or 0) > float(rec.get("last_ok_at") or 0)
        if rec.get("problems"):
            bits.append("manifest: " + "; ".join(rec["problems"])[:200])
        bits.append("%d waiting" % len(rec.get("pending") or []))
        out.append((not bad, "kpi %s (%s)" % (rec["project"], rec["repo"]), "; ".join(bits)))
    return out


# ---------------------------------------------------------------- platform's KPIs, from the ledger

DAY_S = 86400
PLATFORM = "platform"
PLATFORM_PROJECT = "ledger"  # the project column of platform's points: they come from no repository
PLATFORM_KPIS = [
    {"id": "slot_hours", "name": "Slot-hours used", "unit": "h", "better": "higher", "tier": "P0",
     "description": "Per UTC day, written once the day is over: the hours runs were executing, summed over runs, so two runs side by side for an hour count "
                    "2 h. A run executes from its dispatch (org_runs.dispatched_at) to its end (finished_at), to now while it "
                    "runs, or to dispatch plus its elapsed time when it ended without an end time. Left out: runs never "
                    "dispatched, the time a run waited in the queue, the manager's turns and chats, and how many slots there "
                    "were or how much budget remained that day (this is use, not use while budget remains)."},
    {"id": "idle_gap", "name": "Longest gap with no run executing", "unit": "h", "better": "lower", "tier": "P0",
     "description": "Per UTC day, written once the day is over: the longest stretch of that day in which no run was executing, from the "
                    "same intervals as slot-hours. Left out: whether budget remained or work was queued in the gap, and the "
                    "manager's turns, which are not runs; a gap that crosses midnight is cut at it."},
    {"id": "usd_per_done", "name": "Dollars per run ended done", "unit": "$", "better": "lower", "tier": "P0",
     "description": "Per UTC day, written once the day is over: the dollars of every run that ended that day (org_runs.cost_usd, partial, failed and stopped "
                    "runs included) divided by how many of them ended done. No value on a day where none ended done. Left "
                    "out: the manager's turns, chats and reviews, and results that are not a run ended done (a decision "
                    "taken on a partial run's evidence counts as no result here)."},
]


def _day(ts: float) -> float:
    return math.floor(ts / DAY_S) * DAY_S


def platform_points(runs: List[dict], t: float) -> Dict[str, List[dict]]:
    """Platform's three figures per UTC day from rows of runs ({dispatched_at, finished_at, state,
    elapsed_s, cost_usd}): {kpi id: [{"at": day start, "value", "note"}]}, days from the first dispatch to today."""
    spans = []
    for r in runs:
        a = r.get("dispatched_at")
        if not isinstance(a, (int, float)):
            continue
        b = r.get("finished_at")
        if not isinstance(b, (int, float)):
            b = t if r.get("state") == "executing" else a + float(r.get("elapsed_s") or 0)
        spans.append((float(a), max(float(a), min(float(b), t))))
    out: Dict[str, List[dict]] = {k["id"]: [] for k in PLATFORM_KPIS}
    if not spans:
        return out
    spans.sort()
    d = _day(min(a for a, _ in spans))
    while d <= t:
        end = min(d + DAY_S, t)
        used = sum(max(0.0, min(b, end) - max(a, d)) for a, b in spans)
        at, most = d, 0.0
        for a, b in spans:
            if b <= at:
                continue
            if a >= end:
                break
            most = max(most, a - at)
            at = max(at, b)
        most = max(most, end - at)
        out["slot_hours"].append({"at": d, "value": round(used / 3600, 3), "note": None})
        out["idle_gap"].append({"at": d, "value": round(most / 3600, 3), "note": None})
        ended = [r for r in runs if isinstance(r.get("finished_at"), (int, float)) and d <= r["finished_at"] < d + DAY_S]
        done = sum(1 for r in ended if r.get("state") == "done")
        if done:
            usd = sum(float(r.get("cost_usd") or 0) for r in ended)
            out["usd_per_done"].append({"at": d, "value": round(usd / done, 4), "note": "%d run(s) ended, %d done, $%.2f" % (len(ended), done, usd)})
        d += DAY_S
    return out


def day_label(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- rows for the store


PLATFORM_EVERY_S = 3600  # closed days are worked out again this often: a run's end can be recorded late


def platform_runs(ledger: Ledger) -> List[dict]:
    """The runs as platform's figures read them: rows like org_runs'."""
    from . import status

    out = []
    for run_id in ledger.run_ids():
        rec = ledger.run(run_id)
        v = status.run_view(ledger, run_id, None)
        out.append({"dispatched_at": rec.get("dispatched_at"), "finished_at": v.get("finished_at"), "state": v.get("state"),
                    "elapsed_s": v.get("elapsed_s"), "cost_usd": v.get("cost_usd")})
    return out


def platform_due(ledger: Ledger, t: float, runs: Optional[List[dict]] = None, force: bool = False) -> bool:
    """Work out platform's figures for every UTC day that has ended, at most once an hour or when a
    day has ended since, and keep them (`platform.json`). A day's `measured_at` is when its values
    were last different. Returns whether they were worked out."""
    kept = read_json(platform_path(ledger), {}) or {}
    today = _day(t)
    if not force and kept.get("through") == today - DAY_S and 0 <= t - float(kept.get("at") or 0) < PLATFORM_EVERY_S:
        return False
    before = kept.get("points") if isinstance(kept.get("points"), dict) else {}
    figures = platform_points(platform_runs(ledger) if runs is None else runs, t)
    points: Dict[str, dict] = {}
    for kid, found in figures.items():
        for f in found:
            if f["at"] >= today:
                continue  # today is not over: its figure is written tomorrow
            key = "%s|%s" % (kid, day_label(f["at"]))
            old = before.get(key) or {}
            same = old.get("value") == f["value"] and old.get("note") == f["note"]
            points[key] = dict(f, kpi=kid, measured_at=old.get("measured_at") if same and old.get("measured_at") else t)
    write_json(platform_path(ledger), {"at": t, "through": today - DAY_S, "points": points})
    return True


# ---------------------------------------------------------------- rows for the store


def ledger_latest(ledger: Ledger) -> List[dict]:
    """The figures computed from the ledger (platform's, platform-health's), each KPI's newest day:
    [{"project", "program", "kpi", "day", "values": "series value, ..."}]."""
    out = []
    for program, kpis, kept in ((PLATFORM, PLATFORM_KPIS, read_json(platform_path(ledger), {}) or {}),
                                (health.PROGRAM, health.KPIS, read_json(health.path(ledger), {}) or {})):
        points = [p for p in (kept.get("points") or {}).values() if isinstance(p, dict)]
        for k in kpis:
            mine = [p for p in points if p.get("kpi") == k["id"]]
            if not mine:
                continue
            day = max(p["at"] for p in mine)
            shown = ", ".join("%s %g" % (p.get("series") or "value", p["value"]) for p in sorted(mine, key=lambda p: p.get("series") or "") if p["at"] == day)
            out.append({"project": PLATFORM_PROJECT, "program": program, "kpi": k["id"], "day": day_label(day), "values": shown + " " + k["unit"]})
    return out


def store_rows(ledger: Ledger, release: str) -> Tuple[List[dict], List[dict]]:
    """(org_kpis rows, org_kpi_points rows): each project's newest manifest and every value kept,
    and platform's figures as `platform_due` last kept them."""
    st, points = load_state(ledger), load_points(ledger)
    kpis: Dict[Tuple[str, str], dict] = {}
    for key, rec in sorted(st["repos"].items()):
        for k in rec.get("kpis") or []:
            kpis[(k["program"], k["id"])] = {
                "program": k["program"], "kpi": k["id"], "ord": k["ord"], "tier": k["tier"], "name": k["name"], "unit": k["unit"],
                "better": k["better"], "description": k["description"], "series": k["series"] or [{"id": "", "name": k["name"]}],
                "computed": None, "project": rec["project"], "repo": rec["repo"], "definition_commit": rec.get("definition"),
                "command": k["command"], "paths": k["paths"], "timeout_s": k["timeout_s"]}
    out_points: List[dict] = []
    for p in points.values():
        for v in p.get("values") or []:
            out_points.append({"project": p["project"], "program": p["program"], "kpi": p["kpi"], "series": v["series"],
                               "commit": p["commit"], "at": p.get("at"), "value": v["value"], "run": None, "note": v.get("note"),
                               "definition_commit": p.get("definition_commit"), "measured_at": p.get("measured_at")})
    h_kpis, h_points = health.store_rows(ledger, release)  # platform-health's, as health.due last kept them
    for k in h_kpis:
        kpis[(k["program"], k["kpi"])] = k
    out_points += h_points
    from . import warm

    w_kpis, w_points = warm.store_rows(ledger, release)  # platform-health's local_check_s, from the cache warm
    for k in w_kpis:
        kpis[(k["program"], k["kpi"])] = k
    out_points += w_points
    kept = read_json(platform_path(ledger), {}) or {}
    if not kept:
        return list(kpis.values()), out_points  # platform's figures are worked out by the KPI step, which runs with the store
    for i, k in enumerate(PLATFORM_KPIS):
        kpis[(PLATFORM, k["id"])] = {"program": PLATFORM, "kpi": k["id"], "ord": 100 + i, "tier": k["tier"], "name": k["name"],
                                     "unit": k["unit"], "better": k["better"], "description": k["description"],
                                     "series": [{"id": "", "name": k["name"]}], "computed": "day", "project": PLATFORM_PROJECT,
                                     "repo": None, "definition_commit": release, "command": None, "paths": None, "timeout_s": None}
    for f in (kept.get("points") or {}).values():
        out_points.append({"project": PLATFORM_PROJECT, "program": PLATFORM, "kpi": f["kpi"], "series": "", "commit": day_label(f["at"]),
                           "at": f["at"], "value": f["value"], "run": None, "note": f.get("note"), "definition_commit": release,
                           "measured_at": f.get("measured_at")})
    return list(kpis.values()), out_points
