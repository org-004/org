"""The pump as a process of its own: what keeps the organization moving when nobody looks.

`dispatch.pump` starts queued runs, enforces the host's time cap, ticks the plan and the manager's
loop, measures and tears down. Until this module only the dashboard called it on a timer, so an
organization whose dashboard was down did nothing at all: on org-main no turn ran from 2026-11-28
18:16 to 2026-12-02 11:02, with `loop.idle_wake_h` set to 6, because the dashboard's unit had been
emptied and nothing else pumped.

`serve` is that timer by itself: `org pump --serve`, which `org up` installs as `org-pump.service`
(Restart=always). After every pass it stamps `<ledger>/pump.json`, so that the dashboard can leave
the pumping to it (`fresh`) and `org doctor` can say when it has stopped.

  pump.json   {"at": wall, "pid": int, "passes": int, "error": null | str}
              written by `serve` only, after each pass; `error` is the last pass's, if it raised.
"""
from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .ledger import Ledger
from .util import read_json, write_json

INTERVAL_S = 10.0  # between two passes, as the dashboard's loop had it
FRESH_S = 60.0  # a stamp younger than this means a pump service is at work
STALE_S = 600.0  # a stamp older than this means it has stopped (doctor)


def stamp_path(ledger: Ledger) -> Path:
    return ledger.root / "pump.json"


def stamped(ledger: Ledger) -> Optional[dict]:
    """The last stamp, or None when there is none or it cannot be read."""
    rec = read_json(stamp_path(ledger), None)
    if not isinstance(rec, dict) or isinstance(rec.get("at"), bool) or not isinstance(rec.get("at"), (int, float)):
        return None
    return rec


def age(ledger: Ledger, now: Optional[float] = None) -> Optional[float]:
    """Seconds since the last stamp, never negative (a clock set back counts as just now); None
    when nothing has ever stamped."""
    rec = stamped(ledger)
    if rec is None:
        return None
    return max(0.0, (time.time() if now is None else now) - float(rec["at"]))


def fresh(ledger: Ledger, now: Optional[float] = None, mine: Optional[int] = None) -> bool:
    """Whether another process has pumped as a service within `FRESH_S`. `mine` is the caller's
    pid: a stamp of its own does not count."""
    rec = stamped(ledger)
    if rec is None or (mine is not None and rec.get("pid") == mine):
        return False
    a = age(ledger, now)
    return a is not None and a <= FRESH_S


def one_pass(ledger: Ledger, log: Callable[[str], None] = lambda message: None) -> Optional[str]:
    """Pump, then sync every run that can still change. Returns None, or what went wrong; it never
    raises, because a bad machine must not stop the service."""
    from . import dispatch
    from .sync import sync_all

    try:
        dispatch.pump(ledger, log)  # a slot freed since the last pass goes to the next queued run
        sync_all(ledger)
        # What the owner reads in the desk (each program's graph, the scoreboard): once a minute,
        # only the files whose text changed, and never an error out of it.
        from . import board

        board.write_due(ledger, log)
        # What the chats held on this machine have cost since they were last recorded: every five minutes.
        from . import manager

        manager.record_chats_due(ledger)
        # What the ledger knows, copied to the database that outlives this machine: once a minute,
        # only the rows that changed, and only where a database is configured.
        from . import store

        store.sync_due(ledger, log)
        return None
    except Exception as e:  # noqa: BLE001
        return "%s: %s" % (type(e).__name__, e)


def serve(ledger: Ledger, interval: float = INTERVAL_S, passes: Optional[int] = None,
          stopping: Optional[threading.Event] = None, log: Callable[[str], None] = lambda message: None,
          clock: Callable[[], float] = time.time) -> int:
    """Pump every `interval` seconds until `stopping` is set, SIGTERM or SIGINT arrives, or
    `passes` passes have been made (None: for ever). Returns the number of passes made."""
    stopping = stopping or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, lambda *_: stopping.set())
            except (ValueError, OSError):  # not somewhere a handler can be set
                pass
    made = 0
    last_error = object()
    while not stopping.is_set() and (passes is None or made < passes):
        error = one_pass(ledger, log)
        made += 1
        if error != last_error:  # said once, not every ten seconds
            log("pump: %s" % error if error else "pump: ok")
            last_error = error
        try:
            write_json(stamp_path(ledger), {"at": clock(), "pid": os.getpid(), "passes": made, "error": error})
        except OSError as e:
            log("pump: the stamp could not be written: %s" % e)
        if passes is not None and made >= passes:
            break
        stopping.wait(max(0.0, float(interval)))
    return made
