"""Programs: what the organization's work is divided into, and each one's share of a budget window.

The owner writes the shares in one table of the desk, `directives/allocations.md`:

    | Program | Share of inference dollars | Share of slot-hours | Venture |
    |---|---|---|---|
    | 1 rover-cell | 45% | 45% | solar-bay-assembly |

A program's key is its name without the number, as a slug (`rover-cell`). A spec names its program
in its header (`program: rover-cell`), and its runs carry it. A ledger whose desk has no such table
has no programs, and everything here answers as it did before programs existed: the queue is first
come, first served, and nothing is held.

A venture is a group of programs, the owner's division of the work above programs: the column
headed "Venture" (the fourth), as a slug. A table without that column, or a row with it empty,
puts the program under no named venture, and everything works as it did before ventures. A
program whose dollar share is 0% is paused; a venture all of whose programs are is paused.

The window is the weekly limit's, the only cycle there is. Of it, a program's share is:

  dollars     its share of the limit below the brake (`graph.pause_above_weekly_pct`), at the
              calibrated dollars per percent. It pays for the program's engineers and its manager's
              turns. A queued run whose forecast would take its program past this is held, and
              says so (`blocked`): moving share between programs is the owner's, by the table.
  slot-hours  its share of every slot of the pool for the seven days. Never held: a slot that a
              program leaves free goes to the others.

A free slot goes to the queued run of the program that has used the least of its share, counted
on whichever of the two it has used more of (`order`). What a run in flight is still forecast
to spend counts as used, so two runs of one program do not start side by side on the strength
of the same room.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import budget, spec
from .ledger import Ledger
from .runner import TERMINAL_STATES
from .util import now, read_json, read_text, slugify

WEEK_S = 7 * 86400
NONE = ""  # the key of work that names no program

_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_PCT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%\s*$")
_NUMBERED_RE = re.compile(r"^\s*\d+[.)]?\s+")


def path(ledger: Ledger) -> Path:
    return ledger.desk / "directives" / "allocations.md"


def parse(text: str) -> dict:
    """{"programs": [{"key", "name", "usd_share", "slot_share", "venture"}], "problems": [sentence]} from the
    first table whose header row's first cell is "Program". Shares are fractions of one; `venture`
    is the slug of the cell under the header "Venture", "" when there is no such column or the cell
    is empty. A row that cannot be read is a problem and no program; shares that sum to more than
    the whole are a problem."""
    programs: List[dict] = []
    problems: List[str] = []
    in_table = False
    venture_col: Optional[int] = None
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        m = _ROW_RE.match(line)
        if not m:
            if in_table:
                break  # the table has ended
            continue
        cells = [c.strip() for c in m.group(1).split("|")]
        if not in_table:
            in_table = cells[0].lower() == "program"
            venture_col = next((i for i, c in enumerate(cells) if i >= 3 and c.strip("*` ").lower() == "venture"), None)
            continue
        if all(re.match(r"^:?-+:?$", c) for c in cells if c):
            continue
        name = cells[0].strip("*` ")
        bare = _NUMBERED_RE.sub("", name).strip()
        key = slugify(bare, 40) if re.search(r"[A-Za-z0-9]", bare) else ""
        shares = [_PCT_RE.match(c) for c in cells[1:3]]
        if not key or len(cells) < 3 or not all(shares):
            problems.append("row %r: needs a name and two shares written as percentages" % line.strip())
            continue
        if any(p["key"] == key for p in programs):
            problems.append("program %s is listed twice" % key)
            continue
        cell = cells[venture_col].strip("*` ") if venture_col is not None and venture_col < len(cells) else ""
        programs.append({"key": key, "name": name, "usd_share": float(shares[0].group(1)) / 100.0,
                         "slot_share": float(shares[1].group(1)) / 100.0,
                         "venture": slugify(cell, 40) if re.search(r"[A-Za-z0-9]", cell) else ""})
    for field, label in (("usd_share", "dollars"), ("slot_share", "slot-hours")):
        total = sum(p[field] for p in programs)
        if total > 1.0 + 1e-9:
            problems.append("the shares of %s sum to %.0f%%, more than the window" % (label, total * 100))
    return {"programs": programs, "problems": problems}


def load(ledger: Ledger) -> dict:
    """`parse` of the desk's table, with "path" and "exists". No file: no programs and no problem."""
    text = read_text(path(ledger))
    out = parse(text or "")
    out.update(path=str(path(ledger)), exists=text is not None)
    if text is not None and not out["programs"] and not out["problems"]:
        out["problems"].append("no table with a Program column and rows was found")
    return out


