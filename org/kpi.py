"""KPIs measured on each project's commits, and the platform's own figures from the ledger.

A project repository says what it measures in `kpi/kpis.json`:

    {"kpis": [{"program", "id", "name", "unit", "better", "tier", "description",
               "series": [{"id", "name", "dashed"?}], "command": [argv...], "paths": [glob...],
               "timeout_s": n}]}

To measure commit C, C is checked out into TREE and `command + [TREE]` runs with its working
directory at a checkout of the newest `main` (so a command measures old commits the way the
newest definition says). It prints JSON lines `{"kpi", "series", "value"[, "note"]}` on standard
output; no line is no value. A line that is not such an object, names a KPI the run was not asked
for or a series the KPI does not have, or has no finite number for a value, is refused and logged.

The pump calls `step` once a minute. It does nothing while the store is off. It never raises and
never waits: the work (a fetch of `main` at most every FETCH_S per repository, then one
measurement at a time) is done by a worker it starts, `org kpi work`, which holds a lock so that
there is never more than one. A commit is measured for each KPI whose `paths` it changed (a
change to `kpi/kpis.json` counts for every KPI). A failed or timed-out measurement is tried once
more, then given up and logged.

A measurement takes one slot on a node, counted by `dispatch.node_load` like an engineer's, in a
container copied from the engineers' template with the same memory limit a slot gets; only the
repository is cloned into it, by its public address, and nothing else (no token) is given to it.
A long KPI (timeout_s over CHEAP_S) runs only while no engineer's run is queued, and a worker
measuring one is stopped as soon as a run is queued (it is measured again later): a queued task
then waits for at most one cheap measurement. A long KPI is measured on the newest commit that
touched it and has no value; the older ones are skipped (`org kpi backfill` measures them).

State is kept in `<ledger>/kpi/`: state.json (per repository: the last head seen, the commits
waiting, tries, last success and failure), points.json (the measured rows), manifests.json (the
newest manifest of each repository), platform.json (the platform's figures, made by `step`) and
repos/ (bare mirrors of each repository's `main`).
"""

import calendar
import contextlib
import fcntl
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .ledger import Ledger
from .util import read_json, write_json

MANIFEST = "kpi/kpis.json"
FETCH_S = 300          # a repository's main is fetched at most this often
CHEAP_S = 600          # a KPI allowed longer than this is long: newest commit only, only while nothing is queued
DEFAULT_TIMEOUT_S = 300
TRIES = 2              # a measurement is tried at most twice for a commit
PLATFORM_EVERY_S = 600
PLATFORM_DAYS = 30
WORK_LIMIT_S = 3600    # a worker started by the pump stops after this and is started again
NOTE_MAX = 500
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PLATFORM = "platform"
PLATFORM_PROJECT = "ledger"

PLATFORM_KPIS = [
    {"id": "slot_hours_per_day", "name": "Slot-hours used", "unit": "h", "better": "higher", "tier": 1,
     "description": "For each UTC day: the sum over runs of the hours of that day between the run's dispatch (dispatched_at) "
                    "and its end (finished_at; a run still going counts up to now). One run is one slot. Counts engineers' runs only: "
                    "not the manager's turns, not KPI measurements, not time a run spent queued. Days end at 00:00 UTC; "
                    "only whole days are shown."},
    {"id": "idle_gap_per_day", "name": "Longest idle gap", "unit": "h", "better": "lower", "tier": 1,
     "description": "For each UTC day: the longest stretch of that day, in hours, in which no run was between dispatch and end "
                    "(the same spans as slot-hours, the day's start and end included). Leaves out the manager's turns and KPI "
                    "measurements, and does not ask whether anything was queued: an idle day with nothing to do counts 24 h."},
    {"id": "usd_per_done_run_per_day", "name": "Dollars per done run", "unit": "$", "better": "lower", "tier": 2,
     "description": "For each UTC day: the dollars of every run that ended that day (whatever its result) divided by the "
                    "number of those that ended done. No value on a day with no run ended done. Leaves out the manager's "
                    "turns and any spend not recorded in a run's status; a run is counted on the day it ended, whole."},
]


# ---------------------------------------------------------------- files
def home(ledger: Ledger) -> Path:
    return ledger.root / "kpi"


def _path(ledger: Ledger, name: str) -> Path:
    return home(ledger) / name


