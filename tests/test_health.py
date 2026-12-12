"""Platform-health's KPIs (org/health.py): each figure's arithmetic on invented run records."""
import json
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, health, kpi, telemetry  # noqa: E402
from org.util import read_json, write_json  # noqa: E402
from test_programs import Case  # noqa: E402

D = 1796774400.0  # 2026-12-09 00:00 UTC
H = 3600.0
DAY = 86400.0


def row(state, end, usd=None, hours=None, ex_usd=None, ex_hours=None, **more):
    r = {"dispatched_at": end - 3600 if end is not None else D, "finished_at": end, "state": state, "cost_usd": usd,
         "elapsed_s": hours * H if hours is not None else None, "expect_usd": ex_usd, "expect_hours": ex_hours}
    r.update(more)
    return r


def values(points, kpi_id, series):
    return [(p["at"], p["value"]) for p in points.get("%s|%s" % (kpi_id, series), [])]


class Figures(unittest.TestCase):
    def test_not_done_counts_failed_and_partial_apart_from_stopped(self):
        runs = [row("done", D + H), row("failed", D + 2 * H), row("partial", D + 3 * H), row("partial", D + 4 * H), row("stopped", D + 5 * H),
                row("executing", None), row("stopped", None)]  # still running; stopped with no end and no elapsed time
        got = health.run_points(runs, D + 2 * DAY + 1)
        self.assertEqual(values(got, "not_done", "not_done"), [(D, 3), (D + DAY, 0)])
        self.assertEqual(values(got, "not_done", "stopped"), [(D, 1), (D + DAY, 0)])  # a day with no runs is 0, not missing
        self.assertEqual(got["not_done|stopped"][0]["note"], "5 run(s) ended, 1 done, 1 failed, 2 partial, 1 stopped")

    def test_a_run_with_no_end_time_ends_at_dispatch_plus_elapsed_time(self):
        r = {"dispatched_at": D + 23 * H, "finished_at": None, "state": "failed", "elapsed_s": 2 * H}
        self.assertEqual(health.ended_at(r), D + 25 * H)
        got = health.run_points([r], D + 3 * DAY)
        self.assertEqual(values(got, "not_done", "not_done"), [(D, 0), (D + DAY, 1), (D + 2 * DAY, 0)])
        self.assertIsNone(health.ended_at(dict(r, elapsed_s=None)))
        self.assertIsNone(health.ended_at(dict(r, state="executing", finished_at=D + 30 * H)))

    def test_today_is_not_written_and_no_runs_gives_nothing(self):
        self.assertEqual(health.run_points([], D + 5 * DAY), {})
        got = health.run_points([row("done", D + H)], D + DAY - 1)  # day one is not over
        self.assertEqual(got, {})

    def test_forecast_error_is_the_median_and_the_worst_of_actual_over_forecast(self):
        runs = [row("done", D + H, usd=5, hours=1, ex_usd=10, ex_hours=2),      # 0.5, 0.5
                row("partial", D + 2 * H, usd=30, hours=3, ex_usd=10, ex_hours=1),  # 3.0, 3.0
                row("stopped", D + 3 * H, usd=10, hours=2, ex_usd=10, ex_hours=1),  # 1.0, 2.0
                row("done", D + 4 * H, usd=9, hours=1),                        # no forecast: left out
                row("done", D + 5 * H, usd=9, hours=1, ex_usd=0, ex_hours=0),  # a zero forecast: left out
                row("failed", D + 6 * H, usd=None, hours=None, ex_usd=10, ex_hours=1, dispatched_at=None)]  # nothing spent known: left out
        got = health.run_points(runs, D + DAY + 1)
        self.assertEqual(values(got, "forecast_usd", "median"), [(D, 1.0)])
        self.assertEqual(values(got, "forecast_usd", "worst"), [(D, 3.0)])
        self.assertEqual(values(got, "forecast_hours", "median"), [(D, 2.0)])
        self.assertEqual(values(got, "forecast_hours", "worst"), [(D, 3.0)])
        self.assertEqual(got["forecast_usd|worst"][0]["note"], "3 of 6 run(s) ended had a forecast")
        # Hours without elapsed time come from dispatch to end; a day where no run has a forecast has no value.
        r = row("done", D + H, usd=1, hours=None, ex_usd=2, ex_hours=0.5)  # dispatched at D, ended D+1h: 1 h of 0.5 h
        got = health.run_points([r, row("done", D + DAY + H, usd=1, ex_usd=None)], D + 2 * DAY + 1)
        self.assertEqual(values(got, "forecast_hours", "worst"), [(D, 2.0)])
        self.assertNotIn((D + DAY, 1.0), values(got, "forecast_usd", "median"))

    def test_kills_on_a_run_that_spans_midnight_are_counted_on_the_day_of_each_kill(self):
        r = row("done", D + DAY + 2 * H, dispatched_at=D + 22 * H, oom_events=[(D + 23 * H, 2), (D + DAY + H, 1)], oom_kill=4,
                memwatch_kills=[D + 23 * H + 60, D + DAY + 60, D + DAY + 120])
        got = health.run_points([r], D + 2 * DAY + 1)
        self.assertEqual(values(got, "memory_kills", "oom"), [(D, 2), (D + DAY, 2)])  # the record's 4th kill no sample saw: the end day
        self.assertEqual(values(got, "memory_kills", "memwatch"), [(D, 1), (D + DAY, 2)])
        # No samples at all: the record's total is on the day the run ended.
        got = health.run_points([row("failed", D + DAY + H, oom_kill=5)], D + 2 * DAY + 1)
        self.assertEqual(values(got, "memory_kills", "oom"), [(D + DAY, 5)])
        # A day with no kills is 0.
        self.assertEqual(values(health.run_points([row("done", D + H)], D + 2 * DAY + 1), "memory_kills", "memwatch"), [(D, 0), (D + DAY, 0)])


