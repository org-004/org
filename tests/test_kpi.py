"""KPIs measured from each project's main (org/kpi.py), against a fixture repository, a stub
command, the simulated `incus` and a `psql` that writes down what it was given.

The fixture project `acme` has one repository, `acme/widget`, cloned from a directory of the
test's own (kpi.clone_url). Its manifest names two KPIs: `lines` (paths src/) and `docs` (paths
docs/), both measured by kpi/count.py, which counts the lines of the files under a directory of
TREE. A file src/FAIL in TREE makes it exit 1, src/BAD makes it print a bad line first.
"""
import io
import json
import os
import stat
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, dispatch, doctor, kpi, power, store  # noqa: E402
from org.util import write_json  # noqa: E402
from test_incus import TEMPLATE, IncusCase  # noqa: E402
from test_store import FAKE_PSQL, URL  # noqa: E402

COUNT = r'''import json, os, sys
what, tree = sys.argv[1], sys.argv[2]
if os.path.exists(os.path.join(tree, "src", "FAIL")):
    sys.exit("asked to fail")
if os.path.exists(os.path.join(tree, "src", "BAD")):
    print("this is not json")
    print(json.dumps({"kpi": what, "series": "nope", "value": 1}))
if what == "daily":
    print(json.dumps({"kpi": what, "series": "total", "value": 7, "note": "read", "commit": open(os.path.join(tree, "counted")).read().strip()}))
    sys.exit(0)
if what == "slow":
    import time
    open(os.path.expanduser("~/slow-started"), "w").close()
    time.sleep(60)
n = 0
for d, _, files in os.walk(os.path.join(tree, "docs" if what == "docs" else "src")):
    for f in files:
        n += len(open(os.path.join(d, f)).read().splitlines())
print(json.dumps({"kpi": what, "series": "total", "value": n, "note": "files under " + what}))
'''


def manifest(slow=False):
    kpis = [{"program": "widgets", "id": "lines", "name": "Lines of source", "unit": "lines", "better": "lower", "tier": "P0",
             "description": "Lines under src/.", "series": [{"id": "total", "name": "Total"}],
             "command": ["python3", "kpi/count.py", "lines"], "paths": ["src"], "timeout_s": 60},
            {"program": "widgets", "id": "docs", "name": "Lines of docs", "unit": "lines", "better": "higher", "tier": "P1",
             "description": "Lines under docs/.", "series": [{"id": "total", "name": "Total", "dashed": True}],
             "command": ["python3", "kpi/count.py", "docs"], "paths": ["docs/"], "timeout_s": 60}]
    if slow:
        kpis.append({"program": "widgets", "id": "slow", "name": "A benchmark", "unit": "s", "better": "lower", "tier": "P0",
                     "description": "Hours of checks.", "series": [{"id": "total", "name": "Total"}],
                     "command": ["python3", "kpi/count.py", "slow"], "paths": ["bench"], "timeout_s": 4000})
    return json.dumps({"kpis": kpis}, indent=1)


class KpiCase(IncusCase):
    def setUp(self):
        super().setUp()
        self.fakebin = self.tmp / "fakepsql"
        self.fakebin.mkdir()
        psql = self.fakebin / "psql"
        psql.write_text(FAKE_PSQL)
        psql.chmod(psql.stat().st_mode | stat.S_IXUSR)
        self.psql_out = self.tmp / "psql-out"
        self.psql_out.mkdir()
        os.environ["PATH"] = "%s%s%s" % (self.fakebin, os.pathsep, os.environ["PATH"])
        os.environ["FAKE_PSQL_OUT"] = str(self.psql_out)
        self.env_path = self.tmp / "supabase.env"
        self.env_path.write_text("SUPABASE_DB_URL='%s'\n" % URL)
        self.remote = self.tmp / "remote"
        self.repo = self.remote / "acme" / "widget"
        self.repo.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.write("kpi/kpis.json", manifest())
        self.write("kpi/count.py", COUNT)
        self.write("src/a.py", "a = 1\nb = 2\n")
        self.write("docs/readme.md", "hello\n")
        self.c0 = self.commit("first")
        write_json(self.ledger.projects_path, {"acme": {"repos": ["acme/widget"]}})
        self.set_config()
        self.said = []
        kpi._said.clear()
        self.addCleanup(self.reap_fetches)

    def reap_fetches(self):
        """A step without `wait` leaves its fetch in `kpi._fetching`: end it here, or it runs on
        into the next test under the same key and warns at exit (which fails `org upgrade`)."""
        for proc, _ in list(kpi._fetching.values()):
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stderr:
                proc.stderr.close()
        kpi._fetching.clear()

    def set_config(self, **extra):
        write_json(self.ledger.config_path, {"machines": {"detach": "nohup", "incus": {"slots": 2}},
                                             "store": {"env_file": str(self.env_path)},
                                             "kpi": dict({"every_s": 0, "api_url": "", "clone_url": "file://%s/{repo}" % self.remote}, **extra)})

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

    def drive(self, seconds=240, t=None):
        """Step the KPI step, a virtual 21 s apart from `t` (now by default), until nothing is running
        or waiting. The last virtual time stepped is kept in `self.last_t`."""
        t, end = (time.time() if t is None else t), time.time() + seconds
        while time.time() < end:
            kpi.step(self.ledger, self.log, t=t, wait=True)
            self.last_t = t
            st = kpi.load_state(self.ledger)
            if not st["job"] and not any(r["pending"] for r in st["repos"].values()):
                return st
            t += 21
            time.sleep(0.1)
        self.fail("the KPI step did not settle: %s\n%s" % (kpi.load_state(self.ledger), "\n".join(self.said)))

    def measuring(self, commit):
        return [m for m in self.said if "measuring" in m and (" at %s " % commit[:7]) in m]

    def kpi_boxes(self):
        return sorted(p.name for p in self.root.iterdir() if p.name.startswith("org-eng-kpi-"))


