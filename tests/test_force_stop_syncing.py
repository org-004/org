"""`org stop --force` of a run whose machine does not answer, while other processes keep syncing it.

The container is the fake Incus's, told to hang every exec (`exec-stuck`). A thread plays the
plan's tick, `org sync` and the dashboard: it syncs the run again the moment its last sync ends,
so the run's lock is never free for longer than it takes to open the file again. The stop that
exists for such a machine must still end the run, in a time that the sync's bound
(`sync.hold_bound`) and the stop's own timeouts set, and no sync may hold the lock longer than
that bound, even when the machine answers every slice and there is always another to copy.
"""
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import dispatch, hostcap, sync  # noqa: E402
from org.transport import Incus, Local, TransportError  # noqa: E402
from test_hostcap import STUCK, HostCapCase  # noqa: E402

RUN = "270-stuck-r2"
SYNC_TIMEOUT_S = 2      # the transport timeout of the syncer's calls
STOP_TIMEOUT_S = 1      # the force stop's own signal, and its wait for a runner that may answer
MARGIN_S = 10           # sync.HOLD_MARGIN_S as shipped
# What the machine may add to a bound before a test calls it broken: a process that waits for a CPU on a node at
# load 40+ is late by seconds. What these tests catch is a bound that is not kept at all (a transport that waits
# out its 600 s sleep, a sync that copies 200 slices of 0.2 s one after another), which is tens of seconds past
# every bound below, so the slack does not widen what a bound means.
LOAD_SLACK_S = 10


class Snapshot:
    """A transport whose machine answers every call after a pause, with one more slice of events: a
    slow link to a run with a long log, on which a sync that goes slice by slice never finishes."""

    def __init__(self, pause):
        self.pause, self.calls = pause, 0

    def run(self, script, input=None, timeout=120, check=True):
        time.sleep(min(self.pause, timeout))
        self.calls += 1
        out = json.dumps({"files": {}, "events": {"data": "{}\n", "offset": self.calls, "size": 10 ** 6}, "now": time.time(), "alive": True})
        return mock.Mock(stdout=out.encode(), returncode=0)


class ForceStopSyncing(HostCapCase):
    def setUp(self):
        super().setUp()
        for name, value in (("STOP_TIMEOUT_S", STOP_TIMEOUT_S), ("EXEC_WAIT_S", 3), ("FORCE_SYNC_S", 2),
                            ("RUNNER_LOG_TIMEOUT_S", 1), ("FORCE_LOCK_WAIT_S", sync_bound() + 2)):
            patch = mock.patch.object(dispatch, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        self.live_and_stuck()

    def live_and_stuck(self):
        name, self.rdir, proc = self.live(RUN, used_s=3600.0, runner=STUCK)
        self.box_name = name
        (self.root / name / "exec-stuck").write_text("")

    def test_a_forced_stop_is_not_shut_out_by_syncs_that_follow_one_another(self):
        done, syncs = threading.Event(), []

        def syncer():
            while not done.is_set():
                t = time.monotonic()
                sync.sync_run(self.ledger, RUN, timeout=SYNC_TIMEOUT_S, slices=6)
                syncs.append(time.monotonic() - t)

        thread = threading.Thread(target=syncer, daemon=True)
        thread.start()
        self.addCleanup(lambda: (done.set(), thread.join(30)))
        end = time.monotonic() + 10
        while time.monotonic() < end:  # the syncer has the lock before the stop is asked for
            with self.ledger.run_lock(RUN) as held:
                if not held:
                    break
            time.sleep(0.01)
        else:
            self.fail("the syncer never took the run's lock")

        t0 = time.monotonic()
        out = dispatch.stop_force(self.ledger, RUN)
        took = time.monotonic() - t0
        done.set()
        thread.join(30)

        rec = self.ledger.run(RUN)
        self.assertEqual((rec["state"], rec["final"], rec["ended_by"]), ("stopped", True, hostcap.FORCED_BY), out)
        self.assertEqual(len(self.stops(self.box_name)), 1, "the machine was halted once")
        self.assertFalse(self.holds_slot(RUN))
        # the signal's timeout, a sync in flight at most `hold_bound`, the copy of what can be read, the halt
        self.assertLess(took, STOP_TIMEOUT_S + sync_bound() + 2 + 5 + LOAD_SLACK_S, "a forced stop took %.1f s" % took)
        self.assertGreaterEqual(len(syncs), 1)

    def test_no_sync_holds_the_lock_longer_than_its_bound_when_every_slice_answers_slowly(self):
        link = Snapshot(pause=0.2)
        with mock.patch.object(sync, "HOLD_MARGIN_S", 2, create=True), mock.patch.object(sync, "for_machine", lambda *a, **k: link):
            t0 = time.monotonic()
            sync.sync_run(self.ledger, RUN, timeout=1, slices=200)
            held = time.monotonic() - t0
        self.assertLess(held, 1 + 2 + LOAD_SLACK_S, "one sync held the run's lock for %.1f s" % held)
        self.assertGreaterEqual(link.calls, 2, "it did copy more than one slice")
        with self.ledger.run_lock(RUN) as free:
            self.assertTrue(free)

    def test_a_call_to_a_machine_that_hangs_ends_at_its_timeout_and_one_sync_holds_the_lock_for_that_long_only(self):
        t0 = time.monotonic()
        with self.assertRaises(TransportError):
            Incus(self.box_name).run("true", timeout=1)
        self.assertLess(time.monotonic() - t0, 1 + 2 + LOAD_SLACK_S)
        t0 = time.monotonic()
        with self.assertRaises(TransportError):
            Local().run("sleep 30 & sleep 30", timeout=1)  # a child that keeps the output open does not keep the caller
        self.assertLess(time.monotonic() - t0, 1 + 2 + LOAD_SLACK_S)
        t0 = time.monotonic()
        rec = sync.sync_run(self.ledger, RUN, timeout=2, slices=6)
        self.assertLess(time.monotonic() - t0, 2 + MARGIN_S + LOAD_SLACK_S)
        self.assertFalse(rec["reachable"])

    def test_a_stale_mark_of_a_stop_that_died_does_not_stop_the_syncs(self):
        mark = self.ledger.run_dir(RUN) / ".force-stop"
        mark.write_text("%r\n" % (time.time() - 3600))
        self.assertFalse(sync.force_marked(self.ledger, RUN))
        mark.write_text("%r\n" % time.time())
        self.assertTrue(sync.force_marked(self.ledger, RUN))
        before = self.ledger.run(RUN)
        self.assertEqual(sync.sync_run(self.ledger, RUN, timeout=2), before, "a run being force-stopped is left alone")
        mark.unlink()


def sync_bound():
    return SYNC_TIMEOUT_S + MARGIN_S


if __name__ == "__main__":
    unittest.main()
