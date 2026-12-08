"""The time cap, enforced from the host.

A run's `max_hours` is enforced first by its runner, inside the engineer's machine. When that
machine stalls (memory at its hard limit and the kernel reclaiming), the runner stalls with it and
its check fires late: run 073 had a 2-hour cap and ended after 10 hours. So the host enforces the
cap as well, from `dispatch.pump`, which runs whenever anything looks at the ledger.

What the host measures (`elapsed`) is the runner's own measure, carried forward on the host:

    used_s            the runner's `used_s` in the run's synced status.json: the time its
                      processes have run, without the gaps while none ran (a runner that died and
                      was resumed later is not charged for the gap)
  + heartbeat_age_s   how old that status.json was when it was synced, on the machine's own clock,
                      counted only while the sync found the runner's process alive: a runner whose
                      loop stalls still holds its slot, while a runner that is gone holds nothing
                      and is the plan's to resume
  + now - last_sync_at   the host's time since that sync: a machine that stops answering is charged

A healthy runner writes its status every 5 seconds, so for it the sum is its own `used_s` to
within seconds plus the time since the sync, which is real time it is still running: it can end
no healthy run before its runner's own cap would. A status.json from a runner older than this
module carries no `used_s`; for such a run its `elapsed_s` (wall time since its start) is taken
instead, unless the run was ever resumed, when it is left to its runner.

Past `max_hours` plus `host_cap.grace_min` (default 15 minutes, the room the runner's own report
turn needs) the host acts, each step after a fresh sync and only while the run is still not final:

  1. `over`: the first check that finds it past records the time. A check at least CONFIRM_S
     later that finds it still past goes on; a sync taken just as a suspended machine wakes cannot
     end a run on one look.
  2. `asked`: it asks as `org stop` does (`dispatch.stop`: STOP in the run's directory and a
     SIGTERM to the runner). A runner that answers records the run as stopped, sync copies it,
     and nothing more is done.
  3. `forced`: `host_cap.kill_after_min` (default 5 minutes) after asking, a run that is still not
     final is ended without its runner: the tail of its runner.log is copied while the machine can
     be read, the backend halts the machine (`Backend.halt`: `incus stop --force` for Incus), and
     the record is written as a runner would leave it, final, `partial` when the engineer had
     pushed or finished a milestone and `failed` otherwise, with an error that names the host's
     time cap. Its slot is free from there, the loop sees an ended run as for any other end, and
     the next pump deletes the machine as it deletes any finished run's (machines.after_finish).
     The mirrored files (status, report, events) are kept as the last sync left them.
"""
from __future__ import annotations

import json
import time
from typing import List, Optional, Tuple

from . import backends
from .backends import BackendError, for_machine
from .ledger import Ledger
from .runner import TERMINAL_STATES
from .transport import TransportError
from .util import fmt_dur, now, read_json, write_text

GRACE_MIN = 15  # host_cap.grace_min: how long past max_hours the host leaves a run to its runner
KILL_AFTER_MIN = 5  # host_cap.kill_after_min: how long after asking the host waits before it ends a run itself
CONFIRM_S = 60  # how long a run must stay past its cap and grace, over two checks, before it is asked
SYNC_TIMEOUT_S = 30  # how long a fresh sync of a run past its cap may take
# How long the pump waits for the run's lock: longer than any sync holds it (`sync.hold_bound`), since syncs stand off meanwhile.
LOCK_WAIT_S = 60  # `sync.hold_bound(sync.DEFAULT_TIMEOUT_S)` is 55 (`sync` is imported late, see `_one`); a test pins it
BY = "host_cap"  # the record's `ended_by` for a run ended here
FORCED_BY = "org stop --force"  # the `ended_by` of a run the manager ended from the host (dispatch.stop_force)


def settings(cfg: dict) -> Tuple[float, float]:
    """(grace, wait after asking) in seconds, from host_cap.grace_min and host_cap.kill_after_min.
    A value that is not a number at least zero is taken as its default."""
    section = (cfg or {}).get("host_cap") if isinstance(cfg, dict) else None
    section = section if isinstance(section, dict) else {}

    def minutes(key: str, default: float) -> float:
        v = section.get(key, default)
        return float(v) * 60 if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else default * 60

    return minutes("grace_min", GRACE_MIN), minutes("kill_after_min", KILL_AFTER_MIN)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def cap_s(status: dict) -> Optional[float]:
    """The run's time cap in seconds, from the caps its runner reports, or None without one."""
    caps = status.get("caps") if isinstance(status.get("caps"), dict) else {}
    hours = caps.get("max_hours")
    return float(hours) * 3600 if _num(hours) and hours > 0 else None


def elapsed(rec: dict, status: dict, t: float) -> Optional[float]:
    """The host's measure of how long the run has been running, as the module's docstring says;
    None when it cannot be measured fairly (no sync yet, or an older runner's run that was resumed)."""
    if not _num(rec.get("last_sync_at")):
        return None
    if _num(status.get("used_s")):
        used = float(status["used_s"])
    elif _num(status.get("elapsed_s")) and not rec.get("resumed_at"):
        used = float(status["elapsed_s"])
    else:
        return None
    age = float(rec.get("heartbeat_age_s") or 0) if rec.get("alive") is not False else 0.0
    return used + max(0.0, age) + max(0.0, t - float(rec["last_sync_at"]))


