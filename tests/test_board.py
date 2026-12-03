"""What the owner reads in the desk (org/board.py): each program's task graph and the scoreboard."""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from org import board, cli, programs, pumpd, spec  # noqa: E402
from org.util import write_json, write_text  # noqa: E402
from test_manager_side import GOOD  # noqa: E402
from test_programs import HOUR, Case  # noqa: E402


class Graph(Case):
    def planned(self, title, head):
        spec_id = spec.new_draft(self.ledger, title, "acme")
        self.ledger.draft_path(spec_id).write_text(GOOD.replace("CSV export", title).replace("project: acme\n", head + "project: acme\n"))
        return spec_id

    def world(self):
        """A done task, a running one that needs it, a held one, and a planned one that needs the running one."""
        first = self.run_of("platform", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=12.5)
        write_json(self.ledger.mirror_dir(first) / "status.json", {"state": "done", "cost": {"usd": 12.5}, "elapsed_s": 7200,
                                                                  "result": {"msg": "The checks take 2 s | not 20 minutes. More detail follows."}})
        a = self.ledger.run(first)["spec_id"]
        second = self.run_of("platform", "executing", began=self.t - HOUR, cost=4.0)
        b = self.ledger.run(second)["spec_id"]
        held = self.run_of("platform", "queued")
        rec = self.ledger.run(held)
        rec["queue_reason"] = "held: program platform has $100.00 of its $120.00 of this window spent or committed. More."
        self.ledger.save_run(held, rec)
        c = self.planned('A "planned" task [with] marks', "program: platform\nexpect_usd: 9\nexpect_hours: 1.5\nafter: %s\n" % b.split("-")[0])
        other = self.run_of("rover-cell", "done", began=self.t - 5 * HOUR, ended=self.t - 4 * HOUR, cost=1.0)
        return a, b, self.ledger.run(held)["spec_id"], c, self.ledger.run(other)["spec_id"]

    def test_the_tasks_of_a_program_with_their_status_and_what_they_took(self):
        a, b, h, c, other = self.world()
        found = {t["id"]: t for t in board.tasks(self.ledger, "platform")}
        self.assertEqual(sorted(found), sorted([a, b, h, c]))
        self.assertEqual([found[i]["status"] for i in (a, b, h, c)], ["done", "running", "held", "planned"])
        self.assertEqual((found[a]["spent_usd"], found[a]["hours"], found[a]["result"]), (12.5, 2.0, "The checks take 2 s | not 20 minutes."))
        self.assertEqual((found[c]["after"], found[c]["expect_usd"], found[c]["spent_usd"]), ([b], 9.0, None))
        self.assertEqual([t["id"] for t in board.tasks(self.ledger, "rover-cell")], [other])

    def test_the_graph_is_a_mermaid_diagram_and_a_table(self):
        a, b, h, c, _ = self.world()
        text = board.graph_md(self.ledger, "platform", "4 platform")
        n = lambda spec_id: spec_id.split("-")[0]  # noqa: E731
        self.assertTrue(text.startswith("# 4 platform: task graph\n\n" + board.NOTE))
        self.assertIn("4 task(s): 1 running, 1 held, 1 planned, 1 done.", text)
        self.assertIn("```mermaid\nflowchart LR\n", text)
        self.assertIn('  t%s["%s CSV export<br/>done · $12.50"]:::done' % (n(a), n(a)), text)
        self.assertIn('  t%s["%s CSV export<br/>running · $4.00"]:::running' % (n(b), n(b)), text)
        self.assertIn('  t%s("%s A  planned  task  with  marks<br/>planned · forecast $9.00"):::planned' % (n(c), n(c)), text)
        self.assertIn("  t%s --> t%s" % (n(b), n(c)), text)
        self.assertIn("classDef running", text)
        self.assertIn("| [%s CSV export](../../drafts/%s.md) | done | — | $30.00 | $12.50 · 2.0 h | The checks take 2 s \\| not 20 minutes. |" % (n(a), a), text)
        self.assertIn('| [%s A "planned" task [with] marks](../../drafts/%s.md) | planned | %s | $9.00 · 1.5 h | — | — |' % (n(c), c, n(b)), text)
        self.assertIn("| held | — | $30.00 | $0.00 · 0.0 h | held: program platform has $100.00 of its $120.00 of this window spent or committed. |", text)
        self.assertEqual(board.graph_md(self.ledger, "layout-gen"), "# layout-gen: task graph\n\n%s\n\nNo task names this program yet.\n" % board.NOTE)

    def test_a_task_of_another_program_that_one_needs_is_drawn_as_a_plain_node(self):
        other = self.ledger.run(self.run_of("rover-cell", "done", began=self.t - 5 * HOUR, ended=self.t - 4 * HOUR, cost=1.0))["spec_id"]
        mine = self.planned("Needs the rover", "program: platform\nexpect_usd: 9\nafter: %s\n" % other)
        text = board.graph_md(self.ledger, "platform")
        self.assertIn('  t%s("%s, of another program")' % (other.split("-")[0], other), text)
        self.assertIn("  t%s --> t%s" % (other.split("-")[0], mine.split("-")[0]), text)


