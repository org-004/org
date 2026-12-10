"""`org stop` and `org stop --force` on a run whose container does not answer `incus exec`.

The container is the fake Incus's, told to hang every exec (`exec-stuck`), or to hang until it is
given more memory (`exec-stuck-until-memory`), as run 186-r1's did at its memory limit. The
timeouts of dispatch are shortened so that "no answer" takes a second, not a minute.
"""
import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, dispatch, hostcap, status  # noqa: E402
from org.transport import Incus, TransportError  # noqa: E402
from test_hostcap import POLITE, STUCK, HostCapCase  # noqa: E402

RUN = "186-stuck-r1"
STOP_SHIPPED_S = dispatch.STOP_TIMEOUT_S  # 60, before setUp shortens it


class StopForce(HostCapCase):
    def setUp(self):
        super().setUp()
        for name, value in (("STOP_TIMEOUT_S", 1), ("EXEC_WAIT_S", 3), ("FORCE_SYNC_S", 2), ("RUNNER_LOG_TIMEOUT_S", 1)):
            patch = mock.patch.object(dispatch, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        # The host's free memory is what this file says, never this machine's.
        self.meminfo = self.tmp / "meminfo"
        self.free(8192)

    def free(self, mib):
        self.meminfo.write_text("MemTotal:  16777216 kB\nMemAvailable:  %d kB\n" % (mib * 1024))
        patch = mock.patch.dict("os.environ", {"ORG_MEMINFO": str(self.meminfo)})
        patch.start()
        self.addCleanup(patch.stop)

    def stuck(self, runner=STUCK, memory="4096MiB", until_memory=False):
        name, rdir, proc = self.live(RUN, used_s=3600.0, runner=runner)
        box = self.root / name
        if memory:
            (box / "override.json").write_text(json.dumps({"expanded_config": {"limits.memory": memory}}))
        (box / ("exec-stuck-until-memory" if until_memory else "exec-stuck")).write_text("")
        return name, rdir

    def cli(self, force):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.cmd_stop(argparse.Namespace(home=str(self.ledger.root), run=RUN, force=force))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def sets(self, name):
        return [c for c in self.calls() if c[:2] == ["config", "set"] and name in c]

    def test_stop_says_the_runner_did_not_answer_and_what_to_do_and_leaves_the_record(self):
        name, _ = self.stuck()
        before = self.ledger.run(RUN)
        code, out, err = self.cli(force=False)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertIn("did not answer", err)
        self.assertIn("no answer within 1s", err)
        self.assertIn("org stop --force %s" % RUN, err)
        self.assertEqual(self.ledger.run(RUN), before)
        self.assertEqual(self.stops(name), [])

    def test_force_halts_a_container_that_does_not_answer_and_records_the_run_stopped(self):
        name, _ = self.stuck(memory=None)  # no limit to raise
        code, out, err = self.cli(force=True)
        self.assertEqual(code, 0, err)
        rec = self.ledger.run(RUN)
        self.assertEqual((rec["state"], rec["final"], rec["ended_by"]), ("stopped", True, "org stop --force"))
        self.assertIn("runner did not answer", rec["error"])
        self.assertIn("stopped " + name, rec["error"])
        self.assertEqual(len(self.stops(name)), 1)
        self.assertIn("--force", self.stops(name)[0])
        self.assertEqual(self.sets(name), [])
        self.assertFalse(self.holds_slot(RUN))
        self.assertEqual(status.run_view(self.ledger, RUN, None)["state"], "stopped")

    def answering(self):
        """The setUp's one-second wait for the runner's answer is how soon a stuck one is given up on. A runner that
        does answer must not be given up on because the machine is busy: its signal gets the shipped time."""
        patch = mock.patch.object(dispatch, "STOP_TIMEOUT_S", STOP_SHIPPED_S)
        patch.start()
        self.addCleanup(patch.stop)

    def test_force_on_a_run_the_normal_stop_reaches_only_stops_it_normally(self):
        self.answering()
        name, rdir, proc = self.live(RUN, used_s=60.0, runner=POLITE)
        out = dispatch.stop_force(self.ledger, RUN)
        self.assertIn("signalled %d" % proc.pid, out)
        self.assertEqual(self.stops(name), [])
        self.assertTrue((rdir / "STOP").exists())
        self.assertFalse(self.ledger.run(RUN).get("final"))
        self.assertNotIn("ended_by", self.ledger.run(RUN))

    def test_force_gives_a_starved_container_memory_and_stops_it_normally_when_it_answers(self):
        name, rdir = self.stuck(until_memory=True)
        said = []
        # The first signal goes unanswered (the container is starved) and is given up on after a second; once
        # memory is raised, the runner answers, and that signal gets the shipped time.
        signal = dispatch._signal_stop

        def after_the_first(ledger, rec):
            try:
                return signal(ledger, rec)
            finally:
                self.answering()

        with mock.patch.object(dispatch, "_signal_stop", after_the_first):
            out = dispatch.stop_force(self.ledger, RUN, log=said.append)
        self.assertEqual(len(self.sets(name)), 1)
        self.assertEqual(self.sets(name)[0][-2:], ["limits.memory", "6144MiB"])  # 2 GiB more than 4096MiB
        self.assertIn("raised from 4096 MiB to 6144 MiB", out)
        self.assertIn("the runner answered: signalled", out)
        self.assertEqual(self.stops(name), [])
        self.assertTrue((rdir / "STOP").exists())  # its working tree is still there to be read
        self.assertFalse(self.ledger.run(RUN).get("final"))
        self.assertTrue(any("did not answer" in m for m in said))

    def test_force_raises_by_what_the_host_can_spare_and_not_when_that_is_too_little(self):
        name, _ = self.stuck(until_memory=True)
        self.free(1024 + 300)  # 1324 free, 512 kept: 812 MiB more
        dispatch.stop_force(self.ledger, RUN)
        self.assertEqual(self.sets(name)[0][-1], "4908MiB")

    def test_force_halts_when_the_host_has_no_memory_to_spare(self):
        name, _ = self.stuck(until_memory=True)
        self.free(600)  # 88 MiB over the keep: nothing is raised
        out = dispatch.stop_force(self.ledger, RUN)
        self.assertEqual(self.sets(name), [])
        self.assertEqual(len(self.stops(name)), 1)
        self.assertEqual(self.ledger.run(RUN)["state"], "stopped")
        self.assertIn("ended from the host", out)

    def test_force_halts_when_the_container_still_does_not_answer_after_more_memory(self):
        name, _ = self.stuck()  # exec-stuck: memory does not cure it
        dispatch.stop_force(self.ledger, RUN)
        self.assertEqual(len(self.sets(name)), 1)
        self.assertEqual(len(self.stops(name)), 1)
        rec = self.ledger.run(RUN)
        self.assertEqual((rec["state"], rec["ended_by"]), ("stopped", hostcap.FORCED_BY))

    def test_a_halt_that_fails_leaves_the_record_as_it_was_and_says_so(self):
        name, _ = self.stuck(memory=None)
        with mock.patch.object(Incus, "stop", side_effect=TransportError("incus stop failed: busy")):
            code, out, err = self.cli(force=True)
        self.assertEqual(code, 1)
        self.assertIn("could not be halted", err)
        rec = self.ledger.run(RUN)  # what the sync before the halt wrote about the machine is not an end
        self.assertEqual((rec["state"], rec.get("final"), rec.get("ended_by")), ("executing", None, None))

    def test_force_on_a_run_that_has_ended_is_refused(self):
        self.stuck(memory=None)
        rec = self.ledger.run(RUN)
        rec.update(state="done", final=True)
        self.ledger.save_run(RUN, rec)
        with self.assertRaises(dispatch.DispatchError):
            dispatch.stop_force(self.ledger, RUN)
        self.assertEqual(self.calls() and [c for c in self.calls() if c[0] == "stop"], [])


if __name__ == "__main__":
    unittest.main()