@contextlib.contextmanager
def _locked(ledger: Ledger, name: str = ".lock", wait: bool = True):
    """A flock on a file in kpi/; yields False when `wait` is off and another holds it."""
    home(ledger).mkdir(parents=True, exist_ok=True)
    with open(_path(ledger, name), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load_state(ledger: Ledger) -> dict:
    st = read_json(_path(ledger, "state.json"), {}) or {}
    st.setdefault("repos", {})
    st.setdefault("pending", [])
    st.setdefault("tries", {})
    return st


def _update(ledger: Ledger, name: str, fn, default=None):
    """Read kpi/<name>, let fn change it, write it back, under the lock."""
    with _locked(ledger):
        data = read_json(_path(ledger, name), default if default is not None else {}) or (default if default is not None else {})
        if name == "state.json":
            for k, v in (("repos", {}), ("pending", []), ("tries", {})):
                data.setdefault(k, v)
        out = fn(data)
        write_json(_path(ledger, name), data)
        return out


def points(ledger: Ledger) -> Dict[str, dict]:
    return (read_json(_path(ledger, "points.json"), {}) or {}).get("rows") or {}


def manifests(ledger: Ledger) -> Dict[str, dict]:
    return read_json(_path(ledger, "manifests.json"), {}) or {}


def _clip(text, n: int = 300) -> str:
    text = str(text or "").replace("\n", " ").strip()
    return text if len(text) <= n else text[:n - 1] + "…"


# ---------------------------------------------------------------- the manifest and the lines
def parse_manifest(text: str, log=lambda m: None) -> List[dict]:
    """The KPIs of a kpis.json, checked: an entry with no program, id or command is left out and logged."""
    try:
        data = json.loads(text)
    except ValueError as e:
        log("kpi: %s is not JSON: %s" % (MANIFEST, e))
        return []
    entries = data.get("kpis") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        log("kpi: %s has no list `kpis`" % MANIFEST)
        return []
    out, seen = [], set()
    for n, e in enumerate(entries):
        if not isinstance(e, dict):
            log("kpi: %s entry %d is not an object" % (MANIFEST, n))
            continue
        kid, program, command = e.get("id"), e.get("program"), e.get("command")
        if not (isinstance(kid, str) and ID_RE.match(kid) and isinstance(program, str) and ID_RE.match(program)):
            log("kpi: %s entry %d has no good `id` and `program`" % (MANIFEST, n))
            continue
        if not (isinstance(command, list) and command and all(isinstance(a, str) for a in command)):
            log("kpi: %s: %s has no `command` (a list of strings)" % (MANIFEST, kid))
            continue
        if kid in seen:
            log("kpi: %s: %s is listed twice; the first is kept" % (MANIFEST, kid))
            continue
        seen.add(kid)
        series = [s for s in (e.get("series") or []) if isinstance(s, dict) and isinstance(s.get("id"), str)]
        timeout = e.get("timeout_s")
        out.append({
            "program": program, "id": kid, "ord": n, "name": str(e.get("name") or kid), "unit": e.get("unit"),
            "better": e.get("better"), "tier": e.get("tier"), "description": e.get("description"),
            "series": series or [{"id": "", "name": str(e.get("name") or kid)}],
            "command": command, "paths": [p for p in (e.get("paths") or []) if isinstance(p, str) and p],
            "timeout_s": float(timeout) if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0
            else float(DEFAULT_TIMEOUT_S)})
    return out


def is_long(kpi: dict) -> bool:
    return kpi["timeout_s"] > CHEAP_S


def touched(kpi: dict, changed: List[str]) -> bool:
    """Whether a commit that changed these paths changes this KPI. A KPI with no paths is touched
    by every change; a path is a glob, or a directory that holds the file."""
    for path in changed:
        if path == MANIFEST or not kpi["paths"]:
            return True
        for pat in kpi["paths"]:
            if fnmatch.fnmatchcase(path, pat) or path.startswith(pat.rstrip("/") + "/"):
                return True
    return False


def parse_lines(stdout: str, kpis: List[dict], log=lambda m: None) -> List[dict]:
    """The values in a command's output, for the KPIs it was run for; anything else is refused and logged."""
    want = {k["id"]: {s["id"] for s in k["series"]} for k in kpis}
    out, seen = [], set()
    for n, raw in enumerate((stdout or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            log("kpi: line %d refused, not JSON: %s" % (n, _clip(line, 120)))
            continue
        why = None
        if not isinstance(obj, dict):
            why = "not an object"
        elif obj.get("kpi") not in want:
            why = "kpi %r was not asked for" % (obj.get("kpi"),)
        elif obj.get("series", "") not in want[obj["kpi"]]:
            why = "kpi %s has no series %r" % (obj["kpi"], obj.get("series"))
        elif isinstance(obj.get("value"), bool) or not isinstance(obj.get("value"), (int, float)) or not math.isfinite(obj["value"]):
            why = "no finite number for value"
        elif obj.get("note") is not None and not isinstance(obj.get("note"), str):
            why = "note is not a string"
        elif set(obj) - {"kpi", "series", "value", "note"}:
            why = "unknown field(s) %s" % ", ".join(sorted(set(obj) - {"kpi", "series", "value", "note"}))
        if why:
            log("kpi: line %d refused, %s: %s" % (n, why, _clip(line, 120)))
            continue
        key = (obj["kpi"], obj.get("series", ""))
        if key in seen:
            log("kpi: line %d refused, a second value for %s/%s" % (n, key[0], key[1]))
            continue
        seen.add(key)
        out.append({"kpi": obj["kpi"], "series": obj.get("series", ""), "value": float(obj["value"]),
                    "note": _clip(obj["note"], NOTE_MAX) if obj.get("note") else None})
    return out


# ---------------------------------------------------------------- git
def _git(args: List[str], cwd: Optional[Path] = None, timeout: float = 120) -> str:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"), "LANG": "C.UTF-8",
           "GIT_TERMINAL_PROMPT": "0"}
    p = subprocess.run(["git", "-c", "credential.helper="] + args, cwd=str(cwd) if cwd else None, capture_output=True,
                       timeout=timeout, env=env)
    if p.returncode != 0:
        raise RuntimeError("git %s: %s" % (args[0], _clip(p.stderr.decode("utf-8", "replace"), 300)))
    return p.stdout.decode("utf-8", "replace")


def repo_url(repo: str) -> str:
    """A repository's public address: owner/name on GitHub, or a path or URL as given."""
    if "://" in repo or repo.startswith("/"):
        return repo
    return "https://github.com/%s.git" % repo


def mirror(ledger: Ledger, project: str, repo: str) -> Path:
    return home(ledger) / "repos" / project / (re.sub(r"[^A-Za-z0-9_.-]", "_", repo.strip("/")) + ".git")


def fetch(ledger: Ledger, project: str, repo: str) -> str:
    """Fetch main into the repository's mirror; its head."""
    m = mirror(ledger, project, repo)
    if not (m / "HEAD").exists():
        m.mkdir(parents=True, exist_ok=True)
        _git(["init", "-q", "--bare", str(m)])
    _git(["fetch", "-q", "--no-tags", repo_url(repo), "+refs/heads/main:refs/heads/main"], cwd=m, timeout=600)
    return _git(["rev-parse", "refs/heads/main"], cwd=m).strip()


def changed_paths(m: Path, commit: str) -> List[str]:
    """The paths a commit changed against its first parent (all its files for a first commit)."""
    parents = _git(["rev-list", "--parents", "-n", "1", commit], cwd=m).split()[1:]
    if not parents:
        return [p for p in _git(["ls-tree", "-r", "--name-only", commit], cwd=m).splitlines() if p]
    return [p for p in _git(["diff", "--name-only", parents[0], commit], cwd=m).splitlines() if p]


def commit_time(m: Path, commit: str) -> float:
    return float(_git(["show", "-s", "--format=%ct", commit], cwd=m).strip())


def manifest_at(m: Path, commit: str, log=lambda x: None) -> Optional[List[dict]]:
    try:
        text = _git(["show", "%s:%s" % (commit, MANIFEST)], cwd=m)
    except RuntimeError:
        return None
    return parse_manifest(text, log)


def new_commits(m: Path, old: Optional[str], head: str) -> List[str]:
    """Commits of main after `old`, oldest first; only the head when there is no old one or main was rewritten."""
    if not old or old == head:
        return [] if old == head else [head]
    try:
        _git(["merge-base", "--is-ancestor", old, head], cwd=m)
    except RuntimeError:
        return [head]
    return [c for c in _git(["rev-list", "--reverse", "--first-parent", "%s..%s" % (old, head)], cwd=m).split() if c]


# ---------------------------------------------------------------- running a command
class LocalRunner:
    """Runs a command as a process of this machine, with no environment but PATH (tests, and
    ledgers with `kpi.runner: "local"`)."""

    node = None

    def run(self, ledger: Ledger, source: dict, head: str, commit: str, argv: List[str], timeout: float, job: dict) -> Tuple[Optional[int], str, str]:
        m = mirror(ledger, source["project"], source["repo"])
        tmp = Path(tempfile.mkdtemp(prefix="org-kpi-"))
        try:
            for name, sha in (("main", head), ("tree", commit)):
                _git(["clone", "-q", "--shared", "--no-checkout", str(m), str(tmp / name)])
                _git(["checkout", "-q", "--detach", sha], cwd=tmp / name)
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp), "LANG": "C.UTF-8"}
            p = subprocess.Popen(argv + [str(tmp / "tree")], cwd=str(tmp / "main"), env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, start_new_session=True)
            try:
                out, err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)
                p.communicate()
                return None, "", "timed out after %ds" % timeout
            return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class IncusRunner:
    """Runs a command in a container copied from the engineers' template on a node with a free
    slot, with a slot's memory limit, and deletes it after."""

    def __init__(self, ledger: Ledger):
        from .backends import incus
        self.cfg = ledger.config()
        self.settings = incus.IncusBackend._settings(self.cfg)
        self.nodes = incus.node_entries(self.cfg)
        self.node = None

    def free_node(self, ledger: Ledger) -> Optional[str]:
        from . import dispatch
        load = dispatch.node_load(ledger)
        free = sorted((load.get(("incus", n), 0), n) for n, e in self.nodes.items() if load.get(("incus", n), 0) < int(e["slots"]))
        return free[0][1] if free else None

    def run(self, ledger: Ledger, source: dict, head: str, commit: str, argv: List[str], timeout: float, job: dict) -> Tuple[Optional[int], str, str]:
        from .backends import incus
        from .transport import Incus
        node = job.get("node") or self.free_node(ledger)
        if not node:
            raise RuntimeError("no free slot")
        remote = self.nodes[node].get("remote")
        name = "%skpi-%s" % (self.settings["prefix"], uuid.uuid4().hex[:10])
        limit = incus.memory_limit(self.cfg, node=node)
        _job_note(ledger, container=name, node=node, remote=remote)
        Incus.create(self.settings["base"], name, {"limits.memory": limit} if limit else None, remote=remote)
        try:
            script = "\n".join([
                "set -e", "cd /root",
                "git clone -q %s kpi-main" % shlex.quote(repo_url(source["repo"])),
                "git -C kpi-main checkout -q --detach %s" % shlex.quote(head),
                "git clone -q --shared --no-checkout kpi-main kpi-tree",
                "git -C kpi-tree checkout -q --detach %s" % shlex.quote(commit),
                "cd kpi-main", "set +e",
                "timeout -k 10 %d %s /root/kpi-tree" % (int(timeout), " ".join(shlex.quote(a) for a in argv)),
                "rc=$?; [ $rc -eq 124 ] && echo 'org-kpi: timed out' >&2; exit $rc"])
            p = Incus(name, remote).run(script, timeout=timeout + 600, check=False)
            rc = p.returncode
            err = (p.stderr or b"").decode("utf-8", "replace")
            return (None if rc == 124 else rc), (p.stdout or b"").decode("utf-8", "replace"), err
        finally:
            with contextlib.suppress(Exception):
                Incus.delete(name, remote)


