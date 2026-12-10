"""The time cap enforced from the host (org/hostcap.py), against the simulated `incus`.

Each run here has a container of the fake Incus with the run's directory in it and this package
beside it, so the sync that `hostcap` takes before each step is the real one. Its "runner" is a
small process on this machine whose pid is in the run's status.json: one that ignores the request
to stop, as run 073's stalled runner did, or one that stops when asked. The host's clock is moved
forward by patching `hostcap.now`; the run's own figures are what its status.json says.
"""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import dispatch, hostcap, loop, status, sync  # noqa: E402
from org.util import read_json, write_json  # noqa: E402
from test_incus import TEMPLATE, IncusCase  # noqa: E402

PREFIX = "org-eng-"
HOUR = 3600.0

# A runner that does not answer: SIGTERM is ignored and it never writes again.
STUCK = "import signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(600)\n"
# A runner that stops when asked: on SIGTERM it records the run as stopped, as the real one does, and exits.
POLITE = ("import json, os, signal, sys, time\n"
          "def stop(*_):\n"
          "    p = sys.argv[1]\n"
          "    st = json.load(open(p))\n"
          "    st.update(state='stopped', phase='finished', finished_at=time.time(), heartbeat_at=time.time())\n"
          "    open(p + '.new', 'w').write(json.dumps(st))\n"
          "    os.replace(p + '.new', p)\n"
          "    sys.exit(0)\n"
          "signal.signal(signal.SIGTERM, stop)\n"
          "time.sleep(600)\n")