class Measure(Case):
    def test_a_measure_that_wraps_is_read_whole_and_stops_at_the_next_item(self):
        write_text(self.ledger.desk / "programs" / "layout-gen" / "program.md",
                   "# P\n\n- **Measure:** wall time and dollars to a valid layout, over a fixed\n  benchmark of constraint sets.\n"
                   "  No baseline yet.\n- Second objective: a proof.\n")
        self.assertEqual(board.measure(self.ledger, "layout-gen"),
                         "wall time and dollars to a valid layout, over a fixed benchmark of constraint sets. No baseline yet.")
        write_text(self.ledger.desk / "programs" / "platform" / "program.md", "Measure: minutes to checks\n\nMore.\n")
        self.assertEqual(board.measure(self.ledger, "platform"), "minutes to checks")
        self.assertEqual(board.measure(self.ledger, "rover-cell"), "")


class Scoreboard(Case):
    def test_the_scoreboard_has_shares_measures_forecasts_and_slots(self):
        done = self.run_of("platform", "done", began=self.t - 5 * HOUR, ended=self.t - 3 * HOUR, cost=15.0, expect=30.0)
        write_json(self.ledger.mirror_dir(done) / "status.json", {"state": "done", "cost": {"usd": 15.0}, "elapsed_s": 5400})
        self.run_of("platform", "failed", began=self.t - 2 * HOUR, ended=self.t - HOUR, cost=45.0, expect=30.0, cap=60)
        write_text(self.ledger.desk / "programs" / "platform" / "program.md",
                   "# Platform\n\n## For engineers\n\n- **Measure:** minutes from a change to verified checks, now 20 | was 38\n")
        text = board.scoreboard_md(self.ledger, self.t)
        self.assertTrue(text.startswith("# Scoreboard\n\n" + board.NOTE))
        self.assertIn("To share: $800 and 672 slot-hours.", text)
        self.assertIn("| [platform](programs/platform/graph.md) | 15% | $60.00 | 50% of $120 | $0.00 | $0.00 | 3.0 of 101 | 0 | 0 | 0 |", text)
        self.assertIn("| [rover-cell](programs/rover-cell/graph.md) | 45% | $0.00 | 0% of $360 |", text)
        self.assertIn("| [platform](programs/platform/program.md) | minutes from a change to verified checks, now 20 \\| was 38 |", text)
        self.assertIn("| [layout-gen](programs/layout-gen/program.md) | not stated yet |", text)
        self.assertIn("| platform | 2 | 1 | 0 | 1 | 1.00× | — |", text)
        self.assertIn("- Slot-hours used in this window: 3.0 of the window's 672.", text)
        self.assertIn("- Manager turns started in this window: 0, costing $0.00.", text)

    def test_write_replaces_only_what_changed_and_nothing_without_programs(self):
        changed = board.write(self.ledger, self.t)
        self.assertEqual(sorted(str(p.relative_to(self.ledger.desk)) for p in changed),
                         ["programs/field-placement/graph.md", "programs/layout-gen/graph.md", "programs/platform/graph.md",
                          "programs/rover-cell/graph.md", "scoreboard.md"])
        self.assertEqual(board.write(self.ledger, self.t), [], "the same ledger writes nothing a second time")
        self.run_of("platform", "queued")
        self.assertEqual(sorted(p.name for p in board.write(self.ledger, self.t)), ["graph.md", "scoreboard.md"])
        programs.path(self.ledger).unlink()
        self.assertEqual(board.write(self.ledger, self.t), [])

    def test_org_board_writes_now_and_the_pump_writes_once_a_minute_without_ever_raising(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.ledger.root), "board"]), 0)
        self.assertIn("wrote %s" % (self.ledger.desk / "scoreboard.md"), out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--home", str(self.ledger.root), "board"])
        self.assertIn("nothing changed", out.getvalue())
        (self.ledger.desk / "scoreboard.md").unlink()
        board._last["at"] = 0.0
        self.assertIsNone(pumpd.one_pass(self.ledger))
        self.assertTrue((self.ledger.desk / "scoreboard.md").exists(), "a pass of the pump wrote it")
        (self.ledger.desk / "scoreboard.md").unlink()
        self.assertIsNone(pumpd.one_pass(self.ledger))
        self.assertFalse((self.ledger.desk / "scoreboard.md").exists(), "not again within the minute")
        board._last["at"] = 0.0
        said = []
        original = board.write
        board.write = lambda ledger: (_ for _ in ()).throw(ValueError("broken"))
        try:
            self.assertEqual(board.write_due(self.ledger, said.append), [])
        finally:
            board.write = original
        self.assertEqual(said, ["board: ValueError: broken"])


if __name__ == "__main__":
    unittest.main()
