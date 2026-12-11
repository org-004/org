"""What the owner reads on GitHub: each program's task graph and one scoreboard, written by org.

Two kinds of file in the desk, both made from the ledger and never edited by hand:

  programs/<program>/graph.md   the program's tasks as a Mermaid diagram (an arrow from a task to
                                each task that needs its result, `after`) and a table: status,
                                forecast, what it took, the result in a sentence.
  scoreboard.md                 the budget window; each program's share against what it used;
                                the measure each program's plan states; how forecasts held;
                                how much of the slots were used; what the loop's turns cost.

A task is a spec whose header names the program: a draft in the desk that is not approved yet
("planned"), or an approved spec with its runs. `write` makes every file again and replaces only
those whose text changed, so that a desk with nothing new has nothing to commit. Nothing here
holds a time of writing for the same reason: every figure is of the ledger, not of the clock,
except those that say so. The pump service calls `write_due` once a minute; a session of the
manager commits the files with the rest of the desk.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from statistics import median
from typing import Dict, List, Optional

from . import programs, spec
from .ledger import Ledger
from .runner import TERMINAL_STATES
from .util import clip, now, read_json, read_text, write_text

EVERY_S = 60.0  # how often the pump service writes the files again
NOTE = "<!-- Written by org (org/board.py) from the ledger. Do not edit: the next pass replaces it. -->"

_last = {"at": 0.0}


def _usd(v) -> str:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return "—"
    return "$%s" % ("{:,.2f}".format(v) if abs(v) < 100 else "{:,.0f}".format(v))


def _hours(v) -> str:
    return "—" if not isinstance(v, (int, float)) or isinstance(v, bool) else ("%.1f h" % v)


def _cell(text) -> str:
    """Text that stands in one cell of a Markdown table."""
    return re.sub(r"\s+", " ", str(text or "")).replace("|", "\\|").strip()


def _label(text) -> str:
    """Text that stands inside a Mermaid node's quoted label."""
    return re.sub(r"[\"\[\]{}<>|`#]", " ", re.sub(r"\s+", " ", str(text or ""))).strip()


def _first_sentence(text: str, limit: int = 220) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    m = re.search(r"(?<=[.!?])\s", text)
    return clip(text[:m.start()] if m else text, limit)


# ---------------------------------------------------------------- tasks


def tasks(ledger: Ledger, key: str) -> List[dict]:
    """The tasks of program `key`, in the order of their ids:

    {"id", "title", "status", "tier": "P0" | "P1" | "P2" | "", "after": [spec ids], "expect_usd", "expect_hours", "spent_usd",
     "hours", "runs": [run ids], "result": a sentence or "", "draft": whether the desk holds its text,
     "repos": the repositories its header names}

    `status` is `planned` (a draft that is not approved), `approved` (approved, no run yet),
    `queued`, `held` (queued and held: by the plan, a person, or the program's share), `running`,
    or how its latest run ended: `done`, `partial`, `failed`, `stopped`."""
    out = []
    approved = set(ledger.approved_ids())
    for spec_id in ledger.spec_ids():
        meta = ledger.spec_meta(spec_id) if spec_id in approved else None
        if meta:
            header = meta.get("header") or {}
        else:
            header = spec.parse(read_text(ledger.draft_path(spec_id)) or "")[0]
        if str(header.get("program") or "") != key:
            continue
        after = []
        for ref in header.get("after") or []:
            try:
                after.append(ledger.resolve_spec(str(ref)))
            except LookupError:
                continue
        task = {"id": spec_id, "title": str(header.get("title") or (meta or {}).get("title") or spec_id), "status": "planned",
                "tier": programs.tier_of(header), "after": after, "expect_usd": header.get("expect_usd"), "expect_hours": header.get("expect_hours"),
                "spent_usd": None, "hours": None, "runs": [], "result": "", "draft": ledger.draft_path(spec_id).exists(),
                "repos": [str(r) for r in header.get("repos") or [] if isinstance(r, str)]}
        if meta:
            task["status"] = "approved"
            _add_runs(ledger, task)
        out.append(task)
    return out


