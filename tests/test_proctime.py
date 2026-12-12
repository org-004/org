"""The node's per-process records (incus/proctime/proctime.py): the kernel's lines, as recorded on a node, folded into records."""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("proctime", ROOT / "incus" / "proctime" / "proctime.py")
proctime = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(proctime)

TOP = "lxc.payload.user-2000_org-eng-409-give-each-module-pallet-its-r2"
NAME = "org-eng-409-give-each-module-pallet-its-r2"
S = 1_000_000_000


def exit_line(pid, tid=None, ppid=1, cpu=0, wait=0, live=0, status=0, start=0, t=10 * S, task=None, top=TOP, comm="x",
              second=".lxc"):
    tid = pid if tid is None else tid
    return ["T", str(t), str(pid), str(tid), str(ppid), str(cpu), str(wait), str(live), str(status), str(start),
            str(task if task is not None else 7000 + tid), top, second, comm]


def free_line(tid, cpu, wait=0, task=None, delay=(0, 0, 0, 0, 0)):
    return ["R", str(task if task is not None else 7000 + tid), str(cpu), str(wait)] + [str(x) for x in delay]


class Case(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="org-proctime-"))
        self.addCleanup(shutil.rmtree, str(self.base), ignore_errors=True)
        self.proc = self.base / "proc"
        self.proc.mkdir()
        self.cfg = dict(proctime.DEFAULTS)
        self.t = proctime.Tracker(self.cfg, proc=self.proc)

    def alive(self, pid, argv):
        (self.proc / str(pid)).mkdir(exist_ok=True)
        (self.proc / str(pid) / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))

    def gone(self, pid):
        shutil.rmtree(str(self.proc / str(pid)), ignore_errors=True)

    def feed(self, *lines, now=100.0):
        out = []
        for line in lines:
            out += self.t.feed(list(line), now)
        return out


class AProcessBecomesOneRecord(Case):
    def test_the_record_waits_for_the_free_and_carries_the_final_cpu(self):
        self.alive(50, ["python3", "-m", "unittest", "discover"])
        self.assertEqual(self.feed(["X", "50", "40", TOP]), [])
        self.assertEqual(self.feed(exit_line(50, ppid=40, cpu=3 * S, wait=1 * S, start=4 * S, t=10 * S, comm="python3")), [],
                         "the CPU at the exit tracepoint is short of the final figure: nothing is written yet")
        (got,) = self.feed(free_line(50, cpu=3 * S + 800_000, wait=1 * S + 5))
        self.assertEqual(got["container"], NAME)
        self.assertEqual(got["record"], {"v": 2, "kind": "exit", "end": 10.0, "elapsed_ns": 6 * S, "cpu_ns": 3 * S + 800_000, "wait_ns": 1 * S + 5,
                                         "threads": 1, "pid": 50, "ppid": 40, "comm": "python3",
                                         "argv": ["python3", "-m", "unittest", "discover"], "argv_from": "proc",
                                         "exit": 0, "signal": None})

    def test_the_threads_of_a_process_are_summed_and_the_record_is_written_after_the_last_free(self):
        self.alive(60, ["bazel", "test", "//..."])
        self.feed(["X", "60", "1", TOP], ["F", "60", "61"], ["F", "60", "62"])
        self.assertEqual(self.feed(exit_line(60, tid=61, cpu=2 * S, live=2), free_line(61, cpu=2 * S + 10)), [])
        self.assertEqual(self.feed(exit_line(60, tid=62, cpu=5 * S, live=1)), [])
        self.assertEqual(self.feed(exit_line(60, tid=60, cpu=1 * S, live=0, status=256)), [])
        self.assertEqual(self.feed(free_line(60, cpu=1 * S + 20)), [], "thread 62 is not freed yet")
        (got,) = self.feed(free_line(62, cpu=5 * S + 30))
        rec = got["record"]
        self.assertEqual((rec["cpu_ns"], rec["threads"], rec["exit"], rec["signal"]), (8 * S + 60, 3, 1, None))
        self.assertEqual(self.t.live, {})
        self.assertEqual(self.t.dying, {})
        self.assertEqual(self.t.cmd, {}, "nothing of a finished process is kept")

    def test_threads_that_leave_together_and_all_read_no_thread_left_are_one_record(self):
        self.alive(65, ["placement_sweep", "--threads", "2"])
        self.feed(["X", "65", "1", TOP], ["F", "65", "66"])
        out = self.feed(exit_line(65, tid=66, cpu=4 * S, live=0), exit_line(65, tid=65, cpu=1 * S, live=0),
                        free_line(66, cpu=4 * S), free_line(65, cpu=1 * S))
        self.assertEqual(len(out), 1)
        rec = out[0]["record"]
        self.assertEqual((rec["cpu_ns"], rec["threads"], rec["argv"]), (5 * S, 2, ["placement_sweep", "--threads", "2"]))

    def test_a_thread_that_outlives_its_leader_is_counted_in_the_process(self):
        self.feed(exit_line(67, tid=67, cpu=1 * S, live=1))
        self.assertEqual(self.feed(exit_line(67, tid=68, cpu=2 * S, live=0), free_line(68, cpu=2 * S)), [],
                         "the leader is not freed until the process is gone")
        (got,) = self.feed(free_line(67, cpu=1 * S))
        self.assertEqual((got["record"]["cpu_ns"], got["record"]["threads"]), (3 * S, 2))
        self.assertEqual(self.t.live, {})

    def test_a_signal_is_a_signal_and_not_an_exit_code(self):
        self.feed(exit_line(70, status=9))
        (got,) = self.feed(free_line(70, cpu=0))
        self.assertEqual((got["record"]["exit"], got["record"]["signal"]), (None, 9))

    def test_a_process_outside_orgs_containers_leaves_no_record_and_no_state(self):
        for top in ("", "system.slice", "user.slice", "lxc.payload.other_org-eng-1", "lxc.payload.user-2000_someone-else",
                    "lxc.payload.user-2000_org-eng-1/../x"):
            self.assertEqual(self.feed(exit_line(80, top=top), free_line(80, cpu=5)), [], top)
        self.assertEqual((self.t.dying, self.t.waiting, self.t.live), ({}, {}, {}))