class Idle(unittest.TestCase):
    def test_idle_slot_hours_count_free_slots_with_the_brake_off_and_dollars_left(self):
        s = [{"at": D + 1 * H, "free": 2, "brake": False, "left": True},   # a sample stands for 15 min: 2 slots, 0.5
             {"at": D + 2 * H, "free": 2, "brake": True, "left": True},    # braked: 0
             {"at": D + 3 * H, "free": 1, "brake": False, "left": False},  # nobody has dollars left: 0
             {"at": D + 4 * H, "free": 0, "brake": False, "left": True},   # no free slot: 0
             {"at": D + 5 * H, "free": 3, "brake": False, "left": True}]   # 3 slots for 15 min, then a hole: 0.75
        got = health.idle_points(s, D + DAY + 1)
        self.assertEqual([(p["at"], p["value"]) for p in got], [(D, 1.25)])
        self.assertEqual(got[0]["note"], "sampled 1.2 of 24 h, recorded from 01:00 UTC")

    def test_the_figure_starts_at_the_first_sample_and_a_day_without_samples_has_no_value(self):
        s = [{"at": D + 23 * H + 30 * 60, "free": 1, "brake": False, "left": True},
             {"at": D + 2 * DAY + H, "free": 1, "brake": False, "left": True}]
        got = health.idle_points(s, D + 4 * DAY)
        self.assertEqual([(p["at"], p["value"]) for p in got], [(D, 0.25), (D + 2 * DAY, 0.25)])
        self.assertEqual(health.idle_points([], D + DAY), [])


