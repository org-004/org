#!/usr/bin/env python3
"""The pump's own CPU per pass on a synthetic ledger of org-main's shape (run 456).

    python3 tests/bench_pump.py build DIR            write the ledger and the simulated Incus under DIR
    python3 tests/bench_pump.py run DIR N OUT.json   N passes of `pumpd.one_pass` on DIR; CPU per pass
                                                     and what each pass did (started, synced, files) to OUT
    python3 tests/bench_pump.py compare A.json B.json   whether two runs' passes did the same things

The shape (org-main, 12-09): 452 approved specs (131 with `after`), 349 drafts, 502 runs of which
~476 are final, 25 queued runs whose `after` is not satisfied, 6 executing runs on running containers
of the simulated Incus (tests/fake_incus.py), a plan (graph.json), four programs. The slots are full,
so nothing starts; the board and the store (psql stubbed out) are made due every sixth pass, as the
service's 10 s interval makes them due every minute. CPU is this process's own (`time.process_time`,
all its threads; not the `incus exec` children), as `ps` measured the live pump.

What a pass did, for the comparison: the runs `dispatch.start` was asked to start and what it
returned, the runs whose machine was asked for a snapshot (fake_incus's calls.jsonl), and every file
under the ledger whose content changed, with time-valued fields taken out (they differ from one run
to the next by themselves). Standard library only; prints nothing unless run as a script.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

N_SPECS, N_AFTER, N_DRAFTS, N_QUEUED, N_LIVE = 452, 131, 349, 25, 6
PROGRAMS = ["rover-cell", "field-placement", "platform", "site"]
ALLOC = """# Allocations

