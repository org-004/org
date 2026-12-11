"""Programs and their shares of a budget window (org/programs.py): the table the owner writes,
what each program used, which queued run a free slot is offered to, and the run that is held
because its forecast would take its program past its share."""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import cli, dispatch, doctor, programs, spec, status  # noqa: E402
from org.ledger import Ledger  # noqa: E402
from org.util import now, write_json, write_text  # noqa: E402
from test_manager_side import GOOD  # noqa: E402

TABLE = """# Allocations

Words before the table.

| Program | Share of inference dollars | Share of slot-hours |
|---|---|---|
| 1 rover-cell | 45% | 45% |
| 2 layout-gen | 20% | 20% |
| 3 field-placement | 20% | 20% |
| 4 platform | 15% | 15% |

- set: some day

| Another | table |
|---|---|
| 5 not-a-program | 10% | 10% |
"""
HOUR = 3600.0


class Table(unittest.TestCase):
    def test_the_first_program_table_is_read_and_nothing_after_it(self):
        got = programs.parse(TABLE)
        self.assertEqual(got["problems"], [])
        self.assertEqual([(p["key"], p["name"], p["usd_share"], p["slot_share"]) for p in got["programs"]],
                         [("rover-cell", "1 rover-cell", 0.45, 0.45), ("layout-gen", "2 layout-gen", 0.2, 0.2),
                          ("field-placement", "3 field-placement", 0.2, 0.2), ("platform", "4 platform", 0.15, 0.15)])

    def test_a_row_that_cannot_be_read_and_shares_over_the_whole_are_problems(self):
        got = programs.parse("| Program | $ | h |\n|---|---|---|\n| 1 a | 70% | 50% |\n| 2 b | lots | 10% |\n| 3 a | 5% | 5% |\n| 4 c | 40% | 50% |\n")
        self.assertEqual([p["key"] for p in got["programs"]], ["a", "c"])
        self.assertEqual(len(got["problems"]), 3, got["problems"])
        self.assertIn("needs a name and two shares", got["problems"][0])
        self.assertIn("a is listed twice", got["problems"][1])
        self.assertIn("dollars sum to 110%", got["problems"][2])

    def test_the_venture_column_names_each_program_s_venture(self):
        got = programs.parse("| Program | Share of inference dollars | Share of slot-hours | Venture |\n|---|---|---|---|\n"
                             "| 6 bay-cell | 39% | 39% | solar-bay-cell |\n| 7 platform-health | 10% | 10% | **Solar Bay Cell** |\n"
                             "| 1 rover-cell | 0% | 0% | solar-bay-assembly |\n| 9 loose | 0% | 0% |  |\n| 10 short | 0% | 0% |\n")
        self.assertEqual(got["problems"], [])
        self.assertEqual([(p["key"], p["venture"]) for p in got["programs"]],
                         [("bay-cell", "solar-bay-cell"), ("platform-health", "solar-bay-cell"), ("rover-cell", "solar-bay-assembly"),
                          ("loose", ""), ("short", "")])

    def test_a_table_without_the_venture_column_has_no_venture_and_no_problem(self):
        got = programs.parse(TABLE)
        self.assertEqual(got["problems"], [])
        self.assertEqual({p["venture"] for p in got["programs"]}, {""})
        # A fourth column with another header is not a venture.
        got = programs.parse("| Program | $ | h | Notes |\n|---|---|---|---|\n| 1 a | 10% | 10% | first one |\n")
        self.assertEqual((got["problems"], got["programs"][0]["venture"]), ([], ""))

    def test_no_table_is_no_program(self):
        self.assertEqual(programs.parse("# Nothing here\n")["programs"], [])
        self.assertEqual(programs.parse("")["problems"], [])


class Defaults(unittest.TestCase):
    def test_changing_what_config_returned_does_not_change_the_defaults(self):
        from org.ledger import DEFAULT_CONFIG

        tmp = Path(tempfile.mkdtemp(prefix="org-defaults-"))
        ledger = Ledger(tmp / "ledger")
        ledger.init()
        before = DEFAULT_CONFIG["graph"]["review_timeout_min"]
        cfg = ledger.config()
        cfg["graph"].update(review_timeout_min=0.02)
        cfg["loop"]["gap_min"] = -1
        self.assertEqual(DEFAULT_CONFIG["graph"]["review_timeout_min"], before)
        self.assertEqual(Ledger(tmp / "other").config()["graph"]["review_timeout_min"], before)
        self.assertNotEqual(ledger.config()["loop"]["gap_min"], -1)