def keys(ledger: Ledger) -> List[str]:
    return [p["key"] for p in load(ledger)["programs"]]


def of_run(ledger: Ledger, rec: dict) -> str:
    """The program a run belongs to: what its record carries, else its spec's header, else none."""
    if rec.get("program"):
        return str(rec["program"])
    meta = ledger.spec_meta(rec.get("spec_id") or "") or {}
    return str((meta.get("header") or {}).get("program") or NONE)


def opening(text: str, limit: int = 6000) -> str:
    """The part of a program's plan that an engineer is given: everything before the second
    heading of the second level, at most `limit` characters. The manager keeps what the program
    is for, its measure and where it stands there; the rest of the plan is the manager's."""
    marks = [m.start() for m in re.finditer(r"^## ", text or "", re.M)]
    cut = (text or "")[:marks[1]] if len(marks) > 1 else (text or "")
    return cut[:limit].rstrip() + "\n"


# ---------------------------------------------------------------- the window


def window(ledger: Ledger, t: Optional[float] = None) -> dict:
    """{"start", "end", "source", "early_reset", "ended_early"}: the budget window `t` falls in.

    Its start is the newest boundary at or before `t`, its end the first one after. The boundaries
    are the regular resets of the weekly limit (the newest reading's `resets_at`, give or take whole
    weeks) and the early resets recorded in the book (`budget.early_resets`), each from the first
    reading that showed it. `early_reset` is the record the window began at, if it began at one;
    `ended_early` the one it ends at, if any.

    "reading": the newest reading of the weekly limit says when it resets. "assumed": that reading's
    window has ended and nothing has been read since, so the reset is taken to come every seven
    days at the same hour. "rolling": no reading at all, so the last seven days (from an early
    reset, if one is recorded in them)."""
    t = now() if t is None else t
    return _window(ledger, t, False)


def window_before(ledger: Ledger, t: float) -> dict:
    """The window that ends at `t`, a boundary (`window`'s start): the one before it."""
    return _window(ledger, t, True)


def _grid(early: List[dict], t: float, reading: Optional[float], before: bool = False) -> Optional[float]:
    """The regular reset time whose grid holds at `t`: before an early reset that moved the regular
    reset, the one read before it; after the last, the newest reading's."""
    for rec in early:
        if rec["at"] > t or (before and rec["at"] >= t):
            held = (rec.get("before") or {}).get("resets_at")
            if isinstance(held, (int, float)):
                return held
            break
    return reading


