"""Platform-health's KPIs, worked out from the ledger: how smoothly the org's runs go.

Per UTC day, written once the day is over, over every program's runs (`due`, once a day, kept in
`<ledger>/kpi/health.json`; `kpi.store_rows` turns them into `org_kpis` / `org_kpi_points` rows of the
program `platform-health`, project `ledger`, computed "day"), as `kpi.platform_points` does for `platform`:

  not_done         runs ended that day that did not end done: series `not_done` (failed and partial), `stopped`
  memory_kills     processes killed for memory in runs' containers: series `oom` (the container's cgroup),
                   `memwatch` (the node watcher's kills)
  forecast_usd     actual / forecast dollars of runs ended that day: series `median`, `worst`
  forecast_hours   the same for hours
  idle_slot_hours  slot-hours in which a slot was free, the brake was off and a program had dollars of its share left

The first four come from the run records, so past days are filled at once. The ledger does not hold, for a past
hour, how many slots were free or whether a program had dollars left (the pool and the shares are read as they are
now), so the fifth is recorded from now on: `sample` appends a line to `<ledger>/kpi/slots.jsonl` every
SAMPLE_S at most, and the figure starts at the day of the first line.
"""
from __future__ import annotations

import json
import statistics
from typing import Dict, List, Optional, Tuple

from .ledger import Ledger
from .util import read_json, write_json

DAY_S = 86400
PROGRAM = "platform-health"
PROJECT = "ledger"  # the project column of these points: they come from no repository
SAMPLE_S = 300  # a sample of the pool is taken at most this often: it reads every run record
HOLD_S = 900  # a sample stands for what came after it until the next one, at most this long (a pump that stopped leaves a hole)
TERMINAL = ("done", "partial", "failed", "stopped")

KPIS = [
    {"id": "not_done", "name": "Runs that did not end done", "unit": "runs", "better": "lower", "tier": "P1",
     "series": [{"id": "not_done", "name": "Failed or partial"}, {"id": "stopped", "name": "Stopped"}],
     "description": "Per UTC day, written once the day is over: runs of every program that ended that day (by their end time, else dispatch plus "
                    "elapsed time) in a state other than done. `Failed or partial` counts runs that ended failed or partial; `Stopped` counts, apart, "
                    "runs a person or the manager stopped. Left out: runs still executing, runs that never started (queued, dispatch failed) and "
                    "runs with no end time and no elapsed time. A run is counted on the day it ended, once, even when it ran across midnight."},
    {"id": "memory_kills", "name": "Processes killed for memory", "unit": "kills", "better": "lower", "tier": "P1",
     "series": [{"id": "oom", "name": "Container (cgroup OOM)"}, {"id": "memwatch", "name": "Node watcher (memwatch)"}],
     "description": "Per UTC day, written once the day is over, over every program's runs: `Container` is the rise of the container's cgroup "
                    "oom_kill counter between its samples (machine.jsonl; a restart counts from zero), counted on the day of the sample that saw it, "
                    "else the record's total on the day the run ended; `Node watcher` is the events the memwatch of the run's node reported as "
                    "killed, on the day of the event. A kill the container's kernel made and the watcher also reported counts once in each series. "
                    "Left out: processes that exited for other reasons, and kills in containers that are not runs'."},
    {"id": "forecast_usd", "name": "Dollars spent over forecast", "unit": "x", "better": "lower", "tier": "P1",
     "series": [{"id": "median", "name": "Median"}, {"id": "worst", "name": "Worst"}],
     "description": "Per UTC day, written once the day is over: for runs that ended that day, spent dollars (org_runs.cost_usd) divided by the "
                    "task's expect_usd, as the median and the worst (largest) of them; 1 is on forecast. Left out: runs with no or a zero forecast "
                    "and runs with no cost; no value on a day with none left. Stopped and failed runs count: they spent against their forecast too."},
    {"id": "forecast_hours", "name": "Hours spent over forecast", "unit": "x", "better": "lower", "tier": "P1",
     "series": [{"id": "median", "name": "Median"}, {"id": "worst", "name": "Worst"}],
     "description": "Per UTC day, written once the day is over: for runs that ended that day, elapsed hours (org_runs.elapsed_s, else end minus "
                    "dispatch) divided by the task's expect_hours, as the median and the worst of them; 1 is on forecast. Left out: runs with no "
                    "or a zero forecast and runs with no elapsed time; no value on a day with none left."},
    {"id": "idle_slot_hours", "name": "Slot-hours idle while budget remained", "unit": "h", "better": "lower", "tier": "P1",
     "series": [],
     "description": "Per UTC day, written once the day is over: slot-hours in which a slot of the pool was free (not held by a run or a KPI job), "
                    "the brake (graph.pause_above_weekly_pct) was off, and at least one program had dollars of its share of the window left "
                    "(committed under its share). Whether work was queued is not asked: a free slot with nothing to run is the miss. The ledger "
                    "does not hold the pool or the shares of a past hour, so this is recorded by the pump every few minutes from the day it was "
                    "first recorded (the first day is partial; the note says how many hours were sampled) and has no value for earlier days. "
                    "A sample stands for at most 15 minutes: hours the pump did not run are not counted. Left out: nodes' power state (a "
                    "stopped node's slots count as free), and programs without a share in dollars."},
]