class WhatElseHeldIt(Case):
    def test_the_kernels_delays_of_all_threads_are_summed_and_only_those_above_zero_are_written(self):
        self.feed(exit_line(150, tid=151, live=1), exit_line(150, tid=150))
        self.feed(free_line(151, cpu=0, delay=(5, 0, 0, 7, 0)))
        (got,) = self.feed(free_line(150, cpu=0, delay=(1, 0, 2, 0, 0)))
        self.assertEqual(got["record"]["delay"], {"blkio": 6, "reclaim": 2, "thrashing": 7})
        self.feed(exit_line(152))
        (got,) = self.feed(free_line(152, cpu=0))
        self.assertNotIn("delay", got["record"])

    def test_a_delay_longer_than_the_process_had_lived_is_left_out_and_said(self):
        self.feed(exit_line(155, start=8 * S, t=10 * S))
        (got,) = self.feed(free_line(155, cpu=0, delay=(1_162_000 * S, 0, 3, 0, 0)))
        self.assertEqual((got["record"]["delay"], got["record"]["delay_dropped"]), ({"reclaim": 3}, True))
        self.assertEqual(self.t.counts["delay_dropped"], 1)


class ItsOwnPeakMemory(Case):
    KB = proctime.PAGE_KB

    def test_the_peak_of_the_image_is_on_the_record_in_kib_and_absent_when_no_image_was_seen(self):
        self.feed(["M", "50", "1000"], exit_line(50, cpu=1))
        (got,) = self.feed(free_line(50, cpu=1))
        self.assertEqual(got["record"]["peak_rss_kb"], 1000 * self.KB)
        self.feed(exit_line(51, cpu=1))
        (got,) = self.feed(free_line(51, cpu=1))
        self.assertNotIn("peak_rss_kb", got["record"], "a kernel thread or an unseen image: not known, never 0")
        self.feed(["M", "52", "0"], exit_line(52, cpu=1))
        (got,) = self.feed(free_line(52, cpu=1))
        self.assertNotIn("peak_rss_kb", got["record"])

    def test_the_largest_of_the_threads_is_kept_whether_it_comes_before_or_after_the_first_exit_line(self):
        self.feed(["M", "60", "300"], exit_line(61, tid=61 + 1000, cpu=1, task=1), ["M", "60", "900"], ["M", "60", "500"],
                  exit_line(60, cpu=1, task=2))
        self.assertEqual(self.feed(free_line(0, 1, task=1)), [])
        (got,) = self.feed(free_line(0, 1, task=2))
        self.assertEqual(got["record"]["peak_rss_kb"], 900 * self.KB)

    def test_a_process_never_carries_a_figure_of_another_with_the_same_pid(self):
        self.feed(["M", "70", "800"], exit_line(70, task=1))
        self.feed(free_line(0, 0, task=1))
        self.feed(exit_line(70, task=2))
        (got,) = self.feed(free_line(0, 0, task=2))
        self.assertNotIn("peak_rss_kb", got["record"])

    def test_a_victim_of_the_oom_killer_is_marked_and_only_that_one(self):
        self.feed(["O", "80"], ["M", "80", "10"], exit_line(80, status=9))
        (got,) = self.feed(free_line(80, 1))
        self.assertTrue(got["record"]["oom_victim"])
        self.assertEqual(got["record"]["signal"], 9)
        self.feed(exit_line(81, status=9))
        (got,) = self.feed(free_line(81, 1))
        self.assertNotIn("oom_victim", got["record"])

    def test_an_alive_record_has_the_peak_so_far_and_none_when_the_file_is_missing(self):
        (self.proc / "stat").write_text("cpu 1\nbtime 1000\n")
        for pid, status in ((300, "Name:\tx\nVmHWM:\t   2048 kB\nVmRSS:\t 1 kB\n"), (301, None)):
            d = self.proc / str(pid)
            (d / "task").mkdir(parents=True)
            (d / "cgroup").write_text("0::/lxc.payload.user-2000_%s/.lxc\n" % NAME)
            (d / "stat").write_text("%d (x) S 1 %d 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n" % (pid, pid))
            (d / "cmdline").write_bytes(b"x\0")
            if status:
                (d / "status").write_text(status)
        got = proctime.alive(self.cfg, self.proc, 3000.0, 1000.0, 100)
        by = {g["record"]["pid"]: g["record"] for g in got}
        self.assertEqual(by[300]["peak_rss_kb"], 2048)
        self.assertNotIn("peak_rss_kb", by[301])


