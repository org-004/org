"""Bringing the nodes' per-process records home and summing them up (incus/proctime/collect.py), on files of the test's own."""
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
_spec = importlib.util.spec_from_file_location("collect", ROOT / "incus" / "proctime" / "collect.py")
collect = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collect)

S = 1_000_000_000
T0 = 1_796_000_000.0


def ex(pid, end, cpu, elapsed=1.0, argv=("cc1plus",), **kw):
    return dict({"v": 2, "kind": "exit", "end": end, "elapsed_ns": int(elapsed * S), "cpu_ns": int(cpu * S), "wait_ns": 0,
                 "pid": pid, "argv": list(argv), "comm": argv[0]}, **kw)


def al(pid, at, start, cpu, argv=("bazel(sba)",)):
    return {"v": 2, "kind": "alive", "at": at, "start": start, "pid": pid, "argv": list(argv), "comm": "java",
            "cpu_ns": int(cpu * S), "wait_ns": 0}


class Case(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="org-collect-"))
        self.addCleanup(shutil.rmtree, str(self.base), ignore_errors=True)

    def write(self, rel, recs, gz=False):
        p = self.base / "into" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(r) + "\n" for r in recs)
        if gz:
            with gzip.open(str(p), "wt") as f:
                f.write(text)
        else:
            p.write_text(text)
        return p


class Listing(unittest.TestCase):
    def test_only_paths_the_service_writes_are_taken(self):
        text = ("org-eng-1-a.jsonl\t10\norg-eng-1-a.jsonl.gz\t5\nbazel/org-eng-1-a/command-80a955cd-f7bc-45b9-86c5-eb1476d7db18.profile.gz\t7\n"
                "../etc/passwd\t1\nbazel/../../x\t1\n/abs\t1\nhost-user-2000-20261209.jsonl\tx\n")
        self.assertEqual(collect.listing(text), {"org-eng-1-a.jsonl": 10, "org-eng-1-a.jsonl.gz": 5,
                                                 "bazel/org-eng-1-a/command-80a955cd-f7bc-45b9-86c5-eb1476d7db18.profile.gz": 7})


class Usage(unittest.TestCase):
    def test_a_process_living_across_the_windows_start_counts_only_what_it_used_inside(self):
        recs = [al(10, T0 - 600, T0 - 7200, 100), al(10, T0 + 600, T0 - 7200, 160), ex(10, T0 + 900, 175, elapsed=8100, argv=("bazel(sba)",)),
                ex(11, T0 + 50, 3), ex(12, T0 - 50, 9)]
        got = {e["name"]: e for e in collect.usage(recs, T0, T0 + 3600)}
        self.assertEqual(got["bazel(sba)"]["cpu_ns"], 75 * S)
        self.assertEqual(got["cc1plus"]["cpu_ns"], 3 * S, "a process that ended before the window is not counted")

    def test_a_process_first_seen_alive_inside_the_window_counts_from_that_line_when_it_started_before(self):
        recs = [al(20, T0 + 600, T0 - 7200, 500), al(20, T0 + 1200, T0 - 7200, 530)]
        (e,) = collect.usage(recs, T0, T0 + 3600)
        self.assertEqual(e["cpu_ns"], 30 * S)
        recs = [al(21, T0 + 600, T0 + 100, 40), al(21, T0 + 1200, T0 + 100, 70)]
        (e,) = collect.usage(recs, T0, T0 + 3600)
        self.assertEqual(e["cpu_ns"], 70 * S, "born inside: all of it")

    def test_two_lines_of_one_process_are_one_process_and_a_dropped_line_is_no_process(self):
        recs = [ex(30, T0 + 10, 4, argv=("git",)), ex(30, T0 + 10.01, 5, argv=("git",)), ex(31, T0 + 11, 1),
                {"v": 2, "kind": "dropped", "records": 7, "hour": T0, "from": T0, "until": T0 + 5, "cap": 3}]
        got = collect.usage(recs, T0, T0 + 3600)
        self.assertEqual([(e["name"], e["cpu_ns"]) for e in got], [("git", 5 * S), ("cc1plus", 1 * S)])

    def test_a_file_is_summed_as_it_is_read_not_held(self):
        p = Path(tempfile.mkdtemp(prefix="org-collect-")) / "f.jsonl.gz"
        self.addCleanup(shutil.rmtree, str(p.parent), ignore_errors=True)
        recs = [al(1, T0 + 600, T0, 10, argv=("claude",))] + [ex(100 + i, T0 + i, 1) for i in range(2000)] + [ex(1, T0 + 4000, 50, 4000, ("claude",))]
        with gzip.open(str(p), "wt") as f:
            f.write("".join(json.dumps(r) + "\n" for r in recs))
        read = []
        gen = collect.file_usage(p, 0, float("inf"), lambda r: read.append(1))
        first = next(gen)
        self.assertEqual((first["name"], first["cpu_ns"]), ("claude", 50 * S), "a long-lived process is summed at its first line")
        self.assertLess(len(read), collect.SETTLE_S + 10, "the first process is summed once the records have moved on")
        rest = list(gen)
        self.assertEqual((len(rest), len(read)), (2000, len(recs)))
        s = collect.summarize([first] + rest)
        self.assertEqual((s["processes"], s["cpu_s"], s["by_program"][0][:3]), (2001, 2050.0, ["cc1plus", 2000, 2000.0]))

    def test_names_group_interpreters_by_their_script(self):
        self.assertEqual(collect.name_of({"argv": ["python3", "-B", "site/site_cost.py", "--check"]}), "python3 site_cost.py")
        self.assertEqual(collect.name_of({"argv": ["python3", "-m", "org", "pump"]}), "python3 -m org")
        self.assertEqual(collect.name_of({"argv": ["/bin/bash", "-c", "source x; eval 'ls'"]}), "bash -c")
        self.assertEqual(collect.name_of({"argv": ["timeout", "300", "./plan_layout", "x"]}), "timeout plan_layout")
        self.assertEqual(collect.name_of({"argv": None, "comm": "sleep"}), "[sleep]")