class Measuring(KpiCase):
    def test_a_new_commit_is_measured_once_an_untouched_kpi_is_skipped_and_the_rows_are_what_store_sends(self):
        self.drive()
        # First sight of the repository: every KPI at its newest commit, in one container, gone afterwards.
        self.assertEqual(len(self.measuring(self.c0)), 1, self.said)
        self.assertIn("measuring lines, docs at %s" % self.c0[:7], self.measuring(self.c0)[0])
        points = kpi.load_points(self.ledger)
        self.assertEqual(points[kpi.point_key("acme", self.c0, "lines")]["values"], [{"series": "total", "value": 2.0, "note": "files under lines"}])
        self.assertEqual(points[kpi.point_key("acme", self.c0, "docs")]["values"][0]["value"], 1.0)
        self.assertEqual(self.kpi_boxes(), [])
        # A commit that touches src/ only: `lines` is measured at it, once; `docs` is not.
        self.write("src/b.py", "c = 3\n")
        c1 = self.commit("more source")
        self.drive()
        self.assertEqual(len(self.measuring(c1)), 1, self.said)
        self.assertIn("measuring lines at %s" % c1[:7], self.measuring(c1)[0])
        points = kpi.load_points(self.ledger)
        self.assertIn(kpi.point_key("acme", c1, "lines"), points)
        self.assertNotIn(kpi.point_key("acme", c1, "docs"), points)
        self.assertEqual(points[kpi.point_key("acme", c1, "lines")]["values"][0]["value"], 3.0)
        # Nothing new on main: nothing measured again.
        before = len([m for m in self.said if "measuring" in m])
        self.drive()
        self.assertEqual(len([m for m in self.said if "measuring" in m]), before)
        # The rows store.rows would send.
        rows = store.rows(self.ledger)
        mine = [(r["kpi"], r["commit"], r["value"]) for r in rows["org_kpi_points"] if r["project"] == "acme"]
        self.assertEqual(sorted(mine), sorted([("docs", self.c0, 1.0), ("lines", self.c0, 2.0), ("lines", c1, 3.0)]))
        row = next(r for r in rows["org_kpi_points"] if r["commit"] == c1)
        self.assertEqual(row["program"], "widgets")
        self.assertEqual(row["series"], "total")
        self.assertEqual(row["definition_commit"], c1)
        self.assertEqual(row["at"], float(self.git("show", "-s", "--format=%ct", c1)))
        self.assertIsNotNone(row["measured_at"])
        k = next(r for r in rows["org_kpis"] if r["kpi"] == "docs")
        self.assertEqual((k["program"], k["project"], k["ord"], k["series"], k["definition_commit"]),
                         ("widgets", "acme", 1, [{"id": "total", "name": "Total", "dashed": True}], c1))
        self.assertEqual({r["kpi"] for r in rows["org_kpis"] if r["program"] == "platform"}, {"slot_hours", "idle_gap", "usd_per_done"})
        # They go to the database in one sync, with the tables made first.
        got = store.sync(self.ledger)
        self.assertEqual(got["sent"]["org_kpi_points"], 3)
        sql = "".join(json.loads(p.read_text())["sql"] for p in sorted(self.psql_out.iterdir()))
        self.assertIn("create table if not exists public.org_kpi_points", sql)
        self.assertIn("on conflict (project, kpi, series, commit)", sql)
        self.assertNotIn("p@ss", sql)

    def test_the_job_runs_in_a_container_from_the_template_with_a_memory_limit_and_no_token(self):
        self.drive()
        copies = [c for c in self.calls() if c[0] == "copy"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0][:4], ["copy", "-q", "org-base", "org-eng-kpi-1"])
        self.assertTrue(any(w.startswith("limits.memory=") for w in copies[0]), copies[0])
        self.assertIn(["delete", "-q", "-f", "org-eng-kpi-1"], self.calls())
        self.assertTrue(any("systemd-run" in c and "kpi-job.sh" in c[-1] for c in self.calls()))
        # Nothing was pushed into it but the job: no token file, no database address.
        for c in self.calls():
            self.assertNotIn("p@ss", json.dumps(c))
            self.assertNotIn("claude-token", json.dumps(c))

    def test_measuring_a_commit_twice_leaves_one_set_of_rows(self):
        self.drive()
        first = kpi.load_points(self.ledger)[kpi.point_key("acme", self.c0, "lines")]["measured_at"]
        rows_before = [r for r in store.rows(self.ledger)["org_kpi_points"] if r["project"] == "acme"]
        with kpi.locked(self.ledger):
            st = kpi.load_state(self.ledger)
            st["repos"]["acme acme/widget"]["pending"].append({"commit": self.c0, "kpi": "lines", "at": 0, "tries": 0, "seq": 99})
            write_json(kpi.state_path(self.ledger), st)
        # Under load the first drive's virtual clock can end ahead of the wall clock: go on from it.
        self.drive(t=max(time.time(), self.last_t + 21))
        self.assertEqual(len(self.measuring(self.c0)), 2)
        points = kpi.load_points(self.ledger)
        self.assertEqual(len([k for k in points if k.startswith("acme|%s|" % self.c0)]), 2)  # lines and docs, once each
        self.assertGreater(points[kpi.point_key("acme", self.c0, "lines")]["measured_at"], first)
        rows_after = [r for r in store.rows(self.ledger)["org_kpi_points"] if r["project"] == "acme"]
        key = lambda r: (r["project"], r["kpi"], r["series"], r["commit"])  # noqa: E731
        self.assertEqual(sorted(map(key, rows_after)), sorted(map(key, rows_before)))
        self.assertEqual(len(set(map(key, rows_after))), len(rows_after))

    def test_bad_lines_are_refused_and_logged_and_the_good_ones_stand(self):
        self.write("src/BAD", "")
        self.commit("a bad line")
        self.drive()
        refused = [m for m in self.said if "refused" in m]
        self.assertEqual(len(refused), 4, self.said)  # two bad lines for each of the two KPIs
        self.assertTrue(any("not JSON" in m for m in refused))
        self.assertTrue(any("series 'nope' is not one of ['total']" in m for m in refused))
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(kpi.load_points(self.ledger)[kpi.point_key("acme", head, "lines")]["values"][0]["value"], 2.0)

    def test_a_failing_command_is_logged_and_tried_once_more_and_no_more(self):
        self.drive()
        self.write("src/FAIL", "")
        c1 = self.commit("this breaks the script")
        self.drive()
        self.assertEqual(len(self.measuring(c1)), 2, self.said)
        self.assertTrue(any("failed, to be tried once more" in m and "asked to fail" in m for m in self.said), self.said)
        self.assertTrue(any("failed (2 tries), left" in m for m in self.said), self.said)
        self.drive()
        self.assertEqual(len(self.measuring(c1)), 2)
        self.assertNotIn(kpi.point_key("acme", c1, "lines"), kpi.load_points(self.ledger))
        rows = kpi.doctor_rows(self.ledger)
        self.assertEqual(len(rows), 1)
        ok, name, said = rows[0]
        self.assertFalse(ok)
        self.assertEqual(name, "kpi acme (acme/widget)")
        self.assertIn("last failure", said)
        self.assertIn("lines at %s: exited 1" % c1[:7], said)

    def test_with_the_store_off_nothing_runs(self):
        self.env_path.unlink()
        self.assertIsNone(kpi.step(self.ledger, self.log, wait=True))
        self.assertFalse(kpi.state_path(self.ledger).exists())
        self.assertEqual(self.calls(), [])


