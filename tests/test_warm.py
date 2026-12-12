"""The cache warm (org/warm.py), with the simulated `incus`: each machine's cache is filled with the newest
`main` by a command run in a container from the engineers' template, in slots no run needs.

The command is a script of the repository that appends what it saw to a file of this test's, so that
"was warmed" is what a container really ran, with the cache's address as the engineer's Bazel would read it.
"""
import io
import json
import socket
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from org import cli, dispatch, kpi, power, warm  # noqa: E402
from org.util import write_json  # noqa: E402
from test_cache import CARD, network  # noqa: E402
from test_incus import TEMPLATE, IncusCase  # noqa: E402

CACHE = "org-cache"
TWO = {"vm": {"slots": 1}, "w1": {"remote": "w1", "slots": 1, "memory_total": "8GiB"}}
REPO = "acme/widget"
SCRIPT = r'''#!/bin/sh
echo "$(git rev-parse HEAD) $(grep -h "remote_cache=" "$ORG_BAZELRC")" >> "%(ran)s"
if [ -e src/FAIL ]; then echo "a unit failed" >&2; exit 3; fi
if [ -e src/SLOW ]; then touch "%(slow)s"; sleep 300; fi
exit 0
'''


class WarmCase(IncusCase):
    def setUp(self):
        super().setUp()
        power._ready.clear()
        self.said = []
        kpi._said.clear()
        self.addCleanup(self.reap_fetches)
        self.ran, self.slow = self.tmp / "ran.log", self.tmp / "slow-started"
        self.port = self.listen()
        self.cache_in(self.root)
        self.remote = self.tmp / "remote"
        self.repo = self.remote / "acme" / "widget"
        self.repo.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.write("tools/check.sh", SCRIPT % {"ran": self.ran, "slow": self.slow})
        self.write("src/a.py", "a = 1\n")
        self.c0 = self.commit("first")
        self.set_config(nodes={"vm": {"slots": 2}})

    def reap_fetches(self):
        for proc, _ in list(kpi._fetching.values()):
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stderr:
                proc.stderr.close()
        kpi._fetching.clear()

    def listen(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        self.addCleanup(s.close)
        return s.getsockname()[1]

    def cache_in(self, root):
        box = Path(root) / CACHE
        (box / "home").mkdir(parents=True)
        (box / "state").write_text("running\n")
        (box / "override.json").write_text(json.dumps({"state": network("127.0.0.1"), "expanded_devices": {"eth0": CARD}}))

    def add_w1(self, power_cfg=None):
        for name in (TEMPLATE,):
            box = self.root / ".remote-w1" / name
            (box / "home").mkdir(parents=True)
            (box / "state").write_text("stopped\n")
        self.cache_in(self.root / ".remote-w1")
        nodes = json.loads(json.dumps(TWO))
        nodes["vm"]["slots"] = 1
        if power_cfg:
            nodes["w1"]["power"] = power_cfg
        self.set_config(nodes=nodes)

    def set_config(self, nodes, warm_cfg=None, **extra):
        cfg = {"machines": {"detach": "nohup", "incus": {"nodes": nodes, "cache": {"port": self.port}}},
               "engineer": {"retry_backoff_s": 0.05, "max_turn_retries": 1},
               "kpi": {"clone_url": "file://%s/{repo}" % self.remote},
               "cache_warm": dict({"repos": {REPO: ["sh", "tools/check.sh"]}, "every_s": 0}, **(warm_cfg or {}))}
        cfg.update(extra)
        write_json(self.ledger.config_path, cfg)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=T", "-c", "user.email=t@example.test"] + list(args),
                              check=True, capture_output=True).stdout.decode().strip()

    def write(self, path, text):
        p = self.repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def log(self, message):
        self.said.append(message)

    def step(self, t=None):
        return warm.step(self.ledger, self.log, t=time.time() if t is None else t, wait=True)

    def drive(self, seconds=60, t=None):
        """Step until no warm runs and none starts: the last virtual time stepped is kept in self.t."""
        t, end, quiet = (time.time() if t is None else t), time.time() + seconds, 0
        while time.time() < end:
            said = self.step(t)
            self.t = t
            t += 21
            if said is None and not warm.held(self.ledger):
                quiet += 1
                if quiet >= 2:
                    return warm.load_state(self.ledger)
            else:
                quiet = 0
                time.sleep(0.1)
        self.fail("the warm did not settle: %s\n%s" % (warm.load_state(self.ledger), "\n".join(self.said)))

    def drive_until(self, cond, t=None, seconds=30):
        t, end = (time.time() if t is None else t), time.time() + seconds
        while time.time() < end:
            self.step(t)
            self.t = t
            if cond():
                return warm.load_state(self.ledger)
            t += 21
            time.sleep(0.1)
        self.fail("not reached: %s" % "\n".join(self.said))

    def ran_lines(self):
        return self.ran.read_text().splitlines() if self.ran.exists() else []

    def warm_boxes(self):
        return sorted(p.name for base in (self.root, self.root / ".remote-w1") if base.exists() for p in base.iterdir()
                      if p.name.startswith("org-eng-warm-"))

    def occupy(self, node="vm", n=[0]):
        n[0] += 1
        run_id = "00%d-held-r1" % n[0]
        self.ledger.save_run(run_id, {"state": "executing", "spec_id": run_id[:-3], "machine": {"kind": "incus", "name": "m" + run_id, "node": node}})
        return run_id

    def release(self, run_id):
        rec = self.ledger.run(run_id)
        rec.update(state="done", final=True)
        self.ledger.save_run(run_id, rec)