def _add_runs(ledger: Ledger, task: dict) -> None:
    """What the task's runs did: the status and result of the latest, the cost and time of all."""
    spent, seconds = 0.0, 0.0
    for run_id in ledger.runs_for(task["id"]):
        rec = ledger.run(run_id)
        st = read_json(ledger.mirror_dir(run_id) / "status.json") or {}
        st = st if isinstance(st, dict) else {}
        task["runs"].append(run_id)
        cost = (st.get("cost") or {}).get("usd") if isinstance(st.get("cost"), dict) else None
        if isinstance(cost, (int, float)):
            spent += float(cost)
        if isinstance(st.get("elapsed_s"), (int, float)):
            seconds += float(st["elapsed_s"])
        state = rec.get("state")
        if state == "queued":
            hold = rec.get("paused") or rec.get("held") or str(rec.get("queue_reason") or "").startswith("held:")
            task["status"], task["result"] = ("held" if hold else "queued"), _first_sentence(rec.get("queue_reason") or "")
        elif state == "dispatch_failed":
            task["status"], task["result"] = "failed", _first_sentence(rec.get("error") or "the run could not be started")
        else:
            ended = state if state in TERMINAL_STATES else (st.get("state") if st.get("state") in TERMINAL_STATES else None)
            task["status"] = ended or "running"
            result = st.get("result") if isinstance(st.get("result"), dict) else {}
            task["result"] = _first_sentence(result.get("msg") or (rec.get("error") if ended else "") or "")
    if task["runs"]:
        task["spent_usd"], task["hours"] = spent, seconds / 3600.0


SHAPES = {"planned": ("(", ")"), "approved": ("(", ")"), "queued": ("[", "]"), "held": ("[", "]"), "running": ("[", "]"),
          "done": ("[", "]"), "partial": ("[", "]"), "failed": ("[", "]"), "stopped": ("[", "]")}
CLASSES = {"planned": "planned", "approved": "planned", "queued": "queued", "held": "held", "running": "running",
           "done": "done", "partial": "partial", "failed": "failed", "stopped": "failed"}
CLASS_DEFS = ["classDef planned fill:#f6f8fa,stroke:#8c959f,stroke-dasharray: 4 3,color:#24292f",
              "classDef queued fill:#ddf4ff,stroke:#54aeff,color:#24292f",
              "classDef held fill:#fff8c5,stroke:#d4a72c,color:#24292f",
              "classDef running fill:#54aeff,stroke:#0969da,color:#ffffff",
              "classDef done fill:#dafbe1,stroke:#2da44e,color:#24292f",
              "classDef partial fill:#fff1e5,stroke:#bc4c00,color:#24292f",
              "classDef failed fill:#ffebe9,stroke:#cf222e,color:#24292f"]