def runner_for(ledger: Ledger):
    if ((ledger.config().get("kpi") or {}).get("runner") or "incus") == "local":
        return LocalRunner()
    return IncusRunner(ledger)


# ---------------------------------------------------------------- the job file (what a worker measures now)
def _job_note(ledger: Ledger, **kw) -> None:
    job = read_json(_path(ledger, "job.json"), {}) or {}
    job.update(kw)
    write_json(_path(ledger, "job.json"), job)


def _alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child of this process is not alive
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def current_job(ledger: Ledger) -> Optional[dict]:
    job = read_json(_path(ledger, "job.json"), {}) or {}
    return job if job.get("commit") and _alive(job.get("pid")) else None


def busy(ledger: Ledger) -> Dict[Tuple[str, str], int]:
    """Slots taken by a measurement now, by (machine kind, node), for dispatch.node_load."""
    job = current_job(ledger)
    return {("incus", job["node"]): 1} if job and job.get("node") else {}


def queued(ledger: Ledger) -> bool:
    return any(ledger.run(r).get("state") == "queued" for r in ledger.run_ids())


# ---------------------------------------------------------------- planning
def _src_key(project: str, repo: str) -> str:
    return "%s %s" % (project, repo)


def sources(ledger: Ledger) -> List[dict]:
    out = []
    for project, entry in sorted((ledger.projects() or {}).items()):
        for repo in (entry or {}).get("repos") or []:
            if isinstance(repo, str) and repo:
                out.append({"project": project, "repo": repo, "key": _src_key(project, repo)})
    return out