class Ledgered(Case):
    def test_runs_of_reads_the_record_the_samples_and_the_forecast(self):
        run = self.run_of("platform", "failed", began=self.t - 5 * H, ended=self.t - 4 * H, cost=12.0, expect=10.0)
        rec = self.ledger.run(run)
        rec.update(oom_kill=3, memwatch={"events": [{"at": self.t - 4 * H - 60, "action": "killed"}, {"at": self.t - 4 * H - 30, "action": "would-kill"}]})
        self.ledger.save_run(run, rec)
        lines = [{"at": self.t - 5 * H + 60, "oom_kill": 0}, {"at": self.t - 5 * H + 120, "oom_kill": 1}, {"at": self.t - 5 * H + 180, "oom_kill": 3},
                 {"at": self.t - 5 * H + 240, "oom_kill": 1}, {"at": self.t - 5 * H + 300, "oom_kill": 2}]  # a restart: counts from zero again
        telemetry.path(self.ledger, run).write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
        got = health.runs_of(self.ledger)
        self.assertEqual(len(got), 1)
        r = got[0]
        self.assertEqual((r["state"], r["cost_usd"], r["expect_usd"], r["oom_kill"]), ("failed", 12.0, 10.0, 3))
        self.assertEqual([n for _, n in r["oom_events"]], [1, 2, 1, 1])
        self.assertEqual(r["memwatch_kills"], [self.t - 4 * H - 60])

    def test_sample_notes_the_pool_the_brake_and_the_shares_and_waits_between_samples(self):
        pool = [{"kind": "incus", "node": "a", "slots": 3, "used": 1, "kpi_held": 1}, {"kind": "incus", "node": "b", "slots": 2, "used": 2}]
        with mock.patch("org.dispatch.pool", return_value=pool):
            got = health.take_sample(self.ledger, self.t)
            self.assertEqual((got["slots"], got["free"], got["brake"], got["left"]), (5, 1, False, True))
            self.assertTrue(health.sample(self.ledger, self.t))
            self.assertFalse(health.sample(self.ledger, self.t + 60))  # too soon
            self.assertTrue(health.sample(self.ledger, self.t + health.SAMPLE_S))
            write_json(self.ledger.budget_path, {"weekly": {"at": self.t - 60, "utilization": 0.95, "resets_at": self.start + 7 * DAY}})
            self.assertTrue(health.take_sample(self.ledger, self.t)["brake"])
        self.assertEqual(len(health.read_samples(self.ledger)), 2)

    def test_the_figures_are_kept_once_a_day_and_reach_the_store_rows_and_org_kpi_ls(self):
        runs = [row("failed", D + H, usd=20, hours=1, ex_usd=10, ex_hours=1, oom_kill=2)]
        samples = [{"at": D + DAY + H, "free": 2, "brake": False, "left": True}]
        t = D + 2 * DAY + H
        self.assertTrue(health.due(self.ledger, t, runs, samples))
        self.assertFalse(health.due(self.ledger, t + H, runs, samples))  # once a day
        self.assertTrue(health.due(self.ledger, t + DAY, runs, samples))
        kept = read_json(health.path(self.ledger))["points"]
        self.assertEqual(kept["not_done|not_done|2026-12-09"]["value"], 1)
        self.assertEqual(kept["idle_slot_hours||2026-12-10"]["value"], 0.5)
        kpis, points = kpi.store_rows(self.ledger, "abc1234")
        mine = {k["kpi"]: k for k in kpis if k["program"] == "platform-health"}
        self.assertEqual(sorted(mine), ["forecast_hours", "forecast_usd", "idle_slot_hours", "memory_kills", "not_done"])
        self.assertEqual([s["id"] for s in mine["memory_kills"]["series"]], ["oom", "memwatch"])
        self.assertEqual({k["computed"] for k in mine.values()}, {"day"})
        self.assertTrue(all(len(k["description"]) > 150 for k in mine.values()))
        got = {(p["kpi"], p["series"], p["commit"]): p["value"] for p in points if p["program"] == "platform-health"}
        self.assertEqual(got[("memory_kills", "oom", "2026-12-09")], 2)
        self.assertEqual(got[("forecast_usd", "worst", "2026-12-09")], 2.0)
        self.assertEqual(got[("idle_slot_hours", "", "2026-12-10")], 0.5)
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_kpi_ls(self.ledger), 0)
        self.assertIn("platform-health", out.getvalue())
        self.assertIn("not_done", out.getvalue())

    def test_step_never_raises_and_says_what_failed(self):
        said = []
        with mock.patch("org.dispatch.pool", side_effect=RuntimeError("boom")):
            health.step(self.ledger, D + 3 * DAY, said.append)
        self.assertTrue(any("sample" in m and "boom" in m for m in said), said)


def cli_kpi_ls(ledger):
    import argparse

    return cli.cmd_kpi(argparse.Namespace(home=str(ledger.root), action="ls", json=False))


if __name__ == "__main__":
    unittest.main()