class Warming(WarmCase):
    def test_a_new_main_is_warmed_once_on_each_machine_with_the_cache_offered_and_the_container_removed(self):
        self.add_w1()
        st = self.drive()
        self.assertEqual(self.ran_lines(), ["%s build --remote_cache=grpc://127.0.0.1:%d" % (self.c0, self.port)] * 2)
        for node in ("vm", "w1"):
            last = st["nodes"][node]["last"]
            self.assertEqual((last["repo"], last["commit"], last["rc"]), (REPO, self.c0, 0), node)
        self.assertEqual(self.warm_boxes(), [], "every container is removed")
        self.assertEqual(dispatch.node_load(self.ledger), {})
        # The same commit is not warmed again, however often the step runs.
        for _ in range(3):
            self.step()
        self.assertEqual(len(self.ran_lines()), 2)
        # A new commit is warmed once more on each machine.
        self.write("src/b.py", "b = 2\n")
        c1 = self.commit("second")
        self.drive()
        self.assertEqual([l.split()[0] for l in self.ran_lines()], [self.c0] * 2 + [c1] * 2)

    def test_with_no_repositories_nothing_is_fetched_or_started(self):
        self.set_config({"vm": {"slots": 2}}, warm_cfg={"repos": {}})
        self.assertIsNone(self.step())
        self.assertFalse(warm.root(self.ledger).exists())
        self.assertEqual(warm.settings({})["repos"], {})
        self.assertEqual(warm.settings({})["timeout_s"], 1200)

    def test_pool_shows_each_machines_last_warm_with_its_seconds_and_exit_code(self):
        self.drive()
        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_pool(type("A", (), {"home": self.ledger.root})())
        text = out.getvalue()
        self.assertIn("last warm: %s at %s" % (REPO, self.c0[:7]), text)
        self.assertRegex(text, r"\d+ s, exit 0")
        self.assertEqual(dispatch.pool(self.ledger)[0]["warm"]["last"]["rc"], 0)


class AsAKpi(WarmCase):
    def test_each_warm_that_ran_to_its_end_is_a_point_of_local_check_s_by_machine(self):
        self.add_w1()
        self.drive()
        kpis, points = kpi.store_rows(self.ledger, "rel")
        mine = [k for k in kpis if k["kpi"] == "local_check_s"]
        self.assertEqual([(k["program"], k["unit"], [s["id"] for s in k["series"]]) for k in mine],
                         [("platform-health", "s", ["vm", "w1"])])
        got = sorted((p["series"], p["commit"]) for p in points if p["kpi"] == "local_check_s")
        self.assertEqual(got, [("vm", self.c0), ("w1", self.c0)])
        self.assertTrue(all(p["value"] >= 0 for p in points if p["kpi"] == "local_check_s"))


class InThePump(WarmCase):
    def test_the_pump_runs_the_step_and_a_step_that_raises_does_not_stop_it(self):
        end = time.time() + 40
        while time.time() < end and not warm.load_state(self.ledger)["nodes"].get("vm", {}).get("last"):
            dispatch.pump(self.ledger, self.log)  # the first pump starts the fetch, a later one reads it and starts the warm
            time.sleep(0.2)
        self.assertEqual(warm.load_state(self.ledger)["nodes"]["vm"]["last"]["commit"], self.c0)
        real = warm.step
        warm.step = lambda *a, **k: 1 / 0
        self.addCleanup(setattr, warm, "step", real)
        self.assertEqual(dispatch.pump(self.ledger, self.log), [])
        self.assertTrue(any("ZeroDivisionError" in m for m in self.said))