class Sharing(KpiCase):
    def queue_a_run(self):
        self.ledger.save_run("001-x-r1", {"state": "queued", "spec_id": "001-x"})

    def test_a_cheap_job_holds_a_slot_and_starts_while_a_run_is_queued(self):
        self.queue_a_run()
        kpi.step(self.ledger, self.log, wait=True)
        job = kpi.load_state(self.ledger)["job"]  # due and cheap: it takes the free slot, the queued run or not
        self.assertEqual(job["machine"]["node"], "vm")
        self.assertEqual(dispatch.node_load(self.ledger), {("incus", "vm"): 1})
        self.drive()
        self.assertEqual(dispatch.node_load(self.ledger), {})

    def test_a_run_held_by_its_plan_or_share_does_not_hold_kpis_back(self):
        self.ledger.save_run("001-x-r1", {"state": "queued", "spec_id": "001-x", "queue_reason": "waits for 140 to be done"})
        self.assertEqual(kpi.queued(self.ledger), [])
        self.drive()
        self.assertEqual(len(self.measuring(self.c0)), 1)
        self.ledger.save_run("001-x-r1", {"state": "queued", "spec_id": "001-x", "queue_reason": "no free slot on vm (2/2)"})
        self.assertEqual(kpi.queued(self.ledger), ["001-x-r1"])

    def test_a_long_job_stops_for_a_queued_run_and_a_long_kpi_is_measured_at_the_newest_commit(self):
        self.drive()
        self.write("kpi/kpis.json", manifest(slow=True))
        self.write("bench/x", "1\n")
        c1 = self.commit("a benchmark")
        self.write("bench/y", "2\n")
        c2 = self.commit("more of it")
        t = time.time()
        kpi.step(self.ledger, self.log, t=t, wait=True)
        # c1 changed the manifest, so every KPI was due there; `slow` only at c2, the newest.
        self.assertTrue(any("slow skipped at %s" % c1[:7] in m for m in self.said), self.said)
        st = self.drive_until(lambda st: st["job"] and st["job"]["long"], t)
        self.assertEqual((st["job"]["commit"], st["job"]["kpis"]), (c2, ["slow"]))
        # Fake Incus deletes a directory without stopping the detached process.
        # Preempt during the measurement, once both git checkouts have finished writing.
        ready = self.box(st["job"]["machine"]["name"]) / "home" / "slow-started"
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready.exists(), "the slow KPI never started")
        self.queue_a_run()
        self.assertEqual(kpi.step(self.ledger, self.log, t=t + 30, wait=True), "preempted")
        st = kpi.load_state(self.ledger)
        self.assertIsNone(st["job"])
        self.assertEqual([(p["commit"], p["kpi"], p["tries"]) for p in st["repos"]["acme acme/widget"]["pending"]], [(c2, "slow", 0)])
        self.assertEqual(self.kpi_boxes(), [])
        self.assertEqual(dispatch.node_load(self.ledger), {})

    def drive_until(self, cond, t, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            kpi.step(self.ledger, self.log, t=t, wait=True)
            st = kpi.load_state(self.ledger)
            if cond(st):
                return st
            t += 21
            time.sleep(0.1)
        self.fail("not reached: %s" % "\n".join(self.said))


class Priority(KpiCase):
    """A cheap job, or one that has waited over kpi.max_wait_s, takes the next slot that frees on its
    node, ahead of a queued run; the dispatcher leaves the slot to it."""
    H = 3600

    def setUp(self):
        super().setUp()
        self.n = 0

    def occupy(self, node="vm"):
        self.n += 1
        run_id = "00%d-held-r1" % self.n
        self.ledger.save_run(run_id, {"state": "executing", "spec_id": run_id[:-3], "machine": {"kind": "incus", "name": "m" + run_id, "node": node}})
        return run_id

    def release(self, run_id):
        rec = self.ledger.run(run_id)
        rec.update(state="done", final=True)
        self.ledger.save_run(run_id, rec)

    def queue_real_run(self, title="Queued"):
        run_id, rec = dispatch.dispatch(self.ledger, self.approved(title), log=lambda m: None)
        self.assertEqual(rec["state"], "queued", rec)
        return run_id

    def pending(self):
        return [p for r in kpi.load_state(self.ledger)["repos"].values() for p in r["pending"]]

    def only_slow(self):
        """Keep the long KPI's pending item alone: the cheap ones due beside it are not what is tried."""
        with kpi.locked(self.ledger):
            st = kpi.load_state(self.ledger)
            for r in st["repos"].values():
                r["pending"] = [p for p in r["pending"] if p["kpi"] == "slow"]
            write_json(kpi.state_path(self.ledger), st)

    def long_pending(self, wait_h=0.0):
        """A long item pending on a full node, waiting since `wait_h` hours before the returned time."""
        self.drive()
        self.write("kpi/kpis.json", manifest(slow=True))
        self.write("bench/x", "1\n")
        c1 = self.commit("a benchmark")
        t = time.time() + 100
        a, b = self.occupy(), self.occupy()
        kpi.step(self.ledger, self.log, t=t - wait_h * self.H, wait=True)
        self.only_slow()
        self.assertEqual([(p["commit"], p["kpi"]) for p in self.pending()], [(c1, "slow")])
        return c1, t, a, b

    def test_a_cheap_job_takes_the_slot_that_frees_and_the_queued_run_is_placed_after_it(self):
        a, b = self.occupy(), self.occupy()
        kpi.step(self.ledger, self.log, wait=True)  # the commit is seen and due; the node is full
        run_id = self.queue_real_run()
        self.assertEqual(dispatch.pump(self.ledger), [])
        self.assertIsNone(kpi.load_state(self.ledger)["job"], "the node is full: the job waits for a slot")
        self.assertEqual(kpi.reserved(self.ledger), {("incus", "vm"): 1})
        self.assertIn("no free slot on any node (vm 2/2; one held for a KPI measurement on vm)", self.ledger.run(run_id)["queue_reason"])
        self.release(a)  # a slot frees
        machine = {"kind": "incus", "name": "x"}
        self.assertIsNone(dispatch.place(self.ledger, machine), "the dispatcher does not place a run into the slot a job is about to take")
        self.assertEqual(dispatch.pump(self.ledger), [], "the run waits and the job starts in the same pump")
        st = kpi.load_state(self.ledger)
        self.assertEqual((st["job"]["machine"]["node"], st["job"]["long"]), ("vm", False))
        self.assertEqual(self.ledger.run(run_id)["state"], "queued")
        self.assertEqual(dispatch.node_load(self.ledger), {("incus", "vm"): 2}, "never beyond the node's two slots")
        self.assertIsNone(kpi._free_slot(self.ledger, self.ledger.config()))
        self.assertEqual(dispatch.pump(self.ledger), [], "while the job holds the slot the run stays queued")
        self.drive()  # the job ends
        self.assertIsNone(kpi.load_state(self.ledger)["job"])
        self.assertEqual(dispatch.pump(self.ledger), [run_id], "the pump after the job ends places the run")
        self.assertEqual(self.wait_final(run_id)["state"], "done")

    def test_a_long_item_younger_than_max_wait_lets_the_run_go_first_and_a_running_long_job_stops_for_a_run(self):
        c1, t, a, b = self.long_pending(wait_h=5.0)
        run_id = self.queue_real_run()
        self.release(a)
        self.assertEqual(kpi.reserved(self.ledger), {}, "a long item that has not waited long holds no slot")
        self.assertEqual(dispatch.pump(self.ledger), [run_id], "the run is placed first, as before")
        self.assertIsNone(kpi.load_state(self.ledger)["job"])
        self.release(b)
        self.assertEqual(kpi.step(self.ledger, self.log, t=t, wait=True), "started")
        job = kpi.load_state(self.ledger)["job"]
        self.assertEqual((job["kpis"], job["long"], job.get("aged")), (["slow"], True, None))
        self.ledger.save_run("009-y-r1", {"state": "queued", "spec_id": "009-y"})
        self.assertEqual(kpi.step(self.ledger, self.log, t=t + 30, wait=True), "preempted")
        self.assertEqual([(p["commit"], p["kpi"], p["tries"]) for p in self.pending()], [(c1, "slow", 0)])

    def test_a_long_item_older_than_max_wait_takes_the_slot_and_is_not_stopped_for_a_run(self):
        c1, t, a, b = self.long_pending(wait_h=7.0)
        self.assertEqual(kpi.reserved(self.ledger, t=t), {("incus", "vm"): 1})
        self.release(a)
        self.ledger.save_run("009-y-r1", {"state": "queued", "spec_id": "009-y"})
        self.assertEqual(kpi.step(self.ledger, self.log, t=t, wait=True), "started", "a run waits, and the aged job takes the slot")
        job = kpi.load_state(self.ledger)["job"]
        self.assertEqual((job["commit"], job["kpis"], job["long"], job["aged"]), (c1, ["slow"], True, True))
        self.assertIsNone(kpi.step(self.ledger, self.log, t=t + 30, wait=True), "a run queued meanwhile does not stop it")
        self.assertEqual(kpi.load_state(self.ledger)["job"]["id"], job["id"])
        self.assertEqual(dispatch.node_load(self.ledger), {("incus", "vm"): 2})

    def test_the_wait_of_a_long_kpi_is_kept_when_a_newer_commit_replaces_its_item(self):
        c1, t, a, b = self.long_pending()  # due at t - 100 + ...: the clock of the wait starts here
        t0 = t
        self.write("bench/y", "2\n")
        c2 = self.commit("more of it")
        kpi.step(self.ledger, self.log, t=t0 + 5 * self.H, wait=True)
        self.only_slow()
        (item,) = self.pending()
        self.assertEqual(item["commit"], c2)
        self.assertGreater(item["added_at"], t0 + 4 * self.H)
        self.assertLess(item["wait_from"], t0 + 100, "the item that supersedes inherits the start of the wait")
        self.release(a)
        self.ledger.save_run("009-y-r1", {"state": "queued", "spec_id": "009-y"})
        self.assertEqual(kpi.step(self.ledger, self.log, t=t0 + 7 * self.H, wait=True), "started", "7 h waited, not 2")
        job = kpi.load_state(self.ledger)["job"]
        self.assertEqual((job["commit"], job["aged"]), (c2, True))

    def test_a_stopped_long_job_keeps_the_start_of_its_wait(self):
        c1, t, a, b = self.long_pending(wait_h=2.0)
        started = self.pending()[0]["wait_from"]
        self.release(a)
        self.assertEqual(kpi.step(self.ledger, self.log, t=t, wait=True), "started")
        self.ledger.save_run("009-y-r1", {"state": "queued", "spec_id": "009-y"})
        self.assertEqual(kpi.step(self.ledger, self.log, t=t + 30, wait=True), "preempted")
        self.assertEqual(self.pending()[0]["wait_from"], started)
        self.assertEqual(kpi.oldest_wait(self.ledger, t + 60)[1:], ("acme", "slow"))
        self.assertAlmostEqual(kpi.oldest_wait(self.ledger, t + 60)[0], 2 * self.H + 60, delta=5)

    def test_ls_says_how_long_the_oldest_pending_item_has_waited(self):
        c1, t, a, b = self.long_pending(wait_h=3.0)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--home", str(self.ledger.root), "kpi", "ls"])
        self.assertRegex(out.getvalue(), r"Oldest measurement waiting: slow of acme, for \dh\d+m \(kpi.max_wait_s 6h")

    def test_a_cheap_job_waiting_does_not_hold_back_a_run_that_another_node_can_take(self):
        nodes = {"vm": {"slots": 1}, "w1": {"remote": "w1", "slots": 1, "memory_total": "8GiB"}}
        box = self.root / ".remote-w1" / TEMPLATE
        (box / "home").mkdir(parents=True)
        (box / "state").write_text("stopped\n")
        self.set_config(node="vm")
        cfg = json.loads(self.ledger.config_path.read_text())
        cfg["machines"]["incus"] = {"nodes": nodes}
        write_json(self.ledger.config_path, cfg)
        power._ready.clear()
        a, b = self.occupy("vm"), self.occupy("w1")
        kpi.step(self.ledger, self.log, wait=True)
        run_id = self.queue_real_run()
        self.assertEqual(dispatch.pump(self.ledger), [])
        self.assertIsNone(kpi.load_state(self.ledger)["job"])
        self.release(b)  # w1 frees; vm, the KPI node, is full
        self.assertEqual(kpi.reserved(self.ledger), {("incus", "vm"): 1})
        self.assertEqual(dispatch.pump(self.ledger), [run_id], "the run takes the other node in the same pump")
        self.assertEqual(self.ledger.run(run_id)["machine"]["node"], "w1")
        self.assertIsNone(kpi.load_state(self.ledger)["job"], "vm is still full: the cheap job waits for it")
        self.assertEqual(len(self.pending()), 2)

    def test_without_kpi_node_a_cheap_job_takes_the_first_slot_to_free_on_any_node(self):
        nodes = {"vm": {"slots": 1}, "w1": {"remote": "w1", "slots": 1, "memory_total": "8GiB"}}
        box = self.root / ".remote-w1" / TEMPLATE
        (box / "home").mkdir(parents=True)
        (box / "state").write_text("stopped\n")
        cfg = json.loads(self.ledger.config_path.read_text())
        cfg["machines"]["incus"] = {"nodes": nodes}
        write_json(self.ledger.config_path, cfg)
        power._ready.clear()
        a, b = self.occupy("vm"), self.occupy("w1")
        kpi.step(self.ledger, self.log, wait=True)
        self.assertIsNone(kpi.load_state(self.ledger)["job"])
        self.assertEqual(kpi.reserved(self.ledger), {("incus", "vm"): 1, ("incus", "w1"): 1}, "the first to free is taken")
        self.release(b)
        self.assertEqual(kpi.reserved(self.ledger), {("incus", "w1"): 1})
        self.assertEqual(kpi.step(self.ledger, self.log, wait=True), "started")
        self.assertEqual(kpi.load_state(self.ledger)["job"]["machine"]["node"], "w1")
        self.assertEqual(dispatch.node_load(self.ledger), {("incus", "vm"): 1, ("incus", "w1"): 1})

    def test_the_slot_a_job_freed_is_offered_to_a_queued_run_before_the_next_cheap_job(self):
        self.write("src/b.py", "x\n")
        self.commit("two")  # two cheap jobs, one after the other
        self.occupy()
        kpi.step(self.ledger, self.log, wait=True)
        self.assertIsNotNone(kpi.load_state(self.ledger)["job"])
        self.ledger.save_run("009-y-r1", {"state": "queued", "spec_id": "009-y"})
        st = self.drive_job_end()
        self.assertIsNone(st["job"])
        self.assertEqual(kpi.reserved(self.ledger), {}, "for one pump the freed slot is the run's")
        kpi.step(self.ledger, self.log, wait=True)  # the pump after: the dispatcher has had its turn
        self.assertEqual(kpi.load_state(self.ledger).get("yield"), None)

    def drive_job_end(self, seconds=30):
        t, end = time.time(), time.time() + seconds
        while time.time() < end:
            if kpi.step(self.ledger, self.log, t=t, wait=True) in ("ended", "preempted"):
                return kpi.load_state(self.ledger)
            t += 21
            time.sleep(0.1)
        self.fail("the job did not end: %s" % "\n".join(self.said))


class Backfill(KpiCase):
    def test_backfill_queues_past_commits_oldest_first_with_a_time_limit_and_ls_prints_the_latest(self):
        self.write("src/b.py", "x\n")
        c1 = self.commit("two")
        self.write("docs/more.md", "x\ny\n")
        c2 = self.commit("three")
        self.write("src/c.py", "x\n")
        c3 = self.commit("four")
        self.drive()  # first sight: c3 only
        self.assertEqual(self.measuring(c1), [])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.ledger.root), "kpi", "backfill", "acme", "--hours", "2"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("3 past commit(s) of main to measure (4 measurement(s))", out.getvalue())
        self.assertIn("Time limit:", out.getvalue())
        self.assertIn("(2 h from now, no dollars spent)", out.getvalue())
        self.drive()
        order = [m.split(" at ")[1][:7] for m in self.said if "measuring" in m]
        self.assertEqual(order, [c3[:7], self.c0[:7], c1[:7], c2[:7]])
        self.assertIn("measuring docs at %s" % c2[:7], self.measuring(c2)[0])
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--home", str(self.ledger.root), "kpi", "ls"])
        text = out.getvalue()
        self.assertIn("lines", text)
        self.assertIn("total 4 lines; at %s" % c3[:7], text)
        self.assertIn("total 3 lines; at %s" % c3[:7], text)  # docs: measured at c3 on first sight, the newest

    def test_past_the_time_limit_nothing_more_is_measured(self):
        self.drive()
        self.write("src/b.py", "x\n")
        self.commit("two")
        with kpi.locked(self.ledger):
            st = kpi.load_state(self.ledger)
            st["repos"]["acme acme/widget"]["head"] = self.git("rev-parse", "HEAD")  # seen, so only backfill would measure it
            write_json(kpi.state_path(self.ledger), st)
        got = kpi.backfill(self.ledger, "acme", hours=1, log=self.log)
        self.assertEqual(got["added"], 1)
        kpi.step(self.ledger, self.log, t=time.time() + 2 * 3600, wait=True)
        self.assertTrue(any("backfill stopped at its time limit; 1 measurement(s) left unmeasured" in m for m in self.said), self.said)
        self.assertIsNone(kpi.load_state(self.ledger)["job"])


