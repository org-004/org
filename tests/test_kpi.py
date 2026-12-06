"""KPIs measured from a project's main: change detection, the line format, idempotence, the
platform figures, and a whole pass on a fixture repository through the fake Incus."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, dispatch, kpi, store  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.util import write_json  # noqa: E402

DAY = 86400.0
T0 = 1_780_000_000 - (1_780_000_000 % 86400)  # a UTC midnight

STUB = r'''import json, os, sys
tree = sys.argv[1]
def count(d):
    n = 0
    for base, _, files in os.walk(os.path.join(tree, d)):
        for f in files:
            n += sum(1 for _ in open(os.path.join(base, f)))
    return n
print(json.dumps({"kpi": "src_lines", "value": count("src"), "note": "from " + os.path.basename(os.getcwd())}))
print(json.dumps({"kpi": "doc_lines", "series": "all", "value": count("docs")}))
print("this is not json")
print(json.dumps({"kpi": "nope", "value": 1}))
'''

MANIFEST = {"kpis": [
    {"program": "acme", "id": "src_lines", "name": "Source lines", "unit": "lines", "better": "lower", "tier": "P1",
     "description": "lines under src", "command": ["python3", "kpi/stub.py"], "paths": ["src"], "timeout_s": 60},
    {"program": "acme", "id": "doc_lines", "name": "Doc lines", "unit": "lines", "better": "higher", "tier": "P2",
     "description": "lines under docs", "series": [{"id": "all", "name": "All docs"}],
     "command": ["python3", "kpi/stub.py"], "paths": ["docs/*.md"], "timeout_s": 60},
]}


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="A", GIT_AUTHOR_EMAIL="a@example.test", GIT_COMMITTER_NAME="A",
               GIT_COMMITTER_EMAIL="a@example.test")
    return subprocess.run(["git", "-C", str(repo)] + list(args), check=True, capture_output=True, text=True, env=env).stdout.strip()


class Pure(unittest.TestCase):
    def test_touched_by_paths(self):
        kpis = kpi.kpi_list(MANIFEST)
        self.assertEqual(kpi.touched(kpis, ["src/a.py"]), ["src_lines"])
        self.assertEqual(kpi.touched(kpis, ["docs/x.md"]), ["doc_lines"])
        self.assertEqual(kpi.touched(kpis, ["docs/x.txt", "srcfoo/a.py", "README"]), [])
        self.assertEqual(kpi.touched(kpis, ["src"]), ["src_lines"])
        # The manifest itself counts for every KPI.
        self.assertEqual(kpi.touched(kpis, ["kpi/kpis.json"]), ["src_lines", "doc_lines"])

    def test_kpi_list_drops_unusable(self):
        got = kpi.kpi_list({"kpis": [{"id": "a"}, {"id": "b", "command": "not a list"}, {"id": "c", "command": ["x"]}, 7]})
        self.assertEqual([k["id"] for k in got], ["c"])
        self.assertEqual(got[0]["series"][0]["id"], "")
        self.assertEqual(kpi.kpi_list(None), [])

    def test_line_format(self):
        allowed = {"a": [""], "b": ["x", "y"]}
        text = "\n".join([
            json.dumps({"kpi": "a", "value": 3}),
            json.dumps({"kpi": "b", "series": "x", "value": 1.5, "note": "ok"}),
            "",
            "garbage",
            "[1, 2]",
            json.dumps({"kpi": "zzz", "value": 1}),
            json.dumps({"kpi": "b", "series": "q", "value": 1}),
            json.dumps({"kpi": "a", "value": "3"}),
            json.dumps({"kpi": "a", "value": True}),
            json.dumps({"kpi": "a", "value": 1, "note": 5}),
            '{"kpi": "a", "value": NaN}',
        ])
        points, bad = kpi.parse_lines(text, allowed)
        self.assertEqual(points, [{"kpi": "a", "series": "", "value": 3.0, "note": None},
                                  {"kpi": "b", "series": "x", "value": 1.5, "note": "ok"}])
        self.assertEqual(len(bad), 8)
        self.assertTrue(bad[0].startswith("line 4 is not JSON"))


class Platform(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-kpi-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()

    def run_(self, run_id, start, end, state, usd):
        self.ledger.save_run(run_id, {"run_id": run_id, "dispatched_at": start, "state": "dispatched"})
        write_json(self.ledger.mirror_dir(run_id) / "status.json", {"state": state, "finished_at": end, "cost": {"usd": usd},
                                                                    "elapsed_s": end - start})

    def test_platform_figures(self):
        # Day 0: runs 02:00-06:00 and 04:00-08:00 (done, $3 and $1), and 20:00 to 02:00 next day (failed, $2).
        self.run_("r1", T0 + 2 * 3600, T0 + 6 * 3600, "done", 3.0)
        self.run_("r2", T0 + 4 * 3600, T0 + 8 * 3600, "done", 1.0)
        self.run_("r3", T0 + 20 * 3600, T0 + DAY + 2 * 3600, "failed", 2.0)
        pts = kpi.platform_points(self.ledger, T0 + 2 * DAY + 3600)  # day 2 has not ended: left out
        got = {(p["kpi"], p["at"]): p["value"] for p in pts}
        self.assertEqual(got[("slot_hours", T0)], 12.0)  # 4 + 4 + 4
        self.assertEqual(got[("idle_gap", T0)], 12.0)  # 08:00-20:00
        self.assertEqual(got[("usd_per_done_run", T0)], 2.0)  # $4 / 2 done
        self.assertEqual(got[("slot_hours", T0 + DAY)], 2.0)
        self.assertEqual(got[("idle_gap", T0 + DAY)], 22.0)
        self.assertNotIn(("usd_per_done_run", T0 + DAY), got)  # r3 ended then, but none done
        self.assertEqual({p["at"] for p in pts}, {T0, T0 + DAY})
        self.assertTrue(all(p["program"] == "platform" and p["commit"] == "" for p in pts))
        # Written once, a second pass at the same time changes nothing in the rows.
        kpi.platform(self.ledger, T0 + 2 * DAY + 3600)
        first = store.rows(self.ledger)
        kpi.platform(self.ledger, T0 + 2 * DAY + 3600)
        self.assertEqual(store.rows(self.ledger)["org_kpi_points"], first["org_kpi_points"])
        self.assertEqual({d["kpi"] for d in first["org_kpis"]}, {"slot_hours", "idle_gap", "usd_per_done_run"})
        self.assertTrue(all("Leaves out" in d["description"] for d in first["org_kpis"]))

    def test_empty_day_is_all_gap(self):
        self.run_("r1", T0 + 3600, T0 + 7200, "done", 1.0)
        pts = kpi.platform_points(self.ledger, T0 + 3 * DAY)
        got = {(p["kpi"], p["at"]): p["value"] for p in pts}
        self.assertEqual(got[("idle_gap", T0 + DAY)], 24.0)
        self.assertEqual(got[("slot_hours", T0 + 2 * DAY)], 0.0)


class Pump(unittest.TestCase):
    """A fixture repository with a manifest and a stub command, measured in fake Incus containers."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-kpi-"))
        self.old_env = dict(os.environ)
        self.addCleanup(self._cleanup)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        os.symlink(ROOT / "tests" / "fake_incus.py", bindir / "incus")
        secrets = self.tmp / "run-org"
        secrets.mkdir(mode=0o700)
        os.environ.update(PATH=str(bindir) + os.pathsep + self.old_env["PATH"], FAKE_INCUS_ROOT=str(self.tmp / "incus"),
                          ORG_SECRETS_DIR=str(secrets), ORG_CGROUP_ROOT=str(self.tmp / "cgroup"))
        for name in ("ORG_HOME", "FAKE_INCUS_BASE", "FAKE_INCUS_PROJECT"):
            os.environ.pop(name, None)
        (self.tmp / "incus" / "org-base" / "home").mkdir(parents=True)
        (self.tmp / "incus" / "org-base" / "state").write_text("stopped")
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()
        write_json(self.ledger.config_path, {"machines": {"detach": "nohup", "incus": {}},
                                             "kpi": {"inline": True, "fetch_every_s": 0}})
        self.repo = self.tmp / "acme"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "kpi").mkdir()
        (self.repo / "kpi" / "kpis.json").write_text(json.dumps(MANIFEST))
        (self.repo / "kpi" / "stub.py").write_text(STUB)
        (self.repo / "src").mkdir()
        (self.repo / "docs").mkdir()
        (self.repo / "src" / "a.py").write_text("1\n2\n")
        (self.repo / "docs" / "a.md").write_text("doc\n")
        self.commit("first")
        write_json(self.ledger.projects_path, {"acme": {"repos": [str(self.repo)]}})
        self.log = []

    def _cleanup(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def commit(self, msg, files=None):
        for path, text in (files or {}).items():
            p = self.repo / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD")

    def points(self):
        return store.rows(self.ledger)["org_kpi_points"]

    def test_off_without_the_store(self):
        kpi.measure_due(self.ledger, self.log.append)
        self.assertFalse((self.ledger.root / "kpi").exists())
        self.assertEqual(self.log, [])

    def test_measured_once_and_untouched_skipped(self):
        first = git(self.repo, "rev-parse", "HEAD")
        with mock.patch.object(store, "on", return_value=True):
            kpi.measure_due(self.ledger, self.log.append)
        pts = self.points()
        self.assertEqual(sorted((p["kpi"], p["series"], p["value"], p["commit"]) for p in pts),
                         [("doc_lines", "all", 1.0, first), ("src_lines", "", 2.0, first)])
        # The bad lines were refused and logged; nothing of them became a row.
        self.assertTrue(any("refused line 3 is not JSON" in m for m in self.log), self.log)
        self.assertTrue(any("unknown kpi 'nope'" in m for m in self.log))
        # The command ran in a checkout of main and measured the tree of the commit; no container is left.
        src = next(p for p in pts if p["kpi"] == "src_lines")
        self.assertEqual(src["note"], "from kpi-main")
        self.assertEqual(src["program"], "acme")
        self.assertEqual(src["project"], "acme")
        self.assertEqual(src["definition_commit"], first)
        self.assertEqual(src["at"], float(git(self.repo, "show", "-s", "--format=%ct", first)))
        self.assertEqual(sorted(d.name for d in (self.tmp / "incus").iterdir() if d.is_dir() and not d.name.startswith(".")), ["org-base"])
        defs = store.rows(self.ledger)["org_kpis"]
        self.assertEqual({(d["program"], d["kpi"]) for d in defs} >= {("acme", "src_lines"), ("acme", "doc_lines")}, True)

        # A commit touching src only: src_lines measured at it, doc_lines skipped.
        second = self.commit("more src", {"src/b.py": "x\ny\nz\n"})
        for _ in range(3):  # later passes have nothing new: the commit is measured once
            kpi.step(self.ledger, self.log.append)
        at_second = [(p["kpi"], p["value"]) for p in self.points() if p["commit"] == second]
        self.assertEqual(at_second, [("src_lines", 5.0)])
        self.assertEqual(sum(1 for m in self.log if " value(s) for " in m), 2)
        self.assertEqual(kpi.load_state(self.ledger)["repos"]["acme %s" % self.repo]["pending"], [])

        # What store.rows sends: these rows, with the full sha and the times as epoch seconds.
        row = next(p for p in self.points() if p["commit"] == second)
        self.assertEqual(set(row), {"program", "project", "kpi", "series", "commit", "at", "value", "run", "note",
                                    "definition_commit", "measured_at"})
        self.assertEqual(len(row["commit"]), 40)
        self.assertEqual(set(store.TABLES["org_kpi_points"][1]), set(row))
        self.assertTrue(set(defs[0]) <= set(store.TABLES["org_kpis"][1]))

        # Idempotence: the same commit measured again leaves the same rows.
        before = self.points()
        st = kpi.load_state(self.ledger)
        entry = st["repos"]["acme %s" % self.repo]
        job = kpi.new_job(self.ledger, self.ledger.config(), "acme", entry, second, ["src_lines"], entry["kpis"], 600)
        job["programs"] = {"src_lines": "acme", "doc_lines": "acme"}
        kpi.start(self.ledger, st, job, True, self.log.append)
        after = self.points()
        self.assertEqual([{k: v for k, v in p.items() if k != "measured_at"} for p in after],
                         [{k: v for k, v in p.items() if k != "measured_at"} for p in before])
        sql = store.schema_sql()
        self.assertIn("org_kpi_points", sql)
        self.assertIn("org_kpis", sql)

    def test_failure_tried_once_more_then_given_up(self):
        manifest = dict(MANIFEST, kpis=[dict(MANIFEST["kpis"][0], command=["python3", "-c", "import sys; sys.exit(3)"])])
        self.commit("broken", {"kpi/kpis.json": json.dumps(manifest)})
        for _ in range(3):
            kpi.step(self.ledger, self.log.append)
        fails = [m for m in self.log if "failed" in m]
        self.assertEqual(len(fails), 2, self.log)
        self.assertIn("tried once more", fails[0])
        self.assertIn("given up", fails[1])
        entry = kpi.load_state(self.ledger)["repos"]["acme %s" % self.repo]
        self.assertEqual(entry["pending"], [])
        self.assertIn("exited 3", entry["last_error"]["error"])
        rows = kpi.doctor_rows(self.ledger)
        self.assertEqual(rows[0][0], False)
        self.assertIn("last failure", rows[0][2])

    def test_long_kpi_newest_commit_only_and_waits_for_queue(self):
        manifest = dict(MANIFEST, kpis=[dict(MANIFEST["kpis"][0], timeout_s=3600)])
        self.commit("long", {"kpi/kpis.json": json.dumps(manifest)})
        with mock.patch.object(kpi, "queued_runs", return_value=1):
            kpi.step(self.ledger, self.log.append)  # a run waits: the long KPI does not start
            self.assertEqual(self.points(), [])
            c2 = self.commit("src 2", {"src/b.py": "1\n"})
            c3 = self.commit("src 3", {"src/c.py": "1\n"})
            kpi.step(self.ledger, self.log.append)
        pending = kpi.load_state(self.ledger)["repos"]["acme %s" % self.repo]["pending"]
        self.assertEqual(pending, [{"commit": c3, "kpis": ["src_lines"]}])  # the head first seen, then c2, c3: c3 only
        self.assertNotEqual(c2, c3)
        kpi.step(self.ledger, self.log.append)
        self.assertEqual([p["commit"] for p in self.points()], [c3])

    def test_job_holds_a_slot(self):
        st = kpi.load_state(self.ledger)
        st["jobs"]["kpi-x"] = {"node": "vm", "kind": "incus"}
        kpi.save_state(self.ledger, st)
        self.assertEqual(dispatch.node_load(self.ledger), {("incus", "vm"): 1})

    def test_backfill_and_ls(self):
        c2 = self.commit("docs", {"docs/b.md": "a\nb\n"})
        self.commit("other", {"README": "hi\n"})
        out = []
        self.assertEqual(kpi.backfill(self.ledger, "acme", out=out.append), 0)
        self.assertIn("stops after 3600 s of wall time", out[0])
        self.assertIn("measured 2 commit(s)", out[-1])
        got = sorted((p["commit"], p["kpi"]) for p in self.points())
        first = git(self.repo, "rev-list", "--max-parents=0", "HEAD")
        self.assertEqual(got, sorted([(first, "src_lines"), (first, "doc_lines"), (c2, "doc_lines")]))
        out = []
        kpi.backfill(self.ledger, "acme", out=out.append)  # all measured: nothing again
        self.assertIn("measured 0 commit(s)", out[-1])
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "kpi", "ls"]), 0)
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "kpi", "backfill", "acme"]), 2)  # the store is off
        text = buf.getvalue()
        self.assertIn("doc_lines", text)
        self.assertIn(c2[:10], text)
        self.assertIn("store is off", text)


if __name__ == "__main__":
    unittest.main()