def graph_md(ledger: Ledger, key: str, name: str = "") -> str:
    """The text of `programs/<key>/graph.md`."""
    found = tasks(ledger, key)
    lines = ["# %s: task graph" % (name or key), "", NOTE, ""]
    if not found:
        return "\n".join(lines + ["No task names this program yet.", ""])
    counts: Dict[str, int] = {}
    for t in found:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    order = ["running", "queued", "held", "approved", "planned", "done", "partial", "failed", "stopped"]
    lines += ["%d task(s): %s." % (len(found), ", ".join("%d %s" % (counts[s], s) for s in order if counts.get(s))), "",
              "An arrow runs from a task to each task that needs its result. A dashed outline is a task that is planned and not yet approved.",
              "", "```mermaid", "flowchart LR"]
    ids = {t["id"] for t in found}
    for t in found:
        number = t["id"].split("-", 1)[0]
        left, right = SHAPES.get(t["status"], ("[", "]"))
        cost = (" · %s" % _usd(t["spent_usd"])) if t["spent_usd"] is not None else ((" · forecast %s" % _usd(t["expect_usd"])) if t["expect_usd"] else "")
        lines.append('  t%s%s"%s %s<br/>%s%s"%s:::%s' % (number, left, number, _label(clip(t["title"], 60)), t["status"], cost, right,
                                                         CLASSES.get(t["status"], "planned")))
    for t in found:
        for dep in t["after"]:
            # A task of another program is drawn as a plain node, so the edge has an end.
            if dep not in ids:
                lines.append('  t%s("%s, of another program")' % (dep.split("-", 1)[0], _label(dep)))
                ids.add(dep)
            lines.append("  t%s --> t%s" % (dep.split("-", 1)[0], t["id"].split("-", 1)[0]))
    lines += ["  " + d for d in CLASS_DEFS]
    # A column for the tier only once a task of the program has one: most do not.
    tiered = any(t["tier"] for t in found)
    lines += ["```", "", "| Task | %sStatus | Needs | Forecast | Took | Result |" % ("Tier | " if tiered else ""), "|---|%s---|---|---|---|---|" % ("---|" if tiered else "")]
    for t in found:
        number = t["id"].split("-", 1)[0]
        title = "[%s %s](../../drafts/%s.md)" % (number, _cell(t["title"]), t["id"]) if t["draft"] else "%s %s" % (number, _cell(t["title"]))
        forecast = " · ".join(x for x in (_usd(t["expect_usd"]) if t["expect_usd"] else "", _hours(t["expect_hours"]) if t["expect_hours"] else "") if x) or "—"
        took = "%s · %s" % (_usd(t["spent_usd"]), _hours(t["hours"])) if t["spent_usd"] is not None else "—"
        runs = (" (%d runs)" % len(t["runs"])) if len(t["runs"]) > 1 else ""
        lines.append("| %s | %s%s%s | %s | %s | %s | %s |" % (title, (t["tier"] or "—") + " | " if tiered else "", t["status"], runs, ", ".join(d.split("-", 1)[0] for d in t["after"]) or "—",
                                                           forecast, took, _cell(t["result"]) or "—"))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- the scoreboard

MEASURE_RE = re.compile(r"^\s*(?:[-*]\s*)?\**measure\**\s*:\s*(.+?)\s*$", re.I | re.M)


def measure(ledger: Ledger, key: str) -> str:
    """The measure a program's plan states: the first line of `programs/<key>/program.md` that
    begins "Measure:" (bold or in a list as well), with the lines its sentence wraps onto: those
    that follow, up to an empty line, a heading or the next list item, 400 characters at most.
    "" when the plan has none."""
    text = read_text(ledger.desk / "programs" / key / "program.md") or ""
    m = MEASURE_RE.search(text)
    if not m:
        return ""
    words = [m.group(1).strip("* ")]
    at = text.find("\n", m.end(1))  # the end of the measure's own line: the match itself may run over empty lines
    for line in (text[at + 1:].split("\n") if at >= 0 else []):
        if not line.strip() or re.match(r"\s*([-*+#]|\d+\.)\s", line):
            break
        words.append(line.strip())
    return clip(" ".join(w for w in words if w), 400)


def _ratios(ledger: Ledger, key: str, win: dict) -> dict:
    """How the forecasts of the program's runs that ended in this window held."""
    out = {"ended": 0, "done": 0, "partial": 0, "bad": 0, "cost": [], "hours": []}
    for run_id in ledger.run_ids():
        rec = ledger.run(run_id)
        if programs.of_run(ledger, rec) != key or not isinstance(rec.get("dispatched_at"), (int, float)):
            continue
        if rec["dispatched_at"] < win["start"] or rec["dispatched_at"] > win["end"]:
            continue
        st = read_json(ledger.mirror_dir(run_id) / "status.json") or {}
        st = st if isinstance(st, dict) else {}
        state = rec.get("state") if rec.get("state") in TERMINAL_STATES else (st.get("state") if st.get("state") in TERMINAL_STATES else None)
        if not state:
            continue
        out["ended"] += 1
        out["done" if state == "done" else ("partial" if state == "partial" else "bad")] += 1
        header = (ledger.spec_meta(rec.get("spec_id") or "") or {}).get("header") or {}
        cost = (st.get("cost") or {}).get("usd") if isinstance(st.get("cost"), dict) else None
        if isinstance(cost, (int, float)) and isinstance(header.get("expect_usd"), (int, float)) and header["expect_usd"] > 0:
            out["cost"].append(cost / header["expect_usd"])
        if isinstance(st.get("elapsed_s"), (int, float)) and isinstance(header.get("expect_hours"), (int, float)) and header["expect_hours"] > 0:
            out["hours"].append(st["elapsed_s"] / 3600.0 / header["expect_hours"])
    return out