class Case(unittest.TestCase):
    """A ledger with the four programs, $10 a percent and the brake at 80%: $800 to share, of which
    rover-cell $360, layout-gen and field-placement $160, platform $120. Four slots: 672 slot-hours."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="org-programs-"))
        self.ledger = Ledger(self.tmp / "ledger")
        self.ledger.init()
        write_json(self.ledger.config_path, {"budget": {"usd_per_weekly_pct": 10}})
        write_text(programs.path(self.ledger), TABLE)
        self.t = now()
        # The window began two days ago.
        self.start = self.t - 2 * 86400
        write_json(self.ledger.budget_path, {"weekly": {"at": self.t - 60, "utilization": 0.1, "resets_at": self.start + programs.WEEK_S}})
        self.n = 0

    def spec(self, program, expect=30.0, cap=40, tier=""):
        text = GOOD.replace("max_cost_usd: 40", "max_cost_usd: %g" % max(cap, expect or 0))
        head = ("program: %s\n" % program if program else "") + ("expect_usd: %g\n" % expect if expect else "") + ("tier: %s\n" % tier if tier else "")
        spec_id = spec.new_draft(self.ledger, "Work %d" % self.n, "acme")
        self.n += 1
        self.ledger.draft_path(spec_id).write_text(text.replace("project: acme\n", head + "project: acme\n"))
        if program and expect:
            spec.approve(self.ledger, spec_id)
            return spec_id
        # A spec with no program or no forecast is one approved before the programs were written down.
        table = programs.path(self.ledger)
        kept = table.read_text() if table.exists() else None
        if kept is not None:
            table.unlink()
        try:
            spec.approve(self.ledger, spec_id)
        finally:
            if kept is not None:
                table.write_text(kept)
        return spec_id

    def run_of(self, program, state="queued", began=None, ended=None, cost=None, expect=30.0, cap=40, created=None, tier=""):
        """A run record written by hand, with the status.json a sync would have mirrored."""
        spec_id = self.spec(program, expect, cap, tier)
        run_id = self.ledger.next_run_id(spec_id)
        rec = {"run_id": run_id, "spec_id": spec_id, "state": state, "created_at": created or self.t - 100 + self.n,
               "machine": {"kind": "incus", "name": "m-" + run_id}}
        if program:
            rec["program"] = program
        if began is not None:
            rec["dispatched_at"] = began
        st = {"state": state}
        if ended is not None:
            st["finished_at"] = ended
            rec.update(final=True, last_sync_at=ended + 5)
        if cost is not None:
            st["cost"] = {"usd": cost}
        self.ledger.run_dir(run_id).mkdir(parents=True, exist_ok=True)
        self.ledger.save_run(run_id, rec)
        if began is not None:
            write_json(self.ledger.mirror_dir(run_id) / "status.json", st)
        return run_id

    def row(self, key, used=None):
        used = used or programs.usage(self.ledger, self.t)
        return next(p for p in used["programs"] + [used["unassigned"]] if p["key"] == key)


class Window(Case):
    def test_the_window_is_the_weekly_limits(self):
        win = programs.window(self.ledger, self.t)
        self.assertEqual((win["start"], win["source"]), (self.start, "reading"))

    def test_a_reading_whose_window_has_ended_is_carried_forward_by_weeks(self):
        win = programs.window(self.ledger, self.t + 9 * 86400)
        self.assertEqual((win["start"], win["end"], win["source"]), (self.start + programs.WEEK_S, self.start + 2 * programs.WEEK_S, "assumed"))

    def test_with_no_reading_it_is_the_last_seven_days(self):
        self.ledger.budget_path.unlink()
        win = programs.window(self.ledger, self.t)
        self.assertEqual((win["start"], win["end"], win["source"]), (self.t - programs.WEEK_S, self.t, "rolling"))

    def test_the_dollars_to_share_stop_at_the_brake(self):
        self.assertEqual(programs.window_usd(self.ledger), 800.0)
        write_json(self.ledger.config_path, {"budget": {"usd_per_weekly_pct": 10}, "graph": {"pause_above_weekly_pct": 90}})
        self.assertEqual(programs.window_usd(self.ledger), 900.0)
        write_json(self.ledger.config_path, {})
        self.assertIsNone(programs.window_usd(self.ledger), "no calibration: nothing to divide")


class Usage(Case):
    def test_runs_and_turns_are_charged_to_their_program_for_this_window(self):
        self.run_of("rover-cell", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=12.0)
        self.run_of("rover-cell", "executing", began=self.t - 1 * HOUR, cost=4.0, expect=30.0)
        self.run_of("platform", "queued")
        self.run_of("", "done", began=self.t - 4 * HOUR, ended=self.t - 3.5 * HOUR, cost=2.0)
        # Before the window: charged to nothing here. Across its start: its hours inside count, its dollars do not.
        self.run_of("layout-gen", "done", began=self.start - 9 * HOUR, ended=self.start - 8 * HOUR, cost=50.0)
        self.run_of("layout-gen", "done", began=self.start - 1 * HOUR, ended=self.start + 2 * HOUR, cost=7.0)
        with open(self.ledger.root / "manager.jsonl", "a") as f:
            f.write('{"kind": "turn", "at": %f, "cost_usd": 1.5, "program": "rover-cell"}\n' % (self.t - 600))
            f.write('{"kind": "turn", "at": %f, "cost_usd": 0.5}\n' % (self.t - 500))
            f.write('{"kind": "turn", "at": %f, "cost_usd": 9.0, "program": "rover-cell"}\n' % (self.start - 500))
        used = programs.usage(self.ledger, self.t)
        self.assertEqual((used["window_usd"], used["window_slot_hours"]), (800.0, 672.0))
        rover = self.row("rover-cell", used)
        self.assertEqual((rover["share_usd"], round(rover["share_slot_hours"], 1)), (360.0, 302.4))
        self.assertEqual((rover["runs_usd"], rover["turns_usd"], rover["spent_usd"]), (16.0, 1.5, 17.5))
        self.assertEqual(rover["committed_usd"], 12.0 + 30.0 + 1.5, "a run in flight counts at its forecast")
        self.assertAlmostEqual(rover["slot_hours"], 3.0, places=3)
        self.assertEqual((rover["running"], rover["queued"]), (1, 0))
        self.assertAlmostEqual(rover["standing"], 43.5 / 360.0, places=6)
        layout = self.row("layout-gen", used)
        self.assertEqual(layout["spent_usd"], 0.0)
        self.assertAlmostEqual(layout["slot_hours"], 2.0, places=3)
        self.assertAlmostEqual(layout["standing"], 2.0 / 134.4, places=6, msg="the larger of its two fractions")
        self.assertEqual((self.row("platform", used)["queued"], self.row("platform", used)["standing"]), (1, 0.0))
        none = self.row("", used)
        self.assertEqual((none["spent_usd"], none["turns_usd"], none["share_usd"], none["standing"]), (2.5, 0.5, None, None))

    def test_a_run_in_flight_that_has_passed_its_forecast_counts_at_what_it_spent(self):
        self.run_of("platform", "executing", began=self.t - HOUR, cost=35.0, expect=30.0)
        self.assertEqual(self.row("platform")["committed_usd"], 35.0)


class Queue(Case):
    def test_a_free_slot_goes_to_the_program_that_has_used_least_of_its_share(self):
        self.run_of("rover-cell", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=90.0)   # 25% of $360
        self.run_of("platform", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=60.0)     # 50% of $120
        self.run_of("layout-gen", "done", began=self.t - 5 * HOUR, ended=self.t - 4 * HOUR, cost=16.0)   # 10% of $160
        old = self.run_of("", "queued", created=self.t - 900)
        p1 = self.run_of("platform", "queued", created=self.t - 800)
        r1 = self.run_of("rover-cell", "queued", created=self.t - 700)
        r2 = self.run_of("rover-cell", "queued", created=self.t - 750)
        l1 = self.run_of("layout-gen", "queued", created=self.t - 600)
        self.assertEqual(programs.order(self.ledger, [old, p1, r1, r2, l1]), [l1, r2, r1, p1, old])

    def test_at_the_same_standing_the_larger_share_comes_first(self):
        p1 = self.run_of("platform", "queued", created=self.t - 800)
        f1 = self.run_of("field-placement", "queued", created=self.t - 700)
        r1 = self.run_of("rover-cell", "queued", created=self.t - 600)
        self.assertEqual(programs.order(self.ledger, [p1, f1, r1]), [r1, f1, p1])

    def test_with_no_programs_the_order_is_that_of_creation(self):
        programs.path(self.ledger).unlink()
        a = self.run_of("", "queued", created=self.t - 100)
        b = self.run_of("", "queued", created=self.t - 300)
        self.assertEqual(programs.order(self.ledger, [a, b]), [b, a])
        self.assertIsNone(programs.blocked(self.ledger, self.ledger.run(a)))

    def test_a_run_whose_forecast_would_pass_its_programs_share_is_held(self):
        self.run_of("platform", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=100.0)  # of $120
        fits = self.run_of("platform", "queued", expect=20.0)
        over = self.run_of("platform", "queued", expect=21.0)
        capped = self.run_of("platform", "queued", expect=None, cap=40)
        other = self.run_of("rover-cell", "queued", expect=40.0)
        self.assertIsNone(programs.blocked(self.ledger, self.ledger.run(fits)))
        why = programs.blocked(self.ledger, self.ledger.run(over))
        self.assertEqual(why, "held: program platform has $100.00 of its $120.00 of this window spent or committed, "
                              "and this run is forecast at $21.00; the owner moves share in directives/allocations.md")
        self.assertIn("forecast at $40.00", programs.blocked(self.ledger, self.ledger.run(capped)), "with no forecast, its cost cap")
        self.assertIsNone(programs.blocked(self.ledger, self.ledger.run(other)), "another program's room is its own")
        # Held runs are counted, from the reason the dispatcher wrote on them.
        rec = self.ledger.run(over)
        rec["queue_reason"] = why
        self.ledger.save_run(over, rec)
        self.assertEqual((self.row("platform")["queued"], self.row("platform")["held"]), (3, 1))

    def test_nothing_is_held_while_the_dollars_of_a_window_are_not_known(self):
        write_json(self.ledger.config_path, {})
        self.run_of("platform", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=500.0)
        self.assertIsNone(programs.blocked(self.ledger, self.ledger.run(self.run_of("platform", "queued", expect=30.0))))

    def test_start_leaves_a_held_run_queued_with_the_reason(self):
        self.run_of("platform", "executing", began=self.t - HOUR, cost=5.0, expect=110.0)
        run_id = self.run_of("platform", "queued", expect=30.0)
        said = []
        rec = dispatch.start(self.ledger, run_id, log=said.append)
        self.assertEqual(rec["state"], "queued")
        self.assertTrue(rec["queue_reason"].startswith("held: program platform has $110.00 of its $120.00"), rec["queue_reason"])
        self.assertEqual(said, ["queued: " + rec["queue_reason"]])

    def test_a_new_run_does_not_take_a_slot_ahead_of_one_that_waited_for_it(self):
        # Two runs wait (their node was starting); a slot is free by the time a third is dispatched.
        l1 = self.run_of("layout-gen", "queued", expect=8.0, created=self.t - 700)
        f1 = self.run_of("field-placement", "queued", expect=8.0, created=self.t - 600)
        spec_id = self.spec("platform", 10.0)
        asked, free = [], [1]

        def start(ledger, run_id, log=print):
            asked.append(run_id)
            rec = ledger.run(run_id)
            if free[0] > 0:
                free[0] -= 1
                rec.update(state="executing", dispatched_at=now())
                ledger.save_run(run_id, rec)
                write_json(ledger.mirror_dir(run_id) / "status.json", {"state": "executing", "cost": {"usd": 0.0}})
            return rec

        with mock.patch.object(dispatch, "start", start):
            new, rec = dispatch.dispatch(self.ledger, spec_id, log=lambda m: None)
        self.assertEqual(asked, [l1, f1, new], "the two that waited are offered the slot first, in the programs' order")
        self.assertEqual([self.ledger.run(r)["state"] for r in (l1, f1, new)], ["executing", "queued", "queued"])

    def test_the_pump_offers_slots_in_the_programs_order_and_orders_again_after_each_start(self):
        # One slot's worth of starts is watched: each start commits its forecast, which moves its program back.
        self.run_of("layout-gen", "done", began=self.t - 5 * HOUR, ended=self.t - 4 * HOUR, cost=16.0)   # 10% of $160
        r1 = self.run_of("rover-cell", "queued", expect=72.0, cap=80, created=self.t - 900)  # after it: 20% of $360
        r2 = self.run_of("rover-cell", "queued", expect=36.0, created=self.t - 800)
        l1 = self.run_of("layout-gen", "queued", expect=8.0, created=self.t - 700)           # after it: 15% of $160
        asked = []

        def start(ledger, run_id, log=print):
            asked.append(run_id)
            rec = ledger.run(run_id)
            rec.update(state="executing", dispatched_at=now())
            ledger.save_run(run_id, rec)
            write_json(ledger.mirror_dir(run_id) / "status.json", {"state": "executing", "cost": {"usd": 0.0}})
            return rec

        with mock.patch.object(dispatch, "start", start), mock.patch.object(dispatch, "reap"), \
                mock.patch.object(dispatch.telemetry, "measure_due"), mock.patch.object(dispatch, "teardown"), \
                mock.patch.object(dispatch, "power_tick"):
            started = dispatch.pump(self.ledger)
        # rover-cell at 0% first; then layout-gen (10%) before rover-cell's second (now 20%).
        self.assertEqual(asked, [r1, l1, r2])
        self.assertEqual(started, [r1, l1, r2])

    def test_shares_that_cannot_be_worked_out_hold_a_run_and_leave_the_order_as_created(self):
        a = self.run_of("platform", "queued", created=self.t - 100)
        b = self.run_of("rover-cell", "queued", created=self.t - 300)
        with mock.patch.object(programs, "usage", side_effect=ValueError("broken")):
            self.assertEqual(programs.blocked(self.ledger, self.ledger.run(a)), "held: program shares could not be worked out (ValueError: broken)")
            self.assertEqual(programs.order(self.ledger, [a, b]), [b, a])

    def test_dispatch_writes_the_program_on_the_run(self):
        spec_id = self.spec("layout-gen")
        with mock.patch.object(dispatch, "start", lambda ledger, run_id, log=print: ledger.run(run_id)):
            run_id, rec = dispatch.dispatch(self.ledger, spec_id, log=lambda m: None)
        self.assertEqual(rec["program"], "layout-gen")
        self.assertEqual(programs.of_run(self.ledger, rec), "layout-gen")
        del rec["program"]  # a record from before programs: its spec's header answers
        self.assertEqual(programs.of_run(self.ledger, rec), "layout-gen")


class Specs(Case):
    def draft(self, head):
        spec_id = spec.new_draft(self.ledger, "A draft", "acme", "")
        self.ledger.draft_path(spec_id).write_text(GOOD.replace("project: acme\n", head + "project: acme\n"))
        return spec.check_draft(self.ledger, spec_id)[0]

    def test_a_spec_must_name_a_program_and_a_forecast_once_programs_exist(self):
        self.assertEqual(self.draft("program: platform\nexpect_usd: 10\n"), [])
        errors = self.draft("")
        self.assertIn("header: program is required; it must be one of rover-cell, layout-gen, field-placement, platform (directives/allocations.md)", errors)
        self.assertIn("header: expect_usd is required: the forecast is what is held against the program's share", errors)
        self.assertIn("header: program 'rovers' is not a program; it must be one of", self.draft("program: rovers\nexpect_usd: 10\n")[0])

    def test_without_programs_a_spec_needs_neither(self):
        programs.path(self.ledger).unlink()
        self.assertEqual(self.draft(""), [])
        self.assertEqual(self.draft("program: anything\n"), [], "and a program named where there are none is carried, not refused")

    def test_a_new_draft_carries_the_program_it_was_made_for(self):
        spec_id = spec.new_draft(self.ledger, "Made for one", "acme", "platform")
        self.assertEqual(spec.parse(self.ledger.draft_path(spec_id).read_text())[0].get("program"), "platform")


class WhatAnEngineerIsGiven(Case):
    """The bundle of a run of a program: the opening of the program's plan and the whole library,
    of which the spec's header names the pages to read first."""

    def test_the_opening_of_a_plan_is_what_stands_before_its_second_heading(self):
        plan = "# Platform\n\n## For engineers\n\nThe checks must take seconds.\n\n## Levers\n\n- the manager's own notes\n"
        self.assertEqual(programs.opening(plan), "# Platform\n\n## For engineers\n\nThe checks must take seconds.\n")
        self.assertEqual(programs.opening("One paragraph.\n"), "One paragraph.\n")
        self.assertLessEqual(len(programs.opening("x" * 9000)), 6001)

    def test_the_bundle_holds_the_programs_opening_and_every_library_page(self):
        import io as _io
        import tarfile

        write_text(self.ledger.desk / "programs" / "platform" / "program.md", "# Platform\n\n## For engineers\n\nSeconds, not minutes.\n\n## Levers\n\nprivate\n")
        write_text(self.ledger.desk / "library" / "README.md", "# Library\n")
        write_text(self.ledger.desk / "library" / "build-and-test.md", "# Build\n")
        spec_id = spec.new_draft(self.ledger, "A task", "acme", "platform")
        self.ledger.draft_path(spec_id).write_text(GOOD.replace("project: acme\n", "program: platform\nexpect_usd: 10\nlibrary: build-and-test\nproject: acme\n"))
        self.assertEqual(spec.check_draft(self.ledger, spec_id)[0], [])
        meta = spec.approve(self.ledger, spec_id)
        job = dispatch.build_job(self.ledger, meta, spec_id + "-r1", {"kind": "incus", "name": "m"})
        self.assertEqual((job["program"], job["library"], job["compact_window"]), ("platform", ["build-and-test"], None))
        with tarfile.open(fileobj=_io.BytesIO(dispatch.build_bundle(self.ledger, meta, job)), mode="r:gz") as tar:
            names = tar.getnames()
            opening = tar.extractfile("program.md").read().decode()
        self.assertIn("library/README.md", names)
        self.assertIn("library/build-and-test.md", names)
        self.assertEqual(opening, "# Platform\n\n## For engineers\n\nSeconds, not minutes.\n")
        self.assertNotIn("project.md", names)

    def test_a_compact_window_in_the_header_travels_to_the_job_as_a_whole_number(self):
        spec_id = spec.new_draft(self.ledger, "A task", "acme", "platform")
        self.ledger.draft_path(spec_id).write_text(GOOD.replace("project: acme\n", "program: platform\nexpect_usd: 10\ncompact_window: 100000\nproject: acme\n"))
        self.assertEqual(spec.check_draft(self.ledger, spec_id)[0], [])
        job = dispatch.build_job(self.ledger, spec.approve(self.ledger, spec_id), spec_id + "-r1", {"kind": "incus", "name": "m"})
        self.assertEqual(job["compact_window"], 100000)
        bad = spec.new_draft(self.ledger, "Another", "acme", "platform")
        self.ledger.draft_path(bad).write_text(GOOD.replace("project: acme\n", "program: platform\nexpect_usd: 10\ncompact_window: small\nproject: acme\n"))
        self.assertIn("header: compact_window must be a number, got 'small'", spec.check_draft(self.ledger, bad)[0])
        self.ledger.draft_path(bad).write_text(GOOD.replace("project: acme\n", "program: platform\nexpect_usd: 10\ncompact_window: 50000\nproject: acme\n"))
        self.assertIn("header: compact_window must be at least 100000 tokens, Claude Code's least window", spec.check_draft(self.ledger, bad)[0])

    def test_a_library_page_the_header_names_must_exist(self):
        write_text(self.ledger.desk / "library" / "planner.md", "# Planner\n")
        spec_id = spec.new_draft(self.ledger, "A task", "acme", "platform")
        self.ledger.draft_path(spec_id).write_text(GOOD.replace("project: acme\n", "program: platform\nexpect_usd: 10\nlibrary: planner.md, physics, ../config\nproject: acme\n"))
        errors = spec.check_draft(self.ledger, spec_id)[0]
        self.assertEqual(errors, ["header: library page physics is not in %s" % (self.ledger.desk / "library"),
                                  "header: library page ../config is not in %s" % (self.ledger.desk / "library")])