| Program | Share of inference dollars | Share of slot-hours |
|---|---|---|
| 1 rover-cell | 55% | 55% |
| 3 field-placement | 20% | 20% |
| 4 platform | 15% | 15% |
| 5 site | 10% | 10% |
"""


def env(d: Path) -> None:
    """The environment of the simulated machines, as tests/test_incus.IncusCase sets it."""
    d = Path(d).resolve()
    bindir = d / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for name, target in (("incus", "fake_incus.py"), ("claude", "fake_claude.py")):
        if not (bindir / name).exists():
            os.symlink(ROOT / "tests" / target, bindir / name)
    (d / "home").mkdir(exist_ok=True)
    (d / "secrets").mkdir(mode=0o700, exist_ok=True)
    os.environ.update(HOME=str(d / "home"), PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                      ORG_SECRETS_DIR=str(d / "secrets"), FAKE_INCUS_ROOT=str(d / "incus"),
                      ORG_CGROUP_ROOT=str(d / "cgroup"))
    for name in ("ORG_HOME", "FAKE_INCUS_BASE", "FAKE_INCUS_PROJECT", "ORG_ACTOR"):
        os.environ.pop(name, None)


def build(d: Path) -> None:
    from org.ledger import Ledger
    from org.util import write_json, write_text

    d = Path(d).resolve()
    env(d)
    ledger = Ledger(d / "ledger")
    ledger.init()
    t0 = time.time() - 30 * 86400
    write_json(ledger.config_path, {"machines": {"detach": "nohup", "incus": {"slots": N_LIVE}}, "budget": {"usd_per_weekly_pct": 21.11}})
    write_json(ledger.root / "graph.json", {"since": t0})
    write_text(ledger.desk / "directives" / "allocations.md", ALLOC)
    for p in PROGRAMS:
        write_text(ledger.desk / "programs" / p / "program.md", "# %s\n" % p)
    specs = ["%03d-task-number-%d" % (i, i) for i in range(1, N_SPECS + 1)]
    # Queued runs wait on specs whose run is still executing: their `after` is not satisfied.
    live_specs = specs[-N_QUEUED - N_LIVE:-N_QUEUED]
    queued_specs = specs[-N_QUEUED:]
    after = {}
    for i, s in enumerate(specs[:N_AFTER - N_QUEUED]):
        after[specs[200 + i]] = [specs[i][:3]]  # by number, as most specs write it
    for i, s in enumerate(queued_specs):
        after[s] = [live_specs[i % N_LIVE]]
    for i, s in enumerate(specs):
        program = PROGRAMS[i % 4]
        header = {"title": "Task %d" % (i + 1), "project": "org", "repos": ["org-004/org"], "delivery": "merge",
                  "max_cost_usd": 22.0, "max_hours": 6.0, "program": program, "tier": "P1"}
        if s in after:
            header["after"] = after[s]
        text = "---\ntitle: %s\n---\n\n## Intent\n\nx\n" % header["title"]
        write_text(ledger.spec_dir(s) / "spec.md", text)
        write_json(ledger.spec_dir(s) / "meta.json", {"id": s, "version": 1, "header": header, "title": header["title"],
                                                     "sha256": hashlib.sha256(text.encode()).hexdigest(), "approved_at": t0 + i * 600,
                                                     "approved_by": "owner", "acceptance_ids": ["AC1"]})
    for i in range(N_DRAFTS):
        s = specs[i] if i < 300 else "%03d-draft-%d" % (N_SPECS + 1 + i - 300, i)
        write_text(ledger.draft_path(s), "---\ntitle: Draft %d\nproject: org\n---\n\n## Intent\n\nx\n" % i)
    runs = []
    for i, s in enumerate(specs):
        runs.append((s + "-r1", s))
        if i % 9 == 0 and s not in live_specs and s not in queued_specs:
            runs.append((s + "-r2", s))
    finals = [r for r in runs if r[1] not in live_specs and r[1] not in queued_specs]
    states = ["done"] * 14 + ["stopped"] * 3 + ["partial"] * 2 + ["failed"]
    for n, (run_id, s) in enumerate(runs):
        i = specs.index(s)
        program = PROGRAMS[i % 4]
        machine = {"kind": "incus", "name": "org-eng-" + run_id, "node": "vm"}
        rec = {"run_id": run_id, "spec_id": s, "spec_version": 1, "title": "Task %d" % (i + 1), "program": program,
               "machine": machine, "remote_dir": "$HOME/org-runs/" + run_id, "created_at": t0 + n * 300,
               "dispatched_at": t0 + n * 300 + 20, "events_offset": 0, "reachable": True, "alive": False,
               "telemetry": {"cpu_s": 100.0 + n, "mem_peak_mib": 900}, "facts": {"cost_usd": 3.0 + (n % 7)}}
        if s in after:
            rec["after"] = [ledger.resolve_spec(a) for a in after[s]]
        if (run_id, s) in finals:
            rec.update(state=states[n % len(states)], final=True, machine_removed_at=t0 + n * 300 + 9000,
                       machine_removed_by="teardown", last_sync_at=t0 + n * 300 + 8000)
            write_json(ledger.mirror_dir(run_id) / "status.json", {"state": rec["state"], "cost": {"usd": 3.0 + (n % 7)}})
            write_json(ledger.mirror_dir(run_id) / "result.json", {"status": {"done": "done", "partial": "partial"}.get(rec["state"], "fail"),
                                                                    "msg": "made up"})
            write_text(ledger.mirror_dir(run_id) / "report.md", "# Report\n\nmade up\n")
        elif s in queued_specs:
            rec.update(state="queued", queue_reason="waiting for its plan")
            for k in ("machine", "dispatched_at"):
                rec.pop(k)
        else:  # executing, on a running container that answers a snapshot
            rec.update(state="executing", alive=True, last_sync_at=time.time())
            box = d / "incus" / machine["name"]
            rdir = box / "home" / "org-runs" / run_id
            rdir.mkdir(parents=True, exist_ok=True)
            (box / "state").write_text("running")
            os.symlink(ROOT, rdir / ".org")
            write_json(rdir / "status.json", {"state": "executing", "heartbeat_at": time.time() + 10 * 86400, "cost": {"usd": 2.0},
                                              "detail": "working"})
            write_text(rdir / "events.jsonl", "".join('{"type":"x","n":%d}\n' % k for k in range(200)))
            write_text(rdir / "runner.log", "started\n")
        write_json(ledger.run_dir(run_id) / "run.json", rec)
    for lock in (".graph.lock", ".dispatch.lock"):  # as org-main's runs/ holds them
        (ledger.runs / lock).touch()
    # Everything was written just now: date it in the past, as a ledger at rest is.
    old = time.time() - 3600
    for p in [ledger.root] + list(ledger.root.rglob("*")):
        os.utime(p, (old, old), follow_symlinks=False)


VOLATILE = re.compile(r'"(\w*_at|at|now|since|heartbeat_age_s|clock_skew_s|last_attempt_at|pid|elapsed\w*|age\w*|t)": -?[0-9.e+-]+')


def _norm(path: Path) -> str:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return "<unreadable>"
    return hashlib.sha256(VOLATILE.sub(lambda m: '"%s": T' % m.group(1), text).encode()).hexdigest()


def snapshot_tree(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.name.startswith(".") and p.name != "pump.json":
            out[str(p.relative_to(root))] = (p.stat().st_mtime_ns, p)
    return out


def run(d: Path, passes: int, out: Path) -> dict:
    d = Path(d).resolve()
    env(d)
    from org import board, dispatch, pumpd, store
    from org.ledger import Ledger

    ledger = Ledger(d / "ledger")
    started = []
    real_start = dispatch.start

    def start(ledger_, run_id, log=lambda m: None):
        rec = real_start(ledger_, run_id, log)
        started.append([run_id, rec.get("state")])
        return rec

    dispatch.start = start
    store.on = lambda ledger_: True
    store.psql = lambda ledger_, script: None
    calls = d / "incus" / "calls.jsonl"
    logs, rows = [], []
    before = {k: _norm(p) for k, (m, p) in snapshot_tree(ledger.root).items()}
    for n in range(passes):
        if n % 6 == 0:  # a minute of 10 s passes: the board and the store are due
            board._last["at"] = 0.0
            store._state["at"] = 0.0
        started.clear()
        ncalls = len(calls.read_text().splitlines()) if calls.exists() else 0
        c0, w0 = time.process_time(), time.perf_counter()
        error = pumpd.one_pass(ledger, logs.append)
        cpu, wall = time.process_time() - c0, time.perf_counter() - w0
        new_calls = calls.read_text().splitlines()[ncalls:] if calls.exists() else []
        synced = sorted(set(re.findall(r"org-runs/([^\"/\\]+)", "\n".join(c for c in new_calls if "snapshot" in c))))
        after = {k: _norm(p) for k, (m, p) in snapshot_tree(ledger.root).items()}
        changed = sorted(k for k in set(after) | set(before) if after.get(k) != before.get(k))
        before = after
        rows.append({"pass": n, "cpu_s": cpu, "wall_s": wall, "error": error, "started": list(started), "synced": synced,
                     "changed": changed})
    cpus = [r["cpu_s"] for r in rows]
    result = {"passes": rows, "mean_cpu_s": sum(cpus) / len(cpus), "log": logs}
    Path(out).write_text(json.dumps(result, indent=1))
    return result


def compare(a: Path, b: Path) -> list:
    pa, pb = json.loads(Path(a).read_text())["passes"], json.loads(Path(b).read_text())["passes"]
    diffs = []
    if len(pa) != len(pb):
        diffs.append("passes: %d against %d" % (len(pa), len(pb)))
    for x, y in zip(pa, pb):
        for key in ("error", "started", "synced", "changed"):
            if x[key] != y[key]:
                diffs.append("pass %d %s: %s against %s" % (x["pass"], key, x[key], y[key]))
    return diffs


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "build":
        target = Path(sys.argv[2])
        if target.exists():
            shutil.rmtree(target)
        build(target)
    elif cmd == "run":
        res = run(Path(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4]))
        cpus = sorted(r["cpu_s"] for r in res["passes"])
        print("passes %d  mean CPU-s %.4f  median %.4f  max %.4f  errors %d" % (
            len(cpus), res["mean_cpu_s"], cpus[len(cpus) // 2], cpus[-1], sum(1 for r in res["passes"] if r["error"])))
    elif cmd == "compare":
        found = compare(Path(sys.argv[2]), Path(sys.argv[3]))
        print("\n".join(found[:40]) or "same: started, synced and files changed agree on every pass")
        sys.exit(1 if found else 0)