def _apportion(values: List[float], total: float) -> List[str]:
    """`values`, which sum to `total`, as the strings `_usd` shows, rounded so that the shown cells add up to the
    shown total (largest remainder), whether it is shown in cents or, from $100, in dollars."""
    unit = 0.01 if abs(total) < 100 else 1.0
    exact = [v / unit + 1e-9 for v in values]
    cells = [int(x) for x in exact]
    short = int(round(total / unit)) - sum(cells)
    for i in sorted(range(len(exact)), key=lambda i: exact[i] - cells[i], reverse=True)[:max(0, short)]:
        cells[i] += 1
    return [_usd(c * unit) for c in cells]


TIER_COLUMNS = [("P0", "P0"), ("P1", "P1"), ("P2", "P2"), ("", "no tier")]


def _tier_section(used: dict) -> List[str]:
    """"Spend by tier": each program's dollars of this window by the tier of the task whose run spent them,
    its manager's turns (which have no tier), and what its runs in flight are still forecast to spend."""
    lines = ["", "## Spend by tier", "",
             "Dollars spent in this window, counted as in \"Shares against use\": a run in the window it began in, by the `tier` header of its task. "
             "The tiers and the manager's turns add up to Spent. `org` does not enforce tiers.", "",
             "| Program | %s | Manager turns | Spent | %s |" % (" | ".join(n for _, n in TIER_COLUMNS), " | ".join("Forecast held, %s" % n for _, n in TIER_COLUMNS)),
             "|---|%s" % ("---|" * (len(TIER_COLUMNS) * 2 + 2))]
    for p in used["programs"]:
        if p["usd_share"] is None:
            continue
        cells = _apportion([p["tiers"][k]["spent_usd"] for k, _ in TIER_COLUMNS] + [p["turns_usd"]], p["spent_usd"])
        held = [_usd(max(0.0, p["tiers"][k]["forecast_usd"])) for k, _ in TIER_COLUMNS]
        lines.append("| [%s](programs/%s/graph.md) | %s | %s | %s |" % (p["key"], p["key"], " | ".join(cells), _usd(p["spent_usd"]), " | ".join(held)))
    return lines


