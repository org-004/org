"""The forecast note of `org task check`: what recent runs took against their forecasts, and what a draft's forecast
would be at those ratios. Evidence only: it never decides a number and never fails the check."""
from __future__ import annotations

import statistics
from typing import List, Optional

from . import health, spec, status
from .ledger import Ledger
from .util import read_text

RECENT = 20  # runs read per kind
MIN_RUNS = 5  # fewer than this and the scope widens (program, then all programs), then nothing


def _header(ledger: Ledger, cache: dict, spec_id, version) -> dict:
    key = (spec_id, version)
    if key not in cache:
        meta = {}
        if spec_id:
            sdir = ledger.spec_dir(spec_id)
            paths = [sdir / "spec.md"]
            if version:
                paths.insert(0, sdir / ("spec.v%s.md" % version))
            for p in paths:
                text = read_text(p)
                if text:
                    meta = spec.parse(text)[0]
                    break
        cache[key] = meta
    return cache[key]


def _pos(x) -> Optional[float]:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if x > 0 and x == x and x != float("inf") else None


def done_runs(ledger: Ledger) -> List[dict]:
    """One pass over the run records: every run that ended `done`, with its program, model, end time and ratios
    (None for a kind with no forecast or nothing spent). A record that cannot be read is left out."""
    out, cache = [], {}
    for run_id in ledger.run_ids():
        try:
            rec = ledger.run(run_id)
            v = status.run_view(ledger, run_id, None)
            row = {"dispatched_at": rec.get("dispatched_at"), "finished_at": v.get("finished_at"), "state": v.get("state"),
                   "elapsed_s": v.get("elapsed_s")}
            if row["state"] != "done":
                continue
            end = health.ended_at(row)
            if end is None:
                continue
            head = _header(ledger, cache, rec.get("spec_id"), rec.get("spec_version"))
            spent, forecast = _pos(v.get("cost_usd")), _pos(head.get("expect_usd"))
            took = _pos(row["elapsed_s"])
            if took is None and health._num(row["dispatched_at"]):
                took = _pos(end - float(row["dispatched_at"]))
            hours = _pos(head.get("expect_hours"))
            out.append({"end": end, "program": str(head.get("program") or rec.get("program") or ""), "model": str(head.get("model") or ""),
                        "usd": spent / forecast if spent and forecast else None,
                        "hours": took / 3600.0 / hours if took and hours else None})
        except Exception:  # noqa: BLE001  (an odd record: this run is left out)
            continue
    return out


def _basis(runs: List[dict], kind: str, program: str, model: str):
    """The runs a kind's figures come from: (ratios, scope words) or None when fewer than MIN_RUNS exist anywhere."""
    have = sorted((r for r in runs if r[kind] is not None), key=lambda r: r["end"], reverse=True)
    mine = [r for r in have if program and r["program"] == program][:RECENT]
    if len(mine) >= MIN_RUNS:
        scope, picked = "%s's" % program, mine
    else:
        picked = have[:RECENT]
        if len(picked) < MIN_RUNS:
            return None
        scope = ("all programs' (fewer than %d of %s's)" % (MIN_RUNS, program)) if program else "all programs'"
    n_all, label = len(picked), ""
    if model:
        same = [r for r in picked if r["model"] == model]
        if len(same) >= MIN_RUNS:
            picked, label = same, ", the %d on %s," % (len(same), model)
    return [r[kind] for r in picked], "%s last %d runs%s" % (scope, n_all, label)


def note(ledger: Ledger, header: dict, runs: Optional[List[dict]] = None) -> List[str]:
    """The lines (none, one or two) for a draft whose header is `header`."""
    runs = done_runs(ledger) if runs is None else runs
    program, model = str(header.get("program") or ""), str(header.get("model") or "")
    got = {}
    for kind in ("usd", "hours"):
        b = _basis(runs, kind, program, model)
        if b:
            got[kind] = b
    if not got:
        return []
    parts = {}
    for kind, (ratios, scope) in got.items():
        med, worst = statistics.median(ratios), max(ratios)
        mine = _pos(header.get("expect_" + kind))
        unit = "dollars" if kind == "usd" else "hours"
        parts[kind] = (scope, "median %.2fx of their %s" % (med, unit), "%.2fx" % worst,
                       (("$%.2f" if kind == "usd" else "%.2f h") % (mine * med)) if mine else None,
                       (("$%g" if kind == "usd" else "%g h") % mine) if mine else None)
    scopes = {p[0] for p in parts.values()}
    groups = [list(parts)] if len(scopes) == 1 else [[k] for k in parts]
    lines = []
    for g in groups:
        scope = parts[g[0]][0]
        line = "forecast: %s ended done took %s (worst %s)" % (scope, " and ".join(parts[k][1] if i == 0 else parts[k][1][len("median "):] for i, k in enumerate(g)), ", ".join(parts[k][2] for k in g))
        if all(parts[k][3] for k in g):
            line += "; at those ratios this draft's %s would be %s" % (" / ".join(parts[k][4] for k in g), " / ".join(parts[k][3] for k in g))
        lines.append(line)
    return lines