class OrgsOwnProcessesOnTheNode(Case):
    def test_a_kept_user_slice_is_written_to_one_file_a_day_and_other_slices_are_not(self):
        self.feed(exit_line(160, top="user.slice", second="user-2000.slice", t=0))
        (got,) = self.feed(free_line(160, cpu=3))
        self.assertTrue(got["container"].startswith("host-user-2000-19"), got["container"])
        self.assertEqual(self.feed(exit_line(161, top="user.slice", second="user-1000.slice"), free_line(161, cpu=3)), [])
        self.assertEqual(self.feed(exit_line(162, top="system.slice", second="user-2000.slice"), free_line(162, cpu=3)), [])

    def test_long_lived_processes_are_written_as_alive_with_their_threads_summed(self):
        (self.proc / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
        def proc(pid, cgroup, start_ticks, threads, argv, comm="python3"):
            d = self.proc / str(pid)
            (d / "task").mkdir(parents=True)
            (d / "cgroup").write_text("0::%s\n" % cgroup)
            (d / "stat").write_text("%d (%s) S 1 %d 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 %d 0\n" % (pid, comm, pid, start_ticks))
            (d / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
            for i, (c, w) in enumerate(threads):
                (d / "task" / str(pid + i)).mkdir()
                (d / "task" / str(pid + i) / "schedstat").write_text("%d %d 9\n" % (c, w))
        proc(200, "/user.slice/user-2000.slice/user@2000.service/app.slice/org-pump.service", 0, [(5, 1), (7, 2)],
             ["python3", "-m", "org", "pump", "--serve"])
        proc(201, "/lxc.payload.user-2000_%s/.lxc" % NAME, 100 * 100, [(9, 0)], ["bazel(sba)"], comm="java")
        proc(202, "/lxc.payload.user-2000_%s/.lxc" % NAME, 2000 * 100, [(9, 0)], ["sleep", "1"], comm="sleep")  # too young
        proc(203, "/system.slice/incus.service", 0, [(9, 0)], ["incusd"], comm="incusd")
        got = proctime.alive(self.cfg, self.proc, 3000.0, proctime.boot_time(self.proc), 100,
                             {200: {"cpu": 100, "wait": 10}})
        by = {g["record"]["pid"]: g for g in got}
        self.assertEqual(sorted(by), [200, 201])
        self.assertTrue(by[200]["container"].startswith("host-user-2000-19"))
        self.assertEqual({k: by[200]["record"][k] for k in ("kind", "start", "cpu_ns", "wait_ns", "threads", "ppid", "argv")},
                         {"kind": "alive", "start": 1000.0, "cpu_ns": 112, "wait_ns": 13, "threads": 2, "ppid": 1,
                          "argv": ["python3", "-m", "org", "pump", "--serve"]})
        self.assertEqual((by[201]["container"], by[201]["record"]["comm"]), (NAME, "java"))


class WhereTheCommandLineComesFrom(Case):
    def record(self, pid):
        (got,) = self.feed(exit_line(pid), free_line(pid, cpu=1))
        return got["record"]

    def test_a_process_gone_before_proc_is_read_has_the_six_arguments_the_kernel_saw(self):
        self.feed(["E", "90", "/usr/bin/git", "rev-parse", "HEAD", "", "", ""], ["X", "90", "1", TOP])
        rec = self.record(90)
        self.assertEqual((rec["argv"], rec["argv_from"]), (["/usr/bin/git", "rev-parse", "HEAD"], "bpf"))
        self.assertEqual(self.t.asked, {})

    def test_a_fork_that_never_execs_has_its_parents(self):
        self.alive(100, ["bash", "-c", "make all"])
        self.feed(["X", "100", "1", TOP], ["F", "100", "101"])
        rec = self.record(101)
        self.assertEqual((rec["argv"], rec["argv_from"]), (["bash", "-c", "make all"], "fork"))

    def test_an_exec_replaces_what_a_fork_inherited(self):
        self.alive(100, ["bash"])
        self.feed(["X", "100", "1", TOP], ["F", "100", "102"])
        self.alive(102, ["ls", "-l"])
        self.feed(["X", "102", "100", TOP])
        self.assertEqual(self.record(102)["argv"], ["ls", "-l"])

    def test_a_process_older_than_the_service_is_found_by_the_scan_and_marked(self):
        self.alive(110, ["java", "-jar", "server.jar"])
        (self.proc / "self").mkdir()
        (self.proc / "111").mkdir()  # a kernel thread: no command line
        (self.proc / "111" / "cmdline").write_bytes(b"")
        self.feed(["B", "1"])
        self.assertTrue(self.t.attached)
        rec = self.record(110)
        self.assertEqual((rec["argv"], rec["argv_from"], rec.get("pre")), (["java", "-jar", "server.jar"], "scan", True))
        self.feed(["B", "1"], ["F", "110", "112"])
        self.assertNotIn("pre", self.record(112), "its child was born under the service")

    def test_nothing_known_is_said_as_none(self):
        rec = self.record(120)
        self.assertEqual((rec["argv"], rec["argv_from"]), (None, "none"))
        self.feed(["X", "121", "1", TOP])  # exec'd, gone before /proc, and no E line
        rec = self.record(121)
        self.assertEqual((rec["argv"], rec["argv_from"]), (None, "none"))

    def test_a_comm_with_a_tab_and_a_mangled_line_do_not_stop_the_service(self):
        self.assertEqual(self.feed(["T", "x"], ["R", "a", "b", "c"], ["F", "1"], ["X"], ["?"], [""]), [])
        self.feed(exit_line(130, comm="a") + ["b"])
        (got,) = self.feed(free_line(130, cpu=1))
        self.assertEqual(got["record"]["comm"], "a\tb")


class WhatIsWritten(Case):
    def test_secrets_in_a_command_line_are_replaced(self):
        cases = {
            "https://x-access-token:abcDEF123456@github.com/org-004/org.git": "https://x-access-token:***@github.com/org-004/org.git",
            "github_pat_11ABCDEFG0aaaaaaaaaaaa_bbbbbbbbbbbbbbbbbbbbbbbbbbbb": "***",
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789": "***",
            "sk-ant-oat01-abcdefgh_ijk-lmn": "***",
            "Authorization: Bearer abc.def-ghi_jkl": "Authorization: Bearer ***",
            "GH_TOKEN=abcdef123 gh api user": "GH_TOKEN=*** gh api user",
            "--password=hunter2": "--password=***",
            "export CLAUDE_CODE_OAUTH_TOKEN='abc def'; run": "export CLAUDE_CODE_OAUTH_TOKEN=***; run",
            "curl -H 'x-api-key: abc123' https://example.com": "curl -H 'x-api-key: ***' https://example.com",
            "bazel test //layout:scorecard_test --test_output=errors": "bazel test //layout:scorecard_test --test_output=errors",
            "git log --format=%H -1": "git log --format=%H -1",
            "sort --key=2 -t: tokens.txt": "sort --key=2 -t: tokens.txt",
            "SSH_PRIVATE_KEY=abc ./deploy": "SSH_PRIVATE_KEY=*** ./deploy",
        }
        for given, want in cases.items():
            self.assertEqual(proctime.redact(given), want)

    def test_a_long_command_line_is_cut_and_says_so(self):
        got = proctime.clean(["a" * 400] + ["b"] * 30, 24, 300)
        self.assertEqual(len(got), 25)
        self.assertEqual(got[0], "a" * 300 + "…")
        self.assertEqual(got[-1], "…+7")

    def test_a_zombie_nobody_reaps_is_written_after_the_wait_and_marked(self):
        self.feed(exit_line(140, cpu=7), now=100.0)
        self.assertEqual(self.t.flush(105.0), [])
        (got,) = self.t.flush(110.0)
        self.assertEqual((got["record"]["cpu_ns"], got["record"]["unfreed"]), (7, True))
        self.assertEqual(self.feed(free_line(140, cpu=9), now=111.0), [], "written once")
        self.feed(exit_line(141, cpu=1), now=200.0)
        self.t.flush(210.0)
        self.assertEqual(len(self.t.dying), 1)
        self.t.flush(200.0 + proctime.DYING_KEEP_S)
        self.assertEqual(self.t.dying, {}, "a thread never freed is forgotten in the end")

    def test_each_container_has_its_file_and_a_grown_file_is_named_once(self):
        directory = self.base / "records"
        directory.mkdir()
        r = proctime.Records(directory)
        self.addCleanup(r.close)
        r.write([{"container": NAME, "record": {"v": 1, "argv": ["é"]}}, {"container": "org-cache", "record": {"v": 1}},
                 {"container": NAME, "record": {"v": 1, "pid": 2}}])
        r.settle()
        lines = (directory / (NAME + ".jsonl")).read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(x) for x in lines], [{"v": 1, "argv": ["é"]}, {"v": 1, "pid": 2}])
        self.assertEqual(r.take_grown(), ["org-cache.jsonl", NAME + ".jsonl"])
        self.assertEqual(r.take_grown(), [])

    def test_a_file_takes_at_most_its_cap_in_an_hour_and_says_what_it_dropped_once_the_hour_is_over(self):
        directory = self.base / "records"
        directory.mkdir()
        r = proctime.Records(directory, max_per_hour=3, host_max_per_hour=5)
        self.addCleanup(r.close)
        h = 1_796_000_000 // 3600 * 3600
        host = "host-user-2000-20261209"
        r.write([{"container": NAME, "record": {"v": 2, "pid": i}} for i in range(5)], now=h + 10)
        r.write([{"container": host, "record": {"v": 2, "pid": i}} for i in range(6)], now=h + 20)
        r.write([{"container": NAME, "record": {"v": 2, "pid": 9}}], now=h + 30)
        r.settle(now=h + 3599)

        def read(name):
            return [json.loads(x) for x in (directory / (name + ".jsonl")).read_text().splitlines()]

        self.assertEqual([x["pid"] for x in read(NAME)], [0, 1, 2], "nothing is said before the hour is over")
        self.assertEqual(r.dropped, 4)
        r.settle(now=h + 3600)
        self.assertEqual(read(NAME)[3:], [{"v": 2, "kind": "dropped", "records": 3, "hour": h, "from": h + 10, "until": h + 30, "cap": 3}])
        self.assertEqual(read(host)[5:], [{"v": 2, "kind": "dropped", "records": 1, "hour": h, "from": h + 20, "until": h + 20, "cap": 5}])
        r.write([{"container": NAME, "record": {"v": 2, "pid": i}} for i in range(10, 15)], now=h + 3700)
        for _ in range(70):  # many files open: their handles are closed, the hour's count is kept
            r.write([{"container": "org-eng-%d" % _, "record": {"v": 2}}], now=h + 3700)
        r.settle(now=h + 3700)
        r.write([{"container": NAME, "record": {"v": 2, "pid": 16}}], now=h + 3710)
        self.assertEqual([x.get("pid") for x in read(NAME)[4:]], [10, 11, 12], "a new hour, a new count")
        r.close()
        self.assertEqual(read(NAME)[7:], [{"v": 2, "kind": "dropped", "records": 3, "hour": h + 3600, "from": h + 3700,
                                           "until": h + 3710, "cap": 3}], "said at the service's stop")
        cfg = proctime.load_config(str(ROOT / "incus" / "proctime" / "org-proctime.json"))
        self.assertEqual((cfg["max_per_hour"], cfg["host_max_per_hour"]), (200_000, 1_000_000))

    def test_the_dropbox_is_given_each_grown_file_and_a_failed_copy_is_tried_again_and_said_once(self):
        directory = self.base / "records"
        directory.mkdir()
        r = proctime.Records(directory)
        self.addCleanup(r.close)
        said, calls = [], []
        box = proctime.Dropbox(dict(self.cfg, dropbox="org-cache"), r, said.append)
        answers = ["no such instance", "no such instance", None]
        box.incus = lambda args: (calls.append(args), answers.pop(0))[1]
        r.write([{"container": NAME, "record": {"v": 1}}])
        r.settle()
        box.push()
        box.push()
        box.push()
        box.push()
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ["file", "push", "-p", "--mode", "0644", str(directory / (NAME + ".jsonl")),
                                    "org-cache/var/lib/org-proctime/%s.jsonl" % NAME])
        self.assertEqual([s["event"] for s in said], ["push-failed"])

    def test_settings_that_cannot_be_meant_are_refused(self):
        path = self.base / "c.json"
        for bad in ({"prefx": "org-"}, {"project": "a b"}, {"dropbox": "a/b"}, {"keep_days": 0}, {"push_every_s": True},
                    {"host_slices": "user-2000.slice"}, {"host_slices": ["system.slice"]}, {"alive_every_s": 0},
                    {"max_per_hour": 0}, {"host_max_per_hour": "many"}):
            path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                proctime.load_config(str(path))
        path.write_text(json.dumps({"dropbox": "", "keep_days": 3}))
        cfg = proctime.load_config(str(path))
        self.assertEqual((cfg["dropbox"], cfg["keep_days"], cfg["prefix"]), ("", 3, "org-"))

    def test_the_shipped_settings_load_and_the_program_names_every_line_the_reader_takes(self):
        proctime.load_config(str(ROOT / "incus" / "proctime" / "org-proctime.json"))
        program = (ROOT / "incus" / "proctime" / "proctime.bt").read_text()
        for kind in "BEXFMOTR":
            self.assertIn('printf("%s\\t' % kind, program)
        self.assertEqual(program.count("printf("), 8)
        self.assertEqual(program.count("$d->"), len(proctime.DELAYS), "the R line carries every delay the reader names")


