"""The node's memory watcher (incus/memwatch/memwatch.py) on fake cgroup and /proc trees, with a clock of the test's own."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("memwatch", ROOT / "incus" / "memwatch" / "memwatch.py")
memwatch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(memwatch)

MIB = 1024 * 1024
LIMIT = 6763315200
NAME = "org-eng-332-find-a-lighter-rivet-arm-r1"
T0 = 1_796_000_000.0


class Tree:
    """A node's /sys/fs/cgroup and /proc, as files in a directory of the test's own."""

    def __init__(self, base: Path):
        self.cg, self.proc = base / "cgroup", base / "proc"
        self.cg.mkdir()
        self.proc.mkdir()

    def container(self, name=NAME, project="user-2000") -> Path:
        d = self.cg / ("lxc.payload.%s_%s" % (project, name))
        (d / "init.scope").mkdir(parents=True, exist_ok=True)
        (d / "system.slice").mkdir(exist_ok=True)
        self.memory(d)
        return d

    def memory(self, d: Path, full=0.0, some=None, max_events=0, oom_kill=0, current=900 * MIB, peak=None, limit=LIMIT):
        some = full if some is None else some
        (d / "memory.pressure").write_text("some avg10=%.2f avg60=%.2f avg300=%.2f total=1\nfull avg10=%.2f avg60=%.2f avg300=%.2f total=1\n"
                                           % (some, some, some, full, full, full))
        (d / "memory.events").write_text("low 0\nhigh 0\nmax %d\noom 0\noom_kill %d\noom_group_kill 0\n" % (max_events, oom_kill))
        (d / "memory.current").write_text("%d\n" % current)
        (d / "memory.peak").write_text("%d\n" % (peak if peak is not None else current))
        (d / "memory.max").write_text("%d\n" % limit)

    def process(self, d: Path, pid: int, name: str, rss_mib: int, argv, nspid=None, where="system.slice"):
        """A process of the container: listed in a cgroup below `d`, described in /proc/<pid>."""
        procs = d / where / "cgroup.procs"
        procs.parent.mkdir(exist_ok=True)
        procs.write_text((procs.read_text() if procs.exists() else "") + "%d\n" % pid)
        p = self.proc / str(pid)
        p.mkdir()
        nspid = nspid or [pid, pid - 100000]
        (p / "status").write_text("Name:\t%s\nState:\tS (sleeping)\nNSpid:\t%s\nVmRSS:\t%d kB\n"
                                  % (name, "\t".join(map(str, nspid)), rss_mib * 1024))
        (p / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-memwatch-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tree = Tree(self.tmp)
        self.killed, self.reports, self.events = [], [], []

    def watcher(self, **cfg):
        def kill(pid, directory):
            self.killed.append((pid, directory.name))
            return None

        def report(project, name, value):
            self.reports.append((project, name, json.loads(value)))
            return None

        return memwatch.Watcher(cfg, self.tree.cg, self.tree.proc, kill=kill, report=report, out=self.events.append)

    def slot(self, d):
        """An engineer's container as at a stall: init, a shell, the runner, claude, and a build that ate the memory."""
        self.tree.process(d, 200001, "systemd", 4000, ["/sbin/init"], nspid=[200001, 1], where="init.scope")  # largest, and PID 1
        self.tree.process(d, 200010, "bash", 5, ["/bin/bash"])
        self.tree.process(d, 200020, "python3", 3000, ["python3", "-m", "org", "engineer", "run", "/root/org-runs/x"])
        self.tree.process(d, 200030, "claude", 2500, ["/root/.local/bin/claude", "-p", "--output-format", "stream-json"])
        self.tree.process(d, 200040, "python3", 2200, ["python3", "tools/run_physics.py", "--all"])
        self.tree.process(d, 200050, "cc1plus", 400, ["/usr/libexec/gcc/cc1plus", "x.cc"])

    def run_for(self, w, d, seconds, step=10, **memory):
        """Tick every `step` seconds for `seconds`, the container's files as `memory` says, `max` rising by 50,000 a tick
        unless `max_events` is given as a fixed number. Returns the events."""
        out = []
        rising = "max_events" not in memory
        for i in range(int(seconds // step) + 1):
            t = self.t + i * step
            m = dict(memory)
            if rising:
                self.max_count += 50_000
                m["max_events"] = self.max_count
            self.tree.memory(d, **m)
            out += w.tick(t)
        self.t += (int(seconds // step) + 1) * step
        return out

    t = T0
    max_count = 0


class Thrashing(Case):
    def test_a_thrashing_container_is_killed_once_after_the_window(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        before = self.run_for(w, d, 290, full=70.46, current=LIMIT)
        self.assertEqual((before, self.killed), ([], []), "nothing before five minutes")
        at = self.run_for(w, d, 10, full=70.46, current=LIMIT)
        self.assertEqual(self.killed, [(200040, d.name)], "the largest process that is not PID 1, the runner or claude")
        (event,) = at
        self.assertEqual((event["action"], event["pid"], event["name"], event["rss_bytes"], event["full_avg60"], event["container"]),
                         ("killed", 200040, "python3", 2200 * MIB, 70.46, NAME))
        self.assertEqual(event["cmd"], "python3 tools/run_physics.py --all")
        self.assertGreater(event["max_events"], 0)
        self.assertEqual(event["at"] - event["since"], 300)
        # Still at its limit during the cooldown and a little after: one kill for the episode.
        self.run_for(w, d, 170, full=70.46, current=LIMIT)
        self.assertEqual(len(self.killed), 1)
        # The kill is in the Incus key org reads, with the state.
        project, name, value = self.reports[-1]
        self.assertEqual((project, name, value["state"], value["mode"], value["v"]), ("user-2000", NAME, "thrashing", "kill", 1))
        self.assertEqual([e["pid"] for e in value["events"]], [200040])
        self.assertEqual(self.events, [event])

    def test_a_second_episode_after_the_cooldown_gets_a_second_kill(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.run_for(w, d, 300, full=55.0)
        self.assertEqual(len(self.killed), 1)
        self.run_for(w, d, 180 + 280, full=55.0)
        self.assertEqual(len(self.killed), 1, "cooldown, then a whole window again")
        self.run_for(w, d, 20, full=55.0)
        self.assertEqual(len(self.killed), 2)

    def test_after_the_kill_the_state_goes_back_to_ok_when_pressure_falls(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.run_for(w, d, 300, full=70.0)
        self.run_for(w, d, 30, full=12.0, max_events=self.max_count)
        self.assertEqual(self.reports[-1][2]["state"], "ok")

    def test_a_report_that_fails_is_tried_again_in_a_minute_not_at_every_reading(self):
        d = self.tree.container()
        self.slot(d)
        tries = []
        w = memwatch.Watcher({}, self.tree.cg, self.tree.proc, kill=lambda pid, directory: None,
                             report=lambda *a: tries.append(a) or "incus: not found", out=self.events.append)
        self.run_for(w, d, 120, full=0.0)
        self.assertEqual(len(tries), 3)  # at 0, 60 and 120 s
        self.assertEqual([e["action"] for e in self.events], ["report-failed"] * 3)

    def test_detect_only_records_and_does_not_kill(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher(kill=False)
        (event,) = self.run_for(w, d, 300, full=70.0)
        self.assertEqual(self.killed, [])
        self.assertEqual((event["action"], event["pid"]), ("detect-only", 200040))
        self.assertEqual(self.reports[-1][2]["mode"], "detect")

    def test_no_candidate_does_nothing_and_says_so(self):
        d = self.tree.container()
        self.tree.process(d, 200001, "systemd", 4000, ["/sbin/init"], nspid=[200001, 1], where="init.scope")
        self.tree.process(d, 200020, "python3", 3000, ["/usr/bin/python3", "-m", "org", "engineer", "run", "x"])
        self.tree.process(d, 200030, "claude", 2500, ["claude"])
        w = self.watcher()
        (event,) = self.run_for(w, d, 300, full=70.0)
        self.assertEqual(self.killed, [])
        self.assertEqual(event["action"], "none")
        self.assertIn("no process to kill", event["why"])
        self.assertEqual(len(event["passed_over"]), 2)
        self.assertEqual(self.reports[-1][2]["events"][-1]["action"], "none")

    def test_a_nested_container_s_init_can_be_killed_but_not_the_container_s(self):
        d = self.tree.container()
        self.tree.process(d, 200001, "systemd", 4000, ["/sbin/init"], nspid=[200001, 1], where="init.scope")
        self.tree.process(d, 200300, "python3", 3000, ["python3", "simulate.py"], nspid=[200300, 700, 1])  # PID 1 of a Docker container
        w = self.watcher()
        self.run_for(w, d, 300, full=70.0)
        self.assertEqual(self.killed, [(200300, d.name)])

    def test_only_the_engineers_containers_are_read(self):
        other = self.tree.container(name="org-cache")
        default = self.tree.cg / ("lxc.payload.%s" % NAME)
        default.mkdir()
        self.tree.memory(default, full=90.0)
        for directory in (other, default):
            self.tree.process(directory, 300000 + len(directory.name), "hog", 5000, ["hog"])
        w = self.watcher()
        self.run_for(w, other, 400, full=90.0)
        self.assertEqual((self.killed, self.reports), ([], []))


class NotThrashing(Case):
    def test_a_healthy_container_is_not_killed(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.assertEqual(self.run_for(w, d, 1800, full=0.0, max_events=0, current=2000 * MIB), [])
        self.assertEqual(self.killed, [])
        self.assertEqual(self.reports[0][2]["state"], "ok")

    def test_a_container_at_its_limit_with_page_cache_and_no_pressure_is_not_killed(self):
        # The normal state of a slot: memory.current at memory.max, mostly file pages, reclaimed cheaply; `max` rises.
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.assertEqual(self.run_for(w, d, 1800, full=0.0, some=0.4, current=LIMIT), [])
        self.assertEqual(self.killed, [])

    def test_a_container_whose_kernel_kills_for_memory_is_not_killed(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        oom = 0
        for _ in range(40):  # twenty minutes at high pressure, the kernel's OOM killer acting every 30 s
            oom += 1
            self.run_for(w, d, 20, full=70.0, oom_kill=oom, current=LIMIT)
        self.assertEqual(self.killed, [])

    def test_pressure_shorter_than_the_window_is_not_killed(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        for _ in range(4):
            self.run_for(w, d, 240, full=80.0, current=LIMIT)
            self.run_for(w, d, 10, full=10.0, current=LIMIT)
        self.assertEqual(self.killed, [])

    def test_pressure_without_reaching_the_limit_is_not_killed(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.run_for(w, d, 900, full=60.0, max_events=12)  # `max` does not rise
        self.assertEqual(self.killed, [])

    def test_a_hole_in_the_readings_starts_the_window_again(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.run_for(w, d, 200, full=70.0)
        self.t += 600  # the watcher was stopped for ten minutes
        self.run_for(w, d, 200, full=70.0)
        self.assertEqual(self.killed, [])
        self.run_for(w, d, 100, full=70.0)
        self.assertEqual(len(self.killed), 1)

    def test_unreadable_files_are_not_thrashing(self):
        d = self.tree.container()
        self.slot(d)
        w = self.watcher()
        self.run_for(w, d, 100, full=70.0)
        (d / "memory.pressure").unlink()
        w.tick(self.t)
        self.t += 10
        self.run_for(w, d, 250, full=70.0)
        self.assertEqual(self.killed, [])


class Pieces(unittest.TestCase):
    def test_pressure_reads_full_avg60(self):
        text = "some avg10=90.75 avg60=88.10 avg300=80.00 total=9\nfull avg10=70.22 avg60=70.46 avg300=69.65 total=7\n"
        self.assertEqual((memwatch.pressure(text), memwatch.pressure(text, "some")), (70.46, 88.10))
        self.assertIsNone(memwatch.pressure("full avg10=1.00\n"))
        self.assertIsNone(memwatch.pressure(None))

    def test_spared(self):
        self.assertEqual(memwatch.spared(["/root/.local/bin/claude", "-p"], "claude"), "claude")
        self.assertEqual(memwatch.spared(["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"], "node"), "claude")
        self.assertEqual(memwatch.spared(["python3", "-m", "org", "engineer", "run", "."], "python3"), "the runner")
        self.assertIsNone(memwatch.spared(["python3", "-m", "org", "engineer", "snapshot", "."], "python3"))
        self.assertIsNone(memwatch.spared(["bazel", "build", "//..."], "java"))

    def test_config_refuses_unknown_keys(self):
        tmp = Path(tempfile.mkdtemp(prefix="org-memwatch-cfg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "c.json").write_text('{"window_s": 120, "kill": false}')
        cfg = memwatch.load_config(str(tmp / "c.json"))
        self.assertEqual((cfg["window_s"], cfg["kill"], cfg["full_avg60_pct"]), (120, False, 30.0))
        (tmp / "c.json").write_text('{"windows": 120}')
        with self.assertRaises(SystemExit):
            memwatch.load_config(str(tmp / "c.json"))
        self.assertEqual(json.loads((ROOT / "incus" / "memwatch" / "org-memwatch.json").read_text())["full_avg60_pct"], 30)


class RealSignal(Case):
    def test_a_real_process_listed_in_the_cgroup_is_killed_with_sigkill(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; b = bytearray(40 << 20); time.sleep(60)"])
        self.addCleanup(child.kill)
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(bystander.kill)
        time.sleep(0.5)
        d = self.tree.container()
        (d / "system.slice" / "cgroup.procs").write_text("%d\n%d\n" % (child.pid, bystander.pid))
        w = memwatch.Watcher({}, self.tree.cg, Path("/proc"), report=lambda *a: None)
        self.run_for(w, d, 300, full=70.0)
        self.assertEqual(child.wait(10), -9)
        self.assertIsNone(bystander.poll())

    def test_a_process_that_left_the_cgroup_is_not_signalled(self):
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(bystander.kill)
        d = self.tree.container()
        self.assertEqual(memwatch.signal_kill(bystander.pid, d), "the process left the container's cgroup")
        self.assertIsNone(bystander.poll())


if __name__ == "__main__":
    unittest.main()