class ByInterval(KpiCase):
    def test_a_kpi_with_a_least_interval_reads_at_the_newest_main_by_the_clock_and_keeps_the_value_under_its_own_commit(self):
        self.write("counted", self.c0 + "\n")
        m = json.loads(manifest())
        m["kpis"].append({"program": "widgets", "id": "daily", "name": "Daily", "unit": "n", "better": "lower", "tier": "P0",
                          "description": "A figure read.", "series": [{"id": "total", "name": "Total"}],
                          "command": ["python3", "kpi/count.py", "daily"], "paths": [], "least_interval_s": 3600, "timeout_s": 60})
        self.write("kpi/kpis.json", json.dumps(m))
        c1 = self.commit("counted file and manifest")
        t0 = time.time()
        self.drive(t=t0)
        points = kpi.load_points(self.ledger)
        key = kpi.point_key("acme", self.c0, "daily")
        self.assertEqual([k for k in points if k.endswith("|daily")], [key], "kept under the counted commit, not the newest one")
        self.assertEqual(points[key]["values"], [{"series": "total", "value": 7.0, "note": "read"}])
        self.assertEqual(points[key]["definition_commit"], c1)
        self.assertEqual(len(self.measuring(c1)), 1)  # one job, the three KPIs
        # Nothing is due before the interval, nor by a commit that touches nothing of it.
        self.write("src/b.py", "x\n")
        c2 = self.commit("src")
        self.drive(t=self.last_t + 600)
        self.assertEqual([m for m in self.said if "daily" in m and "due" in m], [m for m in self.said if "daily" in m and c1[:7] in m and "due" in m])
        self.assertFalse(any("daily" in m and c2[:7] in m and "due" in m for m in self.said))
        # After it: read again at the newest main, the same row replaced.
        first = points[key]["measured_at"]
        self.drive(t=self.last_t + 3700)
        points = kpi.load_points(self.ledger)
        self.assertEqual([k for k in points if k.endswith("|daily")], [key])
        self.assertGreater(points[key]["measured_at"], first)
        self.assertEqual(len(self.measuring(c2)), 2)  # lines by the commit, daily by the clock
        rows = [r for r in store.rows(self.ledger)["org_kpi_points"] if r["kpi"] == "daily"]
        self.assertEqual([(r["commit"], r["value"]) for r in rows], [(self.c0, 7.0)])

    def test_the_interval_must_be_a_number_and_a_commit_a_full_id(self):
        good = json.loads(manifest())["kpis"][0]
        self.assertEqual(kpi.parse_manifest(json.dumps({"kpis": [dict(good, least_interval_s="daily")]}))[0], [])
        self.assertEqual(kpi.parse_manifest(json.dumps({"kpis": [dict(good, least_interval_s=60)]}))[0][0]["least_interval_s"], 60.0)
        k = {"id": "lines", "series": [{"id": "total"}]}
        self.assertEqual(kpi.parse_lines('{"kpi":"lines","series":"total","value":1,"commit":"abc"}', k)[0], [])
        sha = "a" * 40
        self.assertEqual(kpi.parse_lines('{"kpi":"lines","series":"total","value":1,"commit":"%s"}' % sha, k)[0][0]["commit"], sha)