class HostCapCase(IncusCase):
    def setUp(self):
        super().setUp()
        self.offset = 0.0
        for module in (hostcap, status):  # sync keeps the real clock: the host's time since a sync is the offset
            clock = mock.patch.object(module, "now", lambda: time.time() + self.offset)
            clock.start()
            self.addCleanup(clock.stop)

    def live(self, run_id, used_s, heartbeat_age_s=3.0, runner=STUCK, max_hours=2, wall_s=None, **fields):
        """A live run as sync sees it: its container running, its status.json saying `used_s`
        and a heartbeat `heartbeat_age_s` old, and its runner process alive."""
        name = PREFIX + run_id
        self.container(name, running=True)
        rdir = self.box(name) / "home" / "org-runs" / run_id
        (rdir / ".org").mkdir(parents=True)
        os.symlink(ROOT / "org", rdir / ".org" / "org")
        (rdir / "report.md").write_text("# a report the engineer had begun\n")
        (rdir / "runner.log").write_text("12:00:00  run %s\n14:31:06  $ timeout 590 bash -c ...\n" % run_id)
        proc = subprocess.Popen([sys.executable, "-c", runner, str(rdir / "status.json"), str(self.tmp)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        t = time.time()
        wall = used_s + heartbeat_age_s if wall_s is None else wall_s
        write_json(rdir / "status.json", {
            "run_id": run_id, "state": "executing", "phase": "executing", "pid": proc.pid, "caps": {"max_hours": max_hours},
            "started_at": t - wall, "elapsed_s": wall - heartbeat_age_s, "heartbeat_at": t - heartbeat_age_s,
            "used_s": used_s, "progress": {"done": 0, "total": 0, "milestones": []}})
        rec = {"run_id": run_id, "spec_id": run_id.rsplit("-r", 1)[0], "state": "executing", "created_at": t - wall,
               "dispatched_at": t - wall, "remote_dir": dispatch.remote_dir(run_id), "events_offset": 0,
               "machine": {"kind": "incus", "name": name, "base": TEMPLATE, "node": "vm"}}
        rec.update(fields)
        self.ledger.run_dir(run_id).mkdir(parents=True, exist_ok=True)
        self.ledger.save_run(run_id, rec)
        rec = sync.sync_run(self.ledger, run_id)
        self.assertTrue(rec.get("reachable") and rec.get("alive"), rec)
        return name, rdir, proc

    def holds_slot(self, run_id):
        return dispatch.node_load(self.ledger).get(("incus", "vm"), 0) > 0 and run_id in dispatch.active(self.ledger)

    def stops(self, name):
        return [c for c in self.calls() if c[0] == "stop" and c[-1] == name]

    def pump_until_final(self, run_id, step_s=60.0, limit_s=3600.0):
        """Pump once a host minute from now, as the dashboard and the loop do, until the run is
        final. Returns the host seconds that took."""
        start = self.offset
        while self.offset - start <= limit_s:
            dispatch.pump(self.ledger)
            if self.ledger.run(run_id).get("final"):
                return self.offset - start
            self.offset += step_s
        self.fail("%s was not ended within %ds of host time: %s" % (run_id, limit_s, self.ledger.run(run_id)))


class HostCap(HostCapCase):
    def test_a_run_past_its_cap_and_grace_whose_runner_does_not_answer_is_ended_from_the_host_and_its_slot_freed(self):
        run_id = "073-stalled-r1"
        # Run 073's shape: the runner's own used_s is under the cap (1.5 h of 2 h), but its status
        # has not been written for half an hour while its process is alive. The host's measure is
        # exactly the cap now.
        name, rdir, proc = self.live(run_id, used_s=1.5 * HOUR, heartbeat_age_s=0.5 * HOUR)
        self.assertTrue(self.holds_slot(run_id))
        began = time.monotonic()
        took = self.pump_until_final(run_id)
        wall = time.monotonic() - began
        # Grace 15 min, then a confirming look a minute later that asks, then 5 min for an answer.
        self.assertEqual(took, 21 * 60, "from the cap to the freed slot, in host time")
        rec = self.ledger.run(run_id)
        self.assertEqual((rec["state"], rec["final"], rec["ended_by"]), ("failed", True, "host_cap"))
        self.assertIn("the host's time cap", rec["error"])
        mark = rec["host_cap"]
        # The marks are host time: the simulated minutes plus the real seconds the pumps took, which on a
        # loaded host (the suite's workers side by side beside engineers) run to several.
        self.assertAlmostEqual(mark["asked_at"] - mark["over_at"], 60.0, delta=30)
        self.assertAlmostEqual(mark["forced_at"] - mark["asked_at"], 300.0, delta=30)
        self.assertEqual(mark["asked"], "signalled %d" % proc.pid, "it was asked first, as `org stop` asks")
        self.assertIsNone(proc.poll(), "the stand-in ignored the request, as the stalled runner did")
        self.assertEqual(self.stops(name), [["stop", "-q", "--force", name]], "halted once, from outside")
        self.assertFalse(self.holds_slot(run_id), "the slot is free")
        self.assertEqual(loop._condition(self.ledger, dict(rec, run_id=run_id))[0], "failed", "the loop sees an end")
        # The same pump deleted the finished run's machine, as for any end; what was copied stays.
        self.assertFalse(self.box(name).exists())
        mirror = self.ledger.mirror_dir(run_id)
        self.assertIn("begun", (mirror / "report.md").read_text())
        self.assertIn("14:31:06", (mirror / "runner.log").read_text())
        view = status.run_view(self.ledger, run_id, None)
        self.assertEqual((view["state"], view["terminal"]), ("failed", True))
        self.assertIn("the host's time cap", view["end_reason"])
        # The 21 minutes are stepped on a virtual clock: a test that waited them out would take over a thousand
        # seconds, so the bound is a tenth of that, which a node at load 100 keeps.
        self.assertLess(wall, 120, "the test itself")
        print("\n  host time from cap to freed slot: %ds; test wall time %.1fs" % (took, wall), file=sys.stderr)

    def test_a_run_inside_its_cap_is_left_alone(self):
        run_id = "201-inside-r1"
        name, rdir, proc = self.live(run_id, used_s=1.0 * HOUR)
        for self.offset in (0.0, 30 * 60.0, 74 * 60.0):  # 1h, 1h30, 2h14 by the host's measure
            dispatch.pump(self.ledger)
        rec = self.ledger.run(run_id)
        self.assertNotIn("host_cap", rec)
        self.assertFalse(rec.get("final"))
        self.assertFalse((rdir / "STOP").exists())
        self.assertEqual(self.stops(name), [])
        self.assertTrue(self.holds_slot(run_id))
        self.assertIn("the host asks it to stop in", " ".join(status.run_view(self.ledger, run_id, None)["warnings"]),
                      "past the cap and inside the grace, it is shown")
        self.offset = 0.0
        self.assertIsNone(status.run_view(self.ledger, run_id, None)["host_cap"])

    def test_a_resumed_run_whose_used_time_is_under_the_cap_is_left_alone_though_its_wall_time_is_over(self):
        run_id = "202-resumed-r1"
        # Started 10 hours ago, its runner dead for most of them, resumed a minute ago: it has used 1 hour.
        name, rdir, proc = self.live(run_id, used_s=1.0 * HOUR, wall_s=10 * HOUR, resumed_at=time.time() - 60)
        self.assertGreater(read_json(self.ledger.mirror_dir(run_id) / "status.json")["elapsed_s"], 9 * HOUR)
        for self.offset in (0.0, 60.0, 600.0):
            dispatch.pump(self.ledger)
        rec = self.ledger.run(run_id)
        self.assertNotIn("host_cap", rec)
        self.assertFalse(rec.get("final") or (rdir / "STOP").exists() or self.stops(name))

    def test_a_resumed_run_of_an_older_runner_without_used_time_is_left_to_its_runner(self):
        run_id = "203-older-r1"
        name, rdir, proc = self.live(run_id, used_s=1.0 * HOUR, wall_s=10 * HOUR, resumed_at=time.time() - 60)
        st = read_json(rdir / "status.json")
        st.pop("used_s")
        write_json(rdir / "status.json", st)
        sync.sync_run(self.ledger, run_id)
        rec = self.ledger.run(run_id)
        self.assertIsNone(hostcap.elapsed(rec, read_json(self.ledger.mirror_dir(run_id) / "status.json"), time.time()))
        dispatch.pump(self.ledger)
        self.assertNotIn("host_cap", self.ledger.run(run_id))

    def test_a_runner_that_is_gone_is_not_charged_for_the_age_of_its_last_status(self):
        rec = {"last_sync_at": 1000.0, "heartbeat_age_s": 5 * HOUR, "alive": False}
        self.assertEqual(hostcap.elapsed(rec, {"used_s": HOUR}, 1010.0), HOUR + 10)
        self.assertEqual(hostcap.elapsed(dict(rec, alive=True), {"used_s": HOUR}, 1010.0), 6 * HOUR + 10)
        self.assertIsNone(hostcap.elapsed({}, {"used_s": HOUR}, 1010.0), "never synced")

    def test_a_run_that_stops_on_the_first_request_is_not_force_ended(self):
        run_id = "204-polite-r1"
        name, rdir, proc = self.live(run_id, used_s=2.25 * HOUR + 30, runner=POLITE)
        dispatch.pump(self.ledger)
        self.assertIn("over_at", self.ledger.run(run_id)["host_cap"])
        self.offset = 60.0
        dispatch.pump(self.ledger)  # asks
        self.assertEqual(proc.wait(timeout=10), 0, "the runner stopped when asked")
        self.offset = 120.0
        dispatch.pump(self.ledger)  # syncs the run's own end
        rec = self.ledger.run(run_id)
        self.assertEqual((rec["state"], rec.get("final")), ("stopped", True))
        self.assertNotIn("forced_at", rec["host_cap"])
        self.assertNotIn("ended_by", rec)
        for self.offset in (420.0, 900.0):
            dispatch.pump(self.ledger)
        self.assertEqual(self.stops(name), [], "never halted from the host")
        self.assertNotIn("forced_at", self.ledger.run(run_id)["host_cap"])

    def test_a_run_found_past_on_one_look_only_is_not_asked(self):
        run_id = "205-one-look-r1"
        name, rdir, proc = self.live(run_id, used_s=1.0 * HOUR, heartbeat_age_s=1.3 * HOUR)
        dispatch.pump(self.ledger)
        self.assertIn("over_at", self.ledger.run(run_id)["host_cap"])
        # The runner writes again (a machine that was suspended has woken): its measure is back under.
        st = read_json(rdir / "status.json")
        st.update(heartbeat_at=time.time(), used_s=1.0 * HOUR + 5)
        write_json(rdir / "status.json", st)
        self.offset = 60.0
        dispatch.pump(self.ledger)
        self.assertNotIn("host_cap", self.ledger.run(run_id))
        self.assertFalse((rdir / "STOP").exists())

    def test_status_says_a_run_is_past_its_cap_and_when_the_host_acts(self):
        run_id = "206-shown-r1"
        name, rdir, proc = self.live(run_id, used_s=2.0 * HOUR + 120)
        view = status.run_view(self.ledger, run_id, None)
        self.assertIn("past its time cap of 2h00m by 2m", " ".join(view["warnings"]))
        self.assertIn("the host asks it to stop in 12m", " ".join(view["warnings"]))
        self.offset = 15 * 60.0
        dispatch.pump(self.ledger)
        self.offset += 60.0
        dispatch.pump(self.ledger)
        self.offset += 61.0
        view = status.run_view(self.ledger, run_id, None)
        self.assertIn("the host halts its machine in 3m5", " ".join(view["warnings"]))
        self.assertEqual(view["host_cap"]["next"], "end")
        self.assertIn("halts its machine in", status.render(status.collect(self.ledger), width=300))


class Rules(unittest.TestCase):
    def test_settings_default_to_fifteen_and_five_minutes_and_refuse_what_is_not_a_number(self):
        self.assertEqual(hostcap.settings({}), (900.0, 300.0))
        self.assertEqual(hostcap.settings({"host_cap": {"grace_min": 30, "kill_after_min": 1.5}}), (1800.0, 90.0))
        self.assertEqual(hostcap.settings({"host_cap": {"grace_min": "x", "kill_after_min": -1}}), (900.0, 300.0))
        self.assertEqual(hostcap.settings({"host_cap": None}), (900.0, 300.0))

    def test_a_run_ended_from_the_host_is_partial_when_its_engineer_had_pushed_or_finished_a_milestone(self):
        import tempfile
        from org.ledger import Ledger

        ledger = Ledger(Path(tempfile.mkdtemp(prefix="org-hostcap-")))
        mirror = ledger.mirror_dir("301-x-r1")
        mirror.mkdir(parents=True)
        self.assertFalse(hostcap.pushed(ledger, "301-x-r1"))
        push = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                              "input": {"command": "git push -u origin org/301"}}]}}
        (mirror / "events.jsonl").write_text(json.dumps({"type": "system"}) + "\nnot json git push\n" + json.dumps(push) + "\n")
        self.assertTrue(hostcap.pushed(ledger, "301-x-r1"))
        (mirror / "events.jsonl").unlink()
        write_json(mirror / "status.json", {"progress": {"milestones": [{"outcome": "partial"}]}})
        self.assertTrue(hostcap.pushed(ledger, "301-x-r1"))


if __name__ == "__main__":
    unittest.main()
