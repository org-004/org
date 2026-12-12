"""The build cache kept filled with the newest `main`, on each machine, by slots no run needs.

A repository's engineers rebase onto the newest `main` and run its check before they land. When
nobody on their machine has checked that `main` yet, the check pays for every test and tidy unit
that `main`'s own new commits reach, not only the engineer's. The cache is one container per
machine (org/cache.py), reachable only from that machine's bridge, so only a job on the machine
can fill it. This pump step does, as org/kpi.py measures: it runs a command at each new commit of
`main` in a container made from the engineers' template, with the machine's cache offered as it is
at dispatch, and what the command builds and tests is uploaded to the cache as a side effect.

Off unless config names repositories (`cache_warm.repos`):

  "cache_warm": {"repos": {"org-004/solar-bay-cell": ["tools/check.sh", "--all", "--", "--config=agent"]},
                 "timeout_s": 1200, "every_s": 300, "branch": "main"}

  repos       repository -> command: a list of words, or a string for `bash -c`, run in a fresh clone
              checked out at the commit. Empty (the default): nothing is warmed, nothing is fetched.
  timeout_s   a warm is ended at this many seconds (default 1200), the clone included.
  every_s     how often each repository's `main` is looked at (default 300), by a fetch the pump
              starts and does not wait for, into a mirror of its own (`<ledger>/warm/repos/`).

Each machine of the pool is warmed on its own, newest commit only: a commit superseded before a
warm of it starts is never warmed. A warm
  - holds one slot of its node (`dispatch.node_load` counts it, `held`), but takes one only when
    no queued run could start in it and no KPI job waits for it; a slot that is free at that moment
    and a node that answers (a stopped worker is never started, and one that would stop for idleness
    before the warm could end is left alone);
  - is stopped as soon as a queued run, or a KPI job, would start in its slot (`yield_to_runs`, at
    the start of each pump, before the queue is placed): a run never waits because of a warm. What the
    command had uploaded stays in the cache, so the next warm starts further on; the commit is not
    marked, and is warmed again when a slot is free;
  - does not count as work for a worker's idle stop (`dispatch.power_tick` leaves it out);
  - is one a machine at a time, ended at `timeout_s`, and its container removed in every outcome;
  - whatever it came to (the command's exit code, a time-out, a cache not reachable, a template that
    is missing, a clone that failed) is recorded once for that commit and machine and never tried
    again. `org pool` shows each machine's last: commit, when, seconds and exit code.

Never raises into the pump (`step` and `yield_to_runs` catch everything), and holds no lock a run
or the KPI step takes: both skip their turn when another pump holds `<ledger>/warm/lock`.

  state.json  {"repos": {repo: {head, checked_at, last_error}}, "jobs": n,
               "nodes": {node: {"job": null | {id, repo, commit, machine, started_at, deadline},
                                "last": {repo, commit, at, seconds, rc, why}, "done": {repo: {commit, at, seconds, rc, why}},
                                "leftover": [machine]}}}
"""
from __future__ import annotations

import fcntl
import json
import shlex
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import kpi, power
from .ledger import Ledger
from .util import now, read_json, write_json

DEFAULTS = {"repos": {}, "timeout_s": 1200, "every_s": 300, "branch": "main"}
POLL_S = 20  # a running warm is asked whether it has ended at most this often
NEEDS_S = 600  # a worker that would stop for idleness sooner than this is not given a warm
JOB_DIR = "$HOME/warm-job"
TAIL = 400  # characters of a command's last output kept in a record


class WarmError(Exception):
    pass


