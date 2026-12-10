#!/usr/bin/env python3
"""The unit suite, test by test, in worker processes side by side.

    python3 tests/run.py [-j N] [-k SUBSTRING ...] [--durations N]

The suite mostly waits (on its stand-ins for claude, incus and docker, and on polling loops), so run one
after another it takes minutes on a few CPU-seconds a test. Here N workers (default: 3 per core, at least
8) each import the suite once and take the next test as they finish one, the slowest first (`SLOW`,
measured; a test not named there goes after them in discovery order). Each test runs in a worker exactly as
`python3 -m unittest discover -s tests` would run it, one at a time in that worker, so a test that passes
there passes here unless it depends on another test having run before it in the same process.

What it prints ends as unittest's does (`Ran N tests in Xs`, then `OK` or `FAILED (...)`), which is what
`org upgrade`'s test step and CI read; a failure or error is printed whole, with what its worker wrote.
Standard library only, Python 3.9 or later.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from typing import Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))

# The tests that take longest, slowest first (seconds in a serial run of 915 tests at 66bf6e4, on a busy
# 4-core node). They start first so that none of them is left to run alone at the end.
SLOW = [
    "test_docker.DockerCase.test_runs_spread_over_nodes_and_a_named_node_is_respected",
    "test_docker.DockerCase.test_a_full_pool_queues_and_a_freed_slot_is_taken",
    "test_docker.DockerCase.test_looking_at_and_acting_on_an_engineers_machine",
    "test_cache.OrgUpMakesTheCache.test_org_up_reads_the_settings_as_dispatch_does_and_makes_nothing_under_a_bad_one",
    "test_manager_side.ManagerSide.test_two_engineers_at_once_on_separate_machines",
    "test_docker.DockerCase.test_a_failed_start_frees_the_slot",
    "test_docker.DockerCase.test_a_run_gets_a_container_and_everything_it_needs",
    "test_stop_force.StopForce.test_force_halts_when_the_container_still_does_not_answer_after_more_memory",
    "test_docker.DockerCase.test_without_logins_dispatch_still_works_and_says_so",
    "test_docker.DockerCase.test_a_queued_run_can_be_stopped",
    "test_plan.WhenARunFailsInAChain.test_a_pause_holds_the_whole_chain_tells_the_owner_once_and_a_release_starts_it",
    "test_incus_nodes.Nodes.test_a_second_run_goes_to_the_other_machine_and_everything_of_it_happens_there",
    "test_force_stop_syncing.ForceStopSyncing.test_a_forced_stop_is_not_shut_out_by_syncs_that_follow_one_another",
    "test_incus.ARun.test_slots_bound_how_many_engineers_run_at_once",
    "test_plan.OneReviewForOneRun.test_four_pumps_at_the_same_moment_start_one_review",
    "test_plan_end.WhenAPlanFinishes.test_without_a_notify_url_the_finished_line_is_still_written_once_and_no_outbox_appears",
    "test_cache.OrgUpMakesTheCache.test_a_cache_that_is_there_is_left_as_it_is_and_a_stopped_one_is_only_started",
    "test_plan_end.WhenAPlanFinishes.test_one_finished_alert_and_one_message_name_each_run_and_the_total_and_no_pause_is_written",
    "test_manager_side.ManagerSide.test_cli_round_trip",
    "test_incus_nodes.Nodes.test_an_idle_node_is_stopped_once_and_a_busy_one_is_not",
]


def ids(suite) -> List[str]:
    out = []
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            out += ids(t)
        else:
            out.append(t.id())
    return out


def discover() -> unittest.TestSuite:
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    return unittest.defaultTestLoader.discover(HERE, top_level_dir=HERE)


# ---------------------------------------------------------------- the worker

class Result(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.outcome = "ok"
        self.text = ""

    def _err(self, kind, test, err):
        self.outcome = kind
        self.text += "".join(traceback.format_exception(*err)) if isinstance(err, tuple) else str(err)

    def addError(self, test, err):
        super().addError(test, err)
        self._err("error", test, err)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._err("fail", test, err)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.outcome = "skip"

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.outcome = "ok"

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.outcome = "fail"
        self.text += "unexpected success\n"

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._err("fail" if issubclass(err[0], test.failureException) else "error", subtest, err)


def worker(fd: int) -> int:
    """Reads test ids on stdin, runs each, writes one JSON line a test to `fd`."""
    discover()
    loader = unittest.TestLoader()
    out = os.fdopen(fd, "w", buffering=1)
    for line in sys.stdin:
        tid = line.strip()
        if not tid:
            continue
        r = Result()
        t0 = time.monotonic()
        try:
            loader.loadTestsFromName(tid).run(r)
        except Exception:  # noqa: BLE001  a test that cannot even be loaded is an error of that test
            r.outcome, r.text = "error", traceback.format_exc()
        out.write(json.dumps({"id": tid, "outcome": r.outcome, "s": round(time.monotonic() - t0, 3), "text": r.text}) + "\n")
    return 0


# ---------------------------------------------------------------- the parent

class Worker:
    def __init__(self, n: int, logdir: str):
        r, w = os.pipe()
        self.log_path = os.path.join(logdir, "worker-%d.log" % n)
        self.log = open(self.log_path, "w+b")
        self.p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--worker", str(w)], stdin=subprocess.PIPE,
                                  stdout=self.log, stderr=subprocess.STDOUT, pass_fds=(w,), cwd=os.path.dirname(HERE),
                                  text=True, bufsize=1)
        os.close(w)
        self.fd = r
        self.buf = b""
        self.current: Optional[str] = None
        self.log_at = 0

    def give(self, tid: str) -> None:
        self.current = tid
        self.log_at = self.log.tell()
        self.p.stdin.write(tid + "\n")
        self.p.stdin.flush()

    def written(self) -> str:
        """What the worker wrote to stdout and stderr since its current test began."""
        self.log.flush()
        self.log.seek(self.log_at)
        text = self.log.read().decode("utf-8", "replace")
        self.log.seek(0, io.SEEK_END)
        return text


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="the unit suite, side by side")
    ap.add_argument("-j", type=int, default=max(8, 3 * (os.cpu_count() or 2)))
    ap.add_argument("-k", action="append", default=[], help="only tests whose id contains this")
    ap.add_argument("--durations", type=int, default=0, help="print the N slowest tests")
    ap.add_argument("--worker", type=int, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.worker is not None:
        return worker(a.worker)
    t0 = time.monotonic()
    every = ids(discover())
    if a.k:
        every = [t for t in every if any(k in t for k in a.k)]
    known = set(every)
    queue = [t for t in SLOW if t in known] + [t for t in every if t not in set(SLOW)]
    queue.reverse()  # pop() from the end
    results: Dict[str, dict] = {}
    logdir = tempfile.mkdtemp(prefix="org-tests-")
    sel = selectors.DefaultSelector()
    workers = [Worker(i, logdir) for i in range(min(a.j, len(queue)) or 1)]
    for w in workers:
        sel.register(w.fd, selectors.EVENT_READ, w)
        if queue:
            w.give(queue.pop())
    while any(w.current for w in workers):
        for key, _ in sel.select(timeout=5):
            w = key.data
            chunk = os.read(w.fd, 65536)
            if not chunk:  # the worker died: its test is an error, and the rest goes to the others
                if w.current:
                    results[w.current] = {"id": w.current, "outcome": "error", "s": 0,
                                          "text": "the worker running it exited (%s)\n" % w.p.wait(), "written": w.written()}
                    w.current = None
                sel.unregister(w.fd)
                continue
            w.buf += chunk
            while b"\n" in w.buf:
                line, w.buf = w.buf.split(b"\n", 1)
                r = json.loads(line.decode("utf-8", "replace"))
                if r["outcome"] in ("fail", "error"):
                    r["written"] = w.written()
                results[r["id"]] = r
                w.current = None
                if queue:
                    w.give(queue.pop())
    for w in workers:
        try:
            w.p.stdin.close()
            w.p.wait(timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            w.p.kill()
        w.log.close()
    took = time.monotonic() - t0
    missing = known - set(results)
    for tid in sorted(missing):  # a test given to a worker that died before it began
        results[tid] = {"id": tid, "outcome": "error", "s": 0, "text": "never ran: its worker died\n"}
    bad = [r for r in results.values() if r["outcome"] in ("fail", "error")]
    for r in sorted(bad, key=lambda r: r["id"]):
        sys.stderr.write("=" * 70 + "\n%s: %s\n" % ("FAIL" if r["outcome"] == "fail" else "ERROR", r["id"]) + "-" * 70 + "\n")
        sys.stderr.write(r["text"])
        if r.get("written", "").strip():
            sys.stderr.write("\n-- what its worker wrote meanwhile --\n" + r["written"][-4000:] + "\n")
    if a.durations:
        sys.stderr.write("\nSlowest tests:\n")
        for r in sorted(results.values(), key=lambda r: -r["s"])[:a.durations]:
            sys.stderr.write("%8.3fs  %s\n" % (r["s"], r["id"]))
    skipped = sum(1 for r in results.values() if r["outcome"] == "skip")
    fails = sum(1 for r in bad if r["outcome"] == "fail")
    errors = len(bad) - fails
    sys.stderr.flush()
    print("-" * 70)
    print("Ran %d tests in %.3fs (%d workers)" % (len(results), took, len(workers)))
    print("")
    if bad:
        print("FAILED (%s)" % ", ".join(p for p in ("failures=%d" % fails if fails else "", "errors=%d" % errors if errors else "",
                                                   "skipped=%d" % skipped if skipped else "") if p))
        return 1
    print("OK" + (" (skipped=%d)" % skipped if skipped else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