def _window(ledger: Ledger, t: float, before: bool) -> dict:
    # `before`: the window that ends at `t` (boundaries < t start it, ones >= t end it)
    early = budget.early_resets(ledger)
    reading = (budget.weekly(ledger) or {}).get("resets_at")
    reading = reading if isinstance(reading, (int, float)) else None
    starts = [r for r in early if (r["at"] < t if before else r["at"] <= t)]
    ends = [r for r in early if (r["at"] >= t if before else r["at"] > t)]
    first_end = ends[0] if ends else None
    last_start = starts[-1] if starts else None
    grid = _grid(early, t, reading, before)
    if grid is None:
        start, end, source = t - WEEK_S, t, "rolling"
    else:
        # The reading's own window is kept as it is, as it always was; one that has ended is carried
        # forward by weeks. `before`: the first reset at or after `t` ends the window.
        if grid > t or (before and grid >= t):
            end = grid - ((grid - t) // WEEK_S) * WEEK_S if before else grid
        else:
            end = grid + (-((grid - t) // WEEK_S) if before else (t - grid) // WEEK_S + 1) * WEEK_S
        start = end - WEEK_S
        source = "reading" if end <= grid + 1e-6 else "assumed"
    began = None
    if last_start and last_start["at"] > start:
        start, began = last_start["at"], last_start
    ended = None
    if first_end and first_end["at"] < end and source != "rolling":
        end, ended = first_end["at"], first_end
    return {"start": start, "end": end, "source": source, "early_reset": began, "ended_early": ended}


def window_usd(ledger: Ledger) -> Optional[float]:
    """The dollars of one window that are there to share: the limit up to the brake. None until
    the dollars per percent are known."""
    rate = budget.usd_per_pct(ledger).get("value")
    if not rate:
        return None
    brake = float(((ledger.config().get("graph") or {}).get("pause_above_weekly_pct")) or 100)
    return float(rate) * min(100.0, max(0.0, brake))


def window_slot_hours(ledger: Ledger, win: Optional[dict] = None) -> float:
    """Every slot of the pool for the window's length: seven days, or less for one an early reset
    began or ended."""
    from . import dispatch  # here: dispatch imports this module

    win = win or window(ledger)
    length = win["end"] - win["start"]
    return sum(p["slots"] for p in dispatch.pool(ledger)) * max(0.0, length) / 3600.0


# ---------------------------------------------------------------- what each program has used


def _forecast_usd(header: dict) -> float:
    for key in ("expect_usd", "max_cost_usd"):
        if isinstance(header.get(key), (int, float)):
            return float(header[key])
    return 0.0


def tier_of(header: dict) -> str:
    """The tier a task's header names, upper-case: "P0", "P1", "P2", or "" for none (or an unknown one)."""
    tier = str((header or {}).get("tier") or "").strip().upper()
    return tier if tier in spec.TIERS else ""


def _run_row(ledger: Ledger, run_id: str, rec: dict, win: dict, t: float) -> Optional[dict]:
    """What one run adds to its program in this window; None for a run that adds nothing."""
    state = rec.get("state")
    if state in ("queued", "dispatch_failed") and not rec.get("dispatched_at"):
        return None
    began = rec.get("dispatched_at")
    if not isinstance(began, (int, float)):
        return None
    st = read_json(ledger.mirror_dir(run_id) / "status.json") or {}
    st = st if isinstance(st, dict) else {}
    skew = rec.get("clock_skew_s") or 0.0
    ended = rec.get("finished_at") or ((st.get("finished_at") + skew) if isinstance(st.get("finished_at"), (int, float)) else None)
    terminal = (st.get("state") or state) in TERMINAL_STATES or state in TERMINAL_STATES
    if terminal and not isinstance(ended, (int, float)):
        ended = rec.get("machine_removed_at") or rec.get("last_sync_at") or began
    until = ended if terminal else t
    if until <= win["start"] or began > win["end"]:
        return None
    cost = (st.get("cost") or {}).get("usd") if isinstance(st.get("cost"), dict) else None
    cost = float(cost) if isinstance(cost, (int, float)) else 0.0
    # A run is charged whole to the window it began in: its cost is one figure, not a series.
    spent = cost if began >= win["start"] else 0.0
    header = (ledger.spec_meta(rec.get("spec_id") or "") or {}).get("header") or {}
    committed = spent if terminal else (max(spent, _forecast_usd(header)) if began >= win["start"] else 0.0)
    hours = max(0.0, min(until, win["end"]) - max(began, win["start"])) / 3600.0
    return {"spent_usd": spent, "committed_usd": committed, "slot_hours": hours, "running": 0 if terminal else 1,
            "tier": tier_of(header)}


def usage(ledger: Ledger, t: Optional[float] = None, win: Optional[dict] = None) -> dict:
    """Shares against what was used, for this window (or for `win`, {"start", "end", "source"}, a
    window that has closed: org/audit.py reads the last one with `t` at its end):

    {"window": {...}, "window_usd": $ | None, "window_slot_hours": h, "problems": [...],
     "programs": [{"key", "name", "venture", "usd_share", "slot_share", "share_usd": $ | None, "share_slot_hours": h,
                   "runs_usd", "turns_usd", "spent_usd", "committed_usd", "slot_hours",
                   "tiers": {"P0" | "P1" | "P2" | "": {"spent_usd", "forecast_usd" held for runs in flight}},
                   "running", "queued", "held", "standing": used fraction of its share | None}],
     "unassigned": the same counts for work that names no program (no shares)}

    `spent_usd` is runs and manager turns; `committed_usd` adds what the runs in flight are still
    forecast to spend. `standing` is the larger of dollars committed and slot-hours used, each as
    a fraction of the program's share of it."""
    t = (now() if win is None else win["end"]) if t is None else t
    table = load(ledger)
    win = window(ledger, t) if win is None else win
    total_usd, total_hours = window_usd(ledger), window_slot_hours(ledger, win)

    def blank(key: str, name: str, usd_share: Optional[float], slot_share: Optional[float], venture: str = "") -> dict:
        return {"key": key, "name": name, "venture": venture, "usd_share": usd_share, "slot_share": slot_share,
                "share_usd": (usd_share * total_usd) if (usd_share is not None and total_usd is not None) else None,
                "share_slot_hours": (slot_share * total_hours) if slot_share is not None else None,
                "tiers": {tier: {"spent_usd": 0.0, "forecast_usd": 0.0} for tier in spec.TIERS + ("",)},
                "runs_usd": 0.0, "turns_usd": 0.0, "spent_usd": 0.0, "committed_usd": 0.0, "slot_hours": 0.0,
                "running": 0, "queued": 0, "held": 0, "standing": None}

    rows: Dict[str, dict] = {p["key"]: blank(p["key"], p["name"], p["usd_share"], p["slot_share"], p["venture"]) for p in table["programs"]}
    unassigned = blank(NONE, "(no program)", None, None)
    unassigned["chats_usd"] = 0.0  # of its sessions, the chats: the owner's conversations with the manager
    unassigned["parts"] = {}  # what the row holds, by `row_part`: {"group/program/kind": {"n": sessions, "usd": cost}}

    def row_of(key: str) -> dict:
        return rows.get(key, unassigned)

    for run_id in ledger.run_ids():
        rec = ledger.run(run_id)
        row = row_of(of_run(ledger, rec))
        if rec.get("state") == "queued":
            row["queued"] += 1
            if str(rec.get("queue_reason") or "").startswith(HELD_PREFIX):
                row["held"] += 1
            continue
        # A run that ended before the window began is not opened: most of a long ledger.
        # (`final` is set by the sync that copied the last of it, so that sync was after its end.)
        if rec.get("final") and isinstance(rec.get("last_sync_at"), (int, float)) and rec["last_sync_at"] <= win["start"]:
            continue
        got = _run_row(ledger, run_id, rec, win, t)
        if not got:
            continue
        row["runs_usd"] += got["spent_usd"]
        row["committed_usd"] += got["committed_usd"]
        row["tiers"][got["tier"]]["spent_usd"] += got["spent_usd"]
        row["tiers"][got["tier"]]["forecast_usd"] += got["committed_usd"] - got["spent_usd"]
        row["slot_hours"] += got["slot_hours"]
        row["running"] += got["running"]
    for entry in _sessions(ledger):
        at, cost = entry.get("at"), entry.get("cost_usd")
        if entry.get("kind") == "audit":
            continue  # the spend audit comes off the top of the window, out of every program's row and the unassigned one
        if isinstance(at, (int, float)) and win["start"] <= at <= win["end"] and isinstance(cost, (int, float)):
            row = row_of(str(entry.get("program") or NONE))
            row["turns_usd"] += float(cost)
            row["committed_usd"] += float(cost)
            if row is unassigned:
                if entry.get("kind") == "chat":
                    unassigned["chats_usd"] += float(cost)
                part = unassigned["parts"].setdefault("/".join(row_part(entry)), {"n": 0, "usd": 0.0})
                part["n"] += 1
                part["usd"] += float(cost)
    for row in list(rows.values()) + [unassigned]:
        row["spent_usd"] = row["runs_usd"] + row["turns_usd"]
        row["standing"] = _standing(row)
    return {"window": win, "window_usd": total_usd, "window_slot_hours": total_hours, "problems": table["problems"],
            "programs": [rows[p["key"]] for p in table["programs"]], "unassigned": unassigned}


def row_part(entry: dict) -> Tuple[str, str, str]:
    """(group, program, kind) of a manager session that is in the "(no program)" row, which says what it is.

    Groups, in the order a report lists them: `chat` (the owner's conversations with the manager),
    `program` (a session of a program the desk's allocations no longer name, or never named: its
    `program` is the name and its kind says turn, review or question), `none` (a turn, review or
    question that names no program) and `audit` (a spend audit recorded as a turn of no program, as
    audits were before kind `audit` came out of the rows; one of kind `audit` is left out of every row).
    """
    kind, program = str(entry.get("kind") or "other"), str(entry.get("program") or NONE)
    if kind == "chat":
        return "chat", NONE, kind
    if program:
        return "program", program, kind
    if kind == "turn" and str(entry.get("what") or "").endswith(": audit"):
        return "audit", NONE, kind
    return "none", NONE, kind


def _standing(row: dict) -> Optional[float]:
    parts = []
    if row.get("share_usd"):
        parts.append(row["committed_usd"] / row["share_usd"])
    if row.get("share_slot_hours"):
        parts.append(row["slot_hours"] / row["share_slot_hours"])
    return max(parts) if parts else None


def _sessions(ledger: Ledger) -> list:
    from . import manager  # here: the manager's module is not needed to parse a table

    return manager.sessions(ledger)


# ---------------------------------------------------------------- the queue

HELD_PREFIX = "held: program "


def blocked(ledger: Ledger, record: dict, used: Optional[dict] = None) -> Optional[str]:
    """`_blocked`, and a run whose program's share cannot be worked out waits and says why: a run
    is not started on a share nobody could read (never raises)."""
    try:
        return _blocked(ledger, record, used)
    except Exception as e:  # noqa: BLE001  (whatever it is, the run stays queued with the reason)
        return "%sshares could not be worked out (%s: %s)" % (HELD_PREFIX, type(e).__name__, e)


def _blocked(ledger: Ledger, record: dict, used: Optional[dict] = None) -> Optional[str]:
    """Why a queued run must wait for its program's share, as its `queue_reason`; None when it may
    start. Called by `dispatch.start` under the placement lock; it reads and never writes.

    Only a run of a program that has a share in dollars, in a window whose dollars are known, can
    be held: when what the program has committed plus this run's forecast (`expect_usd`, else its
    cost cap) is more than the share."""
    key = of_run(ledger, record)
    if not key:
        return None
    used = used or usage(ledger)
    row = next((p for p in used["programs"] if p["key"] == key), None)
    if not row or row.get("share_usd") is None:
        return None
    header = (ledger.spec_meta(record.get("spec_id") or "") or {}).get("header") or {}
    want = _forecast_usd(header)
    if row["committed_usd"] + want <= row["share_usd"] + 1e-9:
        return None
    return "%s%s has $%.2f of its $%.2f of this window spent or committed, and this run is forecast at $%.2f; the owner moves share in %s" % (
        HELD_PREFIX, key, row["committed_usd"], row["share_usd"], want, "directives/allocations.md")


def order(ledger: Ledger, queued: List[str], used: Optional[dict] = None) -> List[str]:
    """`_order`; when that cannot be worked out, the order of creation (never raises): the order
    is a preference, and nothing of it may keep a queued run from being offered a slot."""
    try:
        return _order(ledger, queued, used)
    except Exception:  # noqa: BLE001
        try:
            return sorted(queued, key=lambda r: ledger.run(r).get("created_at") or 0)
        except Exception:  # noqa: BLE001
            return list(queued)


def _order(ledger: Ledger, queued: List[str], used: Optional[dict] = None) -> List[str]:
    """The queued runs in the order a free slot is offered to them: the program that has used the
    least of its share first, a larger share before a smaller one at the same standing, and inside
    a program the oldest run first. Runs of no program come last, oldest first. With no programs
    this is the order of creation."""
    recs = {r: ledger.run(r) for r in queued}
    created = lambda r: recs[r].get("created_at") or 0  # noqa: E731
    used = used or (usage(ledger) if load(ledger)["programs"] else None)
    if not used or not used["programs"]:
        return sorted(queued, key=created)
    rank = {p["key"]: (p["standing"] if p["standing"] is not None else 0.0, -(p["usd_share"] or 0.0)) for p in used["programs"]}
    last = (float("inf"), 0.0)
    return sorted(queued, key=lambda r: (rank.get(of_run(ledger, recs[r]), last), created(r)))


# ---------------------------------------------------------------- for a person


def _usd(v: Optional[float]) -> str:
    return "—" if v is None else "$%s" % ("{:,.2f}".format(v) if v < 100 else "{:,.0f}".format(v))


def _when(t: float) -> str:
    import time

    return time.strftime("%a %b %-d %H:%M", time.localtime(t))


def _pct(u) -> str:
    return "%.0f%%" % (u * 100) if isinstance(u, (int, float)) else "?"


def lines(used: dict) -> List[str]:
    """`org program`: the window, then a row per program with its shares against what it used."""
    win = used["window"]
    note = {"reading": "", "assumed": " (assumed: no reading since the last reset)", "rolling": " (no reading of the limit yet: the last seven days)"}[win["source"]]
    early = win.get("early_reset")
    if early:
        b, a = early.get("before") or {}, early.get("after") or {}
        seen = (" (%s used → %s)" % (_pct(b.get("utilization")), _pct(a.get("utilization")))) if b and a else ""
        note += " (began at an early reset%s, %s)" % (seen, "recorded by hand" if early.get("by") == "hand" else "from the readings")
    if win.get("ended_early"):
        note += " (ended at an early reset)"
    left = max(0.0, win["end"] - now())
    out = ["Window: %s to %s%s, %dd%dh left · %s · %.0f slot-hours" % (
        _when(win["start"]), _when(win["end"]), note, int(left // 86400), int(left % 86400 // 3600),
        ("%s to share" % _usd(used["window_usd"])) if used["window_usd"] is not None else "dollars per 1% not known yet", used["window_slot_hours"])]
    for problem in used["problems"]:
        out.append("  ! allocations: %s" % problem)
    rows = [["PROGRAM", "SHARE", "DOLLARS", "OF WHICH TURNS", "IN FLIGHT", "SLOT-HOURS", "RUNNING", "QUEUED", "HELD"]]
    ventures = any(p.get("venture") for p in used["programs"])  # the column only when the table has ventures
    if ventures:
        rows[0].insert(1, "VENTURE")
    for p in used["programs"] + ([used["unassigned"]] if _any(used["unassigned"]) else []):
        venture = (p.get("venture") or "—") + (" (paused)" if p["usd_share"] == 0 else "") if p["usd_share"] is not None else ""
        shares = "—" if p["usd_share"] is None else "%.0f%% · %.0f%%" % (p["usd_share"] * 100, (p["slot_share"] or 0) * 100)
        rows.append([p["key"] or p["name"], shares,
                     "%s of %s" % (_usd(p["spent_usd"]), _usd(p["share_usd"])) if p["usd_share"] is not None else _usd(p["spent_usd"]),
                     _usd(p["turns_usd"]), _usd(max(0.0, p["committed_usd"] - p["spent_usd"])),
                     ("%.1f of %.0f" % (p["slot_hours"], p["share_slot_hours"])) if p["share_slot_hours"] is not None else "%.1f" % p["slot_hours"],
                     str(p["running"]), str(p["queued"]), str(p["held"])])
        if ventures:
            rows[-1].insert(1, venture)
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    out += ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    return out


def _any(row: dict) -> bool:
    return bool(row["spent_usd"] or row["slot_hours"] or row["running"] or row["queued"])


def line(used: dict) -> Optional[str]:
    """One line for `org status`; None in a ledger that has no programs."""
    if not used["programs"]:
        return None
    parts = []
    for p in used["programs"]:
        part = "%s %s/%s" % (p["key"], _usd(p["spent_usd"]), _usd(p["share_usd"]))
        if p["held"]:
            part += " (%d held)" % p["held"]
        parts.append(part)
    if _any(used["unassigned"]):
        parts.append("no program %s" % _usd(used["unassigned"]["spent_usd"]))
    return "Programs: " + " · ".join(parts)
