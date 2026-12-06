"""KPIs: values measured by code from what is on a project's `main`, kept for the store.

A project's repository says what it measures in `kpi/kpis.json` (`{"kpis": [...]}`, each with
`program`, `id`, `name`, `unit`, `better`, `tier`, `description`, `series`, `command`, `paths`,
`timeout_s`). To measure commit C, C is checked out into TREE and `command + [TREE]` runs with
its working directory at a checkout of the newest `main`; it prints JSON lines
`{"kpi", "series", "value"[, "note"]}` and exits 0 unless it failed.

The pump step (`measure_due`, guarded at the end of `dispatch.pump`) does, when the store is on:

  - fetch each project repository's `main` into a bare mirror under `<ledger>/kpi/repos`, at most
    every `kpi.fetch_every_s` (300 s). The host only reads git; no command of a repository runs
    on it.
  - for each new first-parent commit, the KPIs whose `paths` its diff touches (a change to the
    manifest counts for every KPI) go to the repository's pending list. A KPI whose `timeout_s`
    is over `kpi.cheap_s` (600 s) is long: a newer commit touching it takes it off every older
    pending commit, so only the newest unmeasured commit is measured.
  - one job at a time: a container copied from the engineers' template (Incus), on a node with a
    free engineer slot; the job holds that slot (`dispatch.node_load` counts it) and gets the
    engineers' memory limit. No token is pushed into it. A long job starts only while no run is
    queued, and is stopped (and measured again later, not counted as a try) when a run is queued
    and no slot is free, so a queued run waits at most one cheap measurement.
  - the job runs detached (`python3 -m org.kpi run <ledger> <job>`); a later pass collects its
    result. A failed or timed-out command is logged and tried once more; then the commit is
    given up for that KPI.
  - platform's own KPIs, from the runs in the ledger, per ended UTC day, at most hourly.

Everything is kept in ledger files (`kpi/state.json`, `kpi/points.json`, `kpi/defs.json`), and
`store.rows` reads them, so a sync with nothing new sends nothing.
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .ledger import Ledger
from .util import now, read_json, write_json

MANIFEST = "kpi/kpis.json"
FETCH_EVERY_S = 300
CHEAP_S = 600
BACKFILL_LIMIT_S = 3600
PLATFORM_EVERY_S = 3600
TRIES = 2  # a failed command is tried once more per commit, then given up
DAY = 86400


# ---------------------------------------------------------------- files


def home(ledger: Ledger) -> Path:
    return ledger.root / "kpi"


def state_path(ledger: Ledger) -> Path:
    return home(ledger) / "state.json"


def points_path(ledger: Ledger) -> Path:
    return home(ledger) / "points.json"


def defs_path(ledger: Ledger) -> Path:
    return home(ledger) / "defs.json"


def settings(ledger: Ledger) -> dict:
    k = ledger.config().get("kpi") or {}
    return {"off": bool(k.get("off")), "fetch_every_s": float(k.get("fetch_every_s", FETCH_EVERY_S)),
            "cheap_s": float(k.get("cheap_s", CHEAP_S)), "inline": bool(k.get("inline")),
            "backfill_limit_s": float(k.get("backfill_limit_s", BACKFILL_LIMIT_S))}


def load_state(ledger: Ledger) -> dict:
    st = read_json(state_path(ledger), {}) or {}
    st.setdefault("repos", {})
    st.setdefault("jobs", {})
    return st


def save_state(ledger: Ledger, st: dict) -> None:
    home(ledger).mkdir(parents=True, exist_ok=True)
    write_json(state_path(ledger), st)


def point_key(p: dict) -> str:
    return "|".join(str(p.get(k) or "") for k in ("program", "project", "kpi", "series", "commit", "at"))


def put_points(ledger: Ledger, points: List[dict], replace: Optional[Tuple[str, str, List[str]]] = None) -> None:
    """Add points; `replace` = (project, commit, kpis) first drops what that commit had for those KPIs,
    so measuring a commit again leaves one set of rows."""
    kept = read_json(points_path(ledger), {}) or {}
    if replace:
        project, commit, kpis = replace
        kept = {k: p for k, p in kept.items() if not (p.get("project") == project and p.get("commit") == commit and p.get("kpi") in kpis)}
    for p in points:
        kept[point_key(p)] = p
    home(ledger).mkdir(parents=True, exist_ok=True)
    write_json(points_path(ledger), kept)


# ---------------------------------------------------------------- store rows


def def_rows(ledger: Ledger) -> List[dict]:
    return [dict(d) for _, d in sorted((read_json(defs_path(ledger), {}) or {}).items())]


def point_rows(ledger: Ledger) -> List[dict]:
    return [dict(p) for _, p in sorted((read_json(points_path(ledger), {}) or {}).items())]


# ---------------------------------------------------------------- the manifest and the line format


def kpi_list(manifest) -> List[dict]:
    """The usable KPIs of a manifest: each with an id, a command (argv) and paths."""
    out = []
    for k in (manifest or {}).get("kpis") or [] if isinstance(manifest, dict) else []:
        if not isinstance(k, dict) or not isinstance(k.get("id"), str) or not k.get("id"):
            continue
        argv = k.get("command")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            continue
        k = dict(k)
        k["paths"] = [p for p in (k.get("paths") or []) if isinstance(p, str)]
        k["series"] = [s for s in (k.get("series") or []) if isinstance(s, dict) and isinstance(s.get("id"), str)] or [{"id": "", "name": k.get("name") or k["id"]}]
        try:
            k["timeout_s"] = float(k.get("timeout_s") or CHEAP_S)
        except (TypeError, ValueError):
            k["timeout_s"] = float(CHEAP_S)
        out.append(k)
    return out


def touches(path: str, pattern: str) -> bool:
    pattern = pattern.strip()
    if not pattern:
        return False
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatch(path, pattern)
    pattern = pattern.rstrip("/")
    return path == pattern or path.startswith(pattern + "/") or pattern == "."


def touched(kpis: List[dict], files: List[str]) -> List[str]:
    """The ids of the KPIs a change to `files` can move: every KPI when the manifest changed."""
    if MANIFEST in files:
        return [k["id"] for k in kpis]
    return [k["id"] for k in kpis if any(touches(f, p) for f in files for p in k["paths"])]


def parse_lines(text: str, allowed: Dict[str, List[str]]) -> Tuple[List[dict], List[str]]:
    """(points, refusals) of a command's stdout. `allowed` maps a KPI id to its series ids. A line
    that is not one JSON object with a known kpi and series and a finite number as value is refused."""
    points, bad = [], []
    for n, line in enumerate((text or "").splitlines(), 1):
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except ValueError:
            bad.append("line %d is not JSON: %.80s" % (n, line))
            continue
        if not isinstance(o, dict):
            bad.append("line %d is not an object" % n)
            continue
        kpi, series, value, note = o.get("kpi"), o.get("series", ""), o.get("value"), o.get("note")
        if series is None:
            series = ""
        if not isinstance(kpi, str) or kpi not in allowed:
            bad.append("line %d: unknown kpi %r" % (n, kpi))
        elif not isinstance(series, str) or series not in allowed[kpi]:
            bad.append("line %d: kpi %s has no series %r" % (n, kpi, series))
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            bad.append("line %d: value %r is not a number" % (n, value))
        elif note is not None and not isinstance(note, str):
            bad.append("line %d: note is not a string" % n)
        else:
            points.append({"kpi": kpi, "series": series, "value": float(value), "note": (note or None) and note[:500]})
    return points, bad


# ---------------------------------------------------------------- git on the host (read only)


def _git(args: List[str], cwd: Optional[Path] = None, timeout: float = 120) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(["git"] + args, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout, env=env)
    if p.returncode != 0:
        raise RuntimeError("git %s: %s" % (args[0], (p.stderr or "").strip()[-300:]))
    return p.stdout


def clone_url(repo: str) -> Optional[str]:
    if os.path.isdir(repo):  # a local repository (tests, or a checkout the manager names)
        return os.path.abspath(repo)
    from .cli import repo_url

    got = repo_url(repo)
    return got[0] if got else None


def mirror(ledger: Ledger, project: str, repo: str) -> Path:
    return home(ledger) / "repos" / re.sub(r"[^A-Za-z0-9._-]+", "_", "%s__%s" % (project, repo.strip("/")))


def fetch(ledger: Ledger, project: str, repo: str) -> Tuple[Path, str]:
    """(mirror, sha of main) after fetching main."""
    url = clone_url(repo)
    if not url:
        raise RuntimeError("%s is not a repository name or URL" % repo)
    m = mirror(ledger, project, repo)
    if not (m / "HEAD").exists():
        m.parent.mkdir(parents=True, exist_ok=True)
        _git(["init", "-q", "--bare", str(m)])
    _git(["fetch", "-q", "--no-tags", url, "+refs/heads/main:refs/heads/main"], cwd=m, timeout=120)
    return m, _git(["rev-parse", "main"], cwd=m).strip()


def manifest_at(m: Path, commit: str) -> Optional[dict]:
    try:
        return json.loads(_git(["show", "%s:%s" % (commit, MANIFEST)], cwd=m))
    except (RuntimeError, ValueError):
        return None


def changed_files(m: Path, commit: str) -> List[str]:
    try:
        out = _git(["diff", "--name-only", commit + "~1", commit], cwd=m)
    except RuntimeError:  # the first commit: everything in it is new
        out = _git(["ls-tree", "-r", "--name-only", commit], cwd=m)
    return [f for f in out.splitlines() if f]


def commits_after(m: Path, seen: Optional[str], head: str) -> List[str]:
    """First-parent commits of main after `seen`, oldest first; only the head when nothing was seen."""
    if not seen:
        return [head]
    try:
        return _git(["rev-list", "--reverse", "--first-parent", "%s..%s" % (seen, head)], cwd=m).split()
    except RuntimeError:
        return [head]


def commit_time(m: Path, commit: str) -> float:
    return float(_git(["show", "-s", "--format=%ct", commit], cwd=m).strip())


# ---------------------------------------------------------------- definitions


def update_defs(ledger: Ledger, project: str, head: str, kpis: List[dict]) -> None:
    defs = read_json(defs_path(ledger), {}) or {}
    for i, k in enumerate(kpis):
        program = k.get("program") or project
        defs["%s|%s" % (program, k["id"])] = {
            "program": program, "kpi": k["id"], "ord": i, "tier": k.get("tier"), "name": k.get("name") or k["id"],
            "unit": k.get("unit"), "better": k.get("better"), "description": k.get("description"),
            "series": k["series"], "computed": None, "project": project, "definition_commit": head}
    home(ledger).mkdir(parents=True, exist_ok=True)
    write_json(defs_path(ledger), defs)


# ---------------------------------------------------------------- slots


def load(ledger: Ledger) -> Dict[Tuple[str, str], int]:
    """Slots held by KPI jobs, by (machine kind, node): added to `dispatch.node_load`."""
    out: Dict[Tuple[str, str], int] = {}
    for job in (read_json(state_path(ledger), {}) or {}).get("jobs", {}).values():
        if job.get("node"):
            key = (job.get("kind") or "incus", job["node"])
            out[key] = out.get(key, 0) + 1
    return out


def queued_runs(ledger: Ledger) -> int:
    return sum(1 for r in ledger.run_ids() if ledger.run(r).get("state") == "queued")


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------- one job


def new_job(ledger: Ledger, cfg: dict, project: str, entry: dict, commit: str, ids: List[str], kpis: List[dict], cheap_s: float) -> Optional[dict]:
    """A job holding a slot, or None when no slot is free. Raises when containers cannot be made."""
    from . import backends, dispatch

    by_id = {k["id"]: k for k in kpis}
    commands: List[dict] = []
    for i in ids:
        k = by_id[i]
        same = next((c for c in commands if c["argv"] == k["command"]), None)
        if same is None:
            same = {"argv": k["command"], "timeout_s": 0, "kpis": {}}
            commands.append(same)
        same["timeout_s"] = max(same["timeout_s"], k["timeout_s"])
    for c in commands:  # every KPI sharing a command may be printed by it
        c["kpis"] = {k["id"]: [s["id"] for s in k["series"]] for k in kpis if k["command"] == c["argv"]}
    job_id = "kpi-%s-%s" % (commit[:10], format(int(now() * 1000) % 10 ** 8, "x"))
    backend = backends.get(cfg, "incus")
    machine = backend.choose(cfg, "incus", job_id)
    machine["push_token"] = False
    node = dispatch.place(ledger, machine)
    if node is None:
        return None
    if node:
        backend.assign(cfg, machine, node)
    return {"id": job_id, "project": project, "repo": entry["repo"], "url": clone_url(entry["repo"]), "commit": commit,
            "head": entry["head"], "kpis": ids, "commands": commands, "machine": machine, "kind": "incus",
            "node": machine.get("node"), "long": max(c["timeout_s"] for c in commands) > cheap_s, "started_at": now()}


def measure_script(job: dict) -> str:
    q = shlex.quote
    return ("set -e; cd \"$HOME\"; rm -rf kpi-main kpi-tree; git clone -q %s kpi-main; git -C kpi-main checkout -q %s; "
            "git clone -q kpi-main kpi-tree; git -C kpi-tree checkout -q %s" % (q(job["url"]), q(job["head"]), q(job["commit"])))


def run_job(ledger: Ledger, job: dict) -> dict:
    """Measure in a fresh container and write the result file; the container is deleted after."""
    from . import backends
    from .transport import TransportError

    cfg = ledger.config()
    backend = backends.get(cfg, "incus")
    machine = dict(job["machine"])
    result = {"ok": False, "points": [], "refused": [], "error": None, "timed_out": False}
    try:
        t = backend.provision(machine, job["id"], cfg)
        t.run(measure_script(job), timeout=900)
        for c in job["commands"]:
            limit = int(c["timeout_s"])
            script = "cd \"$HOME/kpi-main\" && timeout -k 30 %d %s \"$HOME/kpi-tree\"" % (limit, " ".join(shlex.quote(a) for a in c["argv"]))
            p = t.run(script, timeout=limit + 120, check=False)
            out = (p.stdout or b"").decode("utf-8", "replace")
            if p.returncode == 124:
                result.update(error="%s timed out after %d s" % (c["argv"][0], limit), timed_out=True)
                break
            if p.returncode != 0:
                tail = (p.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                result["error"] = "%s exited %d: %s" % (c["argv"][0], p.returncode, tail or "(no stderr)")
                break
            pts, bad = parse_lines(out, c["kpis"])
            result["points"] += pts
            result["refused"] += bad
        else:
            result["ok"] = True
    except (TransportError, Exception) as e:  # noqa: B014 - anything is a failed measurement
        result["error"] = str(e)[:500]
    finally:
        try:
            backend.remove(machine, cfg)
        except Exception:
            pass
    rp = home(ledger) / "results" / (job["id"] + ".json")
    rp.parent.mkdir(parents=True, exist_ok=True)
    write_json(rp, result)
    return result


def record(ledger: Ledger, st: dict, job: dict, result: dict, log) -> None:
    """Apply a job's result: its points, its tries, the repository's last success or failure."""
    entry = st["repos"].get("%s %s" % (job["project"], job["repo"])) or {}
    for r in result.get("refused") or []:
        log("kpi %s %s: refused %s" % (job["project"], job["commit"][:10], r))
    if result.get("preempted"):
        log("kpi %s %s: stopped to free a slot for a queued run; measured again later" % (job["project"], job["commit"][:10]))
        return
    pending = entry.setdefault("pending", [])
    if result.get("ok"):
        m = mirror(ledger, job["project"], job["repo"])
        try:
            at = commit_time(m, job["commit"])
        except Exception:
            at = job["started_at"]
        programs = job.get("programs") or {}
        pts = [dict(p, program=programs.get(p["kpi"]) or job["project"], project=job["project"], commit=job["commit"], at=at,
                    run=None, definition_commit=job["head"], measured_at=round(now())) for p in result["points"]
               if p["kpi"] in job["kpis"]]  # a shared command also prints KPIs this commit did not touch
        put_points(ledger, pts, replace=(job["project"], job["commit"], job["kpis"]))
        done = set(job["kpis"])
        entry["last_ok"] = {"at": now(), "commit": job["commit"], "points": len(pts)}
        log("kpi %s %s: %d value(s) for %s" % (job["project"], job["commit"][:10], len(pts), ", ".join(job["kpis"])))
    else:
        tries = entry.setdefault("tries", {})
        done = set()
        for k in job["kpis"]:
            key = "%s %s" % (job["commit"], k)
            tries[key] = tries.get(key, 0) + 1
            if tries[key] >= TRIES:
                done.add(k)
        entry["last_error"] = {"at": now(), "commit": job["commit"], "error": result.get("error")}
        log("kpi %s %s: failed (%s)%s" % (job["project"], job["commit"][:10], result.get("error"),
                                          "; given up" if done else "; tried once more later"))
    for p in pending:
        if p["commit"] == job["commit"]:
            p["kpis"] = [k for k in p["kpis"] if k not in done]
    entry["pending"] = [p for p in pending if p["kpis"]]


def start(ledger: Ledger, st: dict, job: dict, inline: bool, log) -> None:
    st["jobs"][job["id"]] = job
    save_state(ledger, st)
    if inline:
        result = run_job(ledger, job)
        st["jobs"].pop(job["id"], None)
        record(ledger, st, job, result, log)
        return
    rp = home(ledger) / "results"
    rp.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "ORG_HOME")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    with open(rp / (job["id"] + ".log"), "ab") as f:
        p = subprocess.Popen([sys.executable, "-m", "org.kpi", "run", str(ledger.root), job["id"]], stdout=f, stderr=f,
                             stdin=subprocess.DEVNULL, start_new_session=True, env=env)
    job["pid"] = p.pid
    log("kpi %s %s: measuring %s on %s" % (job["project"], job["commit"][:10], ", ".join(job["kpis"]), job.get("node") or "incus"))


def collect(ledger: Ledger, st: dict, cfg: dict, log) -> None:
    """Record the jobs that ended; stop a long one when a run waits for its slot."""
    from . import backends, dispatch

    for job_id, job in list(st["jobs"].items()):
        rp = home(ledger) / "results" / (job_id + ".json")
        result = read_json(rp, None) if rp.exists() else None
        if result is None and job.get("pid") and not _alive(job["pid"]):
            result = {"ok": False, "error": "the job's process ended without a result"}
        if result is None and job.get("long") and job.get("pid") and queued_runs(ledger):
            probe = dict(job["machine"], node=None)
            if dispatch.place(ledger, probe) is None:  # every slot is taken: give this one back
                try:
                    os.killpg(int(job["pid"]), signal.SIGTERM)
                except (OSError, ValueError):
                    pass
                try:
                    backends.get(cfg, "incus").remove(dict(job["machine"]), cfg)
                except Exception as e:
                    log("kpi %s: could not delete %s: %s" % (job["project"], job["machine"].get("name"), e))
                result = {"ok": False, "preempted": True}
        if result is None:
            continue
        st["jobs"].pop(job_id, None)
        record(ledger, st, job, result, log)
        if rp.exists():
            rp.unlink()


# ---------------------------------------------------------------- the pump step


def repos_of(ledger: Ledger) -> List[Tuple[str, str]]:
    return [(name, repo) for name, p in sorted(ledger.projects().items()) for repo in (p.get("repos") or [])]


def scan(ledger: Ledger, st: dict, project: str, repo: str, cheap_s: float, log) -> None:
    """Fetch main and queue the KPIs each new commit touches."""
    key = "%s %s" % (project, repo)
    entry = st["repos"].setdefault(key, {"project": project, "repo": repo, "pending": []})
    entry["fetched_at"] = now()
    m, head = fetch(ledger, project, repo)
    kpis = kpi_list(manifest_at(m, head))
    entry["head"] = head
    if entry.get("seen") == head:
        return
    if kpis:
        update_defs(ledger, project, head, kpis)
    long_ids = {k["id"] for k in kpis if k["timeout_s"] > cheap_s}
    for c in commits_after(m, entry.get("seen"), head):
        ids = [k["id"] for k in kpis] if not entry.get("seen") else touched(kpis, changed_files(m, c))
        if not ids:
            continue
        # The newest unmeasured commit is enough for a long KPI: it leaves every older one.
        for p in entry["pending"]:
            p["kpis"] = [k for k in p["kpis"] if not (k in long_ids and k in ids)]
        entry["pending"] = [p for p in entry["pending"] if p["kpis"]] + [{"commit": c, "kpis": ids}]
    entry["seen"] = head
    entry["kpis"] = kpis


def pick(ledger: Ledger, st: dict, cheap_s: float) -> Optional[Tuple[dict, dict, List[str]]]:
    """The next (entry, pending item, kpi ids): the oldest cheap measurement first; a long one only
    while no run is queued."""
    queued = None
    for want_long in (False, True):
        for entry in st["repos"].values():
            by_id = {k["id"]: k for k in entry.get("kpis") or []}
            for p in entry.get("pending") or []:
                ids = [k for k in p["kpis"] if k in by_id and (by_id[k]["timeout_s"] > cheap_s) == want_long]
                if not ids:
                    continue
                if want_long:
                    queued = queued_runs(ledger) if queued is None else queued
                    if queued:
                        return None
                return entry, p, ids
    return None


def step(ledger: Ledger, log, t: Optional[float] = None) -> None:
    """One pass, whatever the store says (`measure_due` checks it)."""
    t = now() if t is None else t
    s = settings(ledger)
    cfg = ledger.config()
    st = load_state(ledger)
    collect(ledger, st, cfg, log)
    if t - float(st.get("platform_at") or 0) >= PLATFORM_EVERY_S:
        platform(ledger, t)
        st["platform_at"] = t
    for project, repo in repos_of(ledger):
        entry = st["repos"].get("%s %s" % (project, repo)) or {}
        if t - float(entry.get("fetched_at") or 0) < s["fetch_every_s"]:
            continue
        try:
            scan(ledger, st, project, repo, s["cheap_s"], log)
        except Exception as e:
            st["repos"].setdefault("%s %s" % (project, repo), {"project": project, "repo": repo, "pending": []})["last_error"] = {
                "at": t, "commit": None, "error": "fetch: %s" % str(e)[:300]}
            log("kpi %s: fetch of %s failed: %s" % (project, repo, e))
    if not st["jobs"]:
        got = pick(ledger, st, s["cheap_s"])
        if got:
            entry, p, ids = got
            try:
                job = new_job(ledger, cfg, entry["project"], entry, p["commit"], ids, entry["kpis"], s["cheap_s"])
            except Exception as e:
                job = None
                entry["last_error"] = {"at": t, "commit": p["commit"], "error": "no container: %s" % str(e)[:300]}
                log("kpi %s: cannot make a container: %s" % (entry["project"], e))
            if job:
                job["programs"] = {k["id"]: k.get("program") or entry["project"] for k in entry["kpis"]}
                start(ledger, st, job, s["inline"], log)
    save_state(ledger, st)


def measure_due(ledger: Ledger, log) -> None:
    """The guarded pump step: nothing when the store is off or `kpi.off` is set; never raises."""
    from . import store

    try:
        if settings(ledger)["off"] or not store.on(ledger):
            return
        step(ledger, log)
    except Exception as e:
        log("kpi: %s" % e)


# ---------------------------------------------------------------- backfill and ls


def backfill(ledger: Ledger, project: str, since: Optional[str] = None, only: Optional[str] = None,
             limit_s: Optional[float] = None, out=print) -> int:
    s = settings(ledger)
    limit_s = s["backfill_limit_s"] if limit_s is None else limit_s
    repos = [r for p, r in repos_of(ledger) if p == project]
    if not repos:
        out("no project %r with a repository (org project ls)" % project)
        return 2
    out("backfill of %s: stops after %d s of wall time (a time limit, not dollars: commands run on our nodes)" % (project, limit_s))
    t0, cfg, done_n = now(), ledger.config(), 0
    for repo in repos:
        m, head = fetch(ledger, project, repo)
        kpis = [k for k in kpi_list(manifest_at(m, head)) if not only or k["id"] == only]
        if not kpis:
            out("%s: no KPI%s in %s" % (repo, " " + only if only else "", MANIFEST))
            continue
        update_defs(ledger, project, head, kpis)
        have = {(p.get("commit"), p.get("kpi")) for p in point_rows(ledger) if p.get("project") == project}
        rng = "%s..%s" % (since, head) if since else head
        commits = _git(["rev-list", "--reverse", "--first-parent", rng], cwd=m).split()
        entry = {"project": project, "repo": repo, "head": head}
        for c in commits:
            ids = [i for i in touched(kpis, changed_files(m, c)) if (c, i) not in have]
            if not ids:
                continue
            if now() - t0 >= limit_s:
                out("time limit reached; run it again with --since %s to go on" % c[:12])
                return 0
            st = load_state(ledger)
            if st["jobs"]:
                out("a KPI job is running; stopped at %s" % c[:12])
                return 1
            job = new_job(ledger, cfg, project, entry, c, ids, kpis, s["cheap_s"])
            if job is None:
                out("no free slot; stopped at %s" % c[:12])
                return 1
            if job["long"] and queued_runs(ledger):
                out("a run is queued and %s is long; stopped at %s" % (", ".join(ids), c[:12]))
                return 1
            job["programs"] = {k["id"]: k.get("program") or project for k in kpis}
            entry_state = load_state(ledger)
            entry_state["repos"].setdefault("%s %s" % (project, repo), {"project": project, "repo": repo, "pending": []})
            start(ledger, entry_state, job, True, out)
            save_state(ledger, entry_state)
            done_n += 1
    out("measured %d commit(s) in %d s" % (done_n, now() - t0))
    return 0


def ls(ledger: Ledger, out=print, t: Optional[float] = None) -> int:
    from .util import fmt_dur

    t = now() if t is None else t
    pts = point_rows(ledger)
    defs = def_rows(ledger)
    if not defs:
        out("no KPI yet")
        return 0
    for d in defs:
        mine = [p for p in pts if p["program"] == d["program"] and p["kpi"] == d["kpi"]]
        last = max(mine, key=lambda p: (p.get("at") or 0, p.get("measured_at") or 0), default=None)
        if not last:
            out("%-12s %-28s —" % (d["program"], d["kpi"]))
            continue
        where = last["commit"][:10] if last.get("commit") else "day " + time.strftime("%Y-%m-%d", time.gmtime(last["at"]))
        out("%-12s %-28s %12g %-8s %s%s  %s ago" % (d["program"], d["kpi"], last["value"], d.get("unit") or "", where,
                                                  " (" + last["series"] + ")" if last.get("series") else "",
                                                  fmt_dur(t - (last.get("measured_at") or last["at"]))))
    return 0


# ---------------------------------------------------------------- platform's own KPIs

PLATFORM_KPIS = [
    {"id": "slot_hours", "name": "Slot-hours used", "unit": "h", "better": "higher", "tier": "P0",
     "description": "Per UTC day: the hours runs held an engineer's slot, summed over runs. A run counts from its dispatch to "
                    "its end (or dispatch plus its elapsed time when no end is recorded; to now while it executes), cut to the day. "
                    "Leaves out time queued, KPI measurements, the manager's turns and reviews, and the day not yet ended; "
                    "every run counts as one slot whatever its machine."},
    {"id": "idle_gap", "name": "Longest gap with no run executing", "unit": "h", "better": "lower", "tier": "P0",
     "description": "Per UTC day: the longest stretch of the day during which no run was between dispatch and end, in hours. "
                    "Leaves out whether budget was left in that gap, KPI measurements and manager turns (they do not count as "
                    "runs), and the day not yet ended."},
    {"id": "usd_per_done_run", "name": "Dollars per run ended done", "unit": "$", "better": "lower", "tier": "P0",
     "description": "Per UTC day: the cost in dollars of every run that ended that day, whatever its state, divided by the "
                    "number of them that ended `done`; no value on a day when none ended done. Leaves out the manager's turns, "
                    "reviews and chats, what runs still executing have spent, and the day not yet ended."},
]


def _spans(ledger: Ledger, t: float) -> Tuple[List[Tuple[float, float]], List[Tuple[float, str, float]]]:
    """(executing intervals, ended runs as (finished_at, state, cost))."""
    from . import status

    spans, ended = [], []
    for run_id in ledger.run_ids():
        rec = ledger.run(run_id)
        a = rec.get("dispatched_at")
        v = status.run_view(ledger, run_id, None)
        b = v.get("finished_at")
        if b:
            ended.append((float(b), v.get("state") or "", float(v.get("cost_usd") or 0)))
        if not a:
            continue
        a = float(a)
        if b:
            b = float(b)
        elif v.get("state") == "executing":
            b = t
        else:
            b = a + float(v.get("elapsed_s") or 0)
        spans.append((a, max(a, b)))
    return spans, ended


def platform_points(ledger: Ledger, t: float) -> List[dict]:
    """Platform's KPI points for every ended UTC day from the first dispatch."""
    spans, ended = _spans(ledger, t)
    if not spans:
        return []
    first = math.floor(min(a for a, _ in spans) / DAY) * DAY
    last = math.floor(t / DAY) * DAY  # today: not ended, left out
    spans.sort()
    out = []
    d = first
    while d < last:
        e = d + DAY
        used = sum(max(0.0, min(b, e) - max(a, d)) for a, b in spans) / 3600
        at, most = d, 0.0
        for a, b in spans:
            if b <= at:
                continue
            if a >= e:
                break
            most = max(most, a - at)
            at = max(at, b)
        most = max(most, e - at) / 3600
        mine = [r for r in ended if d <= r[0] < e]
        n_done = sum(1 for r in mine if r[1] == "done")
        base = {"program": "platform", "project": "", "series": "", "commit": "", "at": d, "run": None,
                "definition_commit": None, "measured_at": None}
        out.append(dict(base, kpi="slot_hours", value=round(used, 4), note=None))
        out.append(dict(base, kpi="idle_gap", value=round(most, 4), note=None))
        if n_done:
            out.append(dict(base, kpi="usd_per_done_run", value=round(sum(r[2] for r in mine) / n_done, 4),
                            note="%d run(s) ended, %d done" % (len(mine), n_done)))
        d = e
    return out