def settings(cfg: dict) -> dict:
    """`cache_warm` over the defaults, with `repos` checked: {repo: shell line}; what is wrong with
    an entry is in `problems` (the entry is left out)."""
    own = (cfg or {}).get("cache_warm")
    s = dict(DEFAULTS, **{k: v for k, v in (own if isinstance(own, dict) else {}).items() if v is not None})
    repos, problems = {}, []
    raw = s.get("repos")
    for repo, cmd in sorted((raw if isinstance(raw, dict) else {}).items()):
        if not isinstance(repo, str) or not kpi.REPO_RE.fullmatch(repo):
            problems.append("cache_warm.repos: %r is not owner/name" % (repo,))
        elif isinstance(cmd, list) and cmd and all(isinstance(a, str) and a for a in cmd):
            repos[repo] = " ".join(shlex.quote(a) for a in cmd)
        elif isinstance(cmd, str) and cmd.strip():
            repos[repo] = cmd
        else:
            problems.append("cache_warm.repos.%s: the command is a list of words or a line of shell" % repo)
    if raw is not None and not isinstance(raw, dict):
        problems.append("cache_warm.repos must map a repository to its command")
    for key, least in (("timeout_s", 1), ("every_s", 0)):
        v = s.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < least:
            s[key] = DEFAULTS[key]
            problems.append("cache_warm.%s must be a number of seconds: %s is used" % (key, DEFAULTS[key]))
    if not isinstance(s.get("branch"), str) or not s["branch"]:
        s["branch"] = DEFAULTS["branch"]
    s["repos"], s["problems"] = repos, problems
    return s


def root(ledger: Ledger) -> Path:
    return ledger.root / "warm"


def state_path(ledger: Ledger) -> Path:
    return root(ledger) / "state.json"


def mirror_path(ledger: Ledger, repo: str) -> Path:
    return root(ledger) / "repos" / (repo.replace("/", "__") + ".git")


def load_state(ledger: Ledger) -> dict:
    st = read_json(state_path(ledger), {}) or {}
    st.setdefault("repos", {})
    st.setdefault("nodes", {})
    st.setdefault("jobs", 0)
    return st


@contextmanager
def locked(ledger: Ledger, wait: bool = False):
    """The warm's lock; yields False when `wait` is off and another process holds it."""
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


def held(ledger: Ledger) -> Dict[Tuple[str, str], int]:
    """The slots running warms hold, as `dispatch.node_load` counts engineers': {(kind, node): 1}."""
    if not state_path(ledger).exists():
        return {}
    nodes = (read_json(state_path(ledger), {}) or {}).get("nodes") or {}
    return {("incus", n): 1 for n, ns in nodes.items() if isinstance(ns, dict) and ns.get("job")}


def view(ledger: Ledger) -> Dict[str, dict]:
    """What `org pool` says of each machine: {node: {"running": job or absent, "last": record or absent}}."""
    if not state_path(ledger).exists():
        return {}
    out = {}
    for node, ns in ((read_json(state_path(ledger), {}) or {}).get("nodes") or {}).items():
        if isinstance(ns, dict) and (ns.get("job") or ns.get("last")):
            out[node] = {k: v for k, v in (("running", ns.get("job")), ("last", ns.get("last"))) if v}
    return out


def describe(node_view: dict) -> List[str]:
    """The lines `org pool` prints under a machine: what is warming, and the last warm."""
    from .util import fmt_clock

    out = []
    job = node_view.get("running")
    if job:
        out.append("warming %s at %s, %d s so far" % (job["repo"], job["commit"][:7], max(0, now() - float(job["started_at"]))))
    last = node_view.get("last")
    if last:
        out.append("last warm: %s at %s, %s, %s s, %s" % (
            last["repo"], last["commit"][:7], fmt_clock(last.get("at")), "%d" % round(float(last.get("seconds") or 0)),
            ("exit %s" % last["rc"]) if last.get("rc") is not None else "no exit code"))
        if last.get("why"):
            out[-1] += " (%s)" % last["why"][:120].replace("\n", " ")
    return out


# ---------------------------------------------------------------- the job