def measured(rows: Dict[str, dict], project: str, kpi: str, commit: str) -> bool:
    return any(r["project"] == project and r["kpi"] == kpi and r["commit"] == commit for r in rows.values())


def refresh(ledger: Ledger, source: dict, log, t: Optional[float] = None, force: bool = False) -> bool:
    """Fetch a repository's main when due, keep its newest manifest and queue each new commit for the
    KPIs it touched. False when not due."""
    t = time.time() if t is None else t
    key = source["key"]
    seen = load_state(ledger)["repos"].get(key) or {}
    if not force and t - (seen.get("checked_at") or 0) < FETCH_S:
        return False
    m = mirror(ledger, source["project"], source["repo"])
    try:
        head = fetch(ledger, source["project"], source["repo"])
        kpis = manifest_at(m, head, log)
        found = []
        if kpis:
            rows = points(ledger)
            for c in new_commits(m, seen.get("head"), head):
                changed = changed_paths(m, c)
                at = commit_time(m, c)
                for k in kpis:
                    if touched(k, changed) and not measured(rows, source["project"], k["id"], c):
                        found.append({"source": key, "commit": c, "kpi": k["id"], "at": at})
    except Exception as e:
        msg = "%s: %s" % (source["repo"], _clip(e))
        _update(ledger, "state.json", lambda st: st["repos"].setdefault(key, {}).update(checked_at=t, error={"at": t, "msg": msg}))
        log("kpi: fetch %s" % msg)
        return True

    def keep(st):
        rec = st["repos"].setdefault(key, {})
        rec.update(checked_at=t, head=head, project=source["project"], repo=source["repo"])
        have = {(p["source"], p["commit"], p["kpi"]) for p in st["pending"]}
        st["pending"].extend(p for p in found if (p["source"], p["commit"], p["kpi"]) not in have)
    _update(ledger, "state.json", keep)
    if kpis is not None:
        _update(ledger, "manifests.json", lambda ms: ms.__setitem__(key, {"project": source["project"], "repo": source["repo"],
                                                                         "commit": head, "kpis": kpis}))
    if found:
        log("kpi: %s: %d measurement(s) to make" % (source["repo"], len(found)))
    return True