class Shown(Case):
    def test_org_program_prints_shares_against_what_was_used(self):
        self.run_of("rover-cell", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=12.0)
        self.run_of("", "done", began=self.t - 4 * HOUR, ended=self.t - 3 * HOUR, cost=2.0)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "program"]), 0)
        text = out.getvalue()
        self.assertIn("$800 to share · 672 slot-hours", text)
        self.assertRegex(text, r"rover-cell\s+45% · 45%\s+\$12\.00 of \$360\s+\$0\.00\s+\$0\.00\s+2\.0 of 302\s+0\s+0\s+0")
        self.assertRegex(text, r"\(no program\)\s+—\s+\$2\.00\s")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "program", "--json"]), 0)
        self.assertIn('"key": "rover-cell"', out.getvalue())

    def test_org_program_prints_each_program_s_venture_when_the_table_has_them(self):
        write_text(programs.path(self.ledger), TABLE.replace("| Share of slot-hours |", "| Share of slot-hours | Venture |")
                   .replace("|---|---|---|\n| 1", "|---|---|---|---|\n| 1").replace("| 45% | 45% |", "| 45% | 45% | solar-bay-assembly |")
                   .replace("| 15% | 15% |", "| 0% | 0% | solar-bay-cell |"))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "program"]), 0)
        text = out.getvalue()
        self.assertRegex(text, r"PROGRAM\s+VENTURE\s+SHARE")
        self.assertRegex(text, r"rover-cell\s+solar-bay-assembly\s+45% · 45%")
        self.assertRegex(text, r"layout-gen\s+—\s+20% · 20%")
        self.assertRegex(text, r"platform\s+solar-bay-cell \(paused\)\s+0% · 0%")
        self.assertEqual(programs.usage(self.ledger)["programs"][0]["venture"], "solar-bay-assembly")

    def test_org_program_says_when_there_are_none(self):
        programs.path(self.ledger).unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "program"]), 0)
        self.assertIn("No programs", out.getvalue())
        self.assertIn("the file is not there", out.getvalue())

    def test_status_has_a_line_for_the_programs_and_none_without_them(self):
        self.run_of("rover-cell", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=12.0)
        text = status.render(status.collect(self.ledger), 200)
        self.assertIn("Programs: rover-cell $12.00/$360 · layout-gen $0.00/$160 · field-placement $0.00/$160 · platform $0.00/$120", text)
        programs.path(self.ledger).unlink()
        state = status.collect(self.ledger)
        self.assertIsNone(state["programs"])
        self.assertNotIn("Programs:", status.render(state, 200))

    def test_a_table_that_cannot_be_read_is_said_in_status_and_by_doctor(self):
        write_text(programs.path(self.ledger), "| Program | $ | h |\n|---|---|---|\n| 1 a | 70% | 50% |\n| 2 b | 40% | 50% |\n")
        self.assertIn("  ! allocations: the shares of dollars sum to 110%, more than the window", status.render(status.collect(self.ledger), 200))
        rows = []
        doctor._program_rows(self.ledger, lambda ok, name, found, fix="", soft=False: rows.append((ok, name, found, soft)))
        self.assertEqual(rows, [(False, "programs", "a 70%, b 40%; the shares of dollars sum to 110%, more than the window", True)])
        programs.path(self.ledger).unlink()
        rows.clear()
        doctor._program_rows(self.ledger, lambda ok, name, found, fix="", soft=False: rows.append((ok, name)))
        self.assertEqual(rows, [(True, "programs")])


if __name__ == "__main__":
    unittest.main()