UUID = "80a955cd-f7bc-45b9-86c5-eb1476d7db18"
BASE = "15ece9c5d3fcc22a7f4afa6407b31687"


def profile(events, other=None):
    return gzip.compress(json.dumps({"otherData": other or {"build_id": "b1", "profile_start_ts": 1796857132763,
                                                             "bazel_version": "release 9.3.0"},
                                     "traceEvents": events}).encode())


EVENTS = [
    {"cat": "build phase marker", "name": "Initialize command", "ph": "i", "ts": 0},
    {"cat": "build phase marker", "name": "Load, analyze dependencies and build artifacts", "ph": "i", "ts": 400_000},
    {"cat": "build phase marker", "name": "Complete build", "ph": "i", "ts": 9_400_000},
    {"cat": "action processing", "name": "Compiling a.cc", "ph": "X", "ts": 500_000, "dur": 3_000_000, "args": {"mnemonic": "CppCompile"}},
    {"cat": "action processing", "name": "Compiling b.cc", "ph": "X", "ts": 500_000, "dur": 2_000_000, "args": {"mnemonic": "CppCompile"}},
    {"cat": "action processing", "name": "Testing //x:y", "ph": "X", "ts": 4_000_000, "dur": 5_000_000, "args": {"mnemonic": "TestRunner"}},
    {"cat": "critical path component", "name": "action 'Compiling a.cc'", "ph": "X", "ts": 500_000, "dur": 3_000_000},
    {"cat": "critical path component", "name": "action 'Testing //x:y'", "ph": "X", "ts": 4_000_000, "dur": 5_000_000},
    {"cat": "remote action cache check", "name": "check cache hit", "ph": "X", "ts": 450_000, "dur": 20_000},
    {"cat": "gc notification", "name": "minor GC", "ph": "X", "ts": 600_000, "dur": 7_000},
    {"name": "thread_name", "ph": "M", "pid": 1, "tid": 0, "args": {"name": "Critical Path"}},
]