def next_job(ledger: Ledger, allow_long: bool, exclude=()) -> Optional[dict]:
    """The next measurement: cheap KPIs oldest commit first; a long KPI only on its newest waiting
    commit (the older ones are dropped), and only when `allow_long`. KPIs of one commit with the same
    command are measured by one run. `exclude` holds (source, commit, kpi) that failed in this pass:
    their second try waits for the next pass."""
    ms = manifests(ledger)
    skipped = []

    def plan(st):
        kpis_of = {key: {k["id"]: k for k in (m.get("kpis") or [])} for key, m in ms.items()}
        live = [p for p in st["pending"] if p["kpi"] in kpis_of.get(p["source"], {})]
        newest: Dict[Tuple[str, str], dict] = {}
        for p in live:
            if is_long(kpis_of[p["source"]][p["kpi"]]):
                k = (p["source"], p["kpi"])
                if k not in newest or p["at"] > newest[k]["at"]:
                    newest[k] = p
        keep = []
        for p in live:
            if is_long(kpis_of[p["source"]][p["kpi"]]) and newest[(p["source"], p["kpi"])] is not p:
                skipped.append(p)
            else:
                keep.append(p)
        st["pending"] = keep
        st["skipped"] = st.get("skipped", 0) + len(skipped)
        ready = [p for p in keep if (p["source"], p["commit"], p["kpi"]) not in exclude]
        cheap = sorted((p for p in ready if not is_long(kpis_of[p["source"]][p["kpi"]])), key=lambda p: p["at"])
        long_ = sorted((p for p in ready if is_long(kpis_of[p["source"]][p["kpi"]])), key=lambda p: -p["at"])
        first = cheap[0] if cheap else (long_[0] if long_ and allow_long else None)
        if first is None:
            return None
        k0 = kpis_of[first["source"]][first["kpi"]]
        group = [kpis_of[p["source"]][p["kpi"]] for p in ready
                 if p["source"] == first["source"] and p["commit"] == first["commit"]
                 and kpis_of[p["source"]][p["kpi"]]["command"] == k0["command"]]
        return {"source": first["source"], "commit": first["commit"], "at": first["at"], "kpis": group,
                "definition_commit": ms[first["source"]]["commit"], "project": ms[first["source"]]["project"],
                "repo": ms[first["source"]]["repo"], "long": any(is_long(k) for k in group)}
    return _update(ledger, "state.json", plan)