class SummariesAndTheRanking(Case):
    def test_a_finished_runs_summary_is_written_once_into_its_ledger_folder(self):
        runs = self.base / "runs"
        (runs / "409-x-r2").mkdir(parents=True)
        self.write("vm/org-eng-409-x-r2.jsonl.gz", [
            ex(1, T0, 2, delay={"blkio": 5 * S}), ex(2, T0 + 1, 3, argv=("score_layout",)),
            {"v": 2, "kind": "bazel", "start": T0, "wall_ms": 9000, "critical_path_ms": 4000,
             "actions": {"CppCompile": {"n": 3, "ms": 6000}}}], gz=True)
        self.write("vm/org-eng-410-gone-r1.jsonl.gz", [ex(1, T0, 1)], gz=True)   # no ledger folder: skipped
        self.write("vm/org-eng-411-live-r1.jsonl", [ex(1, T0, 1)])               # not finished: skipped
        self.assertEqual(collect.run_summaries(self.base / "into", runs), 1)
        s = json.loads((runs / "409-x-r2" / "proctime.json").read_text())
        self.assertEqual((s["run"], s["node"], s["processes"], s["cpu_s"], s["delay_s"]), ("409-x-r2", "vm", 2, 5.0, {"blkio": 5.0}))
        self.assertEqual(s["by_program"][0], ["score_layout", 1, 3.0, 0.0, 1.0])
        self.assertEqual(s["bazel"], {"commands": 1, "wall_s": 9.0, "critical_path_s": 4.0, "actions": {"CppCompile": [3, 6.0]}})
        self.assertEqual(collect.run_summaries(self.base / "into", runs), 0, "once")

    def test_the_ranking_sums_engineers_runs_bazel_and_orgs_own_processes_apart(self):
        now = T0 + 3600
        p = self.write("w1/org-eng-1-a.jsonl", [ex(1, T0 + 10, 7200, argv=("count_faults",)), ex(2, T0 + 20, 3600)])
        self.write("w2/org-eng-2-b.jsonl.gz", [ex(1, T0 + 10, 3600, argv=("count_faults",)),
                                               {"v": 2, "kind": "bazel", "start": T0 + 5, "wall_ms": 60000, "critical_path_ms": 30000,
                                                "actions": {"TestRunner": {"n": 2, "ms": 90000}}}], gz=True)
        self.write("w2/org-eng-kpi-7.jsonl", [ex(1, T0 + 10, 99999, argv=("kpi",))])
        self.write("vm/host-user-2000-20261209.jsonl", [al(5, T0 - 100, T0 - 9000, 1000, argv=("python3", "-m", "org", "pump")),
                                                        al(5, T0 + 3000, T0 - 9000, 2800, argv=("python3", "-m", "org", "pump"))])
        for f in (self.base / "into").rglob("*.jsonl*"):
            os.utime(str(f), (now, now))
        text = collect.ranking(self.base / "into", 1, now)
        self.assertIn("2 engineers' runs, 4.0 CPU-hours", text)
        self.assertIn("| `count_faults` | 3.0 | 75.0% | 2 | 2 |", text)
        self.assertNotIn("kpi", text)
        self.assertIn("| TestRunner | 2 | 0.03 |", text)
        self.assertIn("| `python3 -m org` | 0.8 | 1 |", text, "born inside the day: all 2,800 CPU-s")