def job_script(url: str, commit: str, line: str, timeout_s: float) -> str:
    """The warm, as the container's bash runs it: a fresh clone checked out at the commit, then the
    command under `timeout`, its seconds noted."""
    q = shlex.quote
    return "\n".join([
        'set -u', 'DIR="%s"; OUT="$DIR/out"; rm -rf "$DIR"; mkdir -p "$OUT"' % JOB_DIR, 'export GIT_TERMINAL_PROMPT=0',
        '{ git clone -q --no-checkout %s "$DIR/src" && git -C "$DIR/src" checkout -q --detach %s; } > "$OUT/setup.log" 2>&1; echo $? > "$OUT/setup.rc"'
        % (q(url), q(commit)),
        'if [ "$(cat "$OUT/setup.rc")" = 0 ]; then', '  cd "$DIR/src"; a=$(date +%s)',
        '  timeout -k 30 %d bash -c %s > "$OUT/cmd.out" 2>&1 < /dev/null; echo $? > "$OUT/cmd.rc"' % (int(timeout_s), q(line)),
        '  echo $(( $(date +%s) - a )) > "$OUT/cmd.s"', 'fi', 'touch "$OUT/done"']) + "\n"


# Reads a warm back as one JSON object: {"done", "setup": {rc, log}, "rc", "s", "out"}.
_COLLECT = r'''python3 - <<'PY'
import json, os
out = os.path.join(os.path.expanduser("~/warm-job"), "out")
def read(name, tail=False):
    try:
        with open(os.path.join(out, name), "rb") as f:
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    return data[-%d:] if tail else data.strip()
print(json.dumps({"done": os.path.exists(os.path.join(out, "done")), "setup": {"rc": read("setup.rc"), "log": read("setup.log", True)},
                  "rc": read("cmd.rc"), "s": read("cmd.s"), "out": read("cmd.out", True)}))
PY''' % TAIL


def _backend(cfg: dict):
    return kpi._backend(cfg)


def _remove(cfg: dict, machine: dict, log) -> bool:
    """Delete a warm's container. False (said) when it could not be: it is tried again by the next step."""
    try:
        _backend(cfg).remove(machine, cfg)
        return True
    except Exception as e:  # noqa: BLE001
        log("warm: %s could not be deleted: %s" % (machine.get("name"), str(e)[:300]))
        return False


def _drop_container(cfg: dict, ns: dict, machine: dict, log) -> None:
    if not _remove(cfg, machine, log):
        ns.setdefault("leftover", []).append(machine)


def _record(ns: dict, repo: str, commit: str, t: float, seconds: float, rc: Optional[int], why: Optional[str], log, node: str) -> None:
    """What a warm came to, once for this commit on this machine: it is not tried again."""
    rec = {"repo": repo, "commit": commit, "at": t, "seconds": round(float(seconds), 1), "rc": rc, "why": why}
    ns["last"] = rec
    ns.setdefault("done", {})[repo] = rec
    log("warm: %s: %s at %s: %s in %.0f s%s" % (node, repo, commit[:7], ("exit %s" % rc) if rc is not None else "no exit code", seconds,
                                                 (": " + why) if why else ""))


def _queued_wanted(ledger: Ledger) -> List[Optional[str]]:
    """For each run a free slot would start (`kpi.queued`): the node it asks for, None for any."""
    return [((ledger.run(r).get("machine") or {}).get("wanted_node") or None) for r in kpi.queued(ledger)]


def _room(ledger_load: dict, reserved: dict, nodes: dict, node: str) -> bool:
    return ledger_load.get(("incus", node), 0) + reserved.get(("incus", node), 0) < int(nodes[node]["slots"])


# ---------------------------------------------------------------- the ledger KPI

KPI = {"id": "local_check_s", "name": "Local check, seconds", "unit": "s", "better": "lower", "tier": "P0",
       "description": "Seconds the command of `cache_warm.repos` (for solar-bay-cell, `check.sh --all`) took in a fresh clone at each new `main`, "
                      "on each machine of the pool (one series a machine), as the cache warm (org/warm.py) ran it: what an engineer's check pays "
                      "when nothing of that `main` is in the machine's cache yet, less what earlier commits left there. Left out: a warm that "
                      "was stopped for a run, timed out or never started; a command that exited non-zero is counted, its exit code in the note. "
                      "Recorded from the first warm."}