class RunsGoFirst(WarmCase):
    def queue_real_run(self):
        run_id, rec = dispatch.dispatch(self.ledger, self.approved("Queued"), log=lambda m: None)
        return run_id, rec

    def test_a_queued_run_takes_a_free_slot_before_a_warm_and_a_full_node_gets_none(self):
        a = self.occupy()
        self.set_config({"vm": {"slots": 2}})
        self.ledger.save_run("001-x-r1", {"state": "queued", "spec_id": "001-x"})
        self.assertIsNone(self.step())
        self.assertEqual(warm.load_state(self.ledger)["nodes"], {}, "a run is queued: no warm starts in the free slot")
        self.ledger.save_run("001-x-r1", {"state": "dispatch_failed", "spec_id": "001-x"})
        self.occupy()  # both slots held
        self.assertIsNone(self.step())
        self.assertEqual(self.ran_lines(), [])
        self.release(a)
        self.drive()
        self.assertEqual(len(self.ran_lines()), 1, "the freed slot is warmed when no run waits")

    def test_a_run_for_another_node_does_not_stop_a_warm_and_a_run_for_this_one_does(self):
        self.write("src/SLOW", "x\n")
        self.commit("slow")
        self.set_config({"vm": {"slots": 1}})
        self.drive_until(lambda: self.slow.exists() and warm.held(self.ledger))
        self.assertEqual(self.warm_boxes() != [], True)
        self.assertEqual(dispatch.node_load(self.ledger), {("incus", "vm"): 1}, "the warm holds a slot as an engineer does")
        run_id, rec = self.queue_real_run()
        self.assertEqual(rec["state"], "queued", "the slot is the warm's")
        self.assertEqual(dispatch.pump(self.ledger, self.log), [run_id], "the warm is stopped and the run takes its slot in the same pump")
        self.assertEqual(self.ledger.run(run_id)["machine"]["node"], "vm")
        self.assertEqual(warm.held(self.ledger), {})
        self.assertEqual(self.warm_boxes(), [])
        st = warm.load_state(self.ledger)
        self.assertNotIn("done", st["nodes"]["vm"], "a stopped warm is not marked: the commit is warmed when a slot is free")
        self.assertTrue(any("stopped for a queued run" in m for m in self.said), self.said)

    def test_a_stopped_worker_is_not_started_and_its_commit_is_warmed_when_it_is_up(self):
        marker = self.root / ".down-w1"
        started = self.tmp / "started"
        self.add_w1(power_cfg={"start": ["touch", str(started)], "stop": ["true"], "idle_stop_min": 20})
        marker.touch()
        st = self.drive()
        self.assertFalse(started.exists(), "nothing asks the worker to start")
        self.assertFalse((self.ledger.root / "logs" / "power-w1.log").exists())
        self.assertEqual(len(self.ran_lines()), 1, "this machine is warmed")
        self.assertNotIn("w1", st["nodes"])
        marker.unlink()
        power._ready.clear()
        self.drive()
        self.assertEqual(len(self.ran_lines()), 2)

    def test_a_warm_does_not_keep_a_worker_from_its_idle_stop_and_none_starts_where_the_stop_is_near(self):
        stopped = self.tmp / "stopped"
        self.add_w1(power_cfg={"start": ["true"], "stop": ["touch", str(stopped)], "idle_stop_min": 20})
        self.write("src/SLOW", "x\n")
        self.commit("slow")
        # w1 was last busy 18 minutes ago: 2 minutes from its stop, too few for a warm; vm is warmed.
        write_json(self.ledger.root / "power.json", {"w1": {"busy_at": time.time() - 18 * 60}})
        self.drive_until(lambda: warm.held(self.ledger))
        self.assertEqual(set(warm.held(self.ledger)), {("incus", "vm")})
        # Busy 5 minutes ago: it is warmed, and the warm is not what the idle stop sees.
        write_json(self.ledger.root / "power.json", {"w1": {"busy_at": time.time() - 5 * 60}})
        self.drive_until(lambda: ("incus", "w1") in warm.held(self.ledger))
        write_json(self.ledger.root / "power.json", {"w1": {"busy_at": time.time() - 25 * 60}})
        power._ready.clear()
        dispatch.power_tick(self.ledger)
        for _ in range(50):
            if stopped.exists():
                break
            time.sleep(0.1)
        self.assertTrue(stopped.exists(), "a worker that holds only a warm is idle, and is stopped")


