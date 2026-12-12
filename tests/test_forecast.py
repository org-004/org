"""The forecast note of `org task check` (org/forecast.py), on invented run records."""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from org import cli, forecast  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.util import write_json, write_text  # noqa: E402

T0 = 1796774400.0
BODY = {"Requirements": "- R1 (MUST): Do it.\n", "Acceptance criteria": "- AC1: It is done.\n"}
SECTIONS = "\n".join("## %s\n\n%s" % (h, BODY.get(h, "Text.\n")) for h in ("Intent", "Context", "Requirements", "Out of scope", "Acceptance criteria", "Constraints", "Alternatives considered"))
DRAFT = "---\ntitle: New\nprogram: alpha\nproject: acme\nrepos: a/b\nmodel: sonnet\nexpect_usd: 10\nexpect_hours: 2\nmax_cost_usd: 20\nmax_hours: 4\n---\n\n" + SECTIONS


class Note(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-forecast-"))
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()
        self.n = 0

    def run_of(self, program, usd=5.0, hours=1.0, spent=2.0, took=0.5, model="sonnet", state="done"):
        """A finished run whose spec forecast `usd` dollars and `hours` hours; it spent `spent` in `took` hours."""
        self.n += 1
        spec_id = "%03d-w" % self.n
        head = "title: W\nprogram: %s\nproject: acme\nmodel: %s\n" % (program, model) + ("expect_usd: %s\n" % usd if usd else "") + ("expect_hours: %s\n" % hours if hours else "")
        write_text(self.ledger.spec_dir(spec_id) / "spec.md", "---\n" + head + "---\n")
        run_id = spec_id + "-r1"
        self.ledger.run_dir(run_id).mkdir(parents=True, exist_ok=True)
        self.ledger.save_run(run_id, {"run_id": run_id, "spec_id": spec_id, "state": state, "dispatched_at": T0 + self.n * 10000,
                                       "final": True, "machine": {"kind": "incus", "name": "m"}})
        st = {"state": state, "finished_at": T0 + self.n * 10000 + took * 3600, "elapsed_s": took * 3600}
        if spent is not None:
            st["cost"] = {"usd": spent}
        write_json(self.ledger.mirror_dir(run_id) / "status.json", st)
        return run_id

    def check(self, text=DRAFT):
        write_text(self.ledger.draft_path("900-new"), text)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--home", str(self.ledger.root), "task", "check", "900-new"])
        return code, out.getvalue()

    def lines(self, out):
        return [l for l in out.splitlines() if l.startswith("forecast:")]

    def test_the_programs_own_runs_give_the_ratios_and_the_scaled_forecast(self):  # R1
        for i in range(6):
            self.run_of("alpha", spent=1.0 + i, took=0.2 * (i + 1))  # usd ratios .2 .4 .6 .8 1 1.2; hours .1 .2 .3 .4 .5 .6
        self.run_of("beta", spent=50.0)  # another program's: not read
        code, out = self.check()
        self.assertEqual(self.lines(out), ["forecast: alpha's last 6 runs, the 6 on sonnet, ended done took median 0.70x of their dollars and "
                                           "0.70x of their hours (worst 1.20x, 1.20x); at those ratios this draft's $10 / 2 h would be $7.00 / 1.40 h"])
        rows = out.splitlines()
        self.assertTrue(rows[rows.index(self.lines(out)[0]) + 1].endswith("ready to approve  sha256 " + rows[-2].split("sha256 ")[1]) or "ready to approve" in out)
        self.assertLess(out.index("forecast:"), out.index("ready to approve"))
        self.assertEqual(code, 0)

    def test_only_the_last_20_ended_done_with_a_forecast_and_spend_count(self):  # R1, R2
        for i in range(25):
            self.run_of("alpha", spent=1.0 if i >= 5 else 9.0, took=0.5, model="other")  # the 5 oldest are out of the 20
        self.run_of("alpha", usd=None, spent=99.0)  # no forecast
        self.run_of("alpha", spent=None)  # no spend
        self.run_of("alpha", spent=99.0, state="failed")
        _, out = self.check(DRAFT.replace("model: sonnet\n", ""))
        self.assertIn("alpha's last 20 runs ended done took median 0.20x of their dollars", out)

    def test_with_fewer_than_5_of_the_program_it_uses_all_programs_and_says_so(self):  # R2
        for i in range(4):
            self.run_of("alpha", spent=5.0)  # .5
        for i in range(3):
            self.run_of("beta", spent=1.0)
        code, out = self.check()
        self.assertEqual(self.lines(out), ["forecast: all programs' (fewer than 5 of alpha's) last 7 runs, the 7 on sonnet, ended done took median 1.00x of their "
                                           "dollars and 0.50x of their hours (worst 1.00x, 0.50x); at those ratios this draft's $10 / 2 h would be $10.00 / 1.00 h"])
        self.assertEqual(code, 0)

    def test_with_fewer_than_5_runs_overall_it_prints_nothing(self):  # R2
        for i in range(4):
            self.run_of("alpha")
        before = self.check()
        self.assertEqual(self.lines(before[1]), [])
        self.assertIn("ready to approve", before[1])

    def test_a_broken_record_or_a_failure_leaves_the_output_as_it_was(self):  # R3
        _, plain = self.check()
        for i in range(6):
            self.run_of("alpha")
        bad = self.run_of("alpha")
        (self.ledger.run_dir(bad) / "run.json").write_text("{not json")
        self.run_of("alpha", spent="lots")
        code, out = self.check()
        self.assertIn("alpha's last 6 runs, the 6 on sonnet, ended done took median 0.40x of their dollars", out)  # the odd ones are left out, the rest is read
        with mock.patch("org.forecast.done_runs", side_effect=RuntimeError("boom")):
            code, out = self.check()
        self.assertEqual((code, out), (0, plain))
        with mock.patch("org.status.run_view", side_effect=OSError("unreadable")):
            code, out = self.check()
        self.assertEqual((code, out), (0, plain))
        # never an error or a warning, and a draft that is not ready stays not ready
        code, out = self.check(DRAFT.replace("title: New\n", ""))
        self.assertEqual(code, 1)
        self.assertNotIn("forecast: error", out)

    def test_the_model_s_runs_give_the_ratios_when_5_share_it(self):  # R4
        for i in range(5):
            self.run_of("alpha", spent=1.0, model="sonnet")
        for i in range(5):
            self.run_of("alpha", spent=8.0, model="opus")
        _, out = self.check()
        self.assertIn("alpha's last 10 runs, the 5 on sonnet, ended done took median 0.20x", out)
        _, out = self.check(DRAFT.replace("model: sonnet", "model: haiku"))
        self.assertIn("alpha's last 10 runs ended done took median 0.90x", out)  # no run of 'haiku': all the program's


if __name__ == "__main__":
    unittest.main()