def store_rows(ledger: Ledger, release: str) -> Tuple[List[dict], List[dict]]:
    """(org_kpis rows, org_kpi_points rows) of `local_check_s`: one point per machine and commit warmed."""
    from . import health

    points = list((load_state(ledger).get("points") or {}).values()) if state_path(ledger).exists() else []
    if not points:
        return [], []
    nodes = sorted({p["node"] for p in points})
    kpi_row = {"program": health.PROGRAM, "kpi": KPI["id"], "ord": 200, "tier": KPI["tier"], "name": KPI["name"], "unit": KPI["unit"],
               "better": KPI["better"], "description": KPI["description"], "series": [{"id": n, "name": n} for n in nodes],
               "computed": None, "project": health.PROJECT, "repo": None, "definition_commit": release, "command": None, "paths": None,
               "timeout_s": None}
    rows = [{"project": health.PROJECT, "program": health.PROGRAM, "kpi": KPI["id"], "series": p["node"], "commit": p["commit"], "at": p["at"],
             "value": p["value"], "run": None, "note": p.get("note"), "definition_commit": release, "measured_at": p["at"]} for p in points]
    return [kpi_row], rows


# ---------------------------------------------------------------- watching main


def refresh(ledger: Ledger, st: dict, s: dict, log, t: float, wait: bool = False) -> None:
    """Fetch each named repository whose last look is older than `every_s`, and take its `main`'s head."""
    for repo in sorted(s["repos"]):
        rec = st["repos"].setdefault(repo, {})
        mirror = mirror_path(ledger, repo)
        key = "%s %s" % (repo, mirror)
        if key not in kpi._fetching and 0 <= t - float(rec.get("checked_at") or 0) < float(s["every_s"]):
            continue
        said = kpi.fetch(ledger, repo, s["branch"], wait=wait, mirror=mirror)
        if said == "running":
            continue
        rec["checked_at"] = t
        try:
            if said != "ok":
                raise kpi.KpiError(said)
            rec["head"] = kpi.head_of(mirror, s["branch"])
            rec.pop("last_error", None)
            kpi._say(log, "warm watch " + repo, None)
        except kpi.KpiError as e:
            rec["last_error"] = {"at": t, "what": str(e)[:300]}
            kpi._say(log, "warm watch " + repo, "%s: %s" % (repo, e))


# ---------------------------------------------------------------- the pump's steps


def step(ledger: Ledger, log=lambda message: None, t: Optional[float] = None, wait: bool = False) -> Optional[str]:
    """One look: read each running warm back, retry a container that would not go, fetch what is due,
    start at most one warm. Does nothing, and reads nothing of the ledger, while `cache_warm.repos` is
    empty and no warm is running. Never raises."""
    try:
        cfg = ledger.config()
        s = settings(cfg)
        for why in s["problems"]:
            kpi._say(log, "warm settings " + why, "%s" % why)
        if not s["repos"] and not held(ledger) and not _leftovers(ledger):
            return None
        t = now() if t is None else t
        with locked(ledger) as got:
            if not got:
                return None
            st = load_state(ledger)
            said = None
            for node, ns in sorted(st["nodes"].items()):
                for machine in list(ns.get("leftover") or []):
                    ns["leftover"].remove(machine)
                    _drop_container(cfg, ns, machine, log)
                if ns.get("job"):
                    said = poll(ledger, st, node, cfg, s, log, t) or said
            if s["repos"]:
                refresh(ledger, st, s, log, t, wait=wait)
                if said is None:
                    said = _start_next(ledger, st, cfg, s, log, t)
            write_json(state_path(ledger), st)
            return said
    except Exception as e:  # noqa: BLE001  (the pump guards it too)
        kpi._say(log, "warm step", "warm: %s: %s" % (type(e).__name__, e))
        return None


def _leftovers(ledger: Ledger) -> bool:
    if not state_path(ledger).exists():
        return False
    return any(isinstance(ns, dict) and ns.get("leftover") for ns in (load_state(ledger)["nodes"]).values())


