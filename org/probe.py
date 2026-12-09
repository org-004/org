"""The loop's own reading of the weekly limit, taken while the brake holds (R1 of spec 433).

A reading of the limit arrives only inside a running engineer's or manager's stream. While the brake
holds nothing starts, so none arrives; if the account's limit is reset early the brake would keep
holding on the last reading until the reset time written in it. So when the brake holds and the
reading it holds on is older than `loop.probe_after_min` minutes (default 30; 0 turns this off), the
loop asks the smallest model one word with the machine's own login (`claude -p`, no tools, no
session kept, a system prompt of a few words) and records the `rate_limit_event` it carries with
`budget.record_sample` under the run id `loop:probe`. At most one probe per interval, counted from
the last try, whether it worked or not. A probe that fails (no login, no network, no event, a
timeout) is logged and never stops the loop.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
from typing import Callable, List, Optional

from .ledger import Ledger

RUN_ID = "loop:probe"
DEFAULT_AFTER_MIN = 30.0
DEFAULT_MODEL = "haiku"
TIMEOUT_S = 90.0
MAX_USD = 0.02  # the CLI stops the call at this; a probe costs a fraction of a cent
SYSTEM_PROMPT = "Reply with the word ok."


def after_s(ledger: Ledger) -> float:
    """The interval, in seconds; 0 when probing is off. A value that is not a number is the default."""
    value = (ledger.config().get("loop") or {}).get("probe_after_min")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        value = DEFAULT_AFTER_MIN
    return max(float(value), 0.0) * 60.0


def command(ledger: Ledger) -> List[str]:
    """`claude -p` with nothing in it but the question: the smallest model, no tools, no skills, no
    settings, no saved session, a cost ceiling. The question goes on stdin."""
    from . import manager

    claude = manager._claude(ledger)
    if not claude:
        raise RuntimeError("the claude CLI is not on PATH")
    model = (ledger.config().get("loop") or {}).get("probe_model") or DEFAULT_MODEL
    return [claude, "-p", "--output-format", "stream-json", "--verbose", "--model", str(model),
            "--no-session-persistence", "--tools", "", "--system-prompt", SYSTEM_PROMPT,
            "--disable-slash-commands", "--setting-sources", "", "--max-budget-usd", "%g" % MAX_USD]


def held_reading_at(ledger: Ledger, limit_pct: float) -> Optional[float]:
    """When the newest reading the brake holds on was taken: the newest `at` among the weekly windows
    that are not stale and at or above the limit. None when none holds."""
    from . import budget

    found = [w.get("at") for w in (budget.windows(ledger) or {}).values()
             if isinstance(w, dict) and not w.get("stale") and isinstance(w.get("utilization"), (int, float))
             and w["utilization"] * 100.0 >= limit_pct]
    found = [a for a in found if isinstance(a, (int, float))]
    return max(found) if found else None


def read(ledger: Ledger) -> dict:
    """Run the probe and return the limit as `stream.normalize_rate_limit` shapes it. Raises when the
    call ends without a `rate_limit_event` carrying a weekly window."""
    from . import budget, manager, stream

    cmd = command(ledger)
    cwd = ledger.root / "loop" / "probe"
    cwd.mkdir(parents=True, exist_ok=True)
    env = manager.launch_env(ledger)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=str(cwd), env=env,
                            start_new_session=True)
    try:
        out, _ = proc.communicate(b"ok", timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise RuntimeError("no answer in %d s" % TIMEOUT_S)
    rate, cost, said = None, None, ""
    for raw in out.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "rate_limit_event":
            rate = stream.normalize_rate_limit(ev.get("rate_limit_info") or {})
        elif ev.get("type") == "result":
            cost, said = ev.get("total_cost_usd"), str(ev.get("result") or "")[:120]
    if not rate or not any(budget.is_weekly(n) for n in rate["windows"]):
        raise RuntimeError("the call carried no reading of the weekly limit%s" % ((": " + said) if said else ""))
    rate["probe_cost_usd"] = cost
    return rate


def maybe(ledger: Ledger, state: dict, now: float, log: Callable[[str], None], reader: Optional[Callable] = None) -> bool:
    """Step 1b of the loop's tick: take a reading when the brake holds on one older than the interval
    and none was tried in it. Changes `state` (`probe_at`, `probe_failed`); the caller writes it, and
    this writes it first when it is about to run the call. Returns whether a call was made. Never raises."""
    from . import budget, graph

    try:
        interval = after_s(ledger)
        if interval <= 0 or not graph.over_budget(ledger):
            return False
        held = held_reading_at(ledger, graph._setting(ledger, "pause_above_weekly_pct"))
        if held is None or now - held < interval:
            return False
        if isinstance(state.get("probe_at"), (int, float)) and 0 <= now - state["probe_at"] < interval:
            return False
        state["probe_at"] = now  # before the call: one that hangs or dies is not repeated by the next tick
        from .loop import _write_state

        _write_state(ledger, state)
    except Exception as e:  # noqa: BLE001
        log("loop: probe: %s: %s" % (type(e).__name__, e))
        return False
    try:
        rate = (reader or read)(ledger)
        rate["at"] = now
        budget.record_sample(ledger, {"rate_limit": rate}, RUN_ID)
        state.pop("probe_failed", None)
        week = (rate.get("windows") or {}).get("seven_day") or {}
        log("loop: probe: seven_day %s used%s" % (("%.0f%%" % (week["utilization"] * 100)) if isinstance(week.get("utilization"), (int, float)) else "?",
                                                   (", cost $%.4f" % rate["probe_cost_usd"]) if isinstance(rate.get("probe_cost_usd"), (int, float)) else ""))
    except Exception as e:  # noqa: BLE001
        state["probe_failed"] = "%s: %s" % (type(e).__name__, str(e)[:200])
        log("loop: probe failed: %s" % state["probe_failed"])
    return True