class MemoryByProgram(Case):
    def records(self):
        return [ex(1, T0 + 1, 1, argv=("cc1plus",), peak_rss_kb=1024), ex(2, T0 + 2, 1, argv=("cc1plus",), peak_rss_kb=5 * 1024),
                ex(3, T0 + 3, 1, argv=("cc1plus",)),                                      # an old record: no figure
                ex(4, T0 + 4, 1, argv=("plan_layout",), peak_rss_kb=900 * 1024, signal=9, oom_victim=True),
                ex(5, T0 + 5, 1, argv=("sleep", "1"), signal=9),                           # SIGKILL, no peak
                ex(6, T0 + 6, 1, argv=("sleep", "1"), peak_rss_kb=100, signal=15)]

    def test_a_runs_summary_has_memory_by_program_and_the_killed_and_leaves_out_records_without_a_peak(self):
        runs = self.base / "runs"
        (runs / "9-x-r1").mkdir(parents=True)
        self.write("vm/org-eng-9-x-r1.jsonl.gz", self.records(), gz=True)
        self.assertEqual(collect.run_summaries(self.base / "into", runs), 1)
        s = json.loads((runs / "9-x-r1" / "proctime.json").read_text())
        self.assertEqual(s["v"], 2)
        m = s["memory"]
        self.assertEqual((m["known"], m["unknown"]), (4, 2))
        self.assertEqual(m["by_program"][0][:3], ["plan_layout", 1, 900 * 1024])
        by = {r[0]: r for r in m["by_program"]}
        self.assertEqual(by["cc1plus"][1:3], [2, 5 * 1024])
        self.assertTrue(5 * 1024 * 0.95 <= by["cc1plus"][3] <= 5 * 1024, "p95 within a bucket of the largest")
        self.assertEqual(m["killed_n"], 2)
        self.assertEqual(m["oom_victims"], 1)
        self.assertEqual(m["killed"], [{"name": "plan_layout", "peak_kb": 900 * 1024, "oom_victim": True},
                                       {"name": "sleep", "peak_kb": None}])
        self.assertEqual(s["by_program"][0][0], "cc1plus", "the CPU figures are what they were")
        self.assertEqual(s["processes"], 6)

    def test_the_percentile_follows_the_distribution_not_the_maximum(self):
        sums = collect.Sums()
        for kb in [1000] * 99 + [1_000_000]:
            sums.add({"name": "p", "cpu_ns": 0, "wait_ns": 0, "elapsed_ns": 0, "delay": {}, "pre": False, "peak_kb": kb})
        n, big, p95 = sums.memory()["by_program"][0][1:]
        self.assertEqual((n, big), (100, 1_000_000))
        self.assertTrue(1000 <= p95 <= 1000 * 1.05, p95)

    def test_the_ranking_has_the_memory_table_says_what_it_left_out_and_counts_runs(self):
        now = T0 + 3600
        self.write("vm/org-eng-1-a.jsonl", self.records())
        self.write("w1/org-eng-2-b.jsonl", [ex(1, T0 + 1, 1, argv=("plan_layout",), peak_rss_kb=2048)])
        self.write("w1/org-eng-kpi-3.jsonl", [ex(1, T0 + 1, 1, argv=("kpi",), peak_rss_kb=99999999)])
        for f in (self.base / "into").rglob("*.jsonl*"):
            os.utime(str(f), (now, now))
        text = collect.ranking(self.base / "into", 1, now)
        self.assertIn("## Memory by program", text)
        self.assertIn("5 of 7 (2 left out", text)
        self.assertIn("| `plan_layout` | 2 | 900.0 | ", text)
        row = [x for x in text.split("## Memory by program")[1].splitlines() if x.startswith("| `plan_layout`")][0]
        self.assertTrue(row.endswith("| 2 |"), row)
        self.assertIn("| `cc1plus` | 2 | 5.0 | ", text)
        self.assertNotIn("kpi", text)
        self.assertIn("Ended by SIGKILL: 2 processes, of which 1 chosen", text)

    def test_records_all_without_a_peak_say_so_and_make_no_table(self):
        now = T0 + 3600
        self.write("vm/org-eng-1-a.jsonl", [ex(1, T0 + 1, 1)])
        for f in (self.base / "into").rglob("*.jsonl*"):
            os.utime(str(f), (now, now))
        text = collect.ranking(self.base / "into", 1, now)
        self.assertIn("0 of 1 (1 left out", text)
        self.assertIn("No process of the window has a recorded peak yet.", text)


if __name__ == "__main__":
    unittest.main()