def yield_to_runs(ledger: Ledger, log=lambda message: None, t: Optional[float] = None) -> List[str]:
    """Stop each running warm whose slot a queued run, or a KPI job, would start in, so that the
    dispatcher can place it in this very pump. A run that another node can take, or a slot still free
    beside the warm, is no reason. Returns the nodes freed. Never raises, never waits for the warm's lock
    (a step that is starting or reading a warm holds it for seconds: the next pump looks again)."""
    try:
        if not held(ledger):
            return []
        with locked(ledger) as got:
            if not got:
                return []
            from . import dispatch

            st, cfg = load_state(ledger), ledger.config()
            wanted = _queued_wanted(ledger)
            reserved = kpi.reserved(ledger)
            if not wanted and not reserved:
                return []
            nodes = kpi._nodes(cfg)
            load = dispatch.node_load(ledger)
            backend = _backend(cfg)
            freed = []
            for node, ns in sorted(st["nodes"].items()):
                job = ns.get("job")
                if not job or node not in nodes:
                    continue
                runs = [w for w in wanted if w in (None, node)]
                kpi_waits = ("incus", node) in reserved
                if not runs and not kpi_waits:
                    continue
                others = {n for n in (nodes if None in runs or kpi_waits else set(runs)) if n in nodes}
                if any(_room(load, {}, nodes, n) and (not nodes[n].get("remote") or backend.ready(cfg, n)) for n in others):
                    continue  # a slot is free for it without the warm
                ns["job"] = None
                _drop_container(cfg, ns, job["machine"], log)
                freed.append(node)
                log("warm: %s: %s at %s stopped for %s; it is warmed again when a slot is free" % (
                    node, job["repo"], job["commit"][:7], "a queued run" if runs else "a KPI measurement"))
            if freed:
                write_json(state_path(ledger), st)
            return freed
    except Exception as e:  # noqa: BLE001
        log("warm: %s: %s" % (type(e).__name__, e))
        return []


def _start_next(ledger: Ledger, st: dict, cfg: dict, s: dict, log, t: float) -> Optional[str]:
    """Start a warm on the first machine that has a commit not yet warmed, a free slot nobody queued
    wants, and answers. One start a step."""
    from . import dispatch

    nodes = kpi._nodes(cfg)
    if not nodes or dispatch.draining(ledger):
        return None
    todo = {node: [r for r in sorted(s["repos"]) if (st["repos"].get(r) or {}).get("head")
                   and ((st["nodes"].get(node) or {}).get("done") or {}).get(r, {}).get("commit") != st["repos"][r]["head"]]
            for node in nodes}
    todo = {n: rs for n, rs in todo.items() if rs and not (st["nodes"].get(n) or {}).get("job")}
    if not todo:
        return None
    wanted = _queued_wanted(ledger)
    load, reserved = dispatch.node_load(ledger), kpi.reserved(ledger)
    backend = _backend(cfg)
    for node in sorted(todo, key=lambda n: (bool(nodes[n].get("remote")), n)):
        if any(w in (None, node) for w in wanted):
            continue  # a queued run could start in a slot here: runs go first
        if not _room(load, reserved, nodes, node):
            continue
        if nodes[node].get("remote") and not backend.ready(cfg, node):
            continue  # a stopped worker is never started for a warm
        left = power.idle_left(ledger, nodes[node], node, t)
        if left is not None and left < NEEDS_S:
            continue  # it would stop for idleness before the warm could end
        repo = todo[node][0]
        return _start(ledger, st, cfg, s, node, repo, st["repos"][repo]["head"], nodes, log, t)
    return None