def _live(rec: dict) -> bool:
    """A run that holds a machine and has not ended: the only kind the host's cap is about."""
    if not rec or rec.get("final") or rec.get("machine_removed_at") or not rec.get("machine"):
        return False
    return rec.get("state") not in ("queued", "provisioning", "dispatch_failed") + TERMINAL_STATES


def look(ledger: Ledger, run_id: str, rec: dict, t: float) -> Optional[dict]:
    """Where a live run stands against the host's cap, or None when it has no cap or cannot be measured:
    {"elapsed_s", "cap_s", "over_s" (past the cap), "acts_at" (when the host's next step is due),
    "next" ("ask" or "end")}."""
    status = read_json(ledger.mirror_dir(run_id) / "status.json") or {}
    status = status if isinstance(status, dict) else {}
    cap, used = cap_s(status), elapsed(rec, status, t)
    if cap is None or used is None:
        return None
    grace, wait = settings(ledger.config())
    mark = rec.get(BY) if isinstance(rec.get(BY), dict) else {}
    if _num(mark.get("asked_at")):
        nxt, at = "end", float(mark["asked_at"]) + wait
    elif _num(mark.get("over_at")):
        nxt, at = "ask", float(mark["over_at"]) + CONFIRM_S
    else:
        nxt, at = "ask", t + (cap + grace - used)
    return {"elapsed_s": used, "cap_s": cap, "over_s": used - cap, "acts_at": at, "next": nxt,
            "past_grace": used > cap + grace}


def sentence(ledger: Ledger, run_id: str, rec: dict, t: Optional[float] = None) -> Optional[str]:
    """What `org status` says of a live run past its time cap: by how much, and when the host acts. None otherwise."""
    t = now() if t is None else t
    if not _live(rec):
        return None
    seen = look(ledger, run_id, rec, t)
    if not seen or seen["over_s"] <= 0:
        return None
    what = "asks it to stop" if seen["next"] == "ask" else "halts its machine"
    left = seen["acts_at"] - t
    return "past its time cap of %s by %s (as the host measures it); the host %s %s" % (
        fmt_dur(seen["cap_s"]), fmt_dur(seen["over_s"]), what, ("in %s" % fmt_dur(left)) if left > 0 else "at its next look")


def enforce(ledger: Ledger, log=lambda message: None) -> List[str]:
    """Take each live run past its cap and grace one step further. Returns the runs ended from the host.
    One run's trouble never stops the others' and nothing is raised."""
    ended = []
    for run_id in ledger.run_ids():
        try:
            if _one(ledger, run_id, log):
                ended.append(run_id)
        except Exception as e:  # noqa: BLE001  (the next pump looks again)
            log("%s: the host's time cap: %s: %s" % (run_id, type(e).__name__, e))
    return ended


def _one(ledger: Ledger, run_id: str, log) -> bool:
    from . import sync  # sync imports nothing of this module; the late import keeps the order of loading plain

    rec = ledger.run(run_id)
    if not _live(rec):
        return False
    first = look(ledger, run_id, rec, now())
    if not first or (not first["past_grace"] and not isinstance(rec.get(BY), dict)):
        return False
    # Decided again from a fresh sync: the record may be minutes old, and a runner that has ended
    # by itself meanwhile is left alone.
    rec = sync.sync_run(ledger, run_id, timeout=SYNC_TIMEOUT_S, slices=2) or rec
    # Syncs of the run (the plan's tick, `org sync`, the dashboard) follow one another on a slow machine,
    # each holding the lock for up to `sync.hold_bound`: they are told to stand off, as for a forced stop
    # (`sync.FORCE_MARK`), while this waits for it, so that a run that qualifies is not missed every pump.
    mark_file = ledger.run_dir(run_id) / sync.FORCE_MARK
    marked = not sync.force_marked(ledger, run_id)  # a stop's own mark is left to it
    if marked:
        try:
            write_text(mark_file, "%r\n" % time.time())
        except OSError:
            marked = False
    try:
        return _one_locked(ledger, run_id, log)
    finally:
        if marked:
            try:
                mark_file.unlink()
            except OSError:
                pass


