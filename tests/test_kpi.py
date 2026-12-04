"""KPIs measured on a project's commits (org/kpi.py), on a fixture repository with a manifest and a
stub command, run as a local process; and the platform's figures on a fixture ledger."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from org import kpi, store  # noqa: E402
from org.util import read_json, write_json  # noqa: E402
from test_programs import Case  # noqa: E402
from test_store import StoreCase  # noqa: E402

# The stub command: argv = [which, calls file, TREE]. It counts lines of the tree's src/ (or
# words of docs/), notes each call in the calls file, and for `docs` also prints two bad lines.
MEASURE = r'''import json, os, sys
which, calls, tree = sys.argv[1], sys.argv[2], sys.argv[3]
with open(calls, "a") as fh:
    fh.write("%s %s\n" % (which, open(os.path.join(tree, "STAMP")).read().strip()))
if which == "fail":
    sys.exit(3)
if which == "lines":
    n = sum(len(open(os.path.join(tree, "src", f)).read().splitlines()) for f in sorted(os.listdir(os.path.join(tree, "src"))))
    print(json.dumps({"kpi": "lines", "series": "total", "value": n, "note": "from " + os.path.basename(os.getcwd())}))
else:
    print("not json at all")
    print(json.dumps({"kpi": "lines", "series": "total", "value": 1}))
    print(json.dumps({"kpi": "docs", "value": len(open(os.path.join(tree, "docs", "x.md")).read().split())}))
'''


class Repo:
    def __init__(self, path: Path):
        self.path = path
        self.n = 0
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args) -> str:
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.test", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.test", GIT_COMMITTER_DATE="%d +0000" % (1_700_000_000 + 3600 * self.n),
                   GIT_AUTHOR_DATE="%d +0000" % (1_700_000_000 + 3600 * self.n))
        return subprocess.run(["git"] + list(args), cwd=self.path, env=env, check=True, capture_output=True, text=True).stdout

    def commit(self, files: dict) -> str:
        self.n += 1
        files = dict(files, STAMP="c%d" % self.n)
        for name, text in files.items():
            p = self.path / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.git("add", *files)
        self.git("commit", "-q", "-m", "c%d" % self.n)
        return self.git("rev-parse", "HEAD").strip()


def manifest(calls: Path, extra=()) -> str:
    return json.dumps({"kpis": [
        {"program": "demo", "id": "lines", "name": "Lines", "unit": "lines", "better": "lower", "tier": 1, "description": "lines of src",
         "series": [{"id": "total", "name": "Total"}], "command": [sys.executable, "kpi/measure.py", "lines", str(calls)],
         "paths": ["src/"], "timeout_s": 60},
        {"program": "demo", "id": "docs", "name": "Doc words", "unit": "words", "better": "higher", "tier": 2, "description": "words",
         "command": [sys.executable, "kpi/measure.py", "docs", str(calls)], "paths": ["docs/*.md"], "timeout_s": 60},
    ] + list(extra)})


class PureTest(unittest.TestCase):
    KPIS = kpi.parse_manifest(json.dumps({"kpis": [
        {"program": "p", "id": "a", "command": ["x"], "paths": ["src/", "lib/*.py"], "series": [{"id": "s1"}, {"id": "s2"}]},
        {"program": "p", "id": "b", "command": ["x"]},
        {"program": "p", "id": "bad"},
        {"id": "b2", "command": ["x"]},
    ]}))

    def test_manifest_keeps_good_entries_with_defaults(self):
        log = []
        got = kpi.parse_manifest(json.dumps({"kpis": [{"program": "p", "id": "bad"}, {"program": "p", "id": "ok", "command": ["x"]}]}), log.append)
        self.assertEqual([k["id"] for k in got], ["ok"])
        self.assertEqual(got[0]["timeout_s"], kpi.DEFAULT_TIMEOUT_S)
        self.assertEqual(got[0]["series"], [{"id": "", "name": "ok"}])
        self.assertIn("bad has no `command`", log[0])
        self.assertEqual([k["id"] for k in self.KPIS], ["a", "b"])

    def test_touched(self):
        a, b = self.KPIS
        self.assertTrue(kpi.touched(a, ["src/x/y.c"]))
        self.assertTrue(kpi.touched(a, ["lib/m.py"]))
        self.assertFalse(kpi.touched(a, ["lib/sub/m.c", "srcx/a", "README.md"]))
        self.assertTrue(kpi.touched(a, ["kpi/kpis.json"]))  # a changed manifest counts for every KPI
        self.assertTrue(kpi.touched(b, ["anything"]))  # no paths: any change
        self.assertFalse(kpi.touched(a, []))

    def test_lines_refused_and_logged(self):
        log = []
        out = "\n".join([
            '{"kpi": "a", "series": "s1", "value": 2.5, "note": "ok"}',
            '', 'garbage', '[1, 2]',
            '{"kpi": "zz", "series": "s1", "value": 1}',
            '{"kpi": "a", "series": "s9", "value": 1}',
            '{"kpi": "a", "series": "s2", "value": "3"}',
            '{"kpi": "a", "series": "s2", "value": true}',
            '{"kpi": "a", "series": "s2", "value": NaN}',
            '{"kpi": "a", "series": "s2", "value": 1, "note": 5}',
            '{"kpi": "a", "series": "s2", "value": 1, "extra": 1}',
            '{"kpi": "a", "series": "s1", "value": 9}',
            '{"kpi": "a", "series": "s2", "value": 7}',
        ])
        got = kpi.parse_lines(out, [self.KPIS[0]], log.append)
        self.assertEqual(got, [{"kpi": "a", "series": "s1", "value": 2.5, "note": "ok"}, {"kpi": "a", "series": "s2", "value": 7.0, "note": None}])
        self.assertEqual(len(log), 10)
        for want in ("not JSON", "not an object", "'zz' was not asked for", "no series 's9'", "no finite number", "note is not a string",
                     "unknown field(s) extra", "a second value"):
            self.assertTrue(any(want in m for m in log), want)
        # a KPI of the manifest that this run was not asked for is refused too
        self.assertEqual(kpi.parse_lines('{"kpi": "b", "value": 1}', [self.KPIS[0]], log.append), [])


class StoreOff(Case):
    def test_step_does_nothing_with_the_store_off(self):
        spawned = []
        kpi.step(self.ledger, self.fail, spawn=spawned.append)
        self.assertEqual(spawned, [])
        self.assertFalse(kpi.home(self.ledger).exists())

    def fail(self, msg):
        raise AssertionError(msg)


class Measured(StoreCase):
    def setUp(self):
        super().setUp()
        self.calls = self.tmp / "calls"
        self.calls.write_text("")
        self.repo = Repo(self.tmp / "repo")
        self.c1 = self.repo.commit({"kpi/kpis.json": manifest(self.calls), "kpi/measure.py": MEASURE, "src/a.py": "1\n2\n3\n",
                                    "docs/x.md": "one two\n"})
        write_json(self.ledger.projects_path, {"demo": {"repos": [str(self.repo.path)]}})
        self.log = []
        self.addCleanup(setattr, kpi, "FETCH_S", kpi.FETCH_S)
        kpi.FETCH_S = 0
        self.runner = kpi.LocalRunner()

    def work(self):
        return kpi.work(self.ledger, self.log.append, runner=self.runner)

    def made(self):
        return [line.split() for line in self.calls.read_text().splitlines()]

    def test_new_commit_measured_once_and_untouched_kpi_skipped(self):
        self.assertEqual(self.work(), 2)  # first sight: the head, for every KPI
        self.assertEqual(sorted(self.made()), [["docs", "c1"], ["lines", "c1"]])
        c2 = self.repo.commit({"src/b.py": "x\n"})  # touches `lines` only
        self.assertEqual(self.work(), 1)
        self.assertEqual(self.made()[-1], ["lines", "c2"])
        self.assertEqual(self.work(), 0)  # nothing new: nothing measured again
        self.assertEqual(len(self.made()), 3)
        self.assertTrue(any("refused, not JSON" in m for m in self.log))
        self.assertTrue(any("kpi 'lines' was not asked for" in m for m in self.log))

        rows = store.rows(self.ledger)
        pts = sorted(rows["org_kpi_points"], key=lambda r: (r["kpi"], r["at"]))
        self.assertEqual([(r["kpi"], r["series"], r["commit"], r["value"]) for r in pts],
                         [("docs", "", self.c1, 2.0), ("lines", "total", self.c1, 3.0), ("lines", "total", c2, 4.0)])
        p = pts[-1]
        self.assertEqual(p["at"], 1_700_000_000 + 3600 * 2)  # the commit's time
        self.assertEqual((p["program"], p["project"], p["definition_commit"], p["run"], p["note"]), ("demo", "demo", c2, None, "from main"))
        self.assertIsInstance(p["measured_at"], float)
        defs = {k["kpi"]: k for k in rows["org_kpis"]}
        self.assertEqual(sorted(defs), ["docs", "lines"])
        self.assertEqual(defs["lines"]["series"], [{"id": "total", "name": "Total"}])
        self.assertEqual((defs["docs"]["ord"], defs["docs"]["tier"], defs["docs"]["computed"]), (1, 2, None))
        sql = store.upsert_sql("org_kpi_points", p)
        self.assertIn("on conflict (project, kpi, series, commit)", sql)
        self.assertIn("'%s'" % c2, sql)
        self.assertEqual(store.rows(self.ledger)["org_kpi_points"], rows["org_kpi_points"])  # nothing depends on the time
        for line in self.log:
            self.assertNotIn("SUPABASE", line)
        self.assertNotIn("abc.example.test", json.dumps(rows["org_kpi_points"] + rows["org_kpis"]))
        self.assertIn("lines", "\n".join(kpi.ls_lines(self.ledger)))

    def test_measuring_a_commit_again_replaces_its_rows(self):
        self.work()
        before = store.rows(self.ledger)["org_kpi_points"]
        ms = kpi.manifests(self.ledger)
        key = next(iter(ms))
        job = {"source": key, "commit": self.c1, "at": 5.0, "kpis": [k for k in ms[key]["kpis"] if k["id"] == "lines"],
               "definition_commit": self.c1, "project": "demo", "repo": str(self.repo.path), "long": False}
        self.assertTrue(kpi.measure(self.ledger, job, self.runner, self.log.append, t=99.0))
        after = store.rows(self.ledger)["org_kpi_points"]
        self.assertEqual(len(after), len(before))
        again = next(r for r in after if r["kpi"] == "lines")
        self.assertEqual((again["at"], again["measured_at"], again["value"]), (5.0, 99.0, 3.0))

    def test_a_failure_is_tried_once_more_then_given_up(self):
        bad = {"program": "demo", "id": "broken", "name": "Broken", "command": [sys.executable, "kpi/measure.py", "fail", str(self.calls)],
               "paths": ["src/"], "timeout_s": 60}
        self.repo.commit({"kpi/kpis.json": manifest(self.calls, [bad])})
        self.work()
        self.assertEqual([m for m in self.made() if m[0] == "fail"], [["fail", "c2"]])
        self.assertTrue(any("broken failed: exit 3" in m and "tried again later" in m for m in self.log))
        self.work()
        self.work()
        self.assertEqual(len([m for m in self.made() if m[0] == "fail"]), 2)
        self.assertTrue(any("given up after 2 tries" in m for m in self.log))
        h = kpi.health(self.ledger)[0]
        self.assertIn("exit 3", h["error"]["msg"])
        self.assertEqual(h["pending"], 0)

    def test_backfill_measures_past_commits_oldest_first(self):
        c2 = self.repo.commit({"src/b.py": "x\n"})
        self.repo.commit({"README": "no KPI\n"})
        c4 = self.repo.commit({"docs/x.md": "a b c\n"})
        out = []
        n = kpi.backfill(self.ledger, "demo", self.log.append, since=self.c1, runner=self.runner, out=out.append)
        # first sight queued the head; backfill measures c2 (lines) and c4 (docs, and lines at the head? no: c4 does not touch src)
        self.assertEqual(n, 2)
        self.assertEqual(self.made(), [["lines", "c2"], ["docs", "c4"]])
        self.assertIn("stops after 3600 s", out[0])
        self.assertEqual(sorted(r["commit"] for r in store.rows(self.ledger)["org_kpi_points"]), sorted([c2, c4]))

    def test_step_starts_one_worker_when_due(self):
        spawned = []
        kpi.step(self.ledger, self.log.append, spawn=spawned.append)
        self.assertEqual(spawned, [self.ledger])
        self.assertTrue((kpi.home(self.ledger) / "platform.json").exists())


class LongJobs(StoreCase):
    def setUp(self):
        super().setUp()
        long_ = {"program": "p", "id": "slow", "name": "Slow", "command": ["x"], "timeout_s": 3600, "paths": []}
        cheap = {"program": "p", "id": "fast", "name": "Fast", "command": ["y"], "timeout_s": 30, "paths": []}
        write_json(kpi.home(self.ledger) / "manifests.json", {"p r": {"project": "p", "repo": "r", "commit": "h" * 40,
                                                                      "kpis": kpi.parse_manifest(json.dumps({"kpis": [long_, cheap]}))}})
        pending = [{"source": "p r", "commit": "c%d" % i, "kpi": "slow", "at": float(i)} for i in (1, 2, 3)]
        pending.append({"source": "p r", "commit": "c1", "kpi": "fast", "at": 1.0})
        write_json(kpi.home(self.ledger) / "state.json", {"repos": {}, "pending": pending, "tries": {}})

    def test_long_kpi_waits_for_an_empty_queue_and_takes_the_newest_commit(self):
        job = kpi.next_job(self.ledger, allow_long=False)
        self.assertEqual((job["commit"], [k["id"] for k in job["kpis"]]), ("c1", ["fast"]))
        st = kpi.load_state(self.ledger)
        st["pending"] = [p for p in st["pending"] if p["kpi"] != "fast"]
        write_json(kpi.home(self.ledger) / "state.json", st)
        self.assertEqual(st["skipped"], 2)  # c1 and c2 of the long KPI were dropped for c3
        self.assertIsNone(kpi.next_job(self.ledger, allow_long=False))
        job = kpi.next_job(self.ledger, allow_long=True)
        self.assertEqual((job["commit"], job["long"]), ("c3", True))

    def test_a_queued_run_stops_a_long_measurement(self):
        self.run_of(None, state="queued")
        p = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(p.kill)
        write_json(kpi.home(self.ledger) / "job.json", {"pid": p.pid, "commit": "c3", "long": True, "source": "p r", "node": "n1"})
        self.assertEqual(kpi.busy(self.ledger), {("incus", "n1"): 1})
        log = []
        kpi.step(self.ledger, log.append, spawn=lambda l: self.fail("spawned"))
        self.assertEqual(p.wait(timeout=10), -15)
        self.assertTrue(any("stopped the long measurement" in m for m in log))


class Platform(Case):
    def test_figures_per_utc_day(self):
        d0 = int(self.t // 86400) * 86400 - 86400  # yesterday, a whole day
        H = 3600
        self.run_of(None, state="done", began=d0 + 1 * H, ended=d0 + 3 * H, cost=2.0)
        self.run_of(None, state="failed", began=d0 + 2 * H, ended=d0 + 5 * H, cost=1.0)
        self.run_of(None, state="done", began=d0 - 1 * H, ended=d0 + H / 2, cost=3.0)
        self.run_of(None, state="queued")
        got = {(p["kpi"], p["commit"]): p for p in kpi.platform_points(self.ledger, self.t)}
        day = time.strftime("%Y-%m-%d", time.gmtime(d0))
        before = time.strftime("%Y-%m-%d", time.gmtime(d0 - 86400))
        self.assertEqual(got[("slot_hours_per_day", day)]["value"], 5.5)
        self.assertEqual(got[("idle_gap_per_day", day)]["value"], 19.0)
        self.assertEqual(got[("usd_per_done_run_per_day", day)]["value"], 3.0)
        self.assertEqual(got[("usd_per_done_run_per_day", day)]["note"], "3 run(s) ended, 2 done")
        self.assertEqual(got[("slot_hours_per_day", before)]["value"], 1.0)
        self.assertEqual(got[("idle_gap_per_day", before)]["value"], 23.0)
        self.assertNotIn(("usd_per_done_run_per_day", before), got)  # no run ended done that day
        self.assertEqual(len(got), 5)  # today is not whole: not shown
        p = got[("slot_hours_per_day", day)]
        self.assertEqual((p["program"], p["project"], p["at"], p["series"]), ("platform", "ledger", float(d0), ""))

    def test_store_rows_carry_the_platform_definitions(self):
        self.run_of(None, state="done", began=self.t - 2 * 86400, ended=self.t - 2 * 86400 + 60, cost=1.0)
        kpi.platform_due(self.ledger, self.t)
        rows = kpi.store_rows(self.ledger)
        plat = [k for k in rows["org_kpis"] if k["program"] == "platform"]
        self.assertEqual([k["kpi"] for k in sorted(plat, key=lambda k: k["ord"])],
                         ["slot_hours_per_day", "idle_gap_per_day", "usd_per_done_run_per_day"])
        self.assertTrue(all(k["computed"] == "per_day" and len(k["description"]) > 80 for k in plat))
        self.assertTrue(rows["org_kpi_points"])


if __name__ == "__main__":
    unittest.main()