class Pure(unittest.TestCase):
    def test_change_detection_by_paths(self):
        k = {"paths": ["src", "tools/", "*.bzl"]}
        self.assertTrue(kpi.touches(k, ["src/a.py"]))
        self.assertTrue(kpi.touches(k, ["src"]))
        self.assertTrue(kpi.touches(k, ["tools/x/y.sh"]))
        self.assertTrue(kpi.touches(k, ["defs.bzl"]))
        self.assertTrue(kpi.touches(k, ["kpi/kpis.json"]), "a changed manifest counts for every KPI")
        self.assertFalse(kpi.touches(k, ["srcs/a.py", "docs/src/x", "README.md"]))
        self.assertFalse(kpi.touches(k, []))

    def test_a_manifest_s_bad_kpis_are_left_out_with_the_reason(self):
        good = json.loads(manifest())["kpis"][0]
        text = json.dumps({"kpis": [good, dict(good, id="no command", command=[]), dict(good, id="t", timeout_s="soon"), good]})
        kpis, problems = kpi.parse_manifest(text)
        self.assertEqual([k["id"] for k in kpis], ["lines"])
        self.assertEqual(len(problems), 3, problems)
        self.assertEqual(kpi.parse_manifest("{")[0], [])

    def test_the_line_format(self):
        k = {"id": "lines", "series": [{"id": "total", "name": "Total"}, {"id": "core", "name": "Core"}]}
        text = "\n".join([json.dumps({"kpi": "lines", "series": "total", "value": 3}),
                          json.dumps({"kpi": "lines", "series": "core", "value": 1.5, "note": "n"}),
                          "garbage", "[1, 2]",
                          json.dumps({"kpi": "other", "series": "total", "value": 3}),
                          json.dumps({"kpi": "lines", "series": "total", "value": "3"}),
                          json.dumps({"kpi": "lines", "series": "total", "value": True}),
                          '{"kpi": "lines", "series": "total", "value": NaN}',
                          json.dumps({"kpi": "lines", "value": 2}),
                          json.dumps({"kpi": "lines", "series": "core", "value": 2, "note": 5}), ""])
        values, refused = kpi.parse_lines(text, k)
        self.assertEqual(values, [{"series": "total", "value": 3.0, "note": None}, {"series": "core", "value": 1.5, "note": "n"}])
        self.assertEqual(len(refused), 8, refused)
        # A KPI without series takes lines without one.
        self.assertEqual(kpi.parse_lines(json.dumps({"kpi": "x", "value": 1}), {"id": "x", "series": []})[0][0]["value"], 1.0)

    def test_platform_s_figures_per_utc_day_on_a_fixture_ledger(self):
        d0 = 1796256000.0  # 2026-12-03 00:00 UTC
        H = 3600.0
        runs = [
            {"dispatched_at": d0 + 1 * H, "finished_at": d0 + 3 * H, "state": "done", "cost_usd": 4.0},
            {"dispatched_at": d0 + 2 * H, "finished_at": d0 + 5 * H, "state": "partial", "cost_usd": 2.0},
            {"dispatched_at": d0 + 20 * H, "finished_at": d0 + 26 * H, "state": "done", "cost_usd": 6.0},  # across midnight
            {"dispatched_at": d0 + 30 * H, "finished_at": None, "state": "executing", "cost_usd": 1.0},  # still running
            {"dispatched_at": None, "finished_at": None, "state": "queued", "cost_usd": None},  # never dispatched
        ]
        t = d0 + 32 * H
        got = kpi.platform_points(runs, t)
        self.assertEqual([p["at"] for p in got["slot_hours"]], [d0, d0 + 86400])
        # Day 1: 2 h + 3 h + 4 h (20:00 to midnight). Day 2 (to now, 08:00): 2 h + 2 h.
        self.assertEqual([p["value"] for p in got["slot_hours"]], [9.0, 4.0])
        # Day 1: free 00-01, 05-20 (15 h). Day 2: free 02:00-06:00 (4 h), then busy to now.
        self.assertEqual([p["value"] for p in got["idle_gap"]], [15.0, 4.0])
        # Day 1: $6 of two ended runs (one partial) over one done. Day 2: $6 over one done.
        self.assertEqual([(p["at"], p["value"]) for p in got["usd_per_done"]], [(d0, 6.0), (d0 + 86400, 6.0)])
        self.assertEqual(got["usd_per_done"][0]["note"], "2 run(s) ended, 1 done, $6.00")
        self.assertEqual(kpi.platform_points([], t), {"slot_hours": [], "idle_gap": [], "usd_per_done": []})
        self.assertEqual(kpi.day_label(d0), "2026-12-03")

    def test_platform_s_figures_are_kept_for_days_that_have_ended_and_stay_put_until_they_change(self):
        import shutil
        import tempfile
        from org.ledger import Ledger

        tmp = Path(tempfile.mkdtemp(prefix="org-kpi-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        ledger = Ledger(tmp / "ledger")
        ledger.init()
        d0, H = 1796256000.0, 3600.0
        runs = [{"dispatched_at": d0 + H, "finished_at": d0 + 3 * H, "state": "done", "cost_usd": 4.0},
                {"dispatched_at": d0 + 30 * H, "finished_at": None, "state": "executing", "cost_usd": 1.0}]
        t = d0 + 32 * H
        self.assertTrue(kpi.platform_due(ledger, t, runs))
        _, points = kpi.store_rows(ledger, "abc1234")
        self.assertEqual(sorted((p["kpi"], p["commit"], p["value"]) for p in points),
                         [("idle_gap", "2026-12-03", 21.0), ("slot_hours", "2026-12-03", 2.0), ("usd_per_done", "2026-12-03", 4.0)])
        self.assertEqual({p["measured_at"] for p in points}, {t})
        self.assertEqual({p["program"] for p in points}, {"platform"})
        # Within the hour, nothing is worked out again; after it, the same values keep their time.
        self.assertFalse(kpi.platform_due(ledger, t + 60, runs))
        self.assertTrue(kpi.platform_due(ledger, t + 2 * H, runs))
        self.assertEqual(kpi.store_rows(ledger, "abc1234")[1], points)
        # The next day ends: its figures are added, the first day's are as they were.
        self.assertTrue(kpi.platform_due(ledger, d0 + 49 * H, runs))
        _, later = kpi.store_rows(ledger, "abc1234")
        self.assertEqual(len(later), 5)  # no run ended done on the second day: no dollars per run
        self.assertTrue(all(p in later for p in points))
        kpis, _ = kpi.store_rows(ledger, "abc1234")
        self.assertEqual([(k["kpi"], k["computed"], k["definition_commit"]) for k in kpis],
                         [("slot_hours", "day", "abc1234"), ("idle_gap", "day", "abc1234"), ("usd_per_done", "day", "abc1234")])
        self.assertTrue(all("written once the day is over" in k["description"] and "Left out" in k["description"] for k in kpis))

    def test_the_schema_makes_both_tables_with_the_columns_the_dashboard_reads(self):
        sql = store.schema_sql()
        for col in ("program text", "kpi text", "ord integer", "tier text", "name text", "unit text", "better text",
                    "description text", "series jsonb", "computed text"):
            self.assertIn(col, sql.split("create table if not exists public.org_kpis (")[1].split(";")[0])
        points = sql.split("create table if not exists public.org_kpi_points (")[1].split(";")[0]
        for col in ("program text", "kpi text", "series text", "at timestamptz", "value double precision", "run text", "note text",
                    "project text", "commit text", "definition_commit text", "measured_at timestamptz"):
            self.assertIn(col, points)
        self.assertIn("primary key (project, kpi, series, commit)", points)
        policy = (ROOT / "dashboard" / "read-policy.sql").read_text()
        self.assertIn("'org_kpis','org_kpi_points'", policy)


class Doctor(KpiCase):
    def test_the_doctor_says_each_project_s_last_success(self):
        self.drive()
        rows = [r for r in doctor.checks(self.ledger) if r[1].startswith("kpi ")]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0][1], "kpi acme (acme/widget)")
        self.assertIn("last ok", rows[0][2])
        self.assertIn("0 waiting", rows[0][2])