def platform(ledger: Ledger, t: Optional[float] = None) -> None:
    t = now() if t is None else t
    defs = read_json(defs_path(ledger), {}) or {}
    for i, k in enumerate(PLATFORM_KPIS):
        defs["platform|" + k["id"]] = {"program": "platform", "kpi": k["id"], "ord": i, "tier": k["tier"], "name": k["name"],
                                       "unit": k["unit"], "better": k["better"], "description": k["description"],
                                       "series": [{"id": "", "name": k["name"]}], "computed": None, "project": "",
                                       "definition_commit": None}
    home(ledger).mkdir(parents=True, exist_ok=True)
    write_json(defs_path(ledger), defs)
    kept = read_json(points_path(ledger), {}) or {}
    kept = {k: p for k, p in kept.items() if p.get("program") != "platform"}
    for p in platform_points(ledger, t):
        kept[point_key(p)] = p
    write_json(points_path(ledger), kept)


# ---------------------------------------------------------------- doctor


def doctor_rows(ledger: Ledger) -> List[Tuple[bool, str, str]]:
    from .util import fmt_clock

    out = []
    for entry in load_state(ledger)["repos"].values():
        ok, err = entry.get("last_ok"), entry.get("last_error")
        found = "last success %s" % (fmt_clock(ok["at"]) + " at " + (ok.get("commit") or "")[:10] if ok else "never")
        found += "; last failure %s" % (fmt_clock(err["at"]) + ": " + (err.get("error") or "")[:160] if err else "none")
        out.append((not err or bool(ok and ok["at"] > err["at"]), "kpi " + entry.get("project", "?"), found))
    return out


def _main(argv: List[str]) -> int:
    if len(argv) == 3 and argv[0] == "run":
        ledger = Ledger(argv[1])
        job = load_state(ledger)["jobs"].get(argv[2])
        if not job:
            return 1
        run_job(ledger, job)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