def _one_locked(ledger: Ledger, run_id: str, log) -> bool:
    with ledger.run_lock(run_id, wait=LOCK_WAIT_S) as held:
        if not held:
            return False  # another process is pulling or resuming it: the next pump looks again
        rec = ledger.run(run_id)
        if not _live(rec):
            return False
        t = now()
        seen = look(ledger, run_id, rec, t)
        mark = dict(rec.get(BY)) if isinstance(rec.get(BY), dict) else {}
        if not seen or not seen["past_grace"]:
            if mark and not _num(mark.get("asked_at")):
                rec.pop(BY, None)  # back under (resumed, or measured again): nothing was asked
                ledger.save_run(run_id, rec)
            return False
        if not _num(mark.get("over_at")):
            mark.update(over_at=t, elapsed_s=round(seen["elapsed_s"], 1))
            rec[BY] = mark
            ledger.save_run(run_id, rec)
            log("%s: past its time cap and grace as the host measures it (%s); asked to stop in %ds unless it ends"
                % (run_id, fmt_dur(seen["elapsed_s"]), CONFIRM_S))
            return False
        if not _num(mark.get("asked_at")):
            if t - float(mark["over_at"]) < CONFIRM_S:
                return False
            try:
                said = _ask(ledger, run_id)
            except Exception as e:  # noqa: BLE001  (an ask that cannot be made is waited out all the same)
                said = "the request could not be made: %s" % str(e)[:300]
            mark.update(asked_at=t, asked=said[:300])
            rec[BY] = mark
            ledger.save_run(run_id, rec)
            log("%s: past its time cap; asked to stop (%s)" % (run_id, said[:200]))
            return False
        _, wait = settings(ledger.config())
        if t - float(mark["asked_at"]) < wait:
            return False
        return _force(ledger, run_id, rec, mark, seen, t, log)


def _ask(ledger: Ledger, run_id: str) -> str:
    from . import dispatch

    return dispatch.stop(ledger, run_id)


def _force(ledger: Ledger, run_id: str, rec: dict, mark: dict, seen: dict, t: float, log) -> bool:
    """End a run that did not stop when asked: halt its machine from outside and write its end."""
    cfg = ledger.config()
    try:
        said = halt_machine(ledger, run_id, rec, cfg)
    except (BackendError, TransportError, OSError) as e:
        mark["halt_error"] = {"error": str(e)[:400], "at": t}
        rec[BY] = mark
        ledger.save_run(run_id, rec)
        log("%s: could not be ended from the host, tried again at the next pump: %s" % (run_id, str(e)[:300]))
        return False
    state = "partial" if pushed(ledger, run_id) else "failed"
    mark.pop("halt_error", None)
    mark.update(forced_at=t, halted=said[:300], elapsed_s=round(seen["elapsed_s"], 1))
    error = ("the host's time cap: the run had run %s against a cap of %s and did not stop when asked %s ago, "
             "so the host ended it (%s)" % (fmt_dur(seen["elapsed_s"]), fmt_dur(seen["cap_s"]),
                                            fmt_dur(t - float(mark["asked_at"])), said[:200]))
    rec.update(state=state, final=True, finished_at=t, ended_by=BY, error=error, alive=False)
    rec[BY] = mark
    ledger.save_run(run_id, rec)
    log("%s: ended from the host as %s: %s" % (run_id, state, error))
    return True


def halt_machine(ledger: Ledger, run_id: str, rec: dict, cfg: dict) -> str:
    """End a run from outside, without the runner: keep the tail of its runner.log while the machine
    can be read, then have the backend halt the machine, or kill the runner's session through the
    transport where the backend has no halt. Says what was done; raises what the backend raises.
    Writes nothing on the record: the caller says how the run ended."""
    from . import dispatch

    machine = rec["machine"]
    dispatch._keep_runner_log(ledger, run_id, rec, cfg)  # while it can still be read; passes over any failure
    said = backends.get(cfg, machine.get("kind") or "").halt(machine, cfg)
    return _kill_session(rec, cfg) if said is None else said


def _kill_session(rec: dict, cfg: dict) -> str:
    """For a machine whose backend cannot halt it (ssh, local, a plugin's): kill the runner's whole
    session through the machine's transport, with SIGKILL, which nothing can refuse."""
    script = ('PID=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get(\'pid\',\'\'))" "%s/status.json" 2>/dev/null); '
              '[ -n "$PID" ] || { echo "no runner pid"; exit 0; }; SID=$(ps -o sid= -p "$PID" | tr -d " "); '
              '[ -n "$SID" ] && pkill -KILL -s "$SID"; kill -KILL "$PID" 2>/dev/null; echo "killed the session of $PID"'
              % rec["remote_dir"])
    return for_machine(rec["machine"], cfg).run(script, timeout=60).stdout.decode("utf-8", "replace").strip()


def pushed(ledger: Ledger, run_id: str) -> bool:
    """The rule for a run ended here: `partial` when its engineer had pushed (a `git push` in its
    copied events) or a milestone ended done or partial (the runner's own rule for a run that ends
    without a report); `failed` otherwise."""
    mirror = ledger.mirror_dir(run_id)
    status = read_json(mirror / "status.json") or {}
    ms = ((status.get("progress") or {}).get("milestones") or []) if isinstance(status, dict) else []
    if any(isinstance(m, dict) and m.get("outcome") in ("done", "partial") for m in ms):
        return True
    try:
        with open(mirror / "events.jsonl", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "git" not in line or "push" not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                for block in ((ev.get("message") or {}).get("content") or []) if isinstance(ev, dict) else []:
                    command = ((block.get("input") or {}).get("command") or "") if isinstance(block, dict) else ""
                    if isinstance(command, str) and "git push" in command:
                        return True
    except OSError:
        pass
    return False