def measure(ledger: Ledger, job: dict, runner, log, t: Optional[float] = None) -> bool:
    """Run one job and keep what it printed; a failure counts a try. True when it was measured."""
    source = {"project": job["project"], "repo": job["repo"], "key": job["source"]}
    ids = [k["id"] for k in job["kpis"]]
    timeout = max(k["timeout_s"] for k in job["kpis"])
    _job_note(ledger, pid=os.getpid(), commit=job["commit"], source=job["source"], kpis=ids, long=job["long"],
              started_at=time.time(), node=getattr(runner, "node", None), container=None)
    error = None
    try:
        rc, out, err = runner.run(ledger, source, job["definition_commit"], job["commit"], list(job["kpis"][0]["command"]), timeout, {})
        if rc is None:
            error = "timed out after %ds" % timeout
        elif rc != 0:
            error = "exit %d: %s" % (rc, _clip(err.strip().splitlines()[-1] if err.strip() else "(no stderr)", 300))
    except Exception as e:
        error = "%s: %s" % (type(e).__name__, _clip(e))
    finally:
        with contextlib.suppress(OSError):
            _path(ledger, "job.json").unlink()
    t = time.time() if t is None else t
    where = "%s %s %s" % (job["repo"], job["commit"][:12], ",".join(ids))
    if error:
        def failed(st):
            given = []
            for kid in ids:
                tk = "%s %s %s" % (job["source"], job["commit"], kid)
                st["tries"][tk] = st["tries"].get(tk, 0) + 1
                if st["tries"][tk] >= TRIES:
                    given.append(kid)
            st["pending"] = [p for p in st["pending"]
                             if not (p["source"] == job["source"] and p["commit"] == job["commit"] and p["kpi"] in given)]
            st["repos"].setdefault(job["source"], {})["error"] = {"at": t, "msg": "%s: %s" % (where, error)}
            return given
        given = _update(ledger, "state.json", failed)
        log("kpi: %s failed: %s%s" % (where, error, "; given up after %d tries" % TRIES if given else "; tried again later"))
        return False
    found = parse_lines(out, job["kpis"], lambda m: log("%s (%s)" % (m, where)))
    by_id = {k["id"]: k for k in job["kpis"]}

    def keep(data):
        rows = data.setdefault("rows", {})
        for key in [k for k, r in rows.items() if r["project"] == job["project"] and r["commit"] == job["commit"] and r["kpi"] in by_id]:
            del rows[key]
        for v in found:
            rows["\x1f".join((job["project"], v["kpi"], v["series"], job["commit"]))] = {
                "program": by_id[v["kpi"]]["program"], "kpi": v["kpi"], "series": v["series"], "at": job["at"], "value": v["value"],
                "run": None, "note": v["note"], "project": job["project"], "commit": job["commit"],
                "definition_commit": job["definition_commit"], "measured_at": t}
    _update(ledger, "points.json", keep)

    def done(st):
        st["pending"] = [p for p in st["pending"] if not (p["source"] == job["source"] and p["commit"] == job["commit"] and p["kpi"] in by_id)]
        for kid in ids:
            st["tries"].pop("%s %s %s" % (job["source"], job["commit"], kid), None)
        st["repos"].setdefault(job["source"], {})["ok_at"] = t
    _update(ledger, "state.json", done)
    log("kpi: %s measured: %d value(s)" % (where, len(found)))
    return True


# ---------------------------------------------------------------- the worker and the pump's step
def work(ledger: Ledger, log, runner=None, limit_s: float = WORK_LIMIT_S) -> int:
    """Fetch what is due and measure until nothing can start (or `limit_s` passed). The number measured."""
    with _locked(ledger, ".work.lock", wait=False) as got:
        if not got:
            return 0
        runner = runner or runner_for(ledger)
        start, n, failed = time.time(), 0, set()
        for source in sources(ledger):
            refresh(ledger, source, log)
        while time.time() - start < limit_s:
            if hasattr(runner, "free_node"):
                runner.node = runner.free_node(ledger)
                if not runner.node:
                    break
            job = next_job(ledger, allow_long=not queued(ledger), exclude=failed)
            if job is None:
                break
            if measure(ledger, job, runner, log):
                n += 1
            else:
                failed.update((job["source"], job["commit"], k["id"]) for k in job["kpis"])
        return n


def _due(ledger: Ledger, t: float) -> bool:
    st = load_state(ledger)
    if any(t - ((st["repos"].get(s["key"]) or {}).get("checked_at") or 0) >= FETCH_S for s in sources(ledger)):
        return True
    return bool(st["pending"])


def spawn_worker(ledger: Ledger) -> None:
    home(ledger).mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "USER", "LOGNAME")}
    with open(_path(ledger, "work.log"), "ab") as out:
        subprocess.Popen([sys.executable, "-m", "org", "--home", str(ledger.root), "kpi", "work"], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, env=env, start_new_session=True,
                         cwd=str(Path(__file__).resolve().parent.parent))


def _stop_long(ledger: Ledger, job: dict, log) -> None:
    """A run was queued while a long KPI was measured: stop it so the run gets its slot."""
    with contextlib.suppress(OSError):
        os.killpg(job["pid"], signal.SIGTERM)
    if job.get("container"):
        from .transport import Incus
        with contextlib.suppress(Exception):
            Incus.delete(job["container"], job.get("remote"))
    log("kpi: stopped the long measurement of %s %s: a run is queued (it is measured again later)" % (job.get("source"), str(job.get("commit"))[:12]))


def step(ledger: Ledger, log, spawn=None, t: Optional[float] = None) -> None:
    """The pump's step: never raises, never waits on a measurement."""
    from . import store
    try:
        if not store.on(ledger):
            return
        t = time.time() if t is None else t
        platform_due(ledger, t)
        job = current_job(ledger)
        if job:
            if job.get("long") and queued(ledger):
                _stop_long(ledger, job, log)
            return
        if not _locked_by_other(ledger) and _due(ledger, t):
            (spawn or spawn_worker)(ledger)
    except Exception as e:
        log("kpi: %s: %s" % (type(e).__name__, _clip(e)))


def _locked_by_other(ledger: Ledger) -> bool:
    with _locked(ledger, ".work.lock", wait=False) as got:
        return not got


