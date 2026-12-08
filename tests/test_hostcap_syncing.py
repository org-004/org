"""The host's time cap (org/hostcap.py) on a run whose syncs follow one another.

The run is past its cap and grace and its machine does not answer, so every sync holds the run's lock
for as long as its calls take, and a new one starts the moment the last ended (the plan's tick,
`org sync`, the dashboard). The pump's step for the run needs that lock; it must get it all the same.
"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import hostcap, sync  # noqa: E402
from test_hostcap import HOUR, STUCK, HostCapCase  # noqa: E402

RUN = "271-stuck-r1"
SYNC_TIMEOUT_S = 2
MARGIN_S = 10
HOSTCAP_WAIT = getattr(hostcap, "LOCK_WAIT_S", 5)  # as shipped, before setUp changes it


class PumpSyncing(HostCapCase):
    def setUp(self):
        super().setUp()
        for name, value in (("LOCK_WAIT_S", SYNC_TIMEOUT_S + MARGIN_S + 2), ("SYNC_TIMEOUT_S", 1)):
            patch = mock.patch.object(hostcap, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        name, self.rdir, proc = self.live(RUN, used_s=2.25 * HOUR + 30, runner=STUCK)
        (self.root / name / "exec-stuck").write_text("")  # every exec hangs: each sync runs to its timeout

    def test_a_run_past_its_grace_is_acted_on_while_its_syncs_follow_one_another(self):
        done = threading.Event()

        def syncer():
            while not done.is_set():
                sync.sync_run(self.ledger, RUN, timeout=SYNC_TIMEOUT_S, slices=6)

        thread = threading.Thread(target=syncer, daemon=True)
        thread.start()
        self.addCleanup(lambda: (done.set(), thread.join(30)))
        end = time.monotonic() + 10
        while time.monotonic() < end:  # the syncer has the lock before the pump asks for it
            with self.ledger.run_lock(RUN) as held:
                if not held:
                    break
            time.sleep(0.01)
        else:
            self.fail("the syncer never took the run's lock")

        t0 = time.monotonic()
        hostcap.enforce(self.ledger)
        took = time.monotonic() - t0
        done.set()
        thread.join(30)

        mark = self.ledger.run(RUN).get("host_cap") or {}
        self.assertIn("over_at", mark, "the pump looked at the run and wrote what it found")
        self.assertLess(took, HOSTCAP_WAIT + 10, "the pump took %.1f s" % took)
        self.assertFalse((self.ledger.run_dir(RUN) / sync.FORCE_MARK).exists(), "the stand-off mark is removed")

    def test_the_pump_waits_longer_than_any_sync_holds_the_lock(self):
        self.assertGreater(HOSTCAP_WAIT, sync.hold_bound(sync.DEFAULT_TIMEOUT_S))

    def test_a_stop_marks_own_standoff_is_left_in_place(self):
        mark = self.ledger.run_dir(RUN) / sync.FORCE_MARK
        mark.write_text("%r\n" % time.time())
        hostcap.enforce(self.ledger)
        self.assertTrue(mark.exists(), "the mark of a forced stop under way is its own to remove")


if __name__ == "__main__":
    unittest.main()