def _start(ledger: Ledger, st: dict, cfg: dict, s: dict, node: str, repo: str, commit: str, nodes: dict, log, t: float) -> Optional[str]:
    """Take the slot, make the container, offer it the cache, start the command detached. Anything
    that goes wrong is the commit's record on this machine, and the container goes."""
    from . import dispatch

    backend = _backend(cfg)
    ns = st["nodes"].setdefault(node, {})
    st["jobs"] = int(st.get("jobs") or 0) + 1
    job_id = "warm-%d" % st["jobs"]
    machine = backend.choose(cfg, "incus:%s" % node, job_id)
    backend.assign(cfg, machine, node)
    job = {"id": job_id, "repo": repo, "commit": commit, "machine": machine, "started_at": t, "deadline": t + float(s["timeout_s"])}
    with dispatch._placing(ledger):  # the dispatcher places runs under this lock: the slot is taken by one of us
        if not _room(dispatch.node_load(ledger), kpi.reserved(ledger), nodes, node):
            st["jobs"] -= 1
            return None
        ns["job"] = job  # before the container is made: a pump that dies here leaves a record to delete
        write_json(state_path(ledger), st)
    try:
        tr = backend.provision(machine, job_id, cfg, log)
        backend.vet(machine, {}, cfg)
        offered = backend.build_cache(tr, cfg, log)  # as at dispatch: /etc/bazel.bazelrc, when the cache is reached
        if not offered or offered.get("state") != "reachable":
            raise WarmError("the build cache is not reachable from the container (%s)" % ((offered or {}).get("state") or "switched off"))
        tr.run('cat > "$HOME/warm-job.sh"', input=job_script(kpi.clone_url(cfg, repo), commit, s["repos"][repo], float(s["timeout_s"])).encode(),
               timeout=60)
        tr.run('cd "$HOME" || exit 1; nohup setsid bash "$HOME/warm-job.sh" > "$HOME/warm-job.log" 2>&1 < /dev/null &', timeout=60,
               build_session=True)
    except Exception as e:  # noqa: BLE001  whatever went wrong: said, recorded for the commit, never tried again
        ns["job"] = None
        _drop_container(cfg, ns, machine, log)
        _record(ns, repo, commit, t, 0, None, "not started: %s" % (str(e) or type(e).__name__)[:300], log, node)
        return "failed to start"
    log("warm: %s: warming %s at %s in %s" % (node, repo, commit[:7], machine["name"]))
    return "started"


def poll(ledger: Ledger, st: dict, node: str, cfg: dict, s: dict, log, t: float, wait_s: float = POLL_S) -> Optional[str]:
    """Look at the node's running warm: read it back when it has ended or run out of time. Returns
    "ended" when it was recorded, "interrupted" when its machine went away, else None."""
    import json as _json

    ns = st["nodes"][node]
    job = ns["job"]
    if t - float(job.get("polled_at") or 0) < wait_s and t < float(job["deadline"]):
        return None
    job["polled_at"] = t
    try:
        got = _json.loads(_backend(cfg).transport(job["machine"], cfg).run(_COLLECT, timeout=60).stdout.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        job["errors"] = int(job.get("errors") or 0) + 1
        remote = job["machine"].get("remote")
        if remote and not _backend(cfg).ready(cfg, node):
            ns["job"] = None
            log("warm: %s: %s at %s interrupted: the machine stopped; it is warmed again when it is up" % (node, job["repo"], job["commit"][:7]))
            return "interrupted"
        if job["errors"] < 5 and t < float(job["deadline"]):
            return None
        got = {"done": False, "setup": {"rc": None, "log": "the container could not be read: %s" % str(e)[:200]}}
    if not got.get("done") and t < float(job["deadline"]):
        return None
    ns["job"] = None
    _drop_container(cfg, ns, job["machine"], log)
    setup, rc = got.get("setup") or {}, got.get("rc")
    spent = float(got["s"]) if str(got.get("s") or "").isdigit() else max(0.0, t - float(job["started_at"]))
    code: Optional[int] = int(rc) if str(rc or "").isdigit() else None
    if not got.get("done"):
        why, code = "ended at its time limit of %d s" % float(s["timeout_s"]), 124
    elif setup.get("rc") not in ("0", None):
        why, code = "the clone could not be made: %s" % (setup.get("log") or "").strip()[-200:], None
    elif code in (124, 137):
        why = "ended at its time limit of %d s" % float(s["timeout_s"])
    elif code != 0:
        why = (got.get("out") or "").strip()[-200:] or None
    else:
        why = None
    _record(ns, job["repo"], job["commit"], t, spent, code, why, log, node)
    if got.get("done") and code is not None and code not in (124, 137):  # the command ran to its end, whatever it found
        st.setdefault("points", {})["%s|%s|%s" % (node, job["repo"], job["commit"])] = {
            "node": node, "repo": job["repo"], "commit": job["commit"], "value": round(spent, 1), "at": t,
            "note": "%s on %s%s" % (job["repo"], node, "" if code == 0 else ", exit %d" % code)}
    return "ended"