def scoreboard_md(ledger: Ledger, t: Optional[float] = None) -> str:
    """The text of `scoreboard.md`."""
    from . import loop

    t = now() if t is None else t
    used = programs.usage(ledger, t)
    win = used["window"]
    when = lambda x: time.strftime("%a %Y-%m-%d %H:%M", time.localtime(x))  # noqa: E731
    note = {"reading": "", "assumed": " (assumed: no reading of the limit since the last reset)",
            "rolling": " (no reading of the limit yet: the last seven days)"}[win["source"]]
    lines = ["# Scoreboard", "", NOTE, "",
             "Budget window: %s to %s%s. To share: %s and %.0f slot-hours." % (
                 when(win["start"]) if win["source"] != "rolling" else "seven days ago", when(win["end"]) if win["source"] != "rolling" else "now",
                 note, _usd(used["window_usd"]) if used["window_usd"] is not None else "dollars not known yet", used["window_slot_hours"]), ""]
    for problem in used["problems"]:
        lines += ["**The table of shares has a problem:** %s" % problem, ""]
    lines += ["## Shares against use", "",
              "| Program | Share | Spent | Of its dollars | Still forecast for runs in flight | Of which manager turns | Slot-hours | Running | Queued | Held |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    rows = used["programs"] + ([used["unassigned"]] if programs._any(used["unassigned"]) else [])
    for p in rows:
        share = "—" if p["usd_share"] is None else "%.0f%%" % (p["usd_share"] * 100)
        of = ("%.0f%% of %s" % (100.0 * p["spent_usd"] / p["share_usd"], _usd(p["share_usd"]))) if p.get("share_usd") else "—"
        hours = ("%.1f of %.0f" % (p["slot_hours"], p["share_slot_hours"])) if p["share_slot_hours"] is not None else "%.1f" % p["slot_hours"]
        link = "[%s](programs/%s/graph.md)" % (p["key"], p["key"]) if p["key"] else p["name"]
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %d | %d | %d |" % (
            link, share, _usd(p["spent_usd"]), of, _usd(max(0.0, p["committed_usd"] - p["spent_usd"])), _usd(p["turns_usd"]), hours,
            p["running"], p["queued"], p["held"]))
    lines += _tier_section(used)
    lines += ["", "## Measures", "", "As each program's plan states it (`programs/<program>/program.md`, the line that begins \"Measure:\").", "",
              "| Program | Measure |", "|---|---|"]
    for p in used["programs"]:
        lines.append("| [%s](programs/%s/program.md) | %s |" % (p["key"], p["key"], _cell(measure(ledger, p["key"])) or "not stated yet"))
    lines += ["", "## How forecasts held", "", "Runs dispatched in this window that have ended. A ratio is what the run took over what its task forecast; the median is shown.", "",
              "| Program | Ended | Done | Partial | Failed or stopped | Cost over forecast | Time over forecast |", "|---|---|---|---|---|---|---|"]
    for p in used["programs"]:
        r = _ratios(ledger, p["key"], win)
        lines.append("| %s | %d | %d | %d | %d | %s | %s |" % (p["key"], r["ended"], r["done"], r["partial"], r["bad"],
                                                              ("%.2f×" % median(r["cost"])) if r["cost"] else "—",
                                                              ("%.2f×" % median(r["hours"])) if r["hours"] else "—"))
    total_hours = sum(p["slot_hours"] for p in rows)
    lines += ["", "## Slots and turns", "",
              "- Slot-hours used in this window: %.1f of the window's %.0f." % (total_hours, used["window_slot_hours"])]
    try:
        cost = loop.window_cost(ledger, t)
        count = sum(1 for line in loop.turns(ledger) if isinstance(line.get("started_at"), (int, float)) and win["start"] <= line["started_at"] <= win["end"]
                    and not loop._is_audit(line))
        lines.append("- Manager turns started in this window: %d, costing %s." % (count, _usd(cost)))
    except Exception:  # noqa: BLE001  the loop's files cannot be read: the rest still stands
        lines.append("- Manager turns: not readable.")
    try:
        from . import audit

        n, spent = loop.audit_cost(ledger, t)
        cap = audit.cap_usd(ledger)
        lines.append("- The spend audit, off the top and in no program's row: %d started in this window, costing %s; its cap %s "
                     "(loop.audit_max_pct points of the limit)." % (n, _usd(spent), _usd(cap) if cap else "not known yet"))
    except Exception:  # noqa: BLE001
        lines.append("- The spend audit: not readable.")
    lines.append("- Chats with the manager in this window, on the machine that keeps this ledger: %s (tokens at list prices; a chat held "
                 "on another machine is not counted here)." % _usd(used["unassigned"].get("chats_usd") or 0.0))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- writing


def write(ledger: Ledger, t: Optional[float] = None) -> List[Path]:
    """Make every file again and replace those whose text changed; returns the paths replaced.
    Writes nothing in a ledger that has no programs."""
    table = programs.load(ledger)
    if not table["programs"]:
        return []
    wanted = {ledger.desk / "scoreboard.md": scoreboard_md(ledger, t)}
    for p in table["programs"]:
        wanted[ledger.desk / "programs" / p["key"] / "graph.md"] = graph_md(ledger, p["key"], p["name"])
    changed = []
    for path, text in wanted.items():
        if read_text(path) != text:
            write_text(path, text)
            changed.append(path)
    return changed


def write_due(ledger: Ledger, log=lambda message: None, every: float = EVERY_S) -> List[Path]:
    """`write`, at most once every `every` seconds in this process; never raises."""
    if time.monotonic() - _last["at"] < every and _last["at"]:
        return []
    _last["at"] = time.monotonic()
    try:
        return write(ledger)
    except Exception as e:  # noqa: BLE001  a view that cannot be written stops nothing
        log("board: %s: %s" % (type(e).__name__, e))
        return []