# ---------------------------------------------------------------- backfill
def backfill(ledger: Ledger, project: str, log, since: Optional[str] = None, kpi: Optional[str] = None,
             limit_s: float = 3600, runner=None, out=print) -> int:
    """Measure the past commits of main that touched each KPI's paths and have no value, oldest
    first, until done or the time limit. The number measured."""
    srcs = [s for s in sources(ledger) if s["project"] == project]
    if not srcs:
        raise ValueError("no project %r with repositories in projects.json" % project)
    runner = runner or runner_for(ledger)
    out("kpi backfill %s: stops after %d s" % (project, limit_s))
    start, n = time.time(), 0
    with _locked(ledger, ".work.lock", wait=False) as got:
        if not got:
            raise ValueError("a KPI worker is running; try again when it ends")
        for s in srcs:
            refresh(ledger, s, log, force=True)
            man = manifests(ledger).get(s["key"])
            if not man:
                out("%s: no %s on main" % (s["repo"], MANIFEST))
                continue
            m = mirror(ledger, project, s["repo"])
            kpis = [k for k in man["kpis"] if kpi is None or k["id"] == kpi]
            span = "%s..refs/heads/main" % since if since else "refs/heads/main"
            commits = [c for c in _git(["rev-list", "--reverse", "--first-parent", span], cwd=m).split() if c]
            rows = points(ledger)
            todo = []
            for c in commits:
                changed = changed_paths(m, c)
                ks = [k for k in kpis if touched(k, changed) and not measured(rows, project, k["id"], c)]
                if ks:
                    todo.append((c, ks))
            out("%s: %d commit(s) to measure" % (s["repo"], len(todo)))
            for i, (c, ks) in enumerate(todo):
                if time.time() - start >= limit_s:
                    out("time limit reached: %d commit(s) of %s left" % (len(todo) - i, s["repo"]))
                    return n
                at = commit_time(m, c)
                groups: Dict[str, List[dict]] = {}
                for k in ks:
                    groups.setdefault(json.dumps(k["command"]), []).append(k)
                for group in groups.values():
                    if hasattr(runner, "free_node"):
                        runner.node = runner.free_node(ledger)
                        if not runner.node:
                            out("no free slot: stopping with %d commit(s) of %s left" % (len(todo) - i, s["repo"]))
                            return n
                    job = {"source": s["key"], "commit": c, "at": at, "kpis": group, "definition_commit": man["commit"],
                           "project": project, "repo": s["repo"], "long": any(is_long(k) for k in group)}
                    ok = measure(ledger, job, runner, log)
                    n += ok
                    out("%s %s %s" % (c[:12], ",".join(k["id"] for k in group), "measured" if ok else "failed"))
    return n


# ---------------------------------------------------------------- the platform's figures
def _spans(ledger: Ledger, t: float) -> List[dict]:
    from .runner import TERMINAL_STATES
    out = []
    for run_id in ledger.run_ids():
        rec = ledger.run(run_id)
        began = rec.get("dispatched_at")
        if not isinstance(began, (int, float)):
            continue
        st = read_json(ledger.mirror_dir(run_id) / "status.json") or {}
        st = st if isinstance(st, dict) else {}
        skew = rec.get("clock_skew_s") or 0.0
        ended = rec.get("finished_at") or ((st.get("finished_at") + skew) if isinstance(st.get("finished_at"), (int, float)) else None)
        state = st.get("state") or rec.get("state")
        terminal = state in TERMINAL_STATES or rec.get("state") in TERMINAL_STATES or rec.get("final")
        if terminal and not isinstance(ended, (int, float)):
            ended = rec.get("machine_removed_at") or rec.get("last_sync_at") or began
        cost = (st.get("cost") or {}).get("usd") if isinstance(st.get("cost"), dict) else None
        out.append({"began": float(began), "until": float(ended) if terminal else t, "ended": float(ended) if terminal else None,
                    "done": state == "done", "usd": float(cost) if isinstance(cost, (int, float)) else 0.0})
    return out


