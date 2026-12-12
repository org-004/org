"""An invented copy of the store's tables for the public page (dashboard/): two ventures, one of
them paused, with a program at 0% inside the active one. Times are counted from `now`, so the
page's current cycle is always the fixture's. No real telemetry: every name, figure and text here
is made up.

    python3 tests/dash_fixture.py out.json [--no-ventures]

writes it for `index.html?fixture=out.json` (dashboard/README.md, "Trying a change"); with
`--no-ventures`, as a store from before ventures has it (no `venture` and `repos` on its rows)."""
import hashlib
import json
import sys
import time
from datetime import datetime, timezone

DAY = 86400.0

# key, name, venture, share of dollars, the repositories its tasks name
PROGRAMS = [
    ("bay-cell", "6 bay-cell", "solar-bay-cell", 0.60, ["example-org/solar-bay-cell"]),
    ("platform-health", "7 platform-health", "solar-bay-cell", 0.30, ["example-org/org", "example-org/solar-bay-cell"]),
    ("cell-layout", "8 cell-layout", "solar-bay-cell", 0.0, ["example-org/solar-bay-cell"]),
    ("rover-cell", "1 rover-cell", "solar-bay-assembly", 0.0, ["example-org/solar-bay-assembly"]),
    ("field-placement", "3 field-placement", "solar-bay-assembly", 0.0, ["example-org/solar-bay-assembly"]),
    ("platform", "4 platform", "solar-bay-assembly", 0.0, ["example-org/org", "example-org/solar-bay-assembly"]),
    ("site", "5 site", "solar-bay-assembly", 0.0, []),
]
# The earlier cycle's shares, when the assembly venture had them.
EARLIER = {"rover-cell": 0.45, "field-placement": 0.20, "platform": 0.15, "site": 0.20}
WINDOW_USD = 2000.0
SLOT_HOURS = 672.0


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def make(now: float = None) -> dict:
    now = time.time() if now is None else now
    start = now - 2 * DAY
    earlier = start - 7 * DAY
    out = {k: [] for k in ("org_runs", "org_tasks", "org_turns", "org_sessions", "org_programs", "org_heartbeat", "org_kpis", "org_kpi_points")}
    runs = [  # spec number, program, title, state, dispatched (days from now), hours, cost, forecast, result, needs
        (601, "bay-cell", "Give the cell a working base: the bay, the arms, a fast landing check", "done", -1.6, 2.1, 6.40, 12, "The base builds and its check takes 40 s.", []),
        (602, "bay-cell", "Measure how fast a bay leaves the square", "done", -0.9, 0.6, 3.10, 8, "A bay leaves in 11 min at the slowest arm.", [601]),
        (603, "bay-cell", "Hold each module until its rivets are set", "executing", -0.1, 1.2, 2.20, 14, None, [602]),
        (611, "platform-health", "Count lint findings and the landing check's seconds on every commit", "done", -1.2, 0.8, 4.05, 9, "Both are measured from the first commit: 0 findings, 38 s.", []),
        (612, "platform-health", "Show each venture on its own tab", "partial", -0.4, 1.5, 7.80, 12, "Tabs by venture; screenshots still to do.", [611]),
        (501, "rover-cell", "Drive the rover to the tube within 2 cm", "done", -7.5, 3.0, 9.60, 14, "Within 1.4 cm on all 20 trials.", []),
        (502, "rover-cell", "Place each bay so its holes line up", "failed", -6.8, 0.2, 1.90, 26, "Stopped: the joint needs a stopper the design does not have.", [501]),
        (511, "platform", "Keep the process record of each run", "done", -8.0, 1.0, 3.80, 7, "Every run keeps its process record for 30 days.", []),
        (521, "field-placement", "Find what a real site leaves uncertain", "done", -5.5, 0.4, 1.90, 7, "Seven uncertainties, each with its basis.", []),
    ]
    for n, prog, title, st, at, hours, cost, expect, result, needs in runs:
        spec_id = "%d-%s" % (n, "-".join(title.lower().split()[:4]).replace(",", "").replace(":", ""))
        run_id = spec_id + "-r1"
        t = now + at * DAY
        ended = st != "executing"
        out["org_runs"].append({"run_id": run_id, "spec_id": spec_id, "program": prog, "title": title, "state": st,
                                "created_at": iso(t - 600), "dispatched_at": iso(t), "finished_at": iso(t + hours * 3600) if ended else None,
                                "cost_usd": cost, "cost_cap_usd": 2 * expect, "expect_usd": expect, "expect_hours": 3.0,
                                "elapsed_s": hours * 3600, "model": "opus", "result": result})
        out["org_tasks"].append({"spec_id": spec_id, "program": prog, "title": title,
                                 "status": {"executing": "running", "failed": "failed"}.get(st, st),
                                 "needs": ["%d-x" % d for d in needs], "runs": [run_id], "spent_usd": cost, "hours": hours,
                                 "expect_usd": expect, "expect_hours": 3.0, "result": result or ""})
    ids = {t["spec_id"].split("-")[0]: t["spec_id"] for t in out["org_tasks"]}
    for t in out["org_tasks"]:
        t["needs"] = [ids[d.split("-")[0]] for d in t["needs"]]
    out["org_tasks"].append({"spec_id": "604-tune-the-arms", "program": "bay-cell", "title": "Tune the arms' speed against the faults", "status": "planned",
                             "needs": [ids["603"]], "runs": [], "spent_usd": None, "hours": None, "expect_usd": 10, "expect_hours": 4, "result": ""})
    out["org_runs"].append({"run_id": "590-a-loose-probe-r1", "spec_id": "590-a-loose-probe", "program": None, "title": "A probe that names no program",
                            "state": "done", "created_at": iso(now - 1.0 * DAY), "dispatched_at": iso(now - 1.0 * DAY), "cost_usd": 0.80,
                            "expect_usd": 2, "elapsed_s": 600, "result": "Done."})
    turn = 400
    for prog, at, cost, did in [("bay-cell", -1.7, 1.20, "Planned the base and the first measure."), ("platform-health", -1.3, 0.90, "Wrote the lint task."),
                                ("bay-cell", -0.5, 0.70, "Approved the holding task."), ("rover-cell", -7.0, 1.10, "Reviewed the placement run.")]:
        turn += 1
        out["org_turns"].append({"turn": turn, "program": prog, "started_at": iso(now + at * DAY), "ended_at": iso(now + at * DAY + 900),
                                 "why": "a run ended", "outcome": "done", "cost_usd": cost, "model": "opus", "did": did})
        out["org_sessions"].append({"id": "s%d" % turn, "at": iso(now + at * DAY + 900), "kind": "turn", "program": prog, "model": "opus", "cost_usd": cost})
    out["org_sessions"].append({"id": "chat1", "at": iso(now - 0.3 * DAY), "kind": "chat", "program": None, "model": "opus", "cost_usd": 2.5})
    for win, shares in ((start, None), (earlier, EARLIER)):
        for key, name, venture, share, repos in PROGRAMS:
            if shares is not None and key not in shares and share == 0:
                continue
            u = shares.get(key, share) if shares is not None else share
            mine = [r for r in out["org_runs"] if r["program"] == key and win <= datetime.fromisoformat(r["dispatched_at"]).timestamp() < win + 7 * DAY]
            spent = round(sum(r["cost_usd"] for r in mine), 2)
            out["org_programs"].append({"window_start": iso(win), "window_end": iso(win + 7 * DAY), "program": key, "name": name,
                                        "usd_share": u, "slot_share": u, "share_usd": round(u * WINDOW_USD, 2), "share_slot_hours": round(u * SLOT_HOURS, 2),
                                        "spent_usd": spent, "committed_usd": spent + (5.0 if any(r["state"] == "executing" for r in mine) else 0.0),
                                        "runs_usd": spent, "turns_usd": 0.0, "slot_hours": round(sum(r["elapsed_s"] for r in mine) / 3600, 2),
                                        "running": sum(r["state"] == "executing" for r in mine), "queued": 0, "held": 0, "measure": None,
                                        "venture": venture, "repos": repos or None})
    out["org_heartbeat"].append({"at": iso(now - 120), "machine": "example-machine", "release": "0123456789abcdef", "loop": "loop: on",
                                 "programs": [p[0] for p in PROGRAMS]})
    for prog, kpi, name, unit, better, values in [
            ("bay-cell", "bay-seconds", "Seconds a bay takes to leave the square", "s", "lower", [900, 760, 660]),
            ("platform-health", "landing-check", "Seconds of the landing check", "s", "lower", [52, 38]),
            ("rover-cell", "placement-error", "Placement error", "cm", "lower", [3.1, 2.2, 1.4])]:
        out["org_kpis"].append({"program": prog, "kpi": kpi, "ord": 1, "tier": "P0", "name": name, "unit": unit, "better": better,
                                "description": "Made up for the fixture.", "series": None, "computed": None, "project": prog})
        back = 7.8 if prog == "rover-cell" else 1.8
        for i, v in enumerate(values):
            out["org_kpi_points"].append({"program": prog, "kpi": kpi, "series": "", "at": iso(now - (back - 0.5 * i) * DAY), "value": v,
                                          "run": None, "commit": hashlib.sha1(("%s %s %d" % (prog, kpi, i)).encode()).hexdigest(), "note": None})
    # Platform-health's own figures, computed from the ledger one a UTC day (org/health.py), two series for some.
    day0 = (int(now) // 86400) * 86400
    for ord_, (kpi, name, unit, series, rows) in enumerate([
            ("not_done", "Runs that did not end done", "runs", [("not_done", "Failed or partial"), ("stopped", "Stopped")], [(3, 1), (0, 0), (2, 1)]),
            ("memory_kills", "Processes killed for memory", "kills", [("oom", "Container (cgroup OOM)"), ("memwatch", "Node watcher (memwatch)")], [(5, 5), (0, 0), (1, 0)]),
            ("forecast_usd", "Dollars spent over forecast", "x", [("median", "Median"), ("worst", "Worst")], [(0.6, 1.4), (0.4, 0.9), (0.5, 2.5)]),
            ("idle_slot_hours", "Slot-hours idle while budget remained", "h", [], [(6.5,), (0.0,), (11.25,)])]):
        out["org_kpis"].append({"program": "platform-health", "kpi": kpi, "ord": 100 + ord_, "tier": "P1", "name": name, "unit": unit, "better": "lower",
                                "description": "Made up for the fixture.", "series": [{"id": i, "name": n} for i, n in series] or [{"id": "", "name": name}],
                                "computed": "day", "project": "ledger"})
        for d, vals in enumerate(rows):
            for (sid, _), v in zip(series or [("", "")], vals):
                out["org_kpi_points"].append({"program": "platform-health", "kpi": kpi, "series": sid, "at": iso(day0 + (d - 3) * 86400), "value": v,
                                              "run": None, "commit": "2026-12-%02d" % (d + 1), "note": "Made up for the fixture."})
    # The store reads newest first.
    out["org_programs"].sort(key=lambda p: p["window_start"], reverse=True)
    out["org_runs"].sort(key=lambda r: r["created_at"], reverse=True)
    return out


def without_ventures(data: dict) -> dict:
    """The same as a store from before ventures has it: no `venture` and `repos` on any row."""
    out = json.loads(json.dumps(data))
    for row in out["org_programs"]:
        row.pop("venture", None)
        row.pop("repos", None)
    return out


if __name__ == "__main__":
    data = make()
    if "--no-ventures" in sys.argv[2:]:
        data = without_ventures(data)
    with open(sys.argv[1], "w") as f:
        json.dump(data, f, indent=1)