class Superseding(WarmCase):
    def test_a_commit_superseded_before_its_warm_starts_is_skipped(self):
        a = self.occupy()
        self.set_config({"vm": {"slots": 1}})
        self.step()  # the head is c0, and there is no free slot
        self.write("src/b.py", "b\n")
        self.commit("second")
        self.step()
        self.write("src/c.py", "c\n")
        c2 = self.commit("third")
        self.step()
        self.assertEqual(self.ran_lines(), [])
        self.release(a)
        self.drive()
        self.assertEqual([l.split()[0] for l in self.ran_lines()], [c2], "only the newest main is warmed")


class Failing(WarmCase):
    def test_a_failing_command_is_recorded_once_and_not_retried_and_the_container_goes(self):
        self.write("src/FAIL", "x\n")
        c1 = self.commit("breaks a unit")
        st = self.drive()
        last = st["nodes"]["vm"]["last"]
        self.assertEqual((last["commit"], last["rc"]), (c1, 3))
        self.assertIn("a unit failed", last["why"])
        for _ in range(4):
            self.step()
        self.assertEqual(len(self.ran_lines()), 1, "not tried again")
        self.assertEqual(self.warm_boxes(), [])
        # It holds nothing: a run is placed at once, and the KPI step runs.
        self.assertEqual(dispatch.node_load(self.ledger), {})
        self.assertIsNone(kpi.step(self.ledger, self.log))

    def test_a_cache_that_cannot_be_reached_is_recorded_once_and_the_command_never_runs(self):
        self.set_config({"vm": {"slots": 1}})
        cfg = json.loads(self.ledger.config_path.read_text())
        cfg["machines"]["incus"]["cache"]["port"] = 1  # nothing listens
        write_json(self.ledger.config_path, cfg)
        st = self.drive()
        last = st["nodes"]["vm"]["last"]
        self.assertIsNone(last["rc"])
        self.assertIn("cache is not reachable", last["why"])
        self.step()
        self.assertEqual(self.ran_lines(), [])
        self.assertEqual(self.warm_boxes(), [])
        self.assertEqual(len([m for m in self.said if "no exit code" in m]), 1, "said once")

    def test_a_missing_template_is_recorded_once(self):
        subprocess.run(["rm", "-rf", str(self.box(TEMPLATE))], check=True)
        st = self.drive()
        last = st["nodes"]["vm"]["last"]
        self.assertIn("template", last["why"])
        for _ in range(3):
            self.step()
        self.assertEqual(self.warm_boxes(), [])
        self.assertEqual(st["jobs"], 1)
        self.assertEqual(warm.load_state(self.ledger)["jobs"], 1, "no second try")

    def test_a_warm_is_ended_at_its_time_limit_and_its_container_removed(self):
        self.write("src/SLOW", "x\n")
        self.commit("slow")
        self.set_config({"vm": {"slots": 1}}, warm_cfg={"timeout_s": 90})
        t0 = time.time()
        self.drive_until(lambda: self.slow.exists(), t=t0)
        self.assertEqual(self.warm_boxes() != [], True)
        self.step(t0 + 1000)
        last = warm.load_state(self.ledger)["nodes"]["vm"]["last"]
        self.assertEqual(last["rc"], 124)
        self.assertIn("time limit of 90 s", last["why"])
        self.assertEqual((self.warm_boxes(), warm.held(self.ledger)), ([], {}))
        self.step(t0 + 1100)
        self.assertEqual(len(self.ran_lines()), 1, "not tried again")

    def test_a_container_that_will_not_go_is_deleted_by_the_next_step(self):
        ns = {"nodes": {"vm": {"leftover": [{"kind": "incus", "name": "org-eng-warm-9", "base": TEMPLATE, "node": "vm"}]}}}
        write_json(warm.state_path(self.ledger), ns)
        self.container("org-eng-warm-9")
        self.set_config({"vm": {"slots": 1}}, warm_cfg={"repos": {}})
        self.step()
        self.assertFalse(self.box("org-eng-warm-9").exists())


class Settings(unittest.TestCase):
    def test_the_settings_default_off_and_a_bad_entry_is_left_out_with_the_reason(self):
        self.assertEqual(warm.settings({})["repos"], {})
        s = warm.settings({"cache_warm": {"repos": {"a/b": ["tools/check.sh", "--all", "--", "--config=agent"], "c/d": "make warm", "bad": ["x"], "e/f": []},
                                          "timeout_s": -1}})
        self.assertEqual(s["repos"], {"a/b": "tools/check.sh --all -- --config=agent", "c/d": "make warm"})
        self.assertEqual(s["timeout_s"], 1200)
        self.assertEqual(len(s["problems"]), 3)


if __name__ == "__main__":
    unittest.main()