def platform_points(ledger: Ledger, t: Optional[float] = None, days: int = PLATFORM_DAYS) -> List[dict]:
    """The platform's figures for each whole UTC day (up to `days` back) since the first run began."""
    t = time.time() if t is None else t
    spans = _spans(ledger, t)
    if not spans:
        return []
    today = int(t // 86400) * 86400
    first = max(int(min(s["began"] for s in spans) // 86400) * 86400, today - days * 86400)
    out = []
    for d0 in range(first, today, 86400):
        d1 = d0 + 86400
        day = time.strftime("%Y-%m-%d", time.gmtime(d0))
        hours = sum(max(0.0, min(s["until"], d1) - max(s["began"], d0)) for s in spans) / 3600.0
        at, most = float(d0), 0.0
        for a, b in sorted((s["began"], s["until"]) for s in spans):
            if b <= at:
                continue
            if a >= d1:
                break
            most = max(most, a - at)
            at = max(at, b)
        most = max(most, d1 - at) / 3600.0
        ended = [s for s in spans if s["ended"] is not None and d0 <= s["ended"] < d1]
        done = sum(1 for s in ended if s["done"])

        def row(kid, value, note=None):
            return {"program": PLATFORM, "kpi": kid, "series": "", "at": float(d0), "value": value, "run": None, "note": note,
                    "project": PLATFORM_PROJECT, "commit": day, "definition_commit": None, "measured_at": None}
        out.append(row("slot_hours_per_day", round(hours, 3)))
        out.append(row("idle_gap_per_day", round(most, 3)))
        if done:
            out.append(row("usd_per_done_run_per_day", round(sum(s["usd"] for s in ended) / done, 4),
                           "%d run(s) ended, %d done" % (len(ended), done)))
    return out


def platform_due(ledger: Ledger, t: float) -> None:
    old = read_json(_path(ledger, "platform.json"), {}) or {}
    if t - (old.get("at") or 0) < PLATFORM_EVERY_S:
        return
    found = platform_points(ledger, t)
    home(ledger).mkdir(parents=True, exist_ok=True)
    write_json(_path(ledger, "platform.json"), {"at": t, "points": found})


# ---------------------------------------------------------------- rows for the store
def store_rows(ledger: Ledger) -> Dict[str, List[dict]]:
    """org_kpis and org_kpi_points as the files have them; nothing here depends on the time."""
    out = {"org_kpis": [], "org_kpi_points": []}
    if not home(ledger).is_dir():
        return out
    defs: Dict[Tuple[str, str], dict] = {}
    for key, m in sorted(manifests(ledger).items()):
        for k in m.get("kpis") or []:
            defs[(k["program"], k["id"])] = {
                "program": k["program"], "kpi": k["id"], "ord": k["ord"], "tier": k.get("tier"), "name": k["name"], "unit": k.get("unit"),
                "better": k.get("better"), "description": k.get("description"), "series": k["series"], "computed": None,
                "project": m["project"], "definition_commit": m["commit"]}
    plat = read_json(_path(ledger, "platform.json"), {}) or {}
    if "points" in plat:
        for n, k in enumerate(PLATFORM_KPIS):
            defs[(PLATFORM, k["id"])] = {"program": PLATFORM, "kpi": k["id"], "ord": n, "tier": k["tier"], "name": k["name"],
                                        "unit": k["unit"], "better": k["better"], "description": k["description"],
                                        "series": [{"id": "", "name": k["name"]}], "computed": "per_day",
                                        "project": PLATFORM_PROJECT, "definition_commit": None}
    out["org_kpis"] = [defs[k] for k in sorted(defs)]
    out["org_kpi_points"] = [r for _, r in sorted(points(ledger).items())] + list(plat.get("points") or [])
    return out


# ---------------------------------------------------------------- ls and doctor
def ls_lines(ledger: Ledger, t: Optional[float] = None) -> List[str]:
    t = time.time() if t is None else t
    rows = store_rows(ledger)
    if not rows["org_kpis"]:
        return ["no KPIs yet (a project's main needs %s, and the store must be on)" % MANIFEST]
    latest: Dict[Tuple[str, str, str], dict] = {}
    for p in rows["org_kpi_points"]:
        k = (p["program"], p["kpi"], p["series"])
        if k not in latest or p["at"] > latest[k]["at"]:
            latest[k] = p
    out = ["%-10s %-28s %-10s %12s  %-10s %s" % ("PROGRAM", "KPI", "SERIES", "VALUE", "COMMIT", "AGE")]
    for k in rows["org_kpis"]:
        for s in k["series"]:
            p = latest.get((k["program"], k["kpi"], s["id"]))
            if p is None:
                out.append("%-10s %-28s %-10s %12s  %-10s %s" % (k["program"], k["kpi"], s["id"] or "-", "-", "-", "never measured"))
                continue
            commit = p["commit"][:10] if SHA_RE.match(p["commit"] or "") else p["commit"]
            age = max(0.0, t - p["at"])
            out.append("%-10s %-28s %-10s %12s  %-10s %s" % (k["program"], k["kpi"], s["id"] or "-", "%.4g%s" % (p["value"], k.get("unit") or ""),
                                                             commit, "%.1f d" % (age / 86400) if age >= 86400 else "%.1f h" % (age / 3600)))
    return out


def health(ledger: Ledger) -> List[dict]:
    """Per repository: the step's last success and last failure (for `org doctor`)."""
    st = load_state(ledger)
    out = []
    for key, rec in sorted(st["repos"].items()):
        out.append({"source": key, "ok_at": rec.get("ok_at"), "checked_at": rec.get("checked_at"), "error": rec.get("error"),
                    "pending": sum(1 for p in st["pending"] if p["source"] == key)})
    return out