T0 = 1.7e9


class OneRepositoryOnce(KpiCase):
    """A repository named by two projects, or under two of its names, is measured once; `org project
    add` warns, `org doctor` reports, `org project rm` removes. The GitHub lookup is a fake."""

    RENAMES = {"acme/old-widget": "acme/widget"}  # what GitHub answers for a repository that was renamed

    def setUp(self):
        super().setUp()
        self.lookups = []
        write_json(self.ledger.projects_path, {})
        real = kpi.lookup_full_name

        def fake(repo, url=""):
            self.lookups.append(repo)
            if repo in self.RENAMES:
                return self.RENAMES[repo]
            return "Acme/Widget" if repo.lower() == "acme/widget" else None

        kpi.lookup_full_name = fake
        self.addCleanup(setattr, kpi, "lookup_full_name", real)
        self.set_config(api_url="https://api.test/{repo}")

    def project(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(["--home", str(self.ledger.root)] + list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def run_naming(self, project, state="queued", spec="s1"):
        write_json(self.ledger.spec_dir(spec) / "meta.json", {"id": spec, "header": {"project": project}})
        run_id = self.ledger.next_run_id(spec)
        self.ledger.save_run(run_id, {"run_id": run_id, "spec_id": spec, "state": state})
        return run_id

    def points(self):
        return sorted({p["project"] for p in kpi.load_points(self.ledger).values()})

    def test_a_repository_named_by_two_projects_in_two_cases_is_measured_once_under_the_first_by_name(self):
        write_json(self.ledger.projects_path, {"zeta": {"repos": ["ACME/WIDGET"]}, "acme": {"repos": ["acme/widget"]}})
        st = self.drive()
        self.assertEqual(sorted(st["repos"]), ["acme acme/widget"])
        self.assertEqual(self.points(), ["acme"])
        self.assertEqual(len(self.measuring(self.c0)), 1, self.said)
        self.assertEqual(sorted(p.name for p in (kpi.root(self.ledger) / "repos").iterdir()), ["acme__widget.git"])

    def test_two_names_of_a_renamed_repository_are_one_and_the_lookup_is_kept_a_day(self):
        write_json(self.ledger.projects_path, {"acme": {"repos": ["acme/widget"]}, "old": {"repos": ["acme/old-widget"]}})
        st = self.drive()
        self.assertEqual(sorted(st["repos"]), ["acme acme/widget"])
        self.assertEqual(self.points(), ["acme"])
        self.assertEqual(len(self.measuring(self.c0)), 1, self.said)
        n = len(self.lookups)
        self.assertEqual(sorted(set(self.lookups)), ["acme/old-widget", "acme/widget"])
        kpi.step(self.ledger, self.log, t=time.time() + 100)
        self.assertEqual(len(self.lookups), n)

    def test_a_record_of_a_project_that_lost_the_repository_is_dropped_with_its_pending_jobs(self):
        write_json(self.ledger.projects_path, {"acme": {"repos": ["acme/widget"]}})
        self.drive()
        st = kpi.load_state(self.ledger)
        old = kpi._repo_rec(st, "zeta", "acme/old-widget")
        old["pending"].append({"commit": self.c0, "kpi": "lines", "at": 0, "tries": 0, "added_at": 0, "seq": 99})
        write_json(kpi.state_path(self.ledger), st)
        write_json(self.ledger.projects_path, {"acme": {"repos": ["acme/widget"]}, "zeta": {"repos": ["acme/old-widget"]}})
        st = self.drive()
        self.assertEqual(sorted(st["repos"]), ["acme acme/widget"])
        self.assertTrue(any("no longer measured under zeta" in m for m in self.said), self.said)

    def test_a_failed_lookup_is_not_a_problem_and_keeps_the_name_known(self):
        write_json(self.ledger.projects_path, {"acme": {"repos": ["acme/widget"]}, "old": {"repos": ["acme/old-widget"]}})
        st = kpi.load_state(self.ledger)
        kpi.refresh_names(self.ledger, st, T0)
        self.assertEqual(kpi.canonical(st["names"], "acme/old-widget"), "acme/widget")
        self.RENAMES = {}
        kpi.refresh_names(self.ledger, st, T0 + kpi.NAMES_S + 1)  # due, and the answer is None now
        self.assertEqual(kpi.canonical(st["names"], "acme/old-widget"), "acme/widget")
        self.assertFalse(st["names"]["acme/old-widget"]["ok"])
        self.assertEqual(kpi.overlaps(self.ledger, lookup=lambda repo, url: None), [])  # nothing known, nothing said
        self.assertEqual(kpi.step(self.ledger, self.log), None)  # and the pump goes on

    def test_project_add_warns_of_a_shared_and_of_a_renamed_repository_naming_both(self):
        self.assertEqual(self.project("project", "add", "a", "--repo", "x/y")[::2], (0, ""))
        code, out, err = self.project("project", "add", "b", "--repo", "X/Y")
        self.assertEqual(code, 0)
        self.assertIn("warning: projects a and b name the same repository x/y (X/Y and x/y)", err)
        self.assertIn("measured once, under a", err)
        code, out, err = self.project("project", "add", "c", "--repo", "acme/old-widget")
        self.assertIn("warning: project c names acme/old-widget, which GitHub now calls acme/widget", err)
        # a name that differs from GitHub's in case only is the same repository, not a rename
        code, out, err = self.project("project", "add", "d", "--repo", "acme/widget")
        self.assertNotIn("now calls", err)
        self.assertIn("projects c and d name the same repository acme/widget (acme/old-widget and acme/widget)", err)
        self.assertTrue((self.ledger.briefs / "a.md").exists())

    def test_the_doctor_reports_a_shared_and_a_renamed_repository(self):
        write_json(self.ledger.projects_path, {"a": {"repos": ["x/y"]}, "b": {"repos": ["X/Y"]}, "c": {"repos": ["acme/old-widget"]}})
        rows = [r for r in doctor.checks(self.ledger) if r[1] == "project repositories"]
        self.assertEqual(len(rows), 2, rows)
        self.assertTrue(all(r[0] == "warn" for r in rows), rows)
        text = " | ".join(r[2] for r in rows)
        self.assertIn("projects a and b name the same repository x/y", text)
        self.assertIn("project c names acme/old-widget, which GitHub now calls acme/widget", text)

    def test_the_doctor_is_quiet_when_nothing_can_be_looked_up(self):
        write_json(self.ledger.projects_path, {"a": {"repos": ["p/q"]}, "b": {"repos": ["r/s"]}})
        self.assertEqual([r for r in doctor.checks(self.ledger) if r[1] == "project repositories"], [])

    def test_project_rm_removes_the_entry_and_the_state_keeps_points_and_the_brief_and_refuses_for_a_queued_run(self):
        self.project("project", "add", "a", "--repo", "acme/widget")
        self.project("project", "add", "b", "--repo", "acme/old-widget")
        st = kpi.load_state(self.ledger)
        kpi._repo_rec(st, "b", "acme/old-widget")["pending"].append({"commit": self.c0, "kpi": "lines", "seq": 1})
        kpi._repo_rec(st, "a", "acme/widget")
        write_json(kpi.state_path(self.ledger), st)
        write_json(kpi.points_path(self.ledger), {"b|%s|lines" % self.c0: {"project": "b", "kpi": "lines", "commit": self.c0, "values": []}})
        queued = self.run_naming("a")
        code, out, err = self.project("project", "rm", "a")
        self.assertEqual(code, 1)
        self.assertIn(queued, err)
        self.assertIn("a", self.ledger.projects())
        code, out, err = self.project("project", "rm", "b")
        self.assertEqual(code, 0, err)
        self.assertIn("1 waiting KPI measurement(s) dropped", out)
        self.assertIn("its brief is left in place", out)
        self.assertNotIn("b", self.ledger.projects())
        self.assertEqual(sorted(kpi.load_state(self.ledger)["repos"]), ["a acme/widget"])
        self.assertEqual(len(kpi.load_points(self.ledger)), 1)
        self.assertTrue((self.ledger.briefs / "b.md").exists())
        self.assertEqual(self.project("project", "rm", "nope")[0], 1)
        # a finished run does not hold it; --force overrides a live one
        self.ledger.save_run(queued, {"run_id": queued, "spec_id": "s1", "state": "done"})
        live = self.run_naming("a", state="executing", spec="s2")
        self.assertEqual(self.project("project", "rm", "a")[0], 1)
        code, out, err = self.project("project", "rm", "a", "--force")
        self.assertEqual(code, 0, err)
        self.assertIn("--force: the task of %s (executing) names it" % live, out)
        self.assertEqual(self.ledger.projects(), {})

    def test_project_ls_shows_the_name_github_gives_where_it_differs(self):
        write_json(self.ledger.projects_path, {"a": {"repos": ["acme/old-widget", "acme/widget"]}})
        st = kpi.load_state(self.ledger)
        kpi.refresh_names(self.ledger, st, T0)
        write_json(kpi.state_path(self.ledger), st)
        out = self.project("project", "ls")[1]
        self.assertIn("acme/old-widget (now acme/widget), acme/widget\n", out)


if __name__ == "__main__":
    unittest.main()
