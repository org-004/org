"""Early resets of the weekly limit (spec 458): a reading whose utilization fell well below the one
before it, with the same reset time, is the plan resetting the limit early. The program window
then starts at that reading; the window it closed ends there and is audited as it was."""
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import audit, budget, cli, manager, programs, status  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.util import now, read_json, write_json, write_text  # noqa: E402

DAY = 86400.0
WEEK = programs.WEEK_S
TABLE = """| Program | Share of inference dollars | Share of slot-hours |
|---|---|---|
| 1 alpha | 60% | 60% |
| 2 beta | 40% | 40% |
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-early-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()
        write_json(self.ledger.config_path, {"budget": {"usd_per_weekly_pct": 10}})
        write_text(programs.path(self.ledger), TABLE)
        self.t = now()
        # The regular window began three days ago and ends in four.
        self.start = self.t - 3 * DAY
        self.resets_at = self.start + WEEK

    def read(self, at, utilization, resets_at=None):
        budget.record_sample(self.ledger, {"rate_limit": {"at": at, "windows": {"seven_day": {
            "utilization": utilization, "resets_at": self.resets_at if resets_at is None else resets_at, "status": "allowed"}}}}, "r")

    def session(self, at, cost, program=None, kind="turn"):
        manager.record_session(self.ledger, kind, "opus", cost, "a %s" % kind, at=at, program=program)

    def org(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.ledger.root)] + list(argv))
        return code, out.getvalue(), err.getvalue()


class Recorded(Case):
    """R1: a fall of more than `budget.early_reset_min_points` points is recorded; a small one is not."""

    def test_a_fall_to_zero_with_the_same_reset_time_is_an_early_reset(self):
        self.read(self.t - DAY, 0.66)
        self.read(self.t - 60, 0.0)
        (rec,) = budget.early_resets(self.ledger)
        self.assertEqual((rec["at"], rec["window"], rec["by"]), (self.t - 60, "seven_day", "reading"))
        self.assertEqual((rec["before"]["at"], rec["before"]["utilization"]), (self.t - DAY, 0.66))
        self.assertEqual((rec["after"]["at"], rec["after"]["utilization"]), (self.t - 60, 0.0))
        self.read(self.t - 30, 0.01)
        self.assertEqual(len(budget.early_resets(self.ledger)), 1, "the next reading is no second reset")

    def test_a_fall_of_a_point_or_two_or_of_the_threshold_is_nothing(self):
        self.read(self.t - DAY, 0.64)
        self.read(self.t - 600, 0.63)
        self.read(self.t - 300, 0.61)
        self.read(self.t - 60, 0.56)
        self.assertEqual(budget.early_resets(self.ledger), [])
        self.assertNotIn("early_resets", read_json(self.ledger.budget_path))

    def test_the_threshold_is_the_config_key(self):
        write_json(self.ledger.config_path, {"budget": {"usd_per_weekly_pct": 10, "early_reset_min_points": 20}})
        self.read(self.t - DAY, 0.40)
        self.read(self.t - 60, 0.25)
        self.assertEqual(budget.early_resets(self.ledger), [])
        self.read(self.t - 30, 0.0)
        self.assertEqual(len(budget.early_resets(self.ledger)), 1)

    def test_a_regular_reset_is_not_an_early_one(self):
        self.read(self.resets_at - 60, 0.9)
        self.read(self.resets_at + 60, 0.0, resets_at=self.resets_at + WEEK)
        self.assertEqual(budget.early_resets(self.ledger), [])


class Window(Case):
    """R2 and R3: the window starts at the early reset; the one it closed ends there."""

    def setUp(self):
        super().setUp()
        self.reset = self.t - DAY
        self.read(self.reset - 3600, 0.66)
        self.read(self.reset, 0.0)

    def test_the_window_starts_at_the_reset_and_keeps_its_regular_end(self):
        win = programs.window(self.ledger, self.t)
        self.assertEqual((win["start"], win["end"]), (self.reset, self.resets_at))
        self.assertEqual(win["early_reset"]["at"], self.reset)
        # The slot-hours are the window's real length: three days, not seven.
        slots = programs.window_slot_hours(self.ledger, win) / ((self.resets_at - self.reset) / 3600.0)
        self.assertAlmostEqual(programs.window_slot_hours(self.ledger), slots * (self.resets_at - self.reset) / 3600.0)
        self.assertLess(programs.window_slot_hours(self.ledger), slots * 7 * 24)

    def test_usage_counts_only_what_came_after_the_reset(self):
        self.session(self.reset - 600, 5.0, "alpha")
        self.session(self.reset + 600, 2.0, "alpha")
        self.session(self.reset - 600, 3.0)
        self.session(self.reset + 600, 1.0)
        used = programs.usage(self.ledger, self.t)
        alpha = next(p for p in used["programs"] if p["key"] == "alpha")
        self.assertEqual((alpha["turns_usd"], used["unassigned"]["turns_usd"]), (2.0, 1.0))
        self.assertEqual(used["window"]["start"], self.reset)

    def test_the_closed_window_ends_at_the_reset_without_a_gap_or_an_overlap(self):
        closed = audit.closed_window(self.ledger, self.t)
        self.assertEqual((closed["start"], closed["end"]), (self.start, self.reset))
        self.assertTrue(closed["ended_early"])
        # The window after the next regular reset closed the early one: from the reset to the regular end.
        later = audit.closed_window(self.ledger, self.resets_at + DAY)
        self.assertEqual((later["start"], later["end"]), (self.reset, self.resets_at))
        self.assertNotEqual(later["date"], closed["date"], "each window is audited once, apart")
        after = audit.closed_window(self.ledger, self.resets_at + WEEK + DAY)
        self.assertEqual((after["start"], after["end"]), (self.resets_at, self.resets_at + WEEK))

    def test_the_closed_window_keeps_its_old_grid_when_the_reset_time_moves(self):
        self.read(self.reset + 60, 0.01, resets_at=self.reset + WEEK)
        win = programs.window(self.ledger, self.t)
        self.assertEqual((win["start"], win["end"]), (self.reset, self.reset + WEEK))
        closed = audit.closed_window(self.ledger, self.t)
        self.assertEqual((closed["start"], closed["end"]), (self.start, self.reset))

    def test_runs_that_span_the_reset_give_no_exchange_rate(self):
        write_json(self.ledger.config_path, {})

        def run(run_id, began, ended, cost, u0, u1):
            self.ledger.run_dir(run_id).mkdir(parents=True, exist_ok=True)
            self.ledger.save_run(run_id, {"run_id": run_id, "state": "done"})
            write_json(self.ledger.mirror_dir(run_id) / "actuals.json", {"started_at": began, "finished_at": ended, "total": {"cost_usd": cost},
                                                                       "weekly": {"utilization_start": u0, "utilization_end": u1}})
            write_json(self.ledger.mirror_dir(run_id) / "result.json", {"status": "done"})

        run("a-r1", self.reset - 600, self.reset + 600, 90.0, 0.60, 0.65)
        run("b-r1", self.reset + 600, self.reset + 1200, 10.0, 0.05, 0.10)
        got = budget.usd_per_pct(self.ledger)
        self.assertEqual((got["value"], got["runs"]), (2.0, 1))


class Unchanged(Case):
    """R2: a ledger with no early reset has the same window, usage and closed window as before."""

    def test_no_early_reset_changes_nothing(self):
        write_json(self.ledger.budget_path, {"weekly": {"at": self.t - 60, "utilization": 0.1, "resets_at": self.resets_at}})
        self.session(self.start + 600, 2.0, "alpha")
        win = programs.window(self.ledger, self.t)
        self.assertEqual((win["start"], win["end"], win["source"], win["early_reset"]), (self.start, self.resets_at, "reading", None))
        self.assertEqual(programs.usage(self.ledger, self.t)["programs"][0]["turns_usd"], 2.0)
        closed = audit.closed_window(self.ledger, self.t)
        self.assertEqual((closed["start"], closed["end"], closed["ended_early"]), (self.start - WEEK, self.start, False))
        self.assertEqual(len(closed["date"]), 10)
        self.assertEqual(budget.early_resets(self.ledger), [])


class ByHand(Case):
    """R4 and R5: an early reset recorded and removed by hand; `org program` and `org status` show it."""

    def test_reset_and_unreset_print_the_window(self):
        self.read(self.t - DAY, 0.30)
        at = self.t - 3600
        code, out, _ = self.org("budget", "reset", "%.1f" % at)
        self.assertEqual(code, 0)
        self.assertIn("Early reset", out)
        self.assertIn("early reset", out.splitlines()[-1])
        (rec,) = budget.early_resets(self.ledger)
        self.assertEqual((rec["by"], rec["at"]), ("hand", round(at, 1)))
        self.assertEqual(programs.window(self.ledger, self.t)["start"], rec["at"])
        code, out, _ = self.org("program")
        self.assertIn("early reset", out)
        code, out, _ = self.org("status", "--no-sync")
        self.assertIn("at an early reset", out)
        code, out, _ = self.org("budget", "unreset", "%.1f" % at)
        self.assertEqual(code, 0)
        self.assertEqual(budget.early_resets(self.ledger), [])
        self.assertEqual(programs.window(self.ledger, self.t)["start"], self.start)
        code, _, err = self.org("budget", "unreset", "%.1f" % at)
        self.assertEqual(code, 1)
        self.assertIn("no early reset", err.lower())

    def test_an_iso_time_with_an_offset_is_read(self):
        self.assertEqual(cli.parse_when("2026-12-09T18:40:13.3-08:00"), 1796870413.3)
        self.assertEqual(cli.parse_when("1796870413.3"), 1796870413.3)


class NoProgram(Case):
    """R6: sessions of no program in the window do not break `org status --json` or the audit."""

    def setUp(self):
        super().setUp()
        write_json(self.ledger.budget_path, {"weekly": {"at": self.t - 60, "utilization": 0.1, "resets_at": self.resets_at}})
        self.session(self.t - 600, 1.5)
        self.session(self.t - 500, 0.5, kind="chat")
        self.session(self.t - 400, 0.25, program="gone")

    def test_status_json_with_sessions_of_no_program(self):
        code, out, _ = self.org("status", "--json", "--no-sync")
        self.assertEqual(code, 0)
        parts = json.loads(out)["programs"]["unassigned"]["parts"]
        self.assertEqual(sorted(parts), ["chat//chat", "none//turn", "program/gone/turn"])

    def test_the_state_of_the_dashboard_is_json(self):
        json.dumps(status.collect(self.ledger))

    def test_the_audit_lists_them(self):
        used = programs.usage(self.ledger, self.t)
        text = "\n".join(audit._unassigned_lines(used["unassigned"], manager.sessions(self.ledger)))
        self.assertIn("gone", text)


if __name__ == "__main__":
    unittest.main()