def path(ledger: Ledger):
    return ledger.root / "kpi" / "health.json"


def slots_path(ledger: Ledger):
    return ledger.root / "kpi" / "slots.jsonl"


def _day(ts: float) -> float:
    return (ts // DAY_S) * DAY_S


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def ended_at(r: dict) -> Optional[float]:
    """When a run ended: its end time, else dispatch plus elapsed time; None when it has not or cannot be said."""
    if r.get("state") not in TERMINAL:
        return None
    if _num(r.get("finished_at")):
        return float(r["finished_at"])
    if _num(r.get("dispatched_at")) and _num(r.get("elapsed_s")):
        return float(r["dispatched_at"]) + float(r["elapsed_s"])
    return None


def _ratio(actual, forecast) -> Optional[float]:
    if not _num(actual) or not _num(forecast) or forecast <= 0 or actual < 0:
        return None
    return float(actual) / float(forecast)


def run_points(runs: List[dict], t: float) -> Dict[str, List[dict]]:
    """The four figures of runs, per UTC day from the day of the first run to yesterday's end, from rows
    ({dispatched_at, finished_at, state, elapsed_s, cost_usd, expect_usd, expect_hours,
    oom_events: [(at, n)], oom_kill, memwatch_kills: [at]}): {"<kpi>|<series>": [{"at": day, "value", "note"}]}."""
    out: Dict[str, List[dict]] = {}

    def put(kpi: str, series: str, d: float, value, note=None):
        out.setdefault("%s|%s" % (kpi, series), []).append({"at": d, "value": value, "note": note})

    ends = [(r, ended_at(r)) for r in runs]
    stamps = [e for _, e in ends if e is not None] + [float(r["dispatched_at"]) for r in runs if _num(r.get("dispatched_at"))]
    if not stamps:
        return out
    oom: Dict[float, int] = {}
    wat: Dict[float, int] = {}
    for r, e in ends:
        seen = 0
        for at, n in r.get("oom_events") or []:
            oom[_day(at)] = oom.get(_day(at), 0) + n
            seen += n
        rest = (r.get("oom_kill") or 0) - seen  # what the record counted and no sample saw: on the day the run ended
        if rest > 0:
            anchor = e if e is not None else r.get("dispatched_at")
            if _num(anchor):
                oom[_day(anchor)] = oom.get(_day(anchor), 0) + rest
        for at in r.get("memwatch_kills") or []:
            wat[_day(at)] = wat.get(_day(at), 0) + 1
    d = _day(min(stamps))
    while d + DAY_S <= t:
        today = [(r, e) for r, e in ends if e is not None and d <= e < d + DAY_S]
        done = sum(1 for r, _ in today if r["state"] == "done")
        failed = sum(1 for r, _ in today if r["state"] == "failed")
        partial = sum(1 for r, _ in today if r["state"] == "partial")
        stopped = sum(1 for r, _ in today if r["state"] == "stopped")
        note = "%d run(s) ended, %d done, %d failed, %d partial, %d stopped" % (len(today), done, failed, partial, stopped)
        put("not_done", "not_done", d, failed + partial, note)
        put("not_done", "stopped", d, stopped, note)
        put("memory_kills", "oom", d, oom.get(d, 0))
        put("memory_kills", "memwatch", d, wat.get(d, 0))
        for kpi, key in (("forecast_usd", "cost_usd"), ("forecast_hours", "elapsed_s")):
            ratios = []
            for r, e in today:
                actual = r.get(key)
                if key == "elapsed_s":
                    if not _num(actual) and _num(r.get("dispatched_at")):
                        actual = e - float(r["dispatched_at"])
                    actual = actual / 3600.0 if _num(actual) else None
                ratio = _ratio(actual, r.get("expect_usd" if key == "cost_usd" else "expect_hours"))
                if ratio is not None:
                    ratios.append(ratio)
            if ratios:
                note = "%d of %d run(s) ended had a forecast" % (len(ratios), len(today))
                put(kpi, "median", d, round(statistics.median(ratios), 3), note)
                put(kpi, "worst", d, round(max(ratios), 3), note)
        d += DAY_S
    return out


def _tail(p, size: int = 4096) -> Optional[dict]:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            return item
    return None


def read_samples(ledger: Ledger) -> List[dict]:
    out = []
    try:
        text = slots_path(ledger).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and _num(item.get("at")):
            out.append(item)
    out.sort(key=lambda s: s["at"])
    return out


def take_sample(ledger: Ledger, t: float) -> dict:
    """The pool now: {at, slots, free, brake, left}. `free` slots are those no run and no KPI job holds, `brake`
    whether `graph.over_budget` holds new runs, `left` whether any program with a share in dollars has some of it uncommitted."""
    from . import dispatch, graph, programs

    pool = dispatch.pool(ledger)
    free = sum(max(0, p["slots"] - p["used"] - p.get("kpi_held", 0)) for p in pool)
    used = programs.usage(ledger, t)
    left = any(p.get("share_usd") is not None and p["committed_usd"] < p["share_usd"] - 1e-9 for p in used["programs"])
    return {"at": t, "slots": sum(p["slots"] for p in pool), "free": free, "brake": graph.over_budget(ledger) is not None, "left": left}


def sample(ledger: Ledger, t: float) -> bool:
    """Append a sample of the pool to slots.jsonl unless one was taken less than SAMPLE_S ago; whether it did."""
    last = _tail(slots_path(ledger))
    if last and _num(last.get("at")) and 0 <= t - last["at"] < SAMPLE_S:
        return False
    line = take_sample(ledger, t)
    slots_path(ledger).parent.mkdir(parents=True, exist_ok=True)
    with open(slots_path(ledger), "a") as f:
        f.write(json.dumps(line, sort_keys=True) + "\n")
    return True


def idle_points(samples: List[dict], t: float) -> List[dict]:
    """Idle slot-hours per UTC day from the first sample's day to yesterday's end: [{"at", "value", "note"}]. A sample
    stands for what follows it up to the next sample, at most HOLD_S; a day with no time sampled has no value."""
    if not samples:
        return []
    samples = sorted(samples, key=lambda s: s["at"])
    spans: List[Tuple[float, float, int]] = []  # (from, to, idle slots)
    for i, s in enumerate(samples):
        end = s["at"] + HOLD_S
        if i + 1 < len(samples):
            end = min(end, samples[i + 1]["at"])
        idle = int(s.get("free") or 0) if (not s.get("brake") and s.get("left")) else 0
        spans.append((float(s["at"]), end, max(0, idle)))
    out = []
    d = _day(samples[0]["at"])
    while d + DAY_S <= t:
        covered = sum(max(0.0, min(b, d + DAY_S) - max(a, d)) for a, b, _ in spans)
        if covered > 0:
            idle = sum(max(0.0, min(b, d + DAY_S) - max(a, d)) * n for a, b, n in spans)
            note = "sampled %.1f of 24 h" % (covered / 3600)
            if d == _day(samples[0]["at"]) and samples[0]["at"] > d:
                note += ", recorded from %s UTC" % _clock(samples[0]["at"])
            out.append({"at": d, "value": round(idle / 3600, 3), "note": note})
        d += DAY_S
    return out


def _clock(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M")


def runs_of(ledger: Ledger) -> List[dict]:
    """Rows for `run_points` from the run records, their status and their machine.jsonl."""
    from . import status, telemetry

    out = []
    for run_id in ledger.run_ids():
        rec = ledger.run(run_id)
        v = status.run_view(ledger, run_id, None)
        events, last = [], None
        try:
            lines = telemetry.load(ledger, run_id)
        except Exception:  # noqa: BLE001  (no file or an odd one: the record's total stands)
            lines = []
        for line in lines:
            n, at = line.get("oom_kill"), line.get("at")
            if not isinstance(n, int) or isinstance(n, bool) or not _num(at):
                continue
            gained = n - last if last is not None and n >= last else n  # a lower value is a restarted container, counting from zero again
            if gained > 0:
                events.append((float(at), gained))
            last = n
        kills = [e["at"] for e in (rec.get("memwatch") or {}).get("events") or []
                 if isinstance(e, dict) and e.get("action") == "killed" and _num(e.get("at"))]
        ex = status._forecast_of(ledger, rec.get("spec_id"), rec.get("spec_version"))
        out.append({"run": run_id, "dispatched_at": rec.get("dispatched_at"), "finished_at": v.get("finished_at"), "state": v.get("state"),
                    "elapsed_s": v.get("elapsed_s"), "cost_usd": v.get("cost_usd"), "expect_usd": ex["expect_usd"], "expect_hours": ex["expect_hours"],
                    "oom_events": events, "oom_kill": rec.get("oom_kill") if _num(rec.get("oom_kill")) else 0, "memwatch_kills": kills})
    return out


def due(ledger: Ledger, t: float, runs: Optional[List[dict]] = None, samples: Optional[List[dict]] = None, force: bool = False) -> bool:
    """Work out the figures for every UTC day that has ended, once a day (when a day has ended since the last time), and
    keep them (`health.json`). A point's `measured_at` is when its value last changed. Returns whether it worked them out."""
    kept = read_json(path(ledger), {}) or {}
    today = _day(t)
    if not force and kept.get("through") == today - DAY_S:
        return False
    before = kept.get("points") if isinstance(kept.get("points"), dict) else {}
    found = run_points(runs_of(ledger) if runs is None else runs, t)
    idle = idle_points(read_samples(ledger) if samples is None else samples, t)
    if idle:
        found["idle_slot_hours|"] = idle
    points: Dict[str, dict] = {}
    for key, items in found.items():
        kid, series = key.split("|")
        for f in items:
            k = "%s|%s|%s" % (kid, series, _label(f["at"]))
            old = before.get(k) or {}
            same = old.get("value") == f["value"] and old.get("note") == f["note"]
            points[k] = dict(f, kpi=kid, series=series, measured_at=old.get("measured_at") if same and old.get("measured_at") else t)
    write_json(path(ledger), {"at": t, "through": today - DAY_S, "points": points,
                              "idle_from": min((s["at"] for s in read_samples(ledger)), default=None) if samples is None else None})
    return True


def _label(ts: float) -> str:
    from .kpi import day_label

    return day_label(ts)


def step(ledger: Ledger, t: float, log=lambda message: None) -> None:
    """The pump's part: a sample of the pool, and the figures when a day has ended. Never raises."""
    for what, fn in (("sample", sample), ("figures", due)):
        try:
            fn(ledger, t)
        except Exception as e:  # noqa: BLE001
            log("kpi health %s: %s: %s" % (what, type(e).__name__, e))


def store_rows(ledger: Ledger, release: str) -> Tuple[List[dict], List[dict]]:
    """(org_kpis rows, org_kpi_points rows) of the program, as `due` last kept them."""
    kept = read_json(path(ledger), {}) or {}
    if not kept:
        return [], []
    kpis, points = [], []
    for i, k in enumerate(KPIS):
        kpis.append({"program": PROGRAM, "kpi": k["id"], "ord": 100 + i, "tier": k["tier"], "name": k["name"], "unit": k["unit"],
                     "better": k["better"], "description": k["description"], "series": k["series"] or [{"id": "", "name": k["name"]}],
                     "computed": "day", "project": PROJECT, "repo": None, "definition_commit": release, "command": None, "paths": None,
                     "timeout_s": None})
    for f in (kept.get("points") or {}).values():
        points.append({"project": PROJECT, "program": PROGRAM, "kpi": f["kpi"], "series": f.get("series", ""), "commit": _label(f["at"]),
                       "at": f["at"], "value": f["value"], "run": None, "note": f.get("note"), "definition_commit": release,
                       "measured_at": f.get("measured_at")})
    return kpis, points