class BazelsProfiles(Case):
    def tree(self):
        """A container's root with one whole profile, one Bazel is still writing, and links that lead out."""
        root = self.base / "rootfs"
        ob = root / "root" / ".cache" / "bazel" / "_bazel_root" / BASE
        ob.mkdir(parents=True)
        (ob / ("command-%s.profile.gz" % UUID)).write_bytes(profile(EVENTS))
        (ob / "command-00000000-0000-0000-0000-000000000001.profile.gz").write_bytes(profile(EVENTS)[:-30])
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret").write_text("not the container's")
        os.symlink(str(outside / "secret"), str(ob / "command-00000000-0000-0000-0000-000000000002.profile.gz"))
        os.symlink(str(outside), str(root / "root" / ".cache" / "bazel" / "_bazel_evil"))
        os.symlink("command-%s.profile.gz" % UUID, str(ob / "command.profile.gz"))
        return root

    def test_only_regular_files_reached_without_a_link_are_listed(self):
        root = self.tree()
        fd = os.open(str(root), os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        names = sorted(p[-1] for p, _ in proctime.profiles_in(fd))
        self.assertEqual(names, ["command-00000000-0000-0000-0000-000000000001.profile.gz", "command-%s.profile.gz" % UUID])
        with self.assertRaises(OSError):
            proctime.open_inside(fd, ["root", ".cache", "bazel", "_bazel_evil", "secret"], False)

    def test_a_profile_still_being_written_is_not_read(self):
        self.assertTrue(proctime.gzip_whole(profile(EVENTS)))
        self.assertFalse(proctime.gzip_whole(profile(EVENTS)[:-30]))
        self.assertFalse(proctime.gzip_whole(b"not gzip"))

    def test_the_summary_holds_phases_actions_the_critical_path_and_cache_checks(self):
        got = proctime.summarize_profile(profile(EVENTS))
        self.assertEqual(got["build_id"], "b1")
        self.assertEqual(got["start"], 1796857132.763)
        self.assertEqual(got["wall_ms"], 9400)
        self.assertEqual(got["phases_ms"], {"Initialize command": 400, "Load, analyze dependencies and build artifacts": 9000,
                                            "Complete build": 0})
        self.assertEqual(got["actions"], {"TestRunner": {"n": 1, "ms": 5000}, "CppCompile": {"n": 2, "ms": 5000}})
        self.assertEqual(got["critical_path"], [["action 'Testing //x:y'", 5000], ["action 'Compiling a.cc'", 3000]])
        self.assertEqual((got["critical_path_ms"], got["cache_checks"], got["gc_ms"]), (8000, {"n": 1, "ms": 20}, 7))
        self.assertIsNone(proctime.summarize_profile(gzip.compress(b"[1, 2")))

    def test_each_whole_profile_is_copied_once_and_summed_up_in_the_containers_records(self):
        root = self.tree()
        cg = self.base / "cgroup"
        (cg / ("lxc.payload.user-2000_%s" % NAME) / ".lxc").mkdir(parents=True)
        (cg / ("lxc.payload.user-2000_%s" % NAME) / ".lxc" / "cgroup.procs").write_text("4242\n")
        (self.proc / "4242").mkdir()
        os.symlink(str(root), str(self.proc / "4242" / "root"))
        rec_dir = self.base / "records"
        rec_dir.mkdir()
        r = proctime.Records(rec_dir)
        self.addCleanup(r.close)
        proctime.SKIPPED.clear()
        self.assertEqual(proctime.collect_profiles(self.cfg, r, cg, self.proc), 1)
        self.assertEqual(proctime.collect_profiles(self.cfg, r, cg, self.proc), 0, "copied once; the unfinished one waits")
        copy = rec_dir / "bazel" / NAME / ("command-%s.profile.gz" % UUID)
        self.assertEqual(copy.read_bytes(), profile(EVENTS))
        (line,) = (rec_dir / (NAME + ".jsonl")).read_text().splitlines()
        rec = json.loads(line)
        self.assertEqual((rec["kind"], rec["file"], rec["wall_ms"]), ("bazel", "bazel/%s/command-%s.profile.gz" % (NAME, UUID), 9400))
        self.assertEqual(r.take_grown(), ["bazel/%s/command-%s.profile.gz" % (NAME, UUID), NAME + ".jsonl"])


class FinishedFilesAndTheDropbox(Case):
    def setUp(self):
        super().setUp()
        self.dir = self.base / "records"
        self.dir.mkdir()
        self.cg = self.base / "cgroup"
        (self.cg / ("lxc.payload.user-2000_%s" % NAME)).mkdir(parents=True)
        self.r = proctime.Records(self.dir)
        self.addCleanup(self.r.close)

    def age(self, name, seconds):
        t = 1_796_000_000 - seconds
        os.utime(str(self.dir / name), (t, t))

    def test_a_gone_containers_file_and_a_past_host_day_are_compressed_once_quiet(self):
        self.r.write([{"container": NAME, "record": {"v": 2}}, {"container": "org-eng-1-gone", "record": {"v": 2}},
                      {"container": "host-user-2000-20200101", "record": {"v": 2}},
                      {"container": "org-eng-2-gone", "record": {"v": 2}}])
        self.r.settle()
        for n in (NAME, "org-eng-1-gone", "host-user-2000-20200101"):
            self.age(n + ".jsonl", 3600)
        self.age("org-eng-2-gone.jsonl", 60)
        done = sorted(self.r.finished(1_796_000_000, self.cg, "user-2000"))
        self.assertEqual(done, ["host-user-2000-20200101", "org-eng-1-gone"], "a live container and a file just written wait")
        self.r.take_grown()
        for n in done:
            self.assertEqual(self.r.compress(n), n + ".jsonl.gz")
        self.assertFalse((self.dir / "org-eng-1-gone.jsonl").exists())
        with gzip.open(str(self.dir / "org-eng-1-gone.jsonl.gz"), "rt") as f:
            self.assertEqual(f.read(), '{"v":2}\n')
        self.assertEqual(self.r.take_grown(), ["host-user-2000-20200101.jsonl.gz", "org-eng-1-gone.jsonl.gz"])

    def test_a_compressed_file_replaces_its_plain_copy_in_the_dropbox_and_old_files_leave_it_once(self):
        calls = []
        box = proctime.Dropbox(dict(self.cfg, dropbox="org-cache"), self.r, lambda e: None, self.cg)
        box.incus = lambda args: calls.append(args)
        (self.dir / "a.jsonl.gz").write_bytes(b"x")
        self.r.mark("a.jsonl.gz")
        box.push()
        self.assertEqual([c[:2] + [c[-1]] for c in calls], [["file", "push", "org-cache/var/lib/org-proctime/a.jsonl.gz"],
                                                            ["file", "delete", "org-cache/var/lib/org-proctime/a.jsonl"]])
        calls.clear()
        (self.dir / "old.jsonl.gz").write_bytes(b"x")
        (self.dir / "older.jsonl.gz").write_bytes(b"x")
        self.age("old.jsonl.gz", 4 * 86400)
        self.age("older.jsonl.gz", 15 * 86400)
        box.sweep(1_796_000_000)
        box.sweep(1_796_000_000)
        self.assertEqual(sorted(c[-1] for c in calls), ["org-cache/var/lib/org-proctime/old.jsonl.gz",
                                                       "org-cache/var/lib/org-proctime/older.jsonl.gz"])
        self.assertTrue((self.dir / "old.jsonl.gz").exists(), "kept on the node for keep_days")
        self.assertFalse((self.dir / "older.jsonl.gz").exists())


if __name__ == "__main__":
    unittest.main()
